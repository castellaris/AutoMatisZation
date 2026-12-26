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
    """Генерирует PNG-карточку-заглушку для событий без сохранённого байтового фото."""
    width, height = 640, 360
    bg = (44, 18, 24) if ttl else (24, 32, 46)
    accent = (224, 78, 66) if ttl else (72, 148, 224)
    panel = (30, 34, 46)

    font_5x7 = {
        "A": [0x1C,0x22,0x22,0x3E,0x22,0x22,0x22], "B": [0x3C,0x22,0x22,0x3C,0x22,0x22,0x3C],
        "C": [0x1E,0x20,0x20,0x20,0x20,0x20,0x1E], "D": [0x38,0x24,0x22,0x22,0x22,0x24,0x38],
        "E": [0x3E,0x20,0x20,0x3C,0x20,0x20,0x3E], "F": [0x3E,0x20,0x20,0x3C,0x20,0x20,0x20],
        "G": [0x1E,0x20,0x20,0x2E,0x22,0x22,0x1E], "H": [0x22,0x22,0x22,0x3E,0x22,0x22,0x22],
        "I": [0x1C,0x08,0x08,0x08,0x08,0x08,0x1C], "J": [0x0E,0x04,0x04,0x04,0x24,0x24,0x18],
        "K": [0x22,0x24,0x28,0x30,0x28,0x24,0x22], "L": [0x20,0x20,0x20,0x20,0x20,0x20,0x3E],
        "M": [0x22,0x36,0x2A,0x2A,0x22,0x22,0x22], "N": [0x22,0x32,0x2A,0x26,0x22,0x22,0x22],
        "O": [0x1C,0x22,0x22,0x22,0x22,0x22,0x1C], "P": [0x3C,0x22,0x22,0x3C,0x20,0x20,0x20],
        "Q": [0x1C,0x22,0x22,0x22,0x2A,0x24,0x1A], "R": [0x3C,0x22,0x22,0x3C,0x28,0x24,0x22],
        "S": [0x1E,0x20,0x20,0x1C,0x02,0x02,0x3C], "T": [0x3E,0x08,0x08,0x08,0x08,0x08,0x08],
        "U": [0x22,0x22,0x22,0x22,0x22,0x22,0x1C], "V": [0x22,0x22,0x22,0x22,0x22,0x14,0x08],
        "W": [0x22,0x22,0x22,0x2A,0x2A,0x36,0x22], "X": [0x22,0x22,0x14,0x08,0x14,0x22,0x22],
        "Y": [0x22,0x22,0x14,0x08,0x08,0x08,0x08], "Z": [0x3E,0x02,0x04,0x08,0x10,0x20,0x3E],
        "0": [0x1C,0x26,0x2A,0x2A,0x32,0x22,0x1C], "1": [0x08,0x18,0x08,0x08,0x08,0x08,0x1C],
        "2": [0x1C,0x22,0x02,0x0C,0x10,0x20,0x3E], "3": [0x3E,0x04,0x08,0x0C,0x02,0x22,0x1C],
        "4": [0x04,0x0C,0x14,0x24,0x3E,0x04,0x04], "5": [0x3E,0x20,0x3C,0x02,0x02,0x22,0x1C],
        "6": [0x1E,0x20,0x3C,0x22,0x22,0x22,0x1C], "7": [0x3E,0x02,0x04,0x08,0x10,0x10,0x10],
        "8": [0x1C,0x22,0x22,0x1C,0x22,0x22,0x1C], "9": [0x1C,0x22,0x22,0x1E,0x02,0x04,0x38],
        ":": [0x00,0x08,0x08,0x00,0x08,0x08,0x00], "-": [0x00,0x00,0x00,0x1E,0x00,0x00,0x00],
        "/": [0x02,0x04,0x04,0x08,0x10,0x10,0x20], "|": [0x08,0x08,0x08,0x08,0x08,0x08,0x08],
        "#": [0x14,0x3E,0x14,0x14,0x3E,0x14,0x00], "(": [0x04,0x08,0x10,0x10,0x10,0x08,0x04],
        ")": [0x10,0x08,0x04,0x04,0x04,0x08,0x10], "[": [0x1C,0x10,0x10,0x10,0x10,0x10,0x1C],
        "]": [0x1C,0x04,0x04,0x04,0x04,0x04,0x1C], " ": [0x00,0x00,0x00,0x00,0x00,0x00,0x00],
    }

    fb = [[bg for _ in range(width)] for _ in range(height)]

    def fill_rect(x0, y0, x1, y1, color):
        for y in range(max(0, y0), min(height, y1)):
            row = fb[y]
            for x in range(max(0, x0), min(width, x1)):
                row[x] = color

    fill_rect(12, 12, width - 12, height - 12, panel)
    fill_rect(12, 12, width - 12, 68, accent)

    def draw_text(x, y, text, color=(240, 244, 248), scale=3):
        cx = x
        for ch in text.upper():
            glyph = font_5x7.get(ch, font_5x7[" "])
            for gy, bits in enumerate(glyph):
                for gx in range(5):
                    if bits & (1 << (4 - gx)):
                        fill_rect(cx + gx * scale, y + gy * scale, cx + (gx + 1) * scale, y + (gy + 1) * scale, color)
            cx += 6 * scale

    draw_text(28, 28, title[:28], (255, 255, 255), scale=3)
    parts = [p.strip() for p in subtitle.split("|") if p.strip()][:4]
    y_pos = 104
    for part in parts:
        draw_text(28, y_pos, part[:34], (225, 232, 240), scale=3)
        y_pos += 48

    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for r, g, b in fb[y]:
            raw.extend((r, g, b))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack("!I", len(payload)) + tag + payload + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def decode_media_from_entry(entry: dict) -> tuple[bytes | None, str]:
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
                    blob = build_placeholder_png(f"{kind} TTL", f"{chat} | {who} | {text}", ttl=ttl)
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

    return {"files": used_files, "events": imported_events, "snapshots": imported_snapshots}


def has_ttl(msg) -> bool:
    for obj in (msg, getattr(msg, "photo", None) and msg.photo[-1], msg.video, msg.document):
        if not obj:
            continue
        for attr in ("model_extra", "api_kwargs"):
            bag = getattr(obj, attr, None)
            if isinstance(bag, dict) and any(bag.get(k) for k in ("ttl_seconds", "view_once", "is_ephemeral")):
                return True
    return bool(getattr(msg, "has_media_spoiler", False))


def trim_snapshots():
    with db_lock:
        cnt = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        if cnt > MAX_SNAP:
            db.execute(
                "DELETE FROM snapshots WHERE rowid IN (SELECT rowid FROM snapshots ORDER BY updated_at ASC, rowid ASC LIMIT ?)",
                (cnt - MAX_SNAP,),
            )
            db.commit()


def push_event(kind, chat, who, text, ttl=False, media_blob=None, media_mime="image/png", media_status="none", ensure_image_for_ttl=True):
    ts = datetime.now(TZ).strftime("%H:%M")
    final_blob = media_blob
    final_mime = media_mime
    final_status = media_status
    if final_blob is None and ensure_image_for_ttl and (ttl or kind in ("TTL", "TTL_MISS", "PHOTO")):
        final_blob = build_placeholder_png(f"{kind} TTL", f"{chat} | {who} | {text}", ttl=ttl)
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
        db.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 100)")
        db.commit()
    return ev_id, final_blob, final_mime


def get_snapshot(conn_id, chat_id: int, message_id: int):
    cid = conn_id or "std"
    with db_lock:
        return db.execute(
            "SELECT chat, who, text, media_blob, media_mime, ttl, media_status FROM snapshots WHERE conn_id=? AND chat_id=? AND message_id=?",
            (cid, chat_id, message_id),
        ).fetchone()


def pop_snapshot(conn_id, chat_id: int, message_id: int):
    cid = conn_id or "std"
    with db_lock:
        row_snap = db.execute(
            "SELECT chat, who, text, media_blob, media_mime, ttl, media_status FROM snapshots WHERE conn_id=? AND chat_id=? AND message_id=?",
            (cid, chat_id, message_id),
        ).fetchone()
        if row_snap:
            db.execute(
                "DELETE FROM snapshots WHERE conn_id=? AND chat_id=? AND message_id=?",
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
        except TelegramError as e:
            ttl = True
            media_status = "ttl_expired"
            log_console(f"ФОТО ИСТЕКЛО/НЕДОСТУПНО: {e}")

    user = msg.from_user
    who = f"{user.full_name} (@{user.username})" if user and user.username else (user.full_name if user else "Неизвестно")
    chat = msg.chat.title or msg.chat.full_name or str(msg.chat.id)
    text = msg.text or msg.caption or ""
    now_iso = datetime.now(TZ).isoformat(timespec="seconds")

    with db_lock:
        db.execute(
            """
            INSERT INTO snapshots(conn_id, chat_id, message_id, chat, who, text, media_blob, media_mime, ttl, updated_at, media_status)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conn_id, chat_id, message_id) DO UPDATE SET
                chat=excluded.chat, who=excluded.who, text=excluded.text,
                media_blob=COALESCE(excluded.media_blob, snapshots.media_blob),
                media_mime=COALESCE(excluded.media_mime, snapshots.media_mime),
                ttl=MAX(snapshots.ttl, excluded.ttl), updated_at=excluded.updated_at,
                media_status=CASE WHEN excluded.media_blob IS NOT NULL THEN 'saved'
                                  WHEN excluded.media_status='ttl_expired' THEN 'ttl_expired'
                                  ELSE snapshots.media_status END
            """,
            (conn_id, msg.chat.id, msg.message_id, chat, who, text, media_blob, media_mime, int(ttl), now_iso, media_status),
        )
        db.commit()
    trim_snapshots()
    if record_media_event and (had_photo or ttl):
        note = text or ("[самоуничтожающееся фото истекло/не отдано API]" if media_status == "ttl_expired" else "[фото]")
        push_event("TTL" if ttl else "PHOTO", chat, who, note, ttl=ttl, media_blob=media_blob, media_mime=media_mime, media_status=media_status)


async def notify_owner(context: ContextTypes.DEFAULT_TYPE, text: str, media_blob: bytes | None = None, media_mime: str = "image/png"):
    if not OWNER_ID:
        return
    try:
        if media_blob:
            ext = "png" if "png" in media_mime else "webp" if "webp" in media_mime else "jpg"
            filename = f"snapshot.{ext}"
            bio = BytesIO(media_blob)
            bio.name = filename
            await context.bot.send_photo(OWNER_ID, InputFile(bio, filename=filename), caption=text[:1024])
        else:
            await context.bot.send_message(OWNER_ID, text[:4000])
    except TelegramError as e:
        log_console(f"Не удалось отправить отчёт владельцу: {e}")


def args_text(update: Update) -> str:
    parts = update.effective_message.text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def command(update: Update) -> str:
    return update.effective_message.text.split()[0][1:].split("@")[0].lower()


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        await update.message.reply_text("Команда только для владельца.")
        return
    arg = args_text(update).lower()
    if arg.startswith("photo "):
        try:
            eid = int(arg.split()[1])
        except (IndexError, ValueError):
            await update.message.reply_text("Пример: /history photo 1")
            return
        with db_lock:
            row_ev = db.execute(
                "SELECT id, ts, kind, chat, who, text, ttl, media_blob, media_mime, media_status FROM events WHERE id=?",
                (eid,),
            ).fetchone()
        if not row_ev:
            await update.message.reply_text(f"Запись #{eid} не найдена.")
            return
        _, ts, kind, chat, who, text, ttl, blob, mime, status = row_ev
        if not blob:
            blob = build_placeholder_png(f"{kind} #{eid}", f"{chat} | {who} | {text}", ttl=bool(ttl))
            mime = "image/png"
        caption = f"#{eid} [{ts}] {kind}{" (TTL)" if ttl else ""} [{status}] | {chat} | {who}: {text}"
        await notify_owner(context, caption, blob, mime or "image/png")
        return

    with db_lock:
        rows = db.execute(
            "SELECT id, ts, kind, chat, who, text, ttl, (media_blob IS NOT NULL), media_status FROM events ORDER BY id DESC LIMIT 20"
        ).fetchall()
        snap_cnt = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        ev_cnt = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if not rows:
        await update.message.reply_text(f"История в SQLite пуста (snapshots: {snap_cnt}, events: {ev_cnt}).")
        return
    lines = [
        f"#{eid} [{ts}] {kind}{" (TTL)" if ttl else ""}{" 🖼" if has_img else f" [{status}]"} | {chat} | {who}: {text}"
        for eid, ts, kind, chat, who, text, ttl, has_img, status in reversed(rows)
    ]
    await update.message.reply_text(("\n".join(lines) + "\n\nКартинка: /history photo <id>")[:4000])


async def import_json_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    arg = args_text(update)
    target = Path(arg) if arg else None
    if target and not target.is_absolute():
        target = BASE_DIR / target
    res = import_json_to_sqlite(target)
    await update.message.reply_text(f"Импорт: {res}")


async def deleted_business(update: Update, context: ContextTypes.DEFAULT_TYPE):
    deleted = getattr(update, "deleted_business_messages", None)
    if not deleted:
        return
    chat = deleted.chat.full_name or deleted.chat.title or str(deleted.chat.id)
    for mid in deleted.message_ids:
        snap = pop_snapshot(deleted.business_connection_id, deleted.chat.id, mid)
        if not snap:
            ev_id, blob, mime = push_event("TTL_MISS", chat, "?", f"#{mid} (нет в SQLite)", ttl=True, media_status="ttl_expired")
            await notify_owner(context, f"🗑 #{ev_id} Удалено #{mid} в «{chat}»", blob, mime)
            continue
        _, who, text, media_blob, media_mime, ttl, prev_status = snap
        ttl_flag = bool(ttl)
        status = "saved" if media_blob else ("ttl_expired" if (ttl_flag or prev_status == "ttl_expired") else "none")
        ev_id, blob, mime = push_event("DEL", chat, who, text or "[фото]", ttl=ttl_flag, media_blob=media_blob, media_mime=media_mime or "image/png", media_status=status, ensure_image_for_ttl=True)
        await notify_owner(context, f"🗑 #{ev_id} Удалено в «{chat}» от {who}", blob, mime)


async def check_setup(app: Application):
    import_json_to_sqlite()
    me = await app.bot.get_me()
    print(f"Бот @{me.username}", flush=True)


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")
    def log_message(self, *args):
        pass


def start_web():
    if port := os.getenv("PORT"):
        server = ThreadingHTTPServer(("0.0.0.0", int(port)), Health)
        threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    start_web()
    app = Application.builder().token(TOKEN).post_init(check_setup).defaults(Defaults(do_quote=False)).build()
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(CommandHandler(["import_json", "sync_json"], import_json_cmd))
    app.add_handler(TypeHandler(Update, deleted_business), group=1)
    log_console("Бот запущен")
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1, drop_pending_updates=False)


if __name__ == "__main__":
    main()
