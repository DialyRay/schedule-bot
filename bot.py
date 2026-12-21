import json
import os
import logging
from datetime import datetime, timedelta, time as dtime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters,
    CallbackQueryHandler, ConversationHandler
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

BOT_TOKEN = "9297585458:AAEQKFH1AyOnyDoM5r144BP7aaZwpCfHqr0"
DATA_FILE = "/data/schedule.json"

logging.basicConfig(level=logging.WARNING)
scheduler = AsyncIOScheduler()

DAYS_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
DAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
DAY_MAP = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}

# ---------- Хранилище ----------
def default_user():
    return {
        "study": {},          # {"0": [{"start":"08:30","end":"09:10","title":"Математика"}]}
        "remind_once": [],    # [{"datetime":"2026-12-23 13:00","title":"репетитор"}]
        "everyday": [],       # [{"days":[0,2],"time":"17:00","title":"собака"}]
        "today_tasks": [],    # [{"time":"15:00","title":"репетитор"}] — из утреннего вопроса / remind_today
        "dates": [],          # [{"day":23,"month":12,"title":"ДР Вани"}]
        "awaiting": None,     # состояние диалога
        "tmp": {}             # временные данные диалога
    }

def load_data():
    if not os.path.exists(DATA_FILE):
        return {"users": {}}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or "users" not in d:
            return {"users": {}}
        return d
    except Exception:
        return {"users": {}}
def save_data(data):
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def get_user(chat_id, create=True):
    data = load_data()
    uid = str(chat_id)
    if uid not in data["users"]:
        if not create:
            return None
        data["users"][uid] = default_user()
        save_data(data)
    return data["users"][uid]

def save_user(chat_id, user):
    data = load_data()
    data["users"][str(chat_id)] = user
    save_data(data)

# ---------- Вспомогательное ----------
def parse_days(s):
    s = s.lower().strip()
    if s in ("ежедневно", "каждый", "all", "всё"):
        return list(range(7))
    result = []
    for part in s.split(","):
        part = part.strip()
        if part in DAY_MAP:
            result.append(DAY_MAP[part])
    return result

def parse_date_dmy(s):
    """23.12 / 23/12 / 23-12 -> (23,12) или None"""
    for sep in (".", "/", "-"):
        if sep in s:
            parts = s.split(sep)
            if len(parts) == 2:
                try:
                    d, m = int(parts[0]), int(parts[1])
                    if 1 <= d <= 31 and 1 <= m <= 12:
                        return d, m
                except ValueError:
                    pass
    return None

def parse_time_hm(s):
    """13:00 / 13.00 / 13/00 -> '13:00' или None"""
    for sep in (":", ".", "/"):
        if sep in s:
            parts = s.split(sep)
            if len(parts) == 2:
                try:
                    h, m = int(parts[0]), int(parts[1])
                    if 0 <= h <= 23 and 0 <= m <= 59:
                        return f"{h:02d}:{m:02d}"
                except ValueError:
                    pass
    return None

def next_future_date(d, m):
    """Ближайшая будущая дата с данным днём/месяцем (год подбираем)."""
    now = datetime.now()
    year = now.year
    try:
        target = datetime(year, m, d)
    except ValueError:
        return None
    if target.date() < now.date():
        year += 1
        try:
            target = datetime(year, m, d)
        except ValueError:
            return None
    return target

# ---------- Клавиатуры ----------
def main_menu():
    kb = [
        [KeyboardButton("🔔 Сейчас")],
        [KeyboardButton("📅 Расписание"), KeyboardButton("📚 Учёба")],
        [KeyboardButton("⏰ Напоминания"), KeyboardButton("🎂 Даты")],
    ]
    return ReplyKeyboardMarkup(kb, resize_keyboard=True)

def inline_days(callback_prefix="day"):
    row1 = [InlineKeyboardButton("Пн", callback_data=f"{callback_prefix}:0"),
            InlineKeyboardButton("Вт", callback_data=f"{callback_prefix}:1"),
            InlineKeyboardButton("Ср", callback_data=f"{callback_prefix}:2"),
            InlineKeyboardButton("Чт", callback_data=f"{callback_prefix}:3")]
    row2 = [InlineKeyboardButton("Пт", callback_data=f"{callback_prefix}:4"),
            InlineKeyboardButton("Сб", callback_data=f"{callback_prefix}:5"),
            InlineKeyboardButton("Вс", callback_data=f"{callback_prefix}:6")]
    row3 = [InlineKeyboardButton("Сегодня", callback_data=f"{callback_prefix}:today"),
            InlineKeyboardButton("Завтра", callback_data=f"{callback_prefix}:tomorrow")]
    return InlineKeyboardMarkup([row1, row2, row3])

# ---------- Отправка ----------
async def send_user(app, chat_id, text, **kwargs):
    try:
        await app.bot.send_message(chat_id=chat_id, text=text, **kwargs)
    except Exception as e:
        logging.warning(f"send_user error {chat_id}: {e}")

# ---------- Напоминания ----------
def schedule_once(app, chat_id, dt, title):
    if dt <= datetime.now():
        return
    # за час
    before = dt - timedelta(hours=1)
    if before > datetime.now():
        scheduler.add_job(
            send_user, "date", run_date=before,
            args=[app, chat_id, f"Через час: {title} — не забудь!"],
            id=f"rem_{chat_id}_{dt.timestamp()}_before", replace_existing=True
        )
    # в момент
    scheduler.add_job(
        send_user, "date", run_date=dt,
        args=[app, chat_id, f"*Пора: \"{title}\"*"],
        kwargs={"parse_mode": "Markdown"},
        id=f"rem_{chat_id}_{dt.timestamp()}_now", replace_existing=True
    )

def schedule_everyday(app, chat_id, days, time_s, title):
    h, m = map(int, time_s.split(":"))
    dow = ",".join(str(d) for d in days)
    # за час
    before = (datetime(2000, 1, 1, h, m) - timedelta(hours=1)).time()
    scheduler.add_job(
        send_user, CronTrigger(day_of_week=dow, hour=before.hour, minute=before.minute),
        args=[app, chat_id, f"Через час: {title} — не забудь!"],
        id=f"ev_{chat_id}_{dow}_{time_s}_before", replace_existing=True
    )
    scheduler.add_job(
        send_user, CronTrigger(day_of_week=dow, hour=h, minute=m),
        args=[app, chat_id, f"*Пора: \"{title}\"*"],
        kwargs={"parse_mode": "Markdown"},
        id=f"ev_{chat_id}_{dow}_{time_s}_now", replace_existing=True
    )

# ---------- Утренний вопрос и сброс ----------
async def ask_today(app):
    data = load_data()
    for uid, user in data["users"].items():
        try:
            user["awaiting"] = "morning_tasks"
            user["tmp"] = {}
            save_user(uid, user)
            await send_user(app, uid,
                "☀️ Доброе утро! Не хочешь составить расписание на день?\n\n"
                "Напиши дела в формате:\n"
                "14:00 Встреча с другом\n"
                "16:30 Домашка\n"
                "по одному в строке.\n\n"
                "Или /skip — пропустить."
            )
        except Exception as e:
            logging.warning(f"ask_today {uid}: {e}")

async def reset_today(app):
    data = load_data()
    for uid, user in data["users"].items():
        user["today_tasks"] = []
        user["awaiting"] = None
        user["tmp"] = {}
        save_user(uid, user)

# ---------- Учебные функции ----------
def check_overlap(lessons, start, end):
    for l in lessons:
        if not (end <= l["start"] or start >= l["end"]):
            return l
    return None

def build_today_text(user):
    now = datetime.now()
    idx = now.weekday()
    lines = [f"📅 {DAYS_RU[idx]}, {now.strftime('%d.%m')}\n"]
    lessons = user.get("study", {}).get(str(idx), [])
    if lessons:
        lines.append("📚 Учебное расписание:")
        for l in lessons:
            lines.append(f"{l['start']}–{l['end']} {l['title']}")
    else:
        lines.append("📚 Уроков нет")

    # дела на день: today_tasks + everyday на этот день
    tasks = list(user.get("today_tasks", []))
    for ev in user.get("everyday", []):
        if idx in ev["days"]:
            tasks.append({"time": ev["time"], "title": ev["title"], "bold": True})

    if tasks:
        tasks.sort(key=lambda x: x["time"])
        lines.append("\n──────────────")
        lines.append("📌 Дела на день:")
        for t in tasks:
            if t.get("bold"):
                lines.append(f"{t['time']} **{t['title']}**")
            else:
                lines.append(f"{t['time']} {t['title']}")
    return "\n".join(lines)

def build_tomorrow_text(user):
    now = datetime.now()
    tomorrow = now + timedelta(days=1)
    idx = tomorrow.weekday()
    lines = [f"📅 {DAYS_RU[idx]}, {tomorrow.strftime('%d.%m')}\n"]
    lessons = user.get("study", {}).get(str(idx), [])
    if lessons:
        lines.append("📚 Учебное расписание:")
        for l in lessons:
            lines.append(f"{l['start']}–{l['end']} {l['title']}")
    else:
        lines.append("📚 Уроков нет")

    tasks = []
    for ev in user.get("everyday", []):
        if idx in ev["days"]:
            tasks.append({"time": ev["time"], "title": ev["title"], "bold": True})
    # разовые на завтра
    for r in user.get("remind_once", []):
        try:
            dt = datetime.strptime(r["datetime"], "%Y-%m-%d %H:%M")
            if dt.date() == tomorrow.date():
                tasks.append({"time": dt.strftime("%H:%M"), "title": r["title"]})
        except Exception:
            pass
    if tasks:
        tasks.sort(key=lambda x: x["time"])
        lines.append("\n──────────────")
        lines.append("📌 Дела на день:")
        for t in tasks:
            if t.get("bold"):
                lines.append(f"{t['time']} **{t['title']}**")
            else:
                lines.append(f"{t['time']} {t['title']}")
    return "\n".join(lines)

def build_week_text(user):
    lines = ["🗓 Расписание на неделю:\n"]
    for i in range(7):
        lessons = user.get("study", {}).get(str(i), [])
        tasks = []
        for ev in user.get("everyday", []):
            if i in ev["days"]:
                tasks.append({"time": ev["time"], "title": ev["title"], "bold": True})
        if not lessons and not tasks:
            continue
        lines.append(f"*{DAYS_RU[i]}*")
        for l in lessons:
            lines.append(f"  {l['start']}–{l['end']} {l['title']}")
        if tasks:
            tasks.sort(key=lambda x: x["time"])
            for t in tasks:
                if t.get("bold"):
                    lines.append(f"  {t['time']} **{t['title']}**")
                else:
                    lines.append(f"  {t['time']} {t['title']}")
        lines.append("")
    return "\n".join(lines)

def build_lesson_text(user):
    now = datetime.now()
    idx = now.weekday()
    cur = now.strftime("%H:%M")
    lessons = sorted(user.get("study", {}).get(str(idx), []), key=lambda x: x["start"])
    if not lessons:
        return "Сейчас уроков нет."
    for l in lessons:
        if l["start"] <= cur < l["end"]:
            h, m = map(int, l["end"].split(":"))
            end_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
            diff = int((end_dt - now).total_seconds() // 60)
            return f"Сейчас: {l['title']} ({l['start']}–{l['end']}).\nДо конца: {diff} мин."
    # ищем следующий
    for l in lessons:
        if l["start"] > cur:
            h, m = map(int, l["start"].split(":"))
            start_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
            diff = int((start_dt - now).total_seconds() // 60)
            return f"Сейчас перемена. Следующий урок: {l['title']} в {l['start']} (через {diff} мин)."
    return "Уроки на сегодня закончились."

# ---------- Команды ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    get_user(chat_id, create=True)
    await update.message.reply_text(
        "👋 Привет! Я помогу с расписанием, напоминаниями и важными датами.\n\n"
        "Выбери раздел в меню ниже 👇",
        reply_markup=main_menu()
    )

async def cmd_study(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=3)
    if len(args) < 4:
        await update.message.reply_text("Формат: /study пн 08:30-09:10 Математика")
        return
    _, day_s, time_range, title = args
    days = parse_days(day_s)
    if not days:
        await update.message.reply_text("Не понял день. Используй пн, вт, ср, чт, пт, сб, вс")
        return
    if "-" not in time_range:
        await update.message.reply_text("Укажи время как 08:30-09:10")
        return
    start_s, end_s = time_range.split("-", 1)
    start_t = parse_time_hm(start_s.strip())
    end_t = parse_time_hm(end_s.strip())
    if not start_t or not end_t or start_t >= end_t:
        await update.message.reply_text("Неверное время. Формат: 08:30-09:10")
        return
    day = days[0]
    lessons = user["study"].setdefault(str(day), [])
    overlap = check_overlap(lessons, start_t, end_t)
    if overlap:
        await update.message.reply_text(
            f"⚠️ На это время уже есть урок: {overlap['title']} ({overlap['start']}–{overlap['end']}).\n"
            f"Очисти день через /clear_study {DAYS_SHORT[day]} и добавь заново."
        )
        return
    lessons.append({"start": start_t, "end": end_t, "title": title})
    lessons.sort(key=lambda x: x["start"])
    save_user(chat_id, user)
    await update.message.reply_text(f"✅ {DAYS_RU[day]} {start_t}–{end_t} — {title}")

async def cmd_study_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    lines = ["📚 Учебное расписание:\n"]
    for i in range(7):
        lessons = user.get("study", {}).get(str(i), [])
        if not lessons:
            continue
        lines.append(f"{DAYS_RU[i]}")
        for l in lessons:
            lines.append(f"  {l['start']}–{l['end']} {l['title']}")
        lines.append("")
    if len(lines) == 1:
        lines.append("(пусто)")
    await update.message.reply_text("\n".join(lines))

async def cmd_clear_study(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=1)
    if len(args) < 2:
        await update.message.reply_text("Формат: /clear_study пн (или сегодня/завтра)")
        return
    day_s = args[1].strip().lower()
    if day_s == "сегодня":
        idx = datetime.now().weekday()
    elif day_s == "завтра":
        idx = (datetime.now() + timedelta(days=1)).weekday()
    else:
        days = parse_days(day_s)
        if not days:
            await update.message.reply_text("Не понял день.")
            return
        idx = days[0]
    user["study"].pop(str(idx), None)
    save_user(chat_id, user)
    await update.message.reply_text(f"🗑 {DAYS_RU[idx]} — уроки очищены.")

async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=1)
    if len(args) < 2:
        await update.message.reply_text("Формат: /clear пн (или сегодня/завтра)")
        return
    day_s = args[1].strip().lower()
    if day_s == "сегодня":
        idx = datetime.now().weekday()
    elif day_s == "завтра":
        idx = (datetime.now() + timedelta(days=1)).weekday()
    else:
        days = parse_days(day_s)
        if not days:
            await update.message.reply_text("Не понял день.")
            return
        idx = days[0]
    user["everyday"] = [e for e in user.get("everyday", []) if idx not in e["days"]]
    if day_s in ("сегодня", "завтра"):
        user["today_tasks"] = []
    save_user(chat_id, user)
    await update.message.reply_text(f"🗑 {DAYS_RU[idx]} — дела/напоминания очищены.")

async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    await update.message.reply_text(build_today_text(user))

async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    await update.message.reply_text(build_tomorrow_text(user))

async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    await update.message.reply_text(build_week_text(user))

async def cmd_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    await update.message.reply_text(build_lesson_text(user))

async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=3)
    if len(args) == 1:
        # список
        items = sorted(user.get("remind_once", []), key=lambda x: x["datetime"])
        if not items:
            await update.message.reply_text("Разовых напоминаний нет.")
            return
        lines = ["⏰ Разовые напоминания:"]
        for r in items:
            lines.append(f"• {r['datetime']} — {r['title']}")
        await update.message.reply_text("\n".join(lines))
        return
    if len(args) < 4:
        await update.message.reply_text("Формат: /remind 23.12 13:00 репетитор")
        return
    _, date_s, time_s, title = args
    dm = parse_date_dmy(date_s)
    if not dm:
        await update.message.reply_text("Неверная дата. Формат: 23.12 (точка/слеш/дефис)")
        return
    hm = parse_time_hm(time_s)
    if not hm:
        await update.message.reply_text("Неверное время. Формат: 13:00")
        return
    target = next_future_date(*dm)
    if not target:
        await update.message.reply_text("Неверная дата.")
        return
    h, m = map(int, hm.split(":"))
    dt = target.replace(hour=h, minute=m, second=0, microsecond=0)
    user.setdefault("remind_once", []).append({"datetime": dt.strftime("%Y-%m-%d %H:%M"), "title": title})
    save_user(chat_id, user)
    schedule_once(context.application, chat_id, dt, title)
    await update.message.reply_text(f"✅ Напомню {dt.strftime('%d.%m.%Y %H:%M')} — {title}")

async def cmd_remind_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=2)
    if len(args) < 3:
        await update.message.reply_text("Формат: /remind_today 13:00 репетитор")
        return
    _, time_s, title = args
    hm = parse_time_hm(time_s)
    if not hm:
        await update.message.reply_text("Неверное время. Формат: 13:00 (можно 13.00 или 13/00)")
        return
    user.setdefault("today_tasks", []).append({"time": hm, "title": title})
    save_user(chat_id, user)
    await update.message.reply_text(f"✅ Записал на сегодня: {hm} — {title}")

async def cmd_everyday(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=3)
    if len(args) == 1:
        items = user.get("everyday", [])
        if not items:
            await update.message.reply_text("Постоянных напоминаний нет.")
            return
        lines = ["🔁 Постоянные напоминания:"]
        for r in items:
            ds = ", ".join(DAYS_SHORT[d] for d in r["days"])
            lines.append(f"• {ds} {r['time']} — {r['title']}")
        await update.message.reply_text("\n".join(lines))
        return
    if len(args) < 4:
        await update.message.reply_text("Формат: /everyday пн 17:00 погулять с собакой")
        return
    _, day_s, time_s, title = args
    days = parse_days(day_s)
    if not days:
        await update.message.reply_text("Не понял день. Например: пн,ср,пт или ежедневно")
        return
    hm = parse_time_hm(time_s)
    if not hm:
        await update.message.reply_text("Неверное время. Формат: 17:00")
        return
    user.setdefault("everyday", []).append({"days": days, "time": hm, "title": title})
    save_user(chat_id, user)
    schedule_everyday(context.application, chat_id, days, hm, title)
    ds = ", ".join(DAYS_SHORT[d] for d in days)
    await update.message.reply_text(f"✅ Постоянно: {ds} {hm} — {title}")

async def cmd_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=2)
    if len(args) == 1:
        # ближайшие 10
        items = user.get("dates", [])
        if not items:
            await update.message.reply_text("Сохранённых дат нет.")
            return
        now = datetime.now()
        enriched = []
        for it in items:
            target = next_future_date(it["day"], it["month"])
            if target:
                diff = (target.date() - now.date()).days
                enriched.append((diff, it))
        enriched.sort(key=lambda x: x[0])
        lines = ["🎂 Ближайшие даты:"]
        for diff, it in enriched[:10]:
            lines.append(f"• {it['day']:02d}.{it['month']:02d} (через {diff} дн.) — {it['title']}")
        await update.message.reply_text("\n".join(lines))
        return
    if len(args) < 3:
        await update.message.reply_text("Формат: /date 23.12 ДР Вани")
        return
    _, date_s, title = args
    dm = parse_date_dmy(date_s)
    if not dm:
        await update.message.reply_text("Неверная дата. Формат: 23.12 (точка/слеш/дефис)")
        return
    user.setdefault("dates", []).append({"day": dm[0], "month": dm[1], "title": title})
    save_user(chat_id, user)
    await update.message.reply_text(f"✅ Добавлено: {dm[0]:02d}.{dm[1]:02d} — {title}")

async def cmd_date_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    items = sorted(user.get("dates", []), key=lambda x: (x["month"], x["day"]))
    if not items:
        await update.message.reply_text("Сохранённых дат нет.")
        return
    lines = ["📋 Все даты:"]
    for it in items:
        lines.append(f"• {it['day']:02d}.{it['month']:02d} — {it['title']}")
    await update.message.reply_text("\n".join(lines))

async def cmd_delete_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=1)
    if len(args) < 2:
        await update.message.reply_text("Формат: /delete_date 23.12")
        return
    dm = parse_date_dmy(args[1].strip())
    if not dm:
        await update.message.reply_text("Неверная дата. Формат: 23.12")
        return
    matches = [i for i, it in enumerate(user.get("dates", [])) if it["day"] == dm[0] and it["month"] == dm[1]]
    if not matches:
        await update.message.reply_text("На эту дату записей нет.")
        return
    if len(matches) == 1:
        user["dates"].pop(matches[0])
        save_user(chat_id, user)
        await update.message.reply_text("🗑 Удалено.")
        return
    # несколько — кнопки
    kb = [[InlineKeyboardButton(it["title"], callback_data=f"deldate:{i}")]
          for i, it in enumerate(user["dates"]) if i in matches]
    await update.message.reply_text("На эту дату несколько записей. Какую удалить?",
                                    reply_markup=InlineKeyboardMarkup(kb))

async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    user["awaiting"] = None
    user["tmp"] = {}
    save_user(chat_id, user)
    await update.message.reply_text("Ок, пропустил.")

# ---------- Обработка кнопок ----------
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)

    if text == "🔔 Сейчас":
        await update.message.reply_text(build_lesson_text(user))
        return
    if text == "📅 Расписание":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Сегодня", callback_data="sched:today"),
             InlineKeyboardButton("📅 Завтра", callback_data="sched:tomorrow")],
            [InlineKeyboardButton("🗓 Неделя", callback_data="sched:week")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Выбери:", reply_markup=kb)
        return
    if text == "📚 Учёба":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить урок", callback_data="study:add")],
            [InlineKeyboardButton("📋 Показать", callback_data="study:show")],
            [InlineKeyboardButton("🗑 Очистить день", callback_data="study:clear")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Учёба:", reply_markup=kb)
        return
    if text == "⏰ Напоминания":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Разовое на дату", callback_data="rem:once")],
            [InlineKeyboardButton("➕ На сегодня", callback_data="rem:today")],
            [InlineKeyboardButton("➕ Постоянное", callback_data="rem:every")],
            [InlineKeyboardButton("📋 Список", callback_data="rem:list")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Напоминания:", reply_markup=kb)
        return
    if text == "🎂 Даты":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить", callback_data="date:add")],
            [InlineKeyboardButton("📅 Ближайшие 10", callback_data="date:near")],
            [InlineKeyboardButton("📋 Все", callback_data="date:all")],
            [InlineKeyboardButton("🗑 Удалить", callback_data="date:del")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Даты:", reply_markup=kb)
        return

    # Если пользователь в режиме диалога — обрабатываем
    if user.get("awaiting"):
        await handle_dialog(update, context, user)
        return

    await update.message.reply_text("Не понял. Используй меню ниже или /start.")

# ---------- Диалоги ----------
async def handle_dialog(update: Update, context: ContextTypes.DEFAULT_TYPE, user):
    chat_id = update.effective_chat.id
    text = update.message.text.strip()
    state = user.get("awaiting")

    if state == "morning_tasks":
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        tasks = []
        bad = []
        for line in lines:
            parts = line.split(" ", 1)
            if len(parts) < 2:
                bad.append(line)
                continue
            hm = parse_time_hm(parts[0])
            if not hm:
                bad.append(line)
                continue
            tasks.append({"time": hm, "title": parts[1].strip()})
        if not tasks:
            await update.message.reply_text(
                "Не понял формат. Напиши так:\n14:00 Встреча\n16:30 Домашка\nИли /skip."
            )
            return
        user["today_tasks"] = tasks
        user["awaiting"] = None
        save_user(chat_id, user)
        msg = "✅ Записал дела на сегодня:\n"
        for t in tasks:
            msg += f"• {t['time']} — {t['title']}\n"
        if bad:
            msg += "\n⚠️ Не разобрал:\n" + "\n".join(f"• {b}" for b in bad)
        await update.message.reply_text(msg)
        return

    if state == "add_study_time":
        # ожидаем 08:30-09:10
        if "-" not in text:
            await update.message.reply_text("Формат: 08:30-09:10")
            return
        s, e = text.split("-", 1)
        st = parse_time_hm(s.strip())
        et = parse_time_hm(e.strip())
        if not st or not et or st >= et:
            await update.message.reply_text("Неверное время. Формат: 08:30-09:10")
            return
        day = user["tmp"].get("day")
        lessons = user["study"].setdefault(str(day), [])
        overlap = check_overlap(lessons, st, et)
        if overlap:
            await update.message.reply_text(
                f"⚠️ Пересечение с {overlap['title']} ({overlap['start']}–{overlap['end']}). "
                f"Очисти день /clear_study {DAYS_SHORT[day]} и добавь заново."
            )
            user["awaiting"] = None
            save_user(chat_id, user)
            return
        user["tmp"]["start"] = st
        user["tmp"]["end"] = et
        user["awaiting"] = "add_study_title"
        save_user(chat_id, user)
        await update.message.reply_text("Введи название урока:")
        return

    if state == "add_study_title":
        day = user["tmp"]["day"]
        st = user["tmp"]["start"]
        et = user["tmp"]["end"]
        user["study"].setdefault(str(day), []).append({"start": st, "end": et, "title": text})
        user["study"][str(day)].sort(key=lambda x: x["start"])
        user["awaiting"] = None
        user["tmp"] = {}
        save_user(chat_id, user)
        await update.message.reply_text(f"✅ {DAYS_RU[day]} {st}–{et} — {text}")
        return

    if state == "add_rem_once_time":
        hm = parse_time_hm(text)
        if not hm:
            await update.message.reply_text("Неверное время. Формат: 13:00")
            return
        user["tmp"]["time"] = hm
        user["awaiting"] = "add_rem_once_title"
        save_user(chat_id, user)
        await update.message.reply_text("Введи текст напоминания:")
        return

    if state == "add_rem_once_title":
        date_s = user["tmp"]["date"]
        hm = user["tmp"]["time"]
        h, m = map(int, hm.split(":"))
        dm = user["tmp"]["dm"]
        target = next_future_date(dm[0], dm[1])
        dt = target.replace(hour=h, minute=m, second=0, microsecond=0)
        user["remind_once"].append({"datetime": dt.strftime("%Y-%m-%d %H:%M"), "title": text})
        save_user(chat_id, user)
        schedule_once(context.application, chat_id, dt, text)
        user["awaiting"] = None
        user["tmp"] = {}
        await update.message.reply_text(f"✅ Напомню {dt.strftime('%d.%m.%Y %H:%M')} — {text}")
        return

    if state == "add_rem_today_time":
        hm = parse_time_hm(text)
        if not hm:
            await update.message.reply_text("Неверное время. Формат: 13:00")
            return
        user["tmp"]["time"] = hm
        user["awaiting"] = "add_rem_today_title"
        save_user(chat_id, user)
        await update.message.reply_text("Введи текст:")
        return

    if state == "add_rem_today_title":
        hm = user["tmp"]["time"]
        user["today_tasks"].append({"time": hm, "title": text})
        user["awaiting"] = None
        user["tmp"] = {}
        save_user(chat_id, user)
        await update.message.reply_text(f"✅ На сегодня: {hm} — {text}")
        return

    if state == "add_every_time":
        hm = parse_time_hm(text)
        if not hm:
            await update.message.reply_text("Неверное время. Формат: 17:00")
            return
        user["tmp"]["time"] = hm
        user["awaiting"] = "add_every_title"
        save_user(chat_id, user)
        await update.message.reply_text("Введи текст напоминания:")
        return

    if state == "add_every_title":
        days = user["tmp"]["days"]
        hm = user["tmp"]["time"]
        user["everyday"].append({"days": days, "time": hm, "title": text})
        save_user(chat_id, user)
        schedule_everyday(context.application, chat_id, days, hm, text)
        user["awaiting"] = None
        user["tmp"] = {}
        ds = ", ".join(DAYS_SHORT[d] for d in days)
        await update.message.reply_text(f"✅ Постоянно: {ds} {hm} — {text}")
        return

    if state == "add_date_title":
        dm = user["tmp"]["dm"]
        user["dates"].append({"day": dm[0], "month": dm[1], "title": text})
        user["awaiting"] = None
        user["tmp"] = {}
        save_user(chat_id, user)
        await update.message.reply_text(f"✅ Добавлено: {dm[0]:02d}.{dm[1]:02d} — {text}")
        return

    await update.message.reply_text("Не понял. Попробуй ещё раз или /skip.")

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id
    user = get_user(chat_id)

    if data == "back":
        await query.edit_message_text("Главное меню 👇")
        return

    if data.startswith("sched:"):
        what = data.split(":")[1]
        if what == "today":
            await query.edit_message_text(build_today_text(user))
        elif what == "tomorrow":
            await query.edit_message_text(build_tomorrow_text(user))
        elif what == "week":
            await query.edit_message_text(build_week_text(user))
        return

    if data == "study:add":
        user["awaiting"] = "add_study_day"
        save_user(chat_id, user)
        await query.edit_message_text("Выбери день:", reply_markup=inline_days("studyday"))
        return

    if data == "study:show":
        await query.edit_message_text("Отправь /study — покажу расписание.")
        return

    if data == "study:clear":
        user["awaiting"] = "clear_study_day"
        save_user(chat_id, user)
        await query.edit_message_text("Выбери день для очистки:", reply_markup=inline_days("clearstudy"))
        return

    if data == "rem:once":
        user["awaiting"] = "add_rem_once_date"
        save_user(chat_id, user)
        await query.edit_message_text("Введи дату (ДД.ММ), например 23.12:")
        return

    if data == "rem:today":
        user["awaiting"] = "add_rem_today_time"
        save_user(chat_id, user)
        await query.edit_message_text("Введи время (ЧЧ:ММ):")
        return

    if data == "rem:every":
        user["awaiting"] = "add_every_days"
        save_user(chat_id, user)
        await query.edit_message_text("Выбери дни (можно несколько через запятую в тексте, например пн,ср):")
        return

    if data == "rem:list":
        items = user.get("remind_once", [])
        if not items:
            await query.edit_message_text("Разовых напоминаний нет.")
        else:
            lines = ["⏰ Разовые:"]
            for r in items:
                lines.append(f"• {r['datetime']} — {r['title']}")
            await query.edit_message_text("\n".join(lines))
        return

    if data == "date:add":
        user["awaiting"] = "add_date_dm"
        save_user(chat_id, user)
        await query.edit_message_text("Введи дату (ДД.ММ), например 23.12:")
        return

    if data == "date:near":
        # покажем ближайшие 10
        items = user.get("dates", [])
        if not items:
            await query.edit_message_text("Сохранённых дат нет.")
            return
        now = datetime.now()
        enriched = []
        for it in items:
            target = next_future_date(it["day"], it["month"])
            if target:
                diff = (target.date() - now.date()).days
                enriched.append((diff, it))
        enriched.sort(key=lambda x: x[0])
        lines = ["🎂 Ближайшие даты:"]
        for diff, it in enriched[:10]:
            lines.append(f"• {it['day']:02d}.{it['month']:02d} (через {diff} дн.) — {it['title']}")
        await query.edit_message_text("\n".join(lines))
        return

    if data == "date:all":
        items = sorted(user.get("dates", []), key=lambda x: (x["month"], x["day"]))
        if not items:
            await query.edit_message_text("Сохранённых дат нет.")
            return
        lines = ["📋 Все даты:"]
        for it in items:
            lines.append(f"• {it['day']:02d}.{it['month']:02d} — {it['title']}")
        await query.edit_message_text("\n".join(lines))
        return

    if data == "date:del":
        user["awaiting"] = "delete_date_dm"
        save_user(chat_id, user)
        await query.edit_message_text("Введи дату для удаления (ДД.ММ):")
        return

    if data.startswith("deldate:"):
        idx = int(data.split(":")[1])
        if 0 <= idx < len(user.get("dates", [])):
            removed = user["dates"].pop(idx)
            save_user(chat_id, user)
            await query.edit_message_text(f"🗑 Удалено: {removed['title']}")
        return

    if data.startswith("studyday:"):
        val = data.split(":")[1]
        if val == "today":
            day = datetime.now().weekday()
        elif val == "tomorrow":
            day = (datetime.now() + timedelta(days=1)).weekday()
        else:
            day = int(val)
        user["tmp"] = {"day": day}
        user["awaiting"] = "add_study_time"
        save_user(chat_id, user)
        await query.edit_message_text(f"{DAYS_RU[day]}: введи время (08:30-09:10):")
        return

    if data.startswith("clearstudy:"):
        val = data.split(":")[1]
        if val == "today":
            day = datetime.now().weekday()
        elif val == "tomorrow":
            day = (datetime.now() + timedelta(days=1)).weekday()
        else:
            day = int(val)
        user["study"].pop(str(day), None)
        save_user(chat_id, user)
        await query.edit_message_text(f"🗑 {DAYS_RU[day]} — уроки очищены.")
        return

# ---------- Обработка свободного текста ----------
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)

    # кнопки меню
    if text in ("🔔 Сейчас", "📅 Расписание", "📚 Учёба", "⏰ Напоминания", "🎂 Даты"):
        await on_button(update, context)
        return

    if user.get("awaiting"):
        await handle_dialog(update, context, user)
        return

    # если просто написали список дел — примем как дела на сегодня
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    tasks = []
    for line in lines:
        parts = line.split(" ", 1)
        if len(parts) == 2:
            hm = parse_time_hm(parts[0])
            if hm:
                tasks.append({"time": hm, "title": parts[1].strip()})
    if tasks:
        user["today_tasks"] = tasks
        save_user(chat_id, user)
        msg = "✅ Записал дела на сегодня:\n"
        for t in tasks:
            msg += f"• {t['time']} — {t['title']}\n"
        await update.message.reply_text(msg)
        return

    await update.message.reply_text("Не понял. Используй меню ниже или /start.")

# ---------- Ежедневные проверки дат ----------
async def check_dates(app):
    data = load_data()
    now = datetime.now().date()
    for uid, user in data["users"].items():
        for it in user.get("dates", []):
            target = next_future_date(it["day"], it["month"])
            if not target:
                continue
            diff = (target.date() - now).days
            if diff in (10, 5, 3, 1, 0):
                if diff == 0:
                    text = f"Сегодня: {it['title']} ({it['day']:02d}.{it['month']:02d}) — не забудь!"
                elif diff == 1:
                    text = f"Завтра: {it['title']} ({it['day']:02d}.{it['month']:02d}) — не забудь!"
                else:
                    text = f"Через {diff} дней: {it['title']} ({it['day']:02d}.{it['month']:02d}) — не забудь!"
                await send_user(app, uid, text)

# ---------- Восстановление при старте ----------
async def on_startup(app: Application):
    scheduler.start()
    data = load_data()
    for uid, user in data["users"].items():
        # восстановим разовые
        for r in user.get("remind_once", []):
            try:
                dt = datetime.strptime(r["datetime"], "%Y-%m-%d %H:%M")
                if dt > datetime.now():
                    schedule_once(app, uid, dt, r["title"])
            except Exception:
                pass
        # постоянные
        for e in user.get("everyday", []):
            schedule_everyday(app, uid, e["days"], e["time"], e["title"])

    scheduler.add_job(ask_today, CronTrigger(hour=8, minute=0), args=[app], id="morning_ask", replace_existing=True)
    scheduler.add_job(reset_today, CronTrigger(hour=0, minute=0), args=[app], id="midnight_reset", replace_existing=True)
    scheduler.add_job(check_dates, CronTrigger(hour=0, minute=0), args=[app], id="dates_check", replace_existing=True)

def main():
    app = Application.builder().token(BOT_TOKEN).post_init(on_startup).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("study", cmd_study))
    app.add_handler(CommandHandler("clear_study", cmd_clear_study))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    app.add_handler(CommandHandler("week", cmd_week))
    app.add_handler(CommandHandler("lesson", cmd_lesson))
    app.add_handler(CommandHandler("remind", cmd_remind))
    app.add_handler(CommandHandler("remind_today", cmd_remind_today))
    app.add_handler(CommandHandler("everyday", cmd_everyday))
    app.add_handler(CommandHandler("date", cmd_date))
    app.add_handler(CommandHandler("date_all", cmd_date_all))
    app.add_handler(CommandHandler("delete_date", cmd_delete_date))
    app.add_handler(CommandHandler("skip", cmd_skip))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()

if __name__ == "__main__":
    main()
