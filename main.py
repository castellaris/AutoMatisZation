import asyncio
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from telegram import InputFile, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    TypeHandler,
    filters,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    print(
        "[ERROR] Не задана переменная окружения BOT_TOKEN. "
        "Добавьте её в Render -> Environment Variables и перезапустите сервис.",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(1)

OWNER_ID = int(os.getenv("OWNER_ID", "8671416821"))
TZ = timezone(timedelta(hours=5))
DB_FILE = Path(__file__).with_name("bot_data.db")
MAX_REPEAT, MAX_ANIM, MAX_SNAP = 20, 40, 2000

db = sqlite3.connect(DB_FILE, check_same_thread=False)
db_lock = threading.Lock()
db.execute("PRAGMA journal_mode = WAL")
db.execute("""
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS snapshots (
    conn_id      TEXT    NOT NULL,
    chat_id      INTEGER NOT NULL,
    message_id   INTEGER NOT NULL,
    chat         TEXT    NOT NULL,
    who          TEXT    NOT NULL,
    text         TEXT    NOT NULL,
    media_blob   BLOB,
    media_mime   TEXT,
    ttl          INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT    NOT NULL,
    media_status TEXT    NOT NULL DEFAULT 'none',
    PRIMARY KEY (conn_id, chat_id, message_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT    NOT NULL,
    kind         TEXT    NOT NULL,
    chat         TEXT    NOT NULL,
    who          TEXT    NOT NULL,
    text         TEXT    NOT NULL,
    ttl          INTEGER NOT NULL DEFAULT 0,
    media_blob   BLOB,
    media_status TEXT    NOT NULL DEFAULT 'none'
)
""")
for table, col_def in (
    ("events", "media_blob BLOB"),
    ("snapshots", "media_status TEXT NOT NULL DEFAULT 'none'"),
    ("events", "media_status TEXT NOT NULL DEFAULT 'none'"),
):
    cols = {r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()}
    col_name = col_def.split()[0]
    if col_name not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")
db.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_updated_at ON snapshots (updated_at)")
db.execute("CREATE INDEX IF NOT EXISTS idx_events_id_desc ON events (id DESC)")
db.commit()

data = {
    "replies": {"привет": "Здравствуйте! Чем помочь?"},
    "users": [],
    "daily": [],
    "members": {},
    "muted": {},
}
row = db.execute("SELECT v FROM kv WHERE k = 'data'").fetchone()
if row:
    try:
        data.update(json.loads(row[0]))
    except json.JSONDecodeError:
        pass
removed_log = {}  # сообщения, которые бот сам удалил из-за мута


def log_console(msg: str):
    ts = datetime.now(TZ).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def save():
    with db_lock:
        db.execute(
            "INSERT INTO kv(k, v) VALUES('data', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (json.dumps(data, ensure_ascii=False),),
        )
        db.commit()


def has_ttl(msg) -> bool:
    for obj in (msg, getattr(msg, "photo", None) and msg.photo[-1], msg.video, msg.document):
        if not obj:
            continue
        for attr in ("model_extra", "api_kwargs"):
            bag = getattr(obj, attr, None)
            if isinstance(bag, dict) and any(
                bag.get(k) for k in ("ttl_seconds", "view_once", "is_ephemeral")
            ):
                return True
    return bool(getattr(msg, "has_media_spoiler", False))


def trim_snapshots():
    with db_lock:
        cnt = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        if cnt > MAX_SNAP:
            db.execute(
                """
                DELETE FROM snapshots
                WHERE rowid IN (
                    SELECT rowid FROM snapshots ORDER BY updated_at ASC, rowid ASC LIMIT ?
                )
                """,
                (cnt - MAX_SNAP,),
            )
            db.commit()


def push_event(
    kind: str,
    chat: str,
    who: str,
    text: str,
    ttl: bool = False,
    media_blob: bytes | None = None,
    media_status: str = "none",
):
    ts = datetime.now(TZ).strftime("%H:%M")
    with db_lock:
        cur = db.execute(
            """INSERT INTO events(ts, kind, chat, who, text, ttl, media_blob, media_status)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
            (ts, kind, chat, who, text[:250], int(ttl), media_blob, media_status),
        )
        ev_id = cur.lastrowid
        db.execute("""
            DELETE FROM events
            WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 100)
        """)
        db.commit()
    media_info = f"{len(media_blob)}B" if media_blob else media_status
    log_console(
        f"SQLite events: ДОБАВЛЕНО #{ev_id} | kind={kind} | ttl={int(ttl)} | "
        f"media={media_info} | chat={chat!r} | who={who!r}"
    )
    return ev_id


def get_snapshot(conn_id, chat_id: int, message_id: int):
    cid = conn_id or "std"
    with db_lock:
        return db.execute(
            """SELECT chat, who, text, media_blob, media_mime, ttl, media_status
               FROM snapshots WHERE conn_id = ? AND chat_id = ? AND message_id = ?""",
            (cid, chat_id, message_id),
        ).fetchone()


def pop_snapshot(conn_id, chat_id: int, message_id: int):
    cid = conn_id or "std"
    with db_lock:
        row_snap = db.execute(
            """SELECT chat, who, text, media_blob, media_mime, ttl, media_status
               FROM snapshots WHERE conn_id = ? AND chat_id = ? AND message_id = ?""",
            (cid, chat_id, message_id),
        ).fetchone()
        if row_snap:
            db.execute(
                "DELETE FROM snapshots WHERE conn_id = ? AND chat_id = ? AND message_id = ?",
                (cid, chat_id, message_id),
            )
            db.commit()
        return row_snap


async def cache_msg(msg, context: ContextTypes.DEFAULT_TYPE, record_media_event: bool = False):
    if not msg:
        return
    conn_id = getattr(msg, "business_connection_id", None) or "std"
    prev = get_snapshot(conn_id, msg.chat.id, msg.message_id)
    media_blob = prev[3] if prev else None
    media_mime = prev[4] if prev else None
    ttl = bool(prev[5]) if prev else False
    if has_ttl(msg):
        ttl = True

    had_photo = bool(msg.photo)
    media_status = (prev[6] if prev else None) or ("saved" if media_blob else "none")
    if had_photo and media_blob is None:
        try:
            tg_file = await context.bot.get_file(msg.photo[-1].file_id)
            buf = BytesIO()
            await tg_file.download_to_memory(out=buf)
            media_blob = buf.getvalue()
            media_mime = "image/jpeg"
            media_status = "saved"
            log_console(f"ФОТО СОХРАНЕНО {conn_id}:{msg.chat.id}#{msg.message_id} ({len(media_blob)}B)")
        except TelegramError as e:
            ttl = True
            media_status = "ttl_expired"
            log_console(f"ФОТО ИСТЕКЛО/НЕДОСТУПНО {conn_id}:{msg.chat.id}#{msg.message_id}: {e}")

    user = msg.from_user
    who = (
        f"{user.full_name} (@{user.username})"
        if user and user.username
        else (user.full_name if user else "Неизвестно")
    )
    chat = msg.chat.title or msg.chat.full_name or str(msg.chat.id)
    text = msg.text or msg.caption or ""
    now_iso = datetime.now(TZ).isoformat(timespec="seconds")

    with db_lock:
        db.execute(
            """
            INSERT INTO snapshots(
                conn_id, chat_id, message_id, chat, who, text,
                media_blob, media_mime, ttl, updated_at, media_status
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conn_id, chat_id, message_id) DO UPDATE SET
                chat = excluded.chat,
                who = excluded.who,
                text = excluded.text,
                media_blob = COALESCE(excluded.media_blob, snapshots.media_blob),
                media_mime = COALESCE(excluded.media_mime, snapshots.media_mime),
                ttl = MAX(snapshots.ttl, excluded.ttl),
                updated_at = excluded.updated_at,
                media_status = CASE
                    WHEN excluded.media_blob IS NOT NULL THEN 'saved'
                    WHEN excluded.media_status = 'ttl_expired' THEN 'ttl_expired'
                    ELSE snapshots.media_status
                END
            """,
            (
                conn_id,
                msg.chat.id,
                msg.message_id,
                chat,
                who,
                text,
                media_blob,
                media_mime,
                int(ttl),
                now_iso,
                media_status,
            ),
        )
        db.commit()
    trim_snapshots()

    if had_photo or ttl:
        log_console(
            f"SQLite snapshots: обновлён {conn_id}:{msg.chat.id}#{msg.message_id} | "
            f"ttl={int(ttl)} | status={media_status} | от={who!r}"
        )

    if record_media_event and (had_photo or ttl):
        note = text or (
            "[самоуничтожающееся фото истекло/не отдано API]"
            if media_status == "ttl_expired"
            else "[фото]"
        )
        push_event(
            "TTL" if ttl else "PHOTO",
            chat,
            who,
            note,
            ttl=ttl,
            media_blob=media_blob,
            media_status=media_status,
        )


async def notify_owner(context: ContextTypes.DEFAULT_TYPE, text: str, media_blob: bytes | None = None):
    if not OWNER_ID:
        return
    try:
        if media_blob:
            bio = BytesIO(media_blob)
            bio.name = "snapshot.jpg"
            await context.bot.send_photo(
                OWNER_ID, InputFile(bio, filename="snapshot.jpg"), caption=text[:1024]
            )
        else:
            await context.bot.send_message(OWNER_ID, text[:4000])
    except TelegramError as e:
        log_console(f"Не удалось отправить отчёт владельцу: {e}")


def args_text(update: Update) -> str:
    parts = update.effective_message.text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def command(update: Update) -> str:
    return update.effective_message.text.split()[0][1:].split("@")[0].lower()


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat, user = update.effective_chat, update.effective_user
    if user.id == OWNER_ID or chat.type == "private":
        return True
    sender = update.effective_message.sender_chat
    if sender and sender.id == chat.id:
        return True
    member = await context.bot.get_chat_member(chat.id, user.id)
    return member.status in ("administrator", "creator")


# ---------- удаление команды и анимация мута ----------
async def delete_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    try:
        if msg.business_connection_id:
            await context.bot.delete_business_messages(msg.business_connection_id, [msg.message_id])
        else:
            await msg.delete()
    except TelegramError as e:
        log_console(f"Не удалось удалить сообщение (проверьте право на удаление): {e}")


def clean(func):
    """Сначала удаляет команду, затем выполняет её."""

    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await delete_message(update, context)
        await func(update, context)

    return wrapper


async def mute_animation(update: Update, context: ContextTypes.DEFAULT_TYPE, muting: bool):
    if muting:
        frames = ["🔊 Включаю мут ▰▱▱", "🔉 Включаю мут ▰▰▱", "🔈 Включаю мут ▰▰▰", "🔇 Мут включён"]
    else:
        frames = ["🔇 Снимаю мут ▰▱▱", "🔈 Снимаю мут ▰▰▱", "🔉 Снимаю мут ▰▰▰", "🔊 Мут снят"]
    msg = update.effective_message
    try:
        sent = await context.bot.send_message(
            update.effective_chat.id,
            frames[0],
            business_connection_id=msg.business_connection_id,
        )
        for frame in frames[1:]:
            await asyncio.sleep(0.7)
            await sent.edit_text(frame)
    except TelegramError as e:
        log_console(f"Анимация прервана: {e}")


# ---------- учёт участников и мут ----------
async def watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    cid = str(update.effective_chat.id)
    if msg.sender_chat or not user or user.is_bot:
        return
    await cache_msg(msg, context, record_media_event=True)
    members = data["members"].setdefault(cid, {})
    name = user.username or ""
    if members.get(str(user.id)) != name:
        members[str(user.id)] = name
        save()
    if user.id in data["muted"].get(cid, []):
        content = msg.text or msg.caption or "[вложение]"
        try:
            await msg.delete()
            removed_log.setdefault(cid, deque(maxlen=20)).append(f"{user.full_name}: {content[:150]}")
        except TelegramError as e:
            log_console(f"Не удалось удалить: {e}")
        raise ApplicationHandlerStop


async def moderation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.message, update.effective_chat
    if chat.type == "private" or not await is_admin(update, context):
        await msg.reply_text("Только для админов группы.")
        return
    cid, cmd = str(chat.id), command(update)

    if cmd == "log":
        text = "\n".join(removed_log.get(cid, [])) or "Удалённых из-за мута нет."
        try:
            await context.bot.send_message(update.effective_user.id, text[:4000])
        except TelegramError:
            await msg.reply_text("Сначала напишите боту /start в личке.")
        return

    target = None
    reply = msg.reply_to_message
    if reply and reply.from_user and not reply.sender_chat:
        target = reply.from_user.id
    elif args_text(update):
        name = args_text(update).lstrip("@").casefold()
        target = next(
            (int(i) for i, n in data["members"].get(cid, {}).items() if n.casefold() == name),
            None,
        )
    if not target:
        await msg.reply_text("Ответьте командой на сообщение или укажите @username того, кто уже писал.")
        return

    muted = data["muted"].setdefault(cid, [])
    if cmd == "mute":
        member = await context.bot.get_chat_member(chat.id, target)
        if target == OWNER_ID or member.status in ("administrator", "creator"):
            await msg.reply_text("Админов мутить нельзя.")
            return
        if target not in muted:
            muted.append(target)
    else:
        if target in muted:
            muted.remove(target)
    save()
    await mute_animation(update, context, cmd == "mute")


# ---------- анимация, повторы, отметка всех ----------
async def animate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, mode = args_text(update), command(update)
    if not text or len(text) > MAX_ANIM:
        await update.effective_message.reply_text(f"Пример: /{mode} привет (до {MAX_ANIM} символов)")
        return
    n = len(text)
    if mode == "ltr":
        frames = [text[:i] for i in range(1, n + 1)]
    elif mode == "rtl":
        frames = [text[-i:] for i in range(1, n + 1)]
    else:
        frames = [
            text if 2 * i >= n else f"{text[:i]} … {text[-i:]}"
            for i in range(1, (n + 1) // 2 + 1)
        ]
    sent, last = None, ""
    try:
        for frame in (f.strip() for f in frames):
            if not frame or frame == last:
                continue
            if sent:
                await sent.edit_text(frame)
            else:
                sent = await update.effective_message.reply_text(frame)
            last = frame
            await asyncio.sleep(0.7)
    except TelegramError as e:
        log_console(f"Анимация прервана: {e}")


async def repeat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.business_message and not await is_admin(update, context):
        await update.effective_message.reply_text("Только для админов.")
        return
    try:
        count, text = args_text(update).split(maxsplit=1)
        count = int(count)
        if not 1 <= count <= MAX_REPEAT:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text(f"Пример: /repeat 5 привет (от 1 до {MAX_REPEAT})")
        return
    try:
        for _ in range(count):
            await context.bot.send_message(
                update.effective_chat.id,
                text,
                business_connection_id=update.effective_message.business_connection_id,
            )
            await asyncio.sleep(1.5)
    except TelegramError as e:
        log_console(f"Повтор прерван: {e}")


async def tag_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private" or not await is_admin(update, context):
        await update.message.reply_text("Только для админов группы.")
        return
    members = data["members"].get(str(update.effective_chat.id), {})
    names = [f"@{n}" for n in members.values() if n]
    if not names:
        await update.message.reply_text("Пока никого не знаю: участники должны написать в чат.")
    for i in range(0, len(names), 5):
        await update.effective_chat.send_message(
            f"{args_text(update)[:500]}\n{' '.join(names[i:i + 5])}"
        )
        await asyncio.sleep(1.5)


# ---------- прежние функции ----------
async def broadcast(context, text):
    sent = 0
    for chat_id in data["users"]:
        try:
            await context.bot.send_message(chat_id, text)
            sent += 1
        except TelegramError as e:
            log_console(f"Не отправлено {chat_id}: {e}")
    return sent


async def daily_job(context):
    await broadcast(context, context.job.data)


async def remind_job(context):
    await context.bot.send_message(context.job.chat_id, f"⏰ Напоминание: {context.job.data}")


def schedule_daily(app, item):
    t = datetime.strptime(item["time"], "%H:%M").time().replace(tzinfo=TZ)
    app.job_queue.run_daily(daily_job, t, data=item["text"], name="daily")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id not in data["users"]:
        data["users"].append(update.effective_chat.id)
        save()
    await update.message.reply_text(
        "/ltr, /rtl, /both текст – анимация\n/repeat 5 текст – повтор\n"
        "/mute, /unmute @username (или ответом)\n/log – что удалено мутом\n"
        "/history [photo <id>] – история и фото из SQLite\n"
        "/all текст – отметить участников\n/remind 10 текст\n/stop – отписаться\n\n"
        "Владельцу: /add слово | ответ, /del, /list, /send, /daily 09:00 текст, /cleardaily"
    )


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id in data["users"]:
        data["users"].remove(update.effective_chat.id)
        save()
    await update.message.reply_text("Вы отписаны.")


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Ваш ID: {update.effective_user.id}")


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("Команда только для владельца.")
        return
    arg = args_text(update).lower()
    if arg.startswith("photo "):
        try:
            eid = int(arg.split()[1])
        except (IndexError, ValueError):
            await update.message.reply_text("Пример: /history photo 12")
            return
        with db_lock:
            row_ev = db.execute(
                "SELECT id, ts, kind, chat, who, text, ttl, media_blob, media_status FROM events WHERE id = ?",
                (eid,),
            ).fetchone()
        if not row_ev:
            await update.message.reply_text(f"Запись #{eid} не найдена.")
            return
        _, ts, kind, chat, who, text, ttl, blob, status = row_ev
        ttl_note = " (TTL)" if ttl else ""
        status_note = f" [{status}]" if status and status != "none" else ""
        caption = f"#{eid} [{ts}] {kind}{ttl_note}{status_note} | {chat} | {who}: {text}"
        await notify_owner(context, caption, blob)
        return

    with db_lock:
        rows = db.execute(
            """SELECT id, ts, kind, chat, who, text, ttl, (media_blob IS NOT NULL), media_status
               FROM events ORDER BY id DESC LIMIT 20"""
        ).fetchall()
        snap_cnt = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        ev_cnt = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if not rows:
        await update.message.reply_text(
            f"История в SQLite пуста (snapshots: {snap_cnt}, events: {ev_cnt})."
        )
        return
    lines = [
        f"#{eid} [{ts}] {kind}{' (TTL)' if ttl else ''}"
        f"{' 🖼' if has_img else f' [{status}]' if status == 'ttl_expired' else ''}"
        f" | {chat} | {who}: {text}"
        for eid, ts, kind, chat, who, text, ttl, has_img, status in reversed(rows)
    ]
    await update.message.reply_text(("\n".join(lines) + "\n\nФото: /history photo <id>")[:4000])


async def remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        minutes, text = args_text(update).split(maxsplit=1)
        minutes = int(minutes)
        if not 1 <= minutes <= 10080:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Пример: /remind 10 чайник")
        return
    context.job_queue.run_once(remind_job, minutes * 60, data=text, chat_id=update.effective_chat.id)
    await update.message.reply_text(f"Напомню через {minutes} мин.")


async def owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("Команда только для владельца.")
        return
    cmd, arg = command(update), args_text(update)
    answer = "Неверный формат, смотрите /start"
    if cmd == "add" and "|" in arg:
        key, reply = (s.strip() for s in arg.split("|", 1))
        if key and reply:
            data["replies"][key.casefold()] = reply
            answer = "Автоответ сохранён."
    elif cmd == "del":
        answer = "Удалено." if data["replies"].pop(arg.casefold(), None) else "Такого слова нет."
    elif cmd == "list":
        answer = "\n".join(f"{k} → {v}" for k, v in data["replies"].items()) or "Список пуст."
    elif cmd == "send" and arg:
        answer = f"Отправлено: {await broadcast(context, arg)}"
    elif cmd == "daily":
        try:
            time_str, text = arg.split(maxsplit=1)
            item = {"time": time_str, "text": text}
            schedule_daily(context.application, item)
            data["daily"].append(item)
            answer = f"Буду отправлять каждый день в {time_str}."
        except ValueError:
            pass
    elif cmd == "cleardaily":
        for job in context.job_queue.get_jobs_by_name("daily"):
            job.schedule_removal()
        data["daily"] = []
        answer = "Расписание очищено."
    save()
    await update.message.reply_text(answer[:4000])


async def auto_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cache_msg(update.message, context, record_media_event=True)
    text = (update.message.text or "").casefold()
    for key, reply in data["replies"].items():
        if key in text:
            await update.message.reply_text(reply)
            return
    if update.effective_chat.type == "private":
        await update.message.reply_text("Спасибо за сообщение! Отвечу позже.")


async def secretary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Режим секретаря: ваши команды, автоответы и учёт медиа/TTL."""
    msg = update.business_message
    raw_keys = sorted(update.to_dict().keys()) if hasattr(update, "to_dict") else []
    log_console(
        f"BUSINESS_MESSAGE chat={msg.chat.id} msg={msg.message_id} "
        f"from={msg.from_user.id if msg.from_user else None} "
        f"photo={bool(msg.photo)} text={bool(msg.text or msg.caption)} keys={raw_keys}"
    )
    await cache_msg(msg, context, record_media_event=True)
    conn = await context.bot.get_business_connection(msg.business_connection_id)
    rights = getattr(conn, "rights", None)
    can_reply = bool(rights and rights.can_reply) if hasattr(conn, "rights") else conn.can_reply
    if OWNER_ID and conn.user.id != OWNER_ID:
        log_console(f"Пропущено: conn.user={conn.user.id} != OWNER_ID={OWNER_ID}")
        return
    if msg.sender_business_bot:
        return
    key_chat = f"b{msg.chat.id}"
    muted = data["muted"].get(key_chat, [])
    if msg.from_user.id != conn.user.id and msg.from_user.id in muted:
        await delete_message(update, context)
        return
    if not msg.text:
        return
    if not can_reply:
        return
    if msg.from_user.id == conn.user.id:
        if not msg.text.startswith("/"):
            return
        cmd = command(update)
        if cmd in ("ltr", "rtl", "both"):
            await clean(animate)(update, context)
        elif cmd == "repeat":
            await clean(repeat)(update, context)
        elif cmd in ("mute", "unmute"):
            await delete_message(update, context)
            data["muted"][key_chat] = [msg.chat.id] if cmd == "mute" else []
            save()
            await mute_animation(update, context, cmd == "mute")
        return
    text = msg.text.casefold()
    for key, reply in data["replies"].items():
        if key in text:
            await msg.reply_text(reply)
            return


# ---------- правки и удаления из SQLite ----------
async def edited(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.edited_message or update.edited_business_message
    if not msg:
        return
    conn_id = getattr(msg, "business_connection_id", None) or "std"
    prev = get_snapshot(conn_id, msg.chat.id, msg.message_id)
    old_text = (prev[2] if prev else "") or "[нет текста/кэша]"
    new_text = msg.text or msg.caption or "[вложение]"
    await cache_msg(msg, context, record_media_event=False)
    if old_text == new_text:
        log_console(f"EDIT без изменения текста: {conn_id}:{msg.chat.id}#{msg.message_id}")
        return
    ttl = bool((prev and prev[5]) or has_ttl(msg))
    chat = msg.chat.title or msg.chat.full_name or str(msg.chat.id)
    who = msg.from_user.full_name if msg.from_user else (prev[1] if prev else "Неизвестно")
    old_blob = prev[3] if prev else None
    old_status = prev[6] if prev else "none"
    push_event(
        "EDIT",
        chat,
        who,
        f"{old_text} -> {new_text}",
        ttl=ttl,
        media_blob=old_blob,
        media_status=old_status,
    )
    await notify_owner(
        context,
        f"✏️ Исправлено в «{chat}»{' 🔥 [TTL]' if ttl else ''}\n"
        f"От: {who}\nБыло: {old_text}\nСтало: {new_text}",
        old_blob,
    )


async def deleted_business(update: Update, context: ContextTypes.DEFAULT_TYPE):
    deleted = getattr(update, "deleted_business_messages", None)
    if not deleted:
        return
    chat = deleted.chat.full_name or deleted.chat.title or str(deleted.chat.id)
    raw_keys = sorted(update.to_dict().keys()) if hasattr(update, "to_dict") else []
    log_console(
        f"DELETED_BUSINESS_MESSAGES chat={chat!r} conn={deleted.business_connection_id} "
        f"ids={list(deleted.message_ids)} keys={raw_keys}"
    )
    for mid in deleted.message_ids:
        snap = pop_snapshot(deleted.business_connection_id, deleted.chat.id, mid)
        if not snap:
            log_console(f"DEL #{mid}: нет в snapshots (TTL_MISS — возможно, истекло до кэширования)")
            push_event(
                "TTL_MISS",
                chat,
                "?",
                f"#{mid} (нет в SQLite / возможно TTL)",
                ttl=True,
                media_status="ttl_expired",
            )
            await notify_owner(
                context,
                f"🗑 Удалено #{mid} в «{chat}»\n"
                f"⚠️ Снимка в SQLite не было (фото могло сгореть по TTL или не прийти в апдейте).",
            )
            continue
        _, who, text, media_blob, _, ttl, prev_status = snap
        ttl_flag = bool(ttl)
        if media_blob:
            status = "saved"
            shown_text = text or "[фото из кэша]"
        elif ttl_flag or prev_status == "ttl_expired":
            status = "ttl_expired"
            shown_text = text or "[самоуничтожающееся фото истекло, файл недоступен]"
        else:
            status = "none"
            shown_text = text or "[без текста]"

        log_console(f"DEL #{mid}: найдено в SQLite, ttl={int(ttl_flag)}, status={status}")
        push_event("DEL", chat, who, shown_text, ttl=ttl_flag, media_blob=media_blob, media_status=status)
        ttl_line = (
            "\n🔥 Эффект автоудаления (TTL): файл восстановить невозможно"
            if (ttl_flag and not media_blob)
            else ""
        )
        await notify_owner(
            context,
            f"🗑 Удалено{' 🔥 [TTL]' if ttl_flag else ''}\n"
            f"Чат: {chat}\nОт: {who}\nТекст: {shown_text}{ttl_line}",
            media_blob,
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log_console(f"ОШИБКА: {type(context.error).__name__}: {context.error}")


async def check_setup(app: Application):
    with db_lock:
        snap_cnt = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        ev_cnt = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    log_console(f"SQLite: {DB_FILE.resolve()} (snapshots={snap_cnt}, events={ev_cnt})")
    me = await app.bot.get_me()
    print(f"Бот @{me.username}", flush=True)
    print(
        f"Secretary Mode: {'включён' if me.can_connect_to_business else 'ВЫКЛЮЧЕН (включите в @BotFather)'}",
        flush=True,
    )
    print(
        f"Group Privacy: {'отключён' if me.can_read_all_group_messages else 'ВКЛЮЧЁН (Bot Settings -> Group Privacy)'}",
        flush=True,
    )


class Health(BaseHTTPRequestHandler):
    """Ответ для Render: веб-сервис обязан слушать порт."""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def start_web():
    if port := os.getenv("PORT"):
        server = ThreadingHTTPServer(("0.0.0.0", int(port)), Health)
        threading.Thread(target=server.serve_forever, daemon=True).start()


def keep_awake():
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return

    def ping():
        while True:
            time.sleep(600)
            try:
                urllib.request.urlopen(url, timeout=30).close()
            except Exception as e:
                log_console(f"Пинг не прошёл: {e}")

    threading.Thread(target=ping, daemon=True).start()


def main():
    start_web()
    keep_awake()
    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(check_setup)
        .defaults(Defaults(do_quote=False))
        .build()
    )
    app.add_error_handler(on_error)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, watch), group=-1)
    new = filters.UpdateType.MESSAGE
    for names, func in (
        (["start"], start),
        (["stop"], stop),
        (["myid"], myid),
        (["history"], history_cmd),
        (["remind"], remind),
        (["mute", "unmute", "log"], moderation),
        (["add", "del", "list", "send", "daily", "cleardaily"], owner),
    ):
        app.add_handler(CommandHandler(names, clean(func), filters=new))
    for names, func in (
        (["ltr", "rtl", "both"], animate),
        (["repeat"], repeat),
        (["all"], tag_all),
    ):
        app.add_handler(CommandHandler(names, clean(func), filters=new, block=False))
    app.add_handler(MessageHandler(new & filters.TEXT & ~filters.COMMAND, auto_reply))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, edited))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, secretary, block=False))
    if hasattr(filters.UpdateType, "EDITED_BUSINESS_MESSAGE"):
        app.add_handler(MessageHandler(filters.UpdateType.EDITED_BUSINESS_MESSAGE, edited))
    app.add_handler(TypeHandler(Update, deleted_business), group=1)
    for item in data["daily"]:
        schedule_daily(app, item)
    log_console("Бот запущен")
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1, drop_pending_updates=False)


if __name__ == "__main__":
    main()
