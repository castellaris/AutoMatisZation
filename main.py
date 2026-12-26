import asyncio
import base64
import json
import os
import sqlite3
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from telegram import InputFile, Update
from telegram.error import TelegramError
from telegram.ext import (Application, ApplicationHandlerStop, CommandHandler,
                          ContextTypes, Defaults, MessageHandler, TypeHandler, filters)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "8671416821"))
TZ = timezone(timedelta(hours=5))
BASE_DIR = Path(__file__).resolve().parent
DB_FILE = Path(os.getenv("DB_PATH", str(BASE_DIR / "bot_data.db")))
MAX_REPEAT, MAX_ANIM, MAX_SNAP = 20, 40, 2000
lock = threading.RLock()
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")
db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
 conn_id TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
 chat TEXT NOT NULL, who TEXT NOT NULL, text TEXT NOT NULL,
 media_blob BLOB, media_mime TEXT, ttl INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL, media_status TEXT NOT NULL DEFAULT 'none',
 PRIMARY KEY(conn_id,chat_id,message_id))""")
db.execute("""CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL,
 chat TEXT NOT NULL, who TEXT NOT NULL, text TEXT NOT NULL,
 ttl INTEGER NOT NULL DEFAULT 0, media_blob BLOB,
 media_mime TEXT NOT NULL DEFAULT 'image/png', media_status TEXT NOT NULL DEFAULT 'none')""")
for table, definition in (("events", "media_blob BLOB"),
                          ("events", "media_mime TEXT NOT NULL DEFAULT 'image/png'"),
                          ("events", "media_status TEXT NOT NULL DEFAULT 'none'"),
                          ("snapshots", "media_status TEXT NOT NULL DEFAULT 'none'")):
    if definition.split()[0] not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
db.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_updated_at ON snapshots(updated_at)")
db.commit()
data = {"replies": {"привет": "Здравствуйте! Чем помочь?"}, "users": [],
        "daily": [], "members": {}, "muted": {}}
row = db.execute("SELECT v FROM kv WHERE k='data'").fetchone()
if row:
    try:
        data.update(json.loads(row[0]))
    except (ValueError, TypeError):
        pass
removed_log = {}


def log(msg):
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def save():
    with lock:
        db.execute("INSERT INTO kv(k,v) VALUES('data',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                   (json.dumps(data, ensure_ascii=False),))
        db.commit()


def placeholder(title, subtitle, ttl=True):
    # A real image indicating missing media, never a reconstruction.
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (640, 360), (44, 18, 24) if ttl else (24, 32, 46))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((12, 12, 628, 348), radius=16, fill=(30, 34, 46))
    d.rectangle((12, 12, 628, 75), fill=(224, 78, 66) if ttl else (72, 148, 224))
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 21)
        small = ImageFont.truetype("DejaVuSans.ttf", 17)
    except OSError:
        font = ImageFont.load_default()
        small = font
    d.text((28, 30), str(title)[:43], fill="white", font=font)
    for i, part in enumerate([subtitle[j:j + 65] for j in range(0, min(len(subtitle), 260), 65)]):
        d.text((28, 110 + i * 42), part, fill=(225, 232, 240), font=small)
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def decode_media(item):
    raw = item.get("media_base64") or item.get("image_base64") or item.get("blob_b64")
    mime = item.get("media_mime") or "image/jpeg"
    if isinstance(raw, str) and raw.strip():
        if raw.startswith("data:") and ";base64," in raw:
            header, raw = raw.split(";base64,", 1)
            mime = header[5:] or mime
        try:
            return base64.b64decode(raw), mime
        except (ValueError, Exception) as exc:
            log(f"Base64 error: {exc}")
    name = item.get("media_path") or item.get("file_path")
    if isinstance(name, str) and name:
        path = Path(name)
        if not path.is_absolute():
            path = BASE_DIR / path
        if path.is_file():
            mime = {".png": "image/png", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg")
            return path.read_bytes(), mime
    return None, mime


def import_json(path=None):
    targets = [path] if path else [BASE_DIR / "media_import.json", BASE_DIR / "bot_data.json"]
    result = {"files": [], "events": 0, "snapshots": 0}
    for target in targets:
        if not target or not target.is_file():
            continue
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
            entries = payload if isinstance(payload, list) else payload.get("events", [])
            snaps = [] if isinstance(payload, list) else payload.get("snapshots", [])
            if not isinstance(entries, list) or not isinstance(snaps, list):
                raise ValueError("events/snapshots must be lists")
            with lock:
                for item in snaps:
                    if not isinstance(item, dict):
                        continue
                    blob, mime = decode_media(item)
                    ttl = int(bool(item.get("ttl")))
                    db.execute("""INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(conn_id,chat_id,message_id) DO UPDATE SET
                     chat=excluded.chat,who=excluded.who,text=excluded.text,
                     media_blob=COALESCE(excluded.media_blob,snapshots.media_blob),
                     media_mime=COALESCE(excluded.media_mime,snapshots.media_mime),
                     ttl=MAX(snapshots.ttl,excluded.ttl),updated_at=excluded.updated_at,
                     media_status=CASE WHEN excluded.media_blob IS NOT NULL THEN 'saved'
                     ELSE snapshots.media_status END""",
                     (str(item.get("conn_id") or "json"), int(item.get("chat_id") or 0),
                      int(item.get("message_id") or 0), str(item.get("chat") or "JSON"),
                      str(item.get("who") or "JSON"), str(item.get("text") or ""), blob,
                      mime, ttl, str(item.get("updated_at") or datetime.now(TZ).isoformat()),
                      "saved" if blob else ("ttl_expired" if ttl else "none")))
                    result["snapshots"] += 1
                for item in entries:
                    if not isinstance(item, dict):
                        continue
                    blob, mime = decode_media(item)
                    ttl = bool(item.get("ttl", True))
                    status = "saved" if blob else ("ttl_expired" if ttl else "placeholder")
                    if blob is None:
                        blob, mime = placeholder("MEDIA UNAVAILABLE", str(item.get("text", "")), ttl), "image/png"
                    db.execute("""INSERT INTO events(ts,kind,chat,who,text,ttl,media_blob,media_mime,media_status)
                                  VALUES(?,?,?,?,?,?,?,?,?)""",
                               (str(item.get("ts") or datetime.now(TZ).strftime("%H:%M")),
                                str(item.get("kind") or "TTL"), str(item.get("chat") or "JSON"),
                                str(item.get("who") or "Неизвестно"), str(item.get("text") or "")[:250],
                                int(ttl), blob, mime, status))
                    result["events"] += 1
                db.commit()
            result["files"].append(target.name)
        except Exception as exc:
            log(f"JSON import error {target}: {exc}")
    return result


def has_ttl(msg):
    # Spoilers are NOT TTL. Bot API may not expose expiring media.
    for obj in (msg, (msg.photo[-1] if msg.photo else None), msg.video, msg.document):
        if obj is None:
            continue
        for attr in ("api_kwargs", "model_extra"):
            bag = getattr(obj, attr, None)
            if isinstance(bag, dict) and any(bag.get(k) for k in ("ttl_seconds", "view_once", "is_ephemeral")):
                return True
    return False


def snapshot(conn, chat_id, mid, remove=False):
    with lock:
        row = db.execute("""SELECT chat,who,text,media_blob,media_mime,ttl,media_status
                            FROM snapshots WHERE conn_id=? AND chat_id=? AND message_id=?""",
                         (conn or "std", chat_id, mid)).fetchone()
        if row and remove:
            db.execute("DELETE FROM snapshots WHERE conn_id=? AND chat_id=? AND message_id=?",
                       (conn or "std", chat_id, mid))
            db.commit()
        return row


def push_event(kind, chat, who, text, ttl=False, blob=None, mime="image/png", status="none", fallback=False):
    if blob is None and fallback:
        blob, mime = placeholder("MEDIA UNAVAILABLE", f"{chat} | {who} | {text}", ttl), "image/png"
        if status == "none":
            status = "ttl_expired" if ttl else "placeholder"
    with lock:
        cur = db.execute("""INSERT INTO events(ts,kind,chat,who,text,ttl,media_blob,media_mime,media_status)
                            VALUES(?,?,?,?,?,?,?,?,?)""",
                         (datetime.now(TZ).strftime("%H:%M"), kind, chat, who,
                          text[:250], int(ttl), blob, mime, status))
        eid = cur.lastrowid
        db.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 100)")
        db.commit()
    log(f"Event #{eid}: {kind}, status={status}")
    return eid, blob, mime


async def cache_msg(msg, context, record_media_event=False):
    if msg is None:
        return
    conn = getattr(msg, "business_connection_id", None) or "std"
    prev = snapshot(conn, msg.chat.id, msg.message_id)
    blob = prev[3] if prev else None
    mime = (prev[4] if prev else None) or "image/jpeg"
    ttl = bool(prev[5]) if prev else False
    ttl = ttl or has_ttl(msg)
    status = (prev[6] if prev else None) or ("saved" if blob else "none")
    if msg.photo and blob is None:
        try:
            tg_file = await context.bot.get_file(msg.photo[-1].file_id)
            buf = BytesIO()
            await tg_file.download_to_memory(out=buf)
            blob, mime, status = buf.getvalue(), "image/jpeg", "saved"
        except TelegramError as exc:
            status = "unavailable"
            log(f"Photo unavailable: {exc}")
    user = msg.from_user
    who = (f"{user.full_name} (@{user.username})" if user and user.username else
           user.full_name if user else "Неизвестно")
    chat = msg.chat.title or msg.chat.full_name or str(msg.chat.id)
    text = msg.text or msg.caption or ""
    with lock:
        db.execute("""INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?)
         ON CONFLICT(conn_id,chat_id,message_id) DO UPDATE SET
         chat=excluded.chat,who=excluded.who,text=excluded.text,
         media_blob=COALESCE(excluded.media_blob,snapshots.media_blob),
         media_mime=COALESCE(excluded.media_mime,snapshots.media_mime),
         ttl=MAX(snapshots.ttl,excluded.ttl),updated_at=excluded.updated_at,
         media_status=CASE WHEN excluded.media_blob IS NOT NULL THEN 'saved'
         ELSE excluded.media_status END""",
         (conn, msg.chat.id, msg.message_id, chat, who, text, blob, mime, int(ttl),
          datetime.now(TZ).isoformat(timespec="seconds"), status))
        count = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        if count > MAX_SNAP:
            db.execute("""DELETE FROM snapshots WHERE rowid IN
             (SELECT rowid FROM snapshots ORDER BY updated_at,rowid LIMIT ?)""", (count - MAX_SNAP,))
        db.commit()
    if record_media_event and (msg.photo or ttl):
        push_event("TTL" if ttl else "PHOTO", chat, who, text or "[фото]",
                   ttl, blob, mime, status, fallback=bool(ttl and blob is None))


async def notify_owner(context, text, blob=None, mime="image/png"):
    if not OWNER_ID:
        return
    try:
        if blob:
            ext = "png" if "png" in mime else "webp" if "webp" in mime else "jpg"
            bio = BytesIO(blob)
            await context.bot.send_photo(OWNER_ID, InputFile(bio, filename=f"snapshot.{ext}"),
                                         caption=text[:1024])
        else:
            await context.bot.send_message(OWNER_ID, text[:4000])
    except TelegramError as exc:
        log(f"Owner notification failed: {exc}")


def args_text(update):
    text = update.effective_message.text or ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def command(update):
    return (update.effective_message.text or "").split()[0][1:].split("@")[0].lower()


async def is_admin(update, context):
    chat, user = update.effective_chat, update.effective_user
    if user and user.id == OWNER_ID:
        return True
    if chat.type == "private":
        return True
    if update.effective_message.sender_chat and update.effective_message.sender_chat.id == chat.id:
        return True
    if not user:
        return False
    member = await context.bot.get_chat_member(chat.id, user.id)
    return member.status in ("administrator", "creator")


async def delete_command(update, context):
    msg = update.effective_message
    try:
        if getattr(msg, "business_connection_id", None):
            await context.bot.delete_business_messages(msg.business_connection_id, [msg.message_id])
        else:
            await msg.delete()
    except TelegramError as exc:
        log(f"Cannot delete command: {exc}")


def clean(func):
    async def wrapper(update, context):
        await delete_command(update, context)
        await func(update, context)
    return wrapper


async def mute_animation(update, context, muting):
    frames = (["🔊 Включаю мут ▰▱▱", "🔉 Включаю мут ▰▰▱", "🔈 Включаю мут ▰▰▰", "🔇 Мут включён"]
              if muting else ["🔇 Снимаю мут ▰▱▱", "🔈 Снимаю мут ▰▰▱", "🔉 Снимаю мут ▰▰▰", "🔊 Мут снят"])
    try:
        sent = await context.bot.send_message(update.effective_chat.id, frames[0],
                    business_connection_id=getattr(update.effective_message, "business_connection_id", None))
        for frame in frames[1:]:
            await asyncio.sleep(0.7)
            await sent.edit_text(frame)
    except TelegramError as exc:
        log(f"Animation stopped: {exc}")


async def watch(update, context):
    msg, user = update.effective_message, update.effective_user
    if msg.sender_chat or not user or user.is_bot:
        return
    await cache_msg(msg, context, record_media_event=True)
    cid = str(update.effective_chat.id)
    members = data["members"].setdefault(cid, {})
    name = user.username or ""
    if members.get(str(user.id)) != name:
        members[str(user.id)] = name
        save()
    if user.id in data["muted"].get(cid, []):
        try:
            await msg.delete()
            removed_log.setdefault(cid, deque(maxlen=20)).append(
                f"{user.full_name}: {(msg.text or msg.caption or '[вложение]')[:150]}")
        except TelegramError as exc:
            log(f"Mute deletion failed: {exc}")
        raise ApplicationHandlerStop


async def moderation(update, context):
    msg, chat = update.effective_message, update.effective_chat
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
    reply = msg.reply_to_message
    target = reply.from_user.id if reply and reply.from_user and not reply.sender_chat else None
    if target is None and args_text(update):
        name = args_text(update).lstrip("@").casefold()
        target = next((int(i) for i, n in data["members"].get(cid, {}).items()
                       if n.casefold() == name), None)
    if not target:
        await msg.reply_text("Ответьте на сообщение или укажите известный @username.")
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


async def animate(update, context):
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
        frames = [text if 2*i >= n else f"{text[:i]} … {text[-i:]}"
                  for i in range(1, (n + 1)//2 + 1)]
    sent, last = None, ""
    try:
        for frame in frames:
            if not frame.strip() or frame == last:
                continue
            if sent:
                await sent.edit_text(frame)
            else:
                sent = await update.effective_message.reply_text(frame)
            last = frame
            await asyncio.sleep(0.7)
    except TelegramError as exc:
        log(f"Animation stopped: {exc}")


async def repeat(update, context):
    if not update.business_message and not await is_admin(update, context):
        await update.effective_message.reply_text("Только для админов.")
        return
    try:
        count_str, text = args_text(update).split(maxsplit=1)
        count = int(count_str)
        if not 1 <= count <= MAX_REPEAT:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text(f"Пример: /repeat 5 привет (1-{MAX_REPEAT})")
        return
    try:
        for _ in range(count):
            await context.bot.send_message(update.effective_chat.id, text,
                business_connection_id=getattr(update.effective_message, "business_connection_id", None))
            await asyncio.sleep(1.5)
    except TelegramError as exc:
        log(f"Repeat stopped: {exc}")


async def tag_all(update, context):
    if update.effective_chat.type == "private" or not await is_admin(update, context):
        await update.effective_message.reply_text("Только для админов группы.")
        return
    names = [f"@{n}" for n in data["members"].get(str(update.effective_chat.id), {}).values() if n]
    if not names:
        await update.effective_message.reply_text("Пока никого не знаю.")
    for i in range(0, len(names), 5):
        await update.effective_chat.send_message(f"{args_text(update)[:500]}\n{' '.join(names[i:i+5])}")
        await asyncio.sleep(1.5)


async def broadcast(context, text):
    sent = 0
    for chat_id in data["users"]:
        try:
            await context.bot.send_message(chat_id, text)
            sent += 1
        except TelegramError as exc:
            log(f"Broadcast {chat_id}: {exc}")
    return sent


async def daily_job(context):
    await broadcast(context, context.job.data)


async def remind_job(context):
    await context.bot.send_message(context.job.chat_id, f"⏰ Напоминание: {context.job.data}")


def schedule_daily(app, item):
    t = datetime.strptime(item["time"], "%H:%M").time().replace(tzinfo=TZ)
    app.job_queue.run_daily(daily_job, t, data=item["text"], name="daily")


async def start(update, context):
    cid = update.effective_chat.id
    if cid not in data["users"]:
        data["users"].append(cid)
        save()
    await update.effective_message.reply_text(
        "/ltr, /rtl, /both текст - анимация\n/repeat 5 текст - повтор\n"
        "/mute, /unmute @username (или ответом)\n/log - удалённые мутом\n"
        "/history [photo <id>] - история SQLite\n/import_json - импорт JSON\n"
        "/all текст - отметить участников\n/remind 10 текст\n/stop - отписаться\n"
        "/myid - ваш ID\n\nВладельцу: /add слово | ответ, /del, /list, /send, "
        "/daily 09:00 текст, /cleardaily")


async def stop(update, context):
    cid = update.effective_chat.id
    if cid in data["users"]:
        data["users"].remove(cid)
        save()
    await update.effective_message.reply_text("Вы отписаны.")


async def myid(update, context):
    await update.effective_message.reply_text(f"Ваш ID: {update.effective_user.id}")


async def import_json_cmd(update, context):
    if update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("Только для владельца.")
        return
    arg = args_text(update)
    path = BASE_DIR / Path(arg).name if arg else None
    result = import_json(path)
    await update.effective_message.reply_text(f"Импорт завершён: {result}")


async def history_cmd(update, context):
    if update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("Только для владельца.")
        return
    arg = args_text(update).lower()
    if arg.startswith("photo "):
        try:
            eid = int(arg.split()[1])
        except (IndexError, ValueError):
            await update.effective_message.reply_text("Пример: /history photo 12")
            return
        with lock:
            row = db.execute("""SELECT id,ts,kind,chat,who,text,ttl,media_blob,media_mime,media_status
                                FROM events WHERE id=?""", (eid,)).fetchone()
        if not row:
            await update.effective_message.reply_text(f"Запись #{eid} не найдена.")
            return
        _, ts, kind, chat, who, text, ttl, blob, mime, status = row
        if not blob:
            blob, mime = placeholder("MEDIA UNAVAILABLE", f"{chat} | {who} | {text}", bool(ttl)), "image/png"
        await notify_owner(context, f"#{eid} [{ts}] {kind}{' (TTL)' if ttl else ''} "
                           f"[{status}] | {chat} | {who}: {text}", blob, mime or "image/png")
        return
    with lock:
        rows = db.execute("""SELECT id,ts,kind,chat,who,text,ttl,
                            (media_blob IS NOT NULL),media_status FROM events
                            ORDER BY id DESC LIMIT 20""").fetchall()
        sc = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    if not rows:
        await update.effective_message.reply_text(f"История пуста (snapshots: {sc}).")
        return
    lines = [f"#{eid} [{ts}] {kind}{' (TTL)' if ttl else ''} "
             f"{'🖼' if image else '[' + status + ']'} | {chat} | {who}: {text}"
             for eid, ts, kind, chat, who, text, ttl, image, status in reversed(rows)]
    await update.effective_message.reply_text(("\n".join(lines) + "\n\n/history photo <id>")[:4000])


async def remind(update, context):
    try:
        minutes_str, text = args_text(update).split(maxsplit=1)
        minutes = int(minutes_str)
        if not 1 <= minutes <= 10080:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Пример: /remind 10 чайник")
        return
    context.job_queue.run_once(remind_job, minutes * 60, data=text,
                               chat_id=update.effective_chat.id)
    await update.effective_message.reply_text(f"Напомню через {minutes} мин.")


async def owner(update, context):
    if update.effective_user.id != OWNER_ID:
        await update.effective_message.reply_text("Только для владельца.")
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
    await update.effective_message.reply_text(answer[:4000])


async def auto_reply(update, context):
    await cache_msg(update.message, context, record_media_event=True)
    text = (update.message.text or "").casefold()
    for key, reply in data["replies"].items():
        if key in text:
            await update.message.reply_text(reply)
            return
    if update.effective_chat.type == "private":
        await update.message.reply_text("Спасибо за сообщение! Отвечу позже.")


async def secretary(update, context):
    msg = update.business_message
    if not msg:
        return
    await cache_msg(msg, context, record_media_event=True)
    conn = await context.bot.get_business_connection(msg.business_connection_id)
    if OWNER_ID and conn.user.id != OWNER_ID:
        return
    if getattr(msg, "sender_business_bot", None):
        return
    rights = getattr(conn, "rights", None)
    can_reply = bool(getattr(rights, "can_reply", False)) if rights else bool(getattr(conn, "can_reply", False))
    if msg.from_user and msg.from_user.id != conn.user.id and msg.from_user.id in data["muted"].get(f"b{msg.chat.id}", []):
        try:
            await context.bot.delete_business_messages(msg.business_connection_id, [msg.message_id])
        except TelegramError as exc:
            log(f"Business mute failed: {exc}")
        return
    if not msg.text or not can_reply or not msg.from_user:
        return
    if msg.from_user.id == conn.user.id:
        if not msg.text.startswith("/"):
            return
        cmd = command(update)
        if cmd in ("ltr", "rtl", "both"):
            await delete_command(update, context)
            await animate(update, context)
        elif cmd == "repeat":
            await delete_command(update, context)
            await repeat(update, context)
        elif cmd in ("mute", "unmute"):
            await delete_command(update, context)
            data["muted"][f"b{msg.chat.id}"] = [msg.chat.id] if cmd == "mute" else []
            save()
            await mute_animation(update, context, cmd == "mute")
        return
    for key, reply in data["replies"].items():
        if key in msg.text.casefold():
            await context.bot.send_message(msg.chat.id, reply,
                                           business_connection_id=msg.business_connection_id)
            return


async def edited(update, context):
    msg = update.edited_message or update.edited_business_message
    if not msg:
        return
    conn = getattr(msg, "business_connection_id", None) or "std"
    prev = snapshot(conn, msg.chat.id, msg.message_id)
    old = (prev[2] if prev else "") or "[нет текста/кэша]"
    new = msg.text or msg.caption or "[вложение]"
    await cache_msg(msg, context)
    if old == new:
        return
    ttl = bool((prev and prev[5]) or has_ttl(msg))
    chat = msg.chat.title or msg.chat.full_name or str(msg.chat.id)
    who = msg.from_user.full_name if msg.from_user else (prev[1] if prev else "Неизвестно")
    blob = prev[3] if prev else None
    mime = (prev[4] if prev else None) or "image/jpeg"
    status = prev[6] if prev else "none"
    eid, _, _ = push_event("EDIT", chat, who, f"{old} -> {new}", ttl, blob, mime, status)
    await notify_owner(context, f"✏️ #{eid} Исправлено в «{chat}»\nОт: {who}\nБыло: {old}\nСтало: {new}", blob, mime)


async def deleted_business(update, context):
    deleted = getattr(update, "deleted_business_messages", None)
    if not deleted:
        return
    chat = deleted.chat.full_name or deleted.chat.title or str(deleted.chat.id)
    for mid in deleted.message_ids:
        snap = snapshot(deleted.business_connection_id, deleted.chat.id, mid, remove=True)
        if not snap:
            eid, blob, mime = push_event("TTL_MISS", chat, "?", f"#{mid} нет в SQLite",
                                          status="missing_cache", fallback=True)
            await notify_owner(context, f"🗑 #{eid} Удалено #{mid} в «{chat}». Кэш отсутствует; TTL не подтверждён.", blob, mime)
            continue
        _, who, text, blob, mime, ttl, prev_status = snap
        status = "saved" if blob else ("ttl_expired" if ttl else prev_status)
        eid, image, image_mime = push_event("DEL", chat, who, text or "[фото/без текста]",
                                            bool(ttl), blob, mime or "image/png", status,
                                            fallback=bool(ttl and not blob))
        await notify_owner(context, f"🗑 #{eid} Удалено{' [TTL]' if ttl else ''}\n"
                           f"Чат: {chat}\nОт: {who}\nТекст: {text or '[без текста]'}",
                           image, image_mime)


async def on_error(update, context):
    log(f"ERROR: {type(context.error).__name__}: {context.error}")


async def check_setup(app):
    log(f"JSON import: {import_json()}")
    me = await app.bot.get_me()
    log(f"Bot @{me.username}; Business={me.can_connect_to_business}; "
        f"Group privacy off={me.can_read_all_group_messages}")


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
    port = os.getenv("PORT")
    if port:
        server = ThreadingHTTPServer(("0.0.0.0", int(port)), Health)
        threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN не задан. Укажите его в Render Environment.")
    start_web()
    app = (Application.builder().token(TOKEN).post_init(check_setup)
           .defaults(Defaults(do_quote=False)).build())
    app.add_error_handler(on_error)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, watch), group=-1)
    new = filters.UpdateType.MESSAGE
    for names, func in ((["start"], start), (["stop"], stop), (["myid"], myid),
                        (["history"], history_cmd), (["import_json", "sync_json"], import_json_cmd),
                        (["remind"], remind), (["mute", "unmute", "log"], moderation),
                        (["add", "del", "list", "send", "daily", "cleardaily"], owner)):
        app.add_handler(CommandHandler(names, clean(func), filters=new))
    for names, func in ((["ltr", "rtl", "both"], animate),
                        (["repeat"], repeat), (["all"], tag_all)):
        app.add_handler(CommandHandler(names, clean(func), filters=new, block=False))
    app.add_handler(MessageHandler(new & filters.TEXT & ~filters.COMMAND, auto_reply))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, edited))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, secretary, block=False))
    if hasattr(filters.UpdateType, "EDITED_BUSINESS_MESSAGE"):
        app.add_handler(MessageHandler(filters.UpdateType.EDITED_BUSINESS_MESSAGE, edited))
    app.add_handler(TypeHandler(Update, deleted_business), group=1)
    for item in data["daily"]:
        try:
            schedule_daily(app, item)
        except ValueError as exc:
            log(f"Invalid daily schedule: {exc}")
    log("Бот запущен")
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1,
                    drop_pending_updates=False)


if __name__ == "__main__":
    main()
