import asyncio
import json
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from telegram import ChatAdministratorRights, Update
from telegram.error import TelegramError
from telegram.ext import (Application, ApplicationHandlerStop, CommandHandler, Defaults,
                          ContextTypes, MessageHandler, filters)

TOKEN = os.environ["9118505038:AAH1XZXUweYskkhGq6bOErhkbSXi8H8XprI"]  # токен задаётся в настройках, не в коде
OWNER_ID = int(os.getenv("OWNER_ID", "8671416821"))
TZ = timezone(timedelta(hours=5))
FILE = Path(__file__).with_name("data.json")
MAX_REPEAT, MAX_ANIM = 20, 40

data = {"replies": {"привет": "Здравствуйте! Чем помочь?"}, "users": [], "daily": [],
        "members": {}, "muted": {}}
if FILE.exists():
    data.update(json.loads(FILE.read_text(encoding="utf-8")))
removed_log = {}  # сообщения, которые бот сам удалил из-за мута


def save():
    FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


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
    if sender and sender.id == chat.id:  # анонимный админ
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
        print(f"Не удалось удалить сообщение (проверьте право на удаление): {e}")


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
            update.effective_chat.id, frames[0],
            business_connection_id=msg.business_connection_id)
        for frame in frames[1:]:
            await asyncio.sleep(0.7)
            await sent.edit_text(frame)
    except TelegramError as e:
        print(f"Анимация прервана: {e}")


# ---------- учёт участников и мут ----------
async def watch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    cid = str(update.effective_chat.id)
    if msg.sender_chat or not user or user.is_bot:
        return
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
            print(f"Не удалось удалить: {e}")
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
        target = next((int(i) for i, n in data["members"].get(cid, {}).items()
                       if n.casefold() == name), None)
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
    else:  # both: с двух краёв к середине
        frames = [text if 2 * i >= n else f"{text[:i]} … {text[-i:]}"
                  for i in range(1, (n + 1) // 2 + 1)]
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
        print(f"Анимация прервана: {e}")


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
                update.effective_chat.id, text,
                business_connection_id=update.effective_message.business_connection_id)
            await asyncio.sleep(1.5)  # защита от блокировки за флуд
    except TelegramError as e:
        print(f"Повтор прерван: {e}")


async def tag_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private" or not await is_admin(update, context):
        await update.message.reply_text("Только для админов группы.")
        return
    members = data["members"].get(str(update.effective_chat.id), {})
    names = [f"@{n}" for n in members.values() if n]
    if not names:
        await update.message.reply_text("Пока никого не знаю: участники должны написать в чат.")
    for i in range(0, len(names), 5):
        await update.effective_chat.send_message(f"{args_text(update)[:500]}\n{' '.join(names[i:i + 5])}")
        await asyncio.sleep(1.5)


# ---------- прежние функции ----------
async def broadcast(context, text):
    sent = 0
    for chat_id in data["users"]:
        try:
            await context.bot.send_message(chat_id, text)
            sent += 1
        except TelegramError as e:
            print(f"Не отправлено {chat_id}: {e}")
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
        "/all текст – отметить участников\n/remind 10 текст\n/stop – отписаться\n\n"
        "Владельцу: /add слово | ответ, /del, /list, /send, /daily 09:00 текст, /cleardaily")


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id in data["users"]:
        data["users"].remove(update.effective_chat.id)
        save()
    await update.message.reply_text("Вы отписаны.")


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Ваш ID: {update.effective_user.id}")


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
            time, text = arg.split(maxsplit=1)
            item = {"time": time, "text": text}
            schedule_daily(context.application, item)
            data["daily"].append(item)
            answer = f"Буду отправлять каждый день в {time}."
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
    text = update.message.text.casefold()
    for key, reply in data["replies"].items():
        if key in text:
            await update.message.reply_text(reply)
            return
    if update.effective_chat.type == "private":
        await update.message.reply_text("Спасибо за сообщение! Отвечу позже.")


async def secretary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Режим секретаря: ваши команды и автоответы в личных чатах."""
    msg = update.business_message
    conn = await context.bot.get_business_connection(msg.business_connection_id)
    rights = getattr(conn, "rights", None)
    can_reply = bool(rights and rights.can_reply) if hasattr(conn, "rights") else conn.can_reply
    print(f"Личный чат: '{msg.text}' от {msg.from_user.id}, владелец {conn.user.id}, "
          f"право отвечать: {can_reply}")
    if OWNER_ID and conn.user.id != OWNER_ID:
        print(f"Пропущено: в OWNER_ID указано {OWNER_ID}, а нужно {conn.user.id}")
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
        print("Разрешите боту отвечать: Настройки → Автоматизация чатов")
        return
    if msg.from_user.id == conn.user.id:  # ваши команды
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


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    print(f"ОШИБКА: {type(context.error).__name__}: {context.error}")


async def check_setup(app: Application):
    # права, которые будут отмечены при добавлении бота админом в группу
    await app.bot.set_my_default_administrator_rights(ChatAdministratorRights(
        is_anonymous=False, can_manage_chat=True, can_delete_messages=True,
        can_manage_video_chats=False, can_restrict_members=False, can_promote_members=False,
        can_change_info=False, can_invite_users=False, can_post_stories=False,
        can_edit_stories=False, can_delete_stories=False))
    me = await app.bot.get_me()
    print(f"Бот @{me.username}")
    print(f"Secretary Mode: {'включён' if me.can_connect_to_business else 'ВЫКЛЮЧЕН (включите в @BotFather)'}")
    print(f"Group Privacy: {'отключён' if me.can_read_all_group_messages else 'ВКЛЮЧЁН (/setprivacy → Disable)'}")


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
    if port := os.getenv("PORT"):  # на своём компьютере PORT не задан
        server = ThreadingHTTPServer(("0.0.0.0", int(port)), Health)
        threading.Thread(target=server.serve_forever, daemon=True).start()


def keep_awake():
    """Каждые 10 минут обращается к своему адресу, чтобы Render не усыпил сервис."""
    url = os.getenv("RENDER_EXTERNAL_URL")  # Render задаёт её сам
    if not url:
        return

    def ping():
        while True:
            time.sleep(600)
            try:
                urllib.request.urlopen(url, timeout=30).close()
            except Exception as e:
                print(f"Пинг не прошёл: {e}")

    threading.Thread(target=ping, daemon=True).start()


def main():
    start_web()
    keep_awake()
    app = Application.builder().token(TOKEN).post_init(check_setup).defaults(Defaults(do_quote=False)).build()
    app.add_error_handler(on_error)
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, watch), group=-1)
    new = filters.UpdateType.MESSAGE
    for names, func in ((["start"], start), (["stop"], stop), (["myid"], myid), (["remind"], remind),
                        (["mute", "unmute", "log"], moderation),
                        (["add", "del", "list", "send", "daily", "cleardaily"], owner)):
        app.add_handler(CommandHandler(names, clean(func), filters=new))
    # block=False: долгие команды не останавливают бота
    for names, func in ((["ltr", "rtl", "both"], animate), (["repeat"], repeat), (["all"], tag_all)):
        app.add_handler(CommandHandler(names, clean(func), filters=new, block=False))
    app.add_handler(MessageHandler(new & filters.TEXT & ~filters.COMMAND, auto_reply))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, secretary, block=False))
    for item in data["daily"]:
        schedule_daily(app, item)
    print("Бот запущен")
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1)


if __name__ == "__main__":
    main()
