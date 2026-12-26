import asyncio
import base64
import json
import os
import sqlite3
import struct
import sys
import threading
import time
import urllib.request
import zlib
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
BASE_DIR = Path(__file__).resolve().parent
DB_FILE = BASE_DIR / "bot_data.db"
JSON_CANDIDATES = [
    BASE_DIR / "media_import.json",
    BASE_DIR / "bot_data.json",
]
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
    media_mime   TEXT    NOT NULL DEFAULT 'image/png',
    media_status TEXT    NOT NULL DEFAULT 'none'
)
""")
for table, col_def in (
    ("events", "media_blob BLOB"),
    ("events", "media_mime TEXT NOT NULL DEFAULT 'image/png'"),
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
removed_log = {}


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


def build_placeholder_png(title: str, subtitle: str, ttl: bool = True) -> bytes:
    """Генерирует компактную PNG-карточку без внешних зависимостей."""
    width, height = 640, 360
    bg = (46, 18, 24) if ttl else (26, 32, 44)
    accent = (220, 76, 65) if ttl else (76, 145, 220)
    border = (95, 42, 48) if ttl else (54, 68, 92)

    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0
        for x in range(width):
            in_border = x < 12 or x >= width - 12 or y < 12 or y >= height - 12
            in_bar = 44 <= y <= 76 and 44 <= x <= width - 44
            in_badge = (140 <= x <= 500) and (155 <= y <= 225)
            if in_bar:
                r, g, b = accent
            elif in_badge:
                r, g, b = (32, 36, 48)
            elif in_border:
                r, g, b = border
            else:
                r, g, b = bg
            raw.extend((r, g, b))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack("!I", len(payload)) + tag + payload + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    meta_text = f"Event\x00{title[:70]} | {subtitle[:120]}".encode("latin-1", errors="replace")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"tEXt", meta_text)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def decode_media_from_entry(entry: dict) -> tuple[bytes | None, str]:
    """Извлекает байты изображения из base64, data URI или локального файла."""
    raw_b64 = entry.get("media_base64") or entry.get("image_base64") or entry.get("blob_b64")
    mime = entry.get("media_mime") or "image/jpeg"
    if isinstance(raw_b64, str) and raw_b64.strip():
        s = raw_b64.strip()
        if s.startswith("data:") and ";base64," in s:
            header, s = s.split(";base64,", 1)
            mime = header.removeprefix("data:") or mime
        try:
            blob = base64.b64decode(s, validate=False)
            if blob:
                return blob, mime
        except Exception as e:
            log_console(f"JSON base64 decode error: {e}")

    path_val = entry.get("media_path") or entry.get("file_path")
    if isinstance(path_val, str) and path_val.strip():
        p = Path(path_val)
        if not p.is_absolute():
            p = BASE_DIR / p
        if p.exists() and p.is_file():
            ext = p.suffix.lower()
            detected_mime = "image/png" if ext == ".png" else "image/webp" if ext == ".webp" else "image/jpeg"
            return p.read_bytes(), detected_mime

    return None, mime


def import_json_to_sqlite(json_path: Path | None = None) -> dict:
    """Переносит записи и медиа из JSON в SQLite (snapshots и events)."""
    targets = [json_path] if json_path else JSON_CANDIDATES
    imported_events = 0
    imported_snapshots = 0
    used_files = []

    for path in targets:
        if not path or not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            log_console(f"JSON import skipped ({path.name}): {e}")
            continue

        used_files.append(path.name)
        entries = payload if isinstance(payload, list) else payload.get("events", [])
        snap_entries = [] if isinstance(payload, list) else payload.get("snapshots", [])

        with db_lock:
            for item in snap_entries:
                if not isinstance(item, dict):
                    continue
                conn_id = str(item.get("conn_id") or "json")
                chat_id = int(item.get("chat_id") or 0)
                msg_id = int(item.get("message_id") or 0)
                chat = str(item.get("chat") or chat_id)
                who = str(item.get("who") or "JSON")
                text = str(item.get("text") or "")
                ttl = int(bool(item.get("ttl")))
                blob, mime = decode_media_from_entry(item)
                status = "saved" if blob else ("ttl_expired" if ttl else str(item.get("media_status") or "none"))
                now_iso = str(item.get("updated_at") or datetime.now(TZ).isoformat(timespec="seconds"))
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
                            ELSE excluded.media_status
                        END
                    """,
                    (conn_id, chat_id, msg_id, chat, who, text, blob, mime, ttl, now_iso, status),
                )
                imported_snapshots += 1

            for item in entries:
                if not isinstance(item, dict):
                    continue
                ts = str(item.get("ts") or datetime.now(TZ).strftime("%H:%M"))
                kind = str(item.get("kind") or "TTL")
                chat = str(item.get("chat") or "JSON")
                who = str(item.get("who") or "Неизвестно")
                text = str(item.get("text") or "[исчезнувшее фото]")
                ttl = bool(item.get("ttl", True))
                blob, mime = decode_media_from_entry(item)
                if blob:
                    status = "saved"
                else:
                    status = "ttl_expired" if ttl else "placeholder"
                    blob = build_placeholder_png(
                        f"{kind} {'TTL' if ttl else 'MEDIA'}",
                        f"{chat} | {who} | {text}",
                        ttl=ttl,
                    )
                    mime = "image/png"
                db.execute(
                    """
                    INSERT INTO events(ts, kind, chat, who, text, ttl, media_blob, media_mime, media_status)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (ts, kind, chat, who, text[:250], int(ttl), blob, mime, status),
                )
                imported_events += 1
            db.commit()

    if imported_events or imported_snapshots:
        log_console(
            f"JSON -> SQLite: импортировано events={imported_events}, "
            f"snapshots={imported_snapshots} из {used_files}"
        )
    return {
        "files": used_files,
        "events": imported_events,
        "snapshots": imported_snapshots,
    }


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
    media_mime: str = "image/png",
    media_status: str = "none",
    ensure_image_for_ttl: bool = True,
):
    ts = datetime.now(TZ).strftime("%H:%M")
    final_blob = media_blob
    final_mime = media_mime
    final_status = media_status

    if final_blob is None and ensure_image_for_ttl and (ttl or kind in ("TTL", "TTL_MISS", "PHOTO")):
        final_blob = build_placeholder_png(
            f"{kind} {'TTL' if ttl else 'MEDIA'}",
            f"{chat} | {who} | {text}",
            ttl=ttl,
        )
        final_mime = "image/png"
        if final_status == "none":
            final_status = "ttl_expired" if ttl else "placeholder"

    with db_lock:
        cur = db.execute(
            """INSERT INTO events(ts, kind, chat, who, text, ttl, media_blob, media_mime, media_status)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ts, kind, chat, who, text[:250], int(ttl), final_blob, final_mime, final_status),
        )
        ev_id = cur.lastrowid
        db.execute("""
            DELETE FROM events
            WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 100)
        """)
        db.commit()

    media_info = f"{len(final_blob)}B ({final_mime})" if final_blob else final_status
    log_console(
        f"SQLite events: ДОБАВЛЕНО #{ev_id} | kind={kind} | ttl={int(ttl)} | "
        f"media={media_info} | chat={chat!r} | who={who!r}"
    )
    return ev_id, final_blob, final_mime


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
    media_mime = (prev[4] if prev else None) or "image/jpeg"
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
            media_mime=media_mime,
            media_status=media_status,
        )


async def notify_owner(
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    media_blob: bytes | None = None,
    media_mime: str = "image/png",
):
    if not OWNER_ID:
        return
    try:
        if media_blob:
            ext = "png" if "png" in media_mime else "webp" if "webp" in media_mime else "jpg"
            filename = f"snapshot.{ext}"
            bio = BytesIO(media_blob)
            bio.name = filename
            await context.bot.send_photo(
                OWNER_ID, InputFile(bio, filename=filename), caption=text[:1024]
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
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        await delete_message(update, context)
        await func(update, context)
    return wrapper


async def mute_animation(update: Update, context: ContextTypes.DEFAULT_TYPE, muting: bool):
    frames = (
        ["🔊 Включаю мут ▰▱▱", "🔉 Включаю мут ▰▰▱", "🔈 Включаю мут ▰▰▰", "🔇 Мут включён"]
        if muting
        else ["🔇 Снимаю мут ▰▱▱", "🔈 Снимаю мут ▰▰▱", "🔉 Снимаю мут ▰▰▰", "🔊 Мут снят"]
    )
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
    elif target in muted:
        muted.remove(target)
    save()
    await mute_animation(update, context, cmd == "mute")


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
        "/history [photo <id>] – история и картинка из SQLite\n"
        "/import_json [имя_файла.json] – перенести JSON в SQLite\n"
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


async def import_json_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("Команда только для владельца.")
        return
    arg = args_text(update)
    target = Path(arg) if arg else None
    if target and not target.is_absolute():
        target = BASE_DIR / target
    res = import_json_to_sqlite(target)
    await update.message.reply_text(
        f"Импорт завершён: files={res['files'] or 'не найдены'}, "
        f"events={res['events']}, snapshots={res['snapshots']}"
    )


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
                """SELECT id, ts, kind, chat, who, text, ttl, media_blob, media_mime, media_status
                   FROM events WHERE id = ?""",
                (eid,),
            ).fetchone()
        if not row_ev:
            await update.message.reply_text(f"Запись #{eid} не найдена.")
            return
        _, ts, kind, chat, who, text, ttl, blob, mime, status = row_ev
        if not blob:
            blob = build_placeholder_png(f"{kind} #{eid}", f"{chat} | {who} | {text}", ttl=bool(ttl))
            mime = "image/png"
        caption = f"#{eid} [{ts}] {kind}{' (TTL)' if ttl else ''} [{status}] | {chat} | {who}: {text}"
        await notify_owner(context, caption, blob, mime or "image/png")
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
        f"{' 🖼' if has_img else f' [{status}]'}"
        f" | {chat} | {who}: {text}"
        for eid, ts, kind, chat, who, text, ttl, has_img, status in reversed(rows)
    ]
    await update.message.reply_text(("\n".join(lines) + "\n\nКартинка: /history photo <id>")[:4000])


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
        return
    if msg.sender_business_bot:
        return
    key_chat = f"b{msg.chat.id}"
    muted = data["muted"].get(key_chat, [])
    if msg.from_user.id != conn.user.id and msg.from_user.id in muted:
        await delete_message(update, context)
        return
    if not msg.text or not can_reply:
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
        return
    ttl = bool((prev and prev[5]) or has_ttl(msg))
    chat = msg.chat.title or msg.chat.full_name or str(msg.chat.id)
    who = msg.from_user.full_name if msg.from_user else (prev[1] if prev else "Неизвестно")
    old_blob = prev[3] if prev else None
    old_mime = (prev[4] if prev else None) or "image/jpeg"
    old_status = prev[6] if prev else "none"
    ev_id, blob, mime = push_event(
        "EDIT",
        chat,
        who,
        f"{old_text} -> {new_text}",
        ttl=ttl,
        media_blob=old_blob,
        media_mime=old_mime,
        media_status=old_status,
        ensure_image_for_ttl=False,
    )
    await notify_owner(
        context,
        f"✏️ #{ev_id} Исправлено в «{chat}»{' 🔥 [TTL]' if ttl else ''}\n"
        f"От: {who}\nБыло: {old_text}\nСтало: {new_text}",
        old_blob,
        mime,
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
            ev_id, blob, mime = push_event(
                "TTL_MISS",
                chat,
                "?",
                f"#{mid} (нет в SQLite / возможно TTL)",
                ttl=True,
                media_status="ttl_expired",
                ensure_image_for_ttl=True,
            )
            await notify_owner(
                context,
                f"🗑 #{ev_id} Удалено #{mid} в «{chat}»\n"
                f"⚠️ Снимка в SQLite не было — приложена заглушка TTL.",
                blob,
                mime,
            )
            continue
        _, who, text, media_blob, media_mime, ttl, prev_status = snap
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
        ev_id, blob, mime = push_event(
            "DEL",
            chat,
            who,
            shown_text,
            ttl=ttl_flag,
            media_blob=media_blob,
            media_mime=media_mime or "image/jpeg",
            media_status=status,
            ensure_image_for_ttl=ttl_flag,
        )
        await notify_owner(
            context,
            f"🗑 #{ev_id} Удалено{' 🔥 [TTL]' if ttl_flag else ''}\n"
            f"Чат: {chat}\nОт: {who}\nТекст: {shown_text}",
            blob,
            mime,
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log_console(f"ОШИБКА: {type(context.error).__name__}: {context.error}")


async def check_setup(app: Application):
    import_json_to_sqlite()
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
        (["import_json", "sync_json"], import_json_cmd),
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
