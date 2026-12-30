import json
import os
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters,
    CallbackQueryHandler
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

BOT_TOKEN = "9297585458:AAEM8xJXo6AnguLmNAeihQUHxp2RK8J0A3w"
DATA_FILE = "/data/schedule.json"

logging.basicConfig(level=logging.WARNING)
scheduler = AsyncIOScheduler(timezone="UTC")

DAYS_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
DAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
DAY_MAP = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}

# ---------- Защита от дублей входящих ----------
SEEN_UPDATES = set()
SEEN_LIMIT = 2000

def is_duplicate(update_id):
    if update_id in SEEN_UPDATES:
        return True
    SEEN_UPDATES.add(update_id)
    if len(SEEN_UPDATES) > SEEN_LIMIT:
        SEEN_UPDATES.clear()
    return False

# ---------- Часовые пояса ----------
def parse_tz(s):
    s = s.upper().replace(" ", "")
    if s in ("МСК", "MSK", "МОСКВА"):
        return 3
    if s in ("UTC", "GMT"):
        return 0
    for sign in ("+", "-"):
        if s.startswith(f"UTC{sign}") or s.startswith(f"GMT{sign}") or s.startswith(sign):
            try:
                val = int(s.replace("UTC", "").replace("GMT", "").replace("+", ""))
                if sign == "-":
                    val = -val
                if -12 <= val <= 14:
                    return val
            except ValueError:
                pass
    return None

def user_now(user):
    tz_off = user.get("tz", 0) or 0
    return datetime.now(timezone.utc) + timedelta(hours=tz_off)

# ---------- Хранилище ----------
def default_user():
    return {
        "tz": None,
        "study": {},
        "remind_once": [],
        "everyday": [],
        "today_tasks": [],
        "dates": [],
        "awaiting": None,
        # защита от повторных действий
        "last_ask_date": None,
        "last_reset_date": None,
        "last_dates_check_date": None,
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

def get_user(chat_id):
    data = load_data()
    uid = str(chat_id)
    if uid not in data["users"]:
        data["users"][uid] = default_user()
        save_data(data)
    u = data["users"][uid]
    for k, v in default_user().items():
        u.setdefault(k, v)
    return u

def save_user(chat_id, user):
    data = load_data()
    data["users"][str(chat_id)] = user
    save_data(data)

# ---------- Парсеры ----------
def parse_days(s):
    s = s.lower().strip()
    if s in ("ежедневно", "каждый", "all", "всё", "каждый день"):
        return list(range(7))
    result = []
    for part in s.split(","):
        part = part.strip()
        if part in DAY_MAP:
            result.append(DAY_MAP[part])
    return result

def parse_date_dmy(s):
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

# ---------- Клавиатуры ----------
def main_menu():
    kb = [
        [KeyboardButton("🔔 Сейчас")],
        [KeyboardButton("📅 Расписание"), KeyboardButton("📚 Учёба")],
        [KeyboardButton("⏰ Напоминания"), KeyboardButton("🎂 Даты")],
    ]
    return ReplyKeyboardMarkup(kb, resize_keyboard=True)

def inline_days(prefix):
    row1 = [InlineKeyboardButton("Пн", callback_data=f"{prefix}:0"),
            InlineKeyboardButton("Вт", callback_data=f"{prefix}:1"),
            InlineKeyboardButton("Ср", callback_data=f"{prefix}:2"),
            InlineKeyboardButton("Чт", callback_data=f"{prefix}:3")]
    row2 = [InlineKeyboardButton("Пт", callback_data=f"{prefix}:4"),
            InlineKeyboardButton("Сб", callback_data=f"{prefix}:5"),
            InlineKeyboardButton("Вс", callback_data=f"{prefix}:6")]
    row3 = [InlineKeyboardButton("Сегодня", callback_data=f"{prefix}:today"),
            InlineKeyboardButton("Завтра", callback_data=f"{prefix}:tomorrow")]
    return InlineKeyboardMarkup([row1, row2, row3])

# ---------- Отправка ----------
async def send_user(app, chat_id, text, **kwargs):
    for attempt in range(3):
        try:
            await app.bot.send_message(chat_id=chat_id, text=text, **kwargs)
            return
        except Exception as e:
            logging.warning(f"send_user {chat_id} attempt {attempt+1}: {e}")
            await asyncio.sleep(5)

# ---------- Напоминания ----------
def schedule_once_utc(app, chat_id, dt_utc, title):
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    if dt_utc <= now_utc:
        return
    before = dt_utc - timedelta(hours=1)
    if before > now_utc:
        scheduler.add_job(
            send_user, "date", run_date=before,
            args=[app, chat_id, f"Через час: {title} — не забудь!"],
            id=f"rem_{chat_id}_{dt_utc.timestamp()}_before", replace_existing=True
        )
    scheduler.add_job(
        send_user, "date", run_date=dt_utc,
        args=[app, chat_id, f"*Пора: \"{title}\"*"],
        kwargs={"parse_mode": "Markdown"},
        id=f"rem_{chat_id}_{dt_utc.timestamp()}_now", replace_existing=True
    )

def schedule_everyday_utc(app, chat_id, days, time_local, title, tz_off):
    h, m = map(int, time_local.split(":"))
    local_dt = datetime(2000, 1, 1, h, m)
    utc_dt = local_dt - timedelta(hours=tz_off)
    dow = ",".join(str(d) for d in days)
    before = (utc_dt - timedelta(hours=1)).time()
    scheduler.add_job(
        send_user, CronTrigger(day_of_week=dow, hour=before.hour, minute=before.minute, timezone="UTC"),
        args=[app, chat_id, f"Через час: {title} — не забудь!"],
        id=f"ev_{chat_id}_{dow}_{time_local}_before", replace_existing=True
    )
    scheduler.add_job(
        send_user, CronTrigger(day_of_week=dow, hour=utc_dt.hour, minute=utc_dt.minute, timezone="UTC"),
        args=[app, chat_id, f"*Пора: \"{title}\"*"],
        kwargs={"parse_mode": "Markdown"},
        id=f"ev_{chat_id}_{dow}_{time_local}_now", replace_existing=True
    )

def plan_today_tasks(app, chat_id, user, tasks):
    now = user_now(user)
    tz = user.get("tz", 0) or 0
    for t in tasks:
        try:
            h, m = map(int, t["time"].split(":"))
            local_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
            utc_dt = local_dt - timedelta(hours=tz)
            schedule_once_utc(app, chat_id, utc_dt, t["title"])
        except Exception as e:
            logging.warning(f"plan_today_tasks: {e}")

# ---------- Циклы (без дублей) ----------
async def morning_ask_loop(app):
    data = load_data()
    changed = False
    for uid, user in data["users"].items():
        if not user.get("tz"):
            continue
        now = user_now(user)
        today_str = now.strftime("%Y-%m-%d")
        if now.hour == 8 and now.minute < 5 and user.get("last_ask_date") != today_str:
            user["awaiting"] = "morning_tasks"
            user["last_ask_date"] = today_str
            data["users"][uid] = user
            changed = True
            await send_user(app, uid,
                "☀️ Доброе утро! Не хочешь составить расписание на день?\n\n"
                "Напиши дела в формате:\n14:00 Встреча\n16:30 Домашка\n"
                "по одному в строке.\n\nИли /skip — пропустить."
            )
    if changed:
        save_data(data)

async def midnight_reset_loop(app):
    data = load_data()
    changed = False
    for uid, user in data["users"].items():
        if not user.get("tz"):
            continue
        now = user_now(user)
        today_str = now.strftime("%Y-%m-%d")
        if now.hour == 0 and now.minute < 5 and user.get("last_reset_date") != today_str:
            user["today_tasks"] = []
            user["last_reset_date"] = today_str
            data["users"][uid] = user
            changed = True
    if changed:
        save_data(data)

async def dates_check_loop(app):
    data = load_data()
    changed = False
    for uid, user in data["users"].items():
        if not user.get("tz"):
            continue
        now = user_now(user)
        today_str = now.strftime("%Y-%m-%d")
        if now.hour == 0 and now.minute < 5 and user.get("last_dates_check_date") != today_str:
            today = now.date()
            for it in user.get("dates", []):
                try:
                    target = datetime(today.year, it["month"], it["day"]).date()
                    if target < today:
                        target = datetime(today.year + 1, it["month"], it["day"]).date()
                except ValueError:
                    continue
                diff = (target - today).days
                if diff in (10, 5, 3, 1, 0):
                    if diff == 0:
                        text = f"Сегодня: {it['title']} ({it['day']:02d}.{it['month']:02d}) — не забудь!"
                    elif diff == 1:
                        text = f"Завтра: {it['title']} ({it['day']:02d}.{it['month']:02d}) — не забудь!"
                    else:
                        text = f"Через {diff} дней: {it['title']} ({it['day']:02d}.{it['month']:02d}) — не забудь!"
                    await send_user(app, uid, text)
            user["last_dates_check_date"] = today_str
            data["users"][uid] = user
            changed = True
    if changed:
        save_data(data)

# ---------- Пересечения ----------
def check_overlap(lessons, start, end):
    for l in lessons:
        if not (end <= l["start"] or start >= l["end"]):
            return l
    return None

# ---------- Тексты ----------
def build_today_text(user):
    now = user_now(user)
    idx = now.weekday()
    lines = [f"📅 {DAYS_RU[idx]}, {now.strftime('%d.%m')}\n"]
    lessons = user.get("study", {}).get(str(idx), [])
    if lessons:
        lines.append("📚 Учебное расписание:")
        for l in lessons:
            lines.append(f"{l['start']}–{l['end']} {l['title']}")
    else:
        lines.append("📚 Уроков нет")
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
    now = user_now(user)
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
    for r in user.get("remind_once", []):
        try:
            dt = datetime.strptime(r["datetime_local"], "%Y-%m-%d %H:%M")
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
    now = user_now(user)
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
    for l in lessons:
        if l["start"] > cur:
            h, m = map(int, l["start"].split(":"))
            start_dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
            diff = int((start_dt - now).total_seconds() // 60)
            return f"Сейчас перемена. Следующий урок: {l['title']} в {l['start']} (через {diff} мин)."
    return "Уроки на сегодня закончились."

# ---------- Команды ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    if not user.get("tz"):
        user["awaiting"] = "tz_set"
        save_user(chat_id, user)
        await update.message.reply_text(
            "👋 Привет! Я помогу с расписанием, напоминаниями и важными датами.\n\n"
            "🌍 Для начала укажи свой часовой пояс.\n"
            "Например: UTC+3 или МСК (для Москвы), UTC+5, UTC-2.\n\n"
            "⚠️ Важно: я не рассылаю рекламу. Если вам пишут другие боты с рекламой — это не я."
        )
        return
    await update.message.reply_text(
        "👋 Привет! Выбери раздел в меню ниже 👇\n\n"
        "⚠️ Важно: я не рассылаю рекламу. Если вам пишут другие боты с рекламой — это не я.",
        reply_markup=main_menu()
    )

async def cmd_study(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    text = update.message.text.strip()
    args = text.split(maxsplit=3)
    if len(args) == 1:
        await cmd_study_view(update, context)
        return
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
    s, e = time_range.split("-", 1)
    st = parse_time_hm(s.strip())
    et = parse_time_hm(e.strip())
    if not st or not et or st >= et:
        await update.message.reply_text("Неверное время. Формат: 08:30-09:10")
        return
    day = days[0]
    lessons = user["study"].setdefault(str(day), [])
    overlap = check_overlap(lessons, st, et)
    if overlap:
        await update.message.reply_text(
            f"⚠️ На это время уже есть урок: {overlap['title']} ({overlap['start']}–{overlap['end']}).\n"
            f"Очисти день через /clear_study {DAYS_SHORT[day]} и добавь заново."
        )
        return
    lessons.append({"start": st, "end": et, "title": title})
    lessons.sort(key=lambda x: x["start"])
    save_user(chat_id, user)
    await update.message.reply_text(f"✅ {DAYS_RU[day]} {st}–{et} — {title}")

async def cmd_study_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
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
    if is_duplicate(update.update_id):
        return
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=1)
    if len(args) < 2:
        await update.message.reply_text("Формат: /clear_study пн (или сегодня/завтра)")
        return
    day_s = args[1].strip().lower()
    if day_s == "сегодня":
        idx = user_now(user).weekday()
    elif day_s == "завтра":
        idx = (user_now(user) + timedelta(days=1)).weekday()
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
    if is_duplicate(update.update_id):
        return
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=1)
    if len(args) < 2:
        await update.message.reply_text("Формат: /clear пн (или сегодня/завтра)")
        return
    day_s = args[1].strip().lower()
    if day_s == "сегодня":
        idx = user_now(user).weekday()
    elif day_s == "завтра":
        idx = (user_now(user) + timedelta(days=1)).weekday()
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
    if is_duplicate(update.update_id):
        return
    user = get_user(update.effective_chat.id)
    await update.message.reply_text(build_today_text(user))

async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    user = get_user(update.effective_chat.id)
    await update.message.reply_text(build_tomorrow_text(user))

async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    user = get_user(update.effective_chat.id)
    await update.message.reply_text(build_week_text(user))

async def cmd_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    user = get_user(update.effective_chat.id)
    await update.message.reply_text(build_lesson_text(user))

async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=3)
    if len(args) == 1:
        items = sorted(user.get("remind_once", []), key=lambda x: x["datetime_local"])
        if not items:
            await update.message.reply_text("Разовых напоминаний нет.")
            return
        lines = ["⏰ Разовые напоминания:"]
        for r in items:
            lines.append(f"• {r.get('datetime_local', r['datetime'])} — {r['title']}")
        await update.message.reply_text("\n".join(lines))
        return
    if len(args) < 4:
        await update.message.reply_text("Формат: /remind 23.12 13:00 репетитор")
        return
    _, date_s, time_s, title = args
    dm = parse_date_dmy(date_s)
    if not dm:
        await update.message.reply_text("Неверная дата. Формат: 23.12")
        return
    hm = parse_time_hm(time_s)
    if not hm:
        await update.message.reply_text("Неверное время. Формат: 13:00")
        return
    now = user_now(user)
    year = now.year
    try:
        target = datetime(year, dm[1], dm[0])
        if target.date() < now.date():
            target = datetime(year + 1, dm[1], dm[0])
    except ValueError:
        await update.message.reply_text("Неверная дата.")
        return
    h, m = map(int, hm.split(":"))
    local_dt = target.replace(hour=h, minute=m, second=0, microsecond=0)
    utc_dt = local_dt - timedelta(hours=user.get("tz", 0) or 0)
    user.setdefault("remind_once", []).append({
        "datetime_local": local_dt.strftime("%Y-%m-%d %H:%M"),
        "datetime": utc_dt.strftime("%Y-%m-%d %H:%M"),
        "title": title
    })
    save_user(chat_id, user)
    schedule_once_utc(context.application, chat_id, utc_dt, title)
    await update.message.reply_text(f"✅ Напомню {local_dt.strftime('%d.%m.%Y %H:%M')} — {title}")

async def cmd_everyday(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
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
    schedule_everyday_utc(context.application, chat_id, days, hm, title, user.get("tz", 0) or 0)
    ds = ", ".join(DAYS_SHORT[d] for d in days)
    await update.message.reply_text(f"✅ Постоянно: {ds} {hm} — {title}")

async def cmd_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    args = text.split(maxsplit=2)
    if len(args) == 1:
        items = user.get("dates", [])
        if not items:
            await update.message.reply_text("Сохранённых дат нет.")
            return
        now = user_now(user)
        enriched = []
        for it in items:
            try:
                target = datetime(now.year, it["month"], it["day"]).date()
                if target < now.date():
                    target = datetime(now.year + 1, it["month"], it["day"]).date()
                diff = (target - now.date()).days
                enriched.append((diff, it))
            except ValueError:
                pass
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
        await update.message.reply_text("Неверная дата. Формат: 23.12")
        return
    user.setdefault("dates", []).append({"day": dm[0], "month": dm[1], "title": title})
    save_user(chat_id, user)
    await update.message.reply_text(f"✅ Добавлено: {dm[0]:02d}.{dm[1]:02d} — {title}")

async def cmd_date_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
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
    if is_duplicate(update.update_id):
        return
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
        removed = user["dates"].pop(matches[0])
        save_user(chat_id, user)
        await update.message.reply_text(f"🗑 Удалено: {removed['title']}")
        return
    kb = [[InlineKeyboardButton(it["title"], callback_data=f"deldate:{i}")]
          for i, it in enumerate(user["dates"]) if i in matches]
    await update.message.reply_text("На эту дату несколько записей. Какую удалить?",
                                    reply_markup=InlineKeyboardMarkup(kb))

async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    user["awaiting"] = None
    save_user(chat_id, user)
    await update.message.reply_text("Ок, пропустил.")

# ---------- Ввод ----------
async def handle_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    chat_id = update.effective_chat.id
    user = get_user(chat_id)
    text = update.message.text.strip()
    state = user.get("awaiting")

    if state == "tz_set":
        tz = parse_tz(text)
        if tz is None:
            await update.message.reply_text("Не понял часовой пояс. Введи, например: UTC+3 или МСК")
            return
        user["tz"] = tz
        user["awaiting"] = None
        save_user(chat_id, user)
        replan_all(context.application, chat_id, user)
        await update.message.reply_text(
            f"✅ Часовой пояс установлен: UTC{'+' if tz >= 0 else ''}{tz}\n\n"
            "Выбери раздел в меню ниже 👇",
            reply_markup=main_menu()
        )
        return

    if state == "morning_tasks":
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        tasks, bad = [], []
        for line in lines:
            parts = line.split(" ", 1)
            if len(parts) < 2:
                bad.append(line); continue
            hm = parse_time_hm(parts[0])
            if not hm:
                bad.append(line); continue
            tasks.append({"time": hm, "title": parts[1].strip()})
        if not tasks:
            await update.message.reply_text("Не понял. Напиши: 14:00 Встреча\nИли /skip.")
            return
        user["today_tasks"] = tasks
        user["awaiting"] = None
        save_user(chat_id, user)
        plan_today_tasks(context.application, chat_id, user, tasks)
        msg = "✅ Записал дела на сегодня:\n"
        for t in tasks:
            msg += f"• {t['time']} — {t['title']}\n"
        if bad:
            msg += "\n⚠️ Не разобрал:\n" + "\n".join(f"• {b}" for b in bad)
        await update.message.reply_text(msg)
        return

    if state == "study_add":
        args = text.split(maxsplit=2)
        if len(args) < 3:
            await update.message.reply_text("Формат: пн 08:30-09:10 Математика")
            return
        day_s, time_range, title = args
        days = parse_days(day_s)
        if not days:
            await update.message.reply_text("Не понял день. Например: пн или пн,ср")
            return
        if "-" not in time_range:
            await update.message.reply_text("Укажи время как 08:30-09:10")
            return
        s, e = time_range.split("-", 1)
        st = parse_time_hm(s.strip()); et = parse_time_hm(e.strip())
        if not st or not et or st >= et:
            await update.message.reply_text("Неверное время. Формат: 08:30-09:10")
            return
        day = days[0]
        lessons = user["study"].setdefault(str(day), [])
        overlap = check_overlap(lessons, st, et)
        if overlap:
            await update.message.reply_text(
                f"⚠️ На это время уже есть урок: {overlap['title']} ({overlap['start']}–{overlap['end']}).\n"
                f"Очисти день через /clear_study {DAYS_SHORT[day]} и добавь заново."
            )
            user["awaiting"] = None
            save_user(chat_id, user)
            return
        lessons.append({"start": st, "end": et, "title": title})
        lessons.sort(key=lambda x: x["start"])
        user["awaiting"] = None
        save_user(chat_id, user)
        await update.message.reply_text(f"✅ {DAYS_RU[day]} {st}–{et} — {title}")
        return

    if state == "rem_once":
        args = text.split(maxsplit=2)
        if len(args) < 3:
            await update.message.reply_text("Формат: 23.12 13:00 репетитор")
            return
        date_s, time_s, title = args
        dm = parse_date_dmy(date_s)
        hm = parse_time_hm(time_s)
        if not dm or not hm:
            await update.message.reply_text("Неверная дата/время. Формат: 23.12 13:00 репетитор")
            return
        now = user_now(user)
        year = now.year
        try:
            target = datetime(year, dm[1], dm[0])
            if target.date() < now.date():
                target = datetime(year + 1, dm[1], dm[0])
        except ValueError:
            await update.message.reply_text("Неверная дата.")
            return
        h, m = map(int, hm.split(":"))
        local_dt = target.replace(hour=h, minute=m, second=0, microsecond=0)
        utc_dt = local_dt - timedelta(hours=user.get("tz", 0) or 0)
        user.setdefault("remind_once", []).append({
            "datetime_local": local_dt.strftime("%Y-%m-%d %H:%M"),
            "datetime": utc_dt.strftime("%Y-%m-%d %H:%M"),
            "title": title
        })
        user["awaiting"] = None
        save_user(chat_id, user)
        schedule_once_utc(context.application, chat_id, utc_dt, title)
        await update.message.reply_text(f"✅ Напомню {local_dt.strftime('%d.%m.%Y %H:%M')} — {title}")
        return

    if state == "rem_every":
        args = text.split(maxsplit=2)
        if len(args) < 3:
            await update.message.reply_text("Формат: пн 17:00 собака")
            return
        day_s, time_s, title = args
        days = parse_days(day_s)
        hm = parse_time_hm(time_s)
        if not days or not hm:
            await update.message.reply_text("Неверный день или время. Формат: пн 17:00 собака")
            return
        user.setdefault("everyday", []).append({"days": days, "time": hm, "title": title})
        user["awaiting"] = None
        save_user(chat_id, user)
        schedule_everyday_utc(context.application, chat_id, days, hm, title, user.get("tz", 0) or 0)
        ds = ", ".join(DAYS_SHORT[d] for d in days)
        await update.message.reply_text(f"✅ Постоянно: {ds} {hm} — {title}")
        return

    if state == "date_add":
        args = text.split(maxsplit=1)
        if len(args) < 2:
            await update.message.reply_text("Формат: 01.01 Новый год")
            return
        date_s, title = args
        dm = parse_date_dmy(date_s)
        if not dm:
            await update.message.reply_text("Неверная дата. Формат: 01.01 Новый год")
            return
        user.setdefault("dates", []).append({"day": dm[0], "month": dm[1], "title": title})
        user["awaiting"] = None
        save_user(chat_id, user)
        await update.message.reply_text(f"✅ Добавлено: {dm[0]:02d}.{dm[1]:02d} — {title}")
        return

    if state == "date_del":
        dm = parse_date_dmy(text)
        if not dm:
            await update.message.reply_text("Неверная дата. Формат: 01.01")
            return
        matches = [i for i, it in enumerate(user.get("dates", [])) if it["day"] == dm[0] and it["month"] == dm[1]]
        if not matches:
            await update.message.reply_text("На эту дату записей нет.")
            user["awaiting"] = None; save_user(chat_id, user)
            return
        if len(matches) == 1:
            removed = user["dates"].pop(matches[0])
            user["awaiting"] = None; save_user(chat_id, user)
            await update.message.reply_text(f"🗑 Удалено: {removed['title']}")
            return
        kb = [[InlineKeyboardButton(it["title"], callback_data=f"deldate:{i}")]
              for i, it in enumerate(user["dates"]) if i in matches]
        user["awaiting"] = None; save_user(chat_id, user)
        await update.message.reply_text("На эту дату несколько записей. Какую удалить?",
                                        reply_markup=InlineKeyboardMarkup(kb))
        return

    # просто список дел на сегодня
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
        plan_today_tasks(context.application, chat_id, user, tasks)
        msg = "✅ Записал дела на сегодня:\n"
        for t in tasks:
            msg += f"• {t['time']} — {t['title']}\n"
        await update.message.reply_text(msg)
        return

    await update.message.reply_text("Не понял. Используй меню ниже или /start.")

# ---------- Кнопки ----------
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = get_user(chat_id)

    if text == "🔔 Сейчас":
        await update.message.reply_text(build_lesson_text(user)); return

    if text == "📅 Расписание":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📅 Сегодня", callback_data="sched:today"),
             InlineKeyboardButton("📅 Завтра", callback_data="sched:tomorrow")],
            [InlineKeyboardButton("🗓 Неделя", callback_data="sched:week")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Выбери:", reply_markup=kb); return

    if text == "📚 Учёба":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить урок", callback_data="study:add")],
            [InlineKeyboardButton("📋 Показать", callback_data="study:show")],
            [InlineKeyboardButton("🗑 Очистить день", callback_data="study:clear")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Учёба:", reply_markup=kb); return

    if text == "⏰ Напоминания":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Разовое на дату", callback_data="rem:once")],
            [InlineKeyboardButton("➕ Постоянное", callback_data="rem:every")],
            [InlineKeyboardButton("📋 Список", callback_data="rem:list")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Напоминания:", reply_markup=kb); return

    if text == "🎂 Даты":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить", callback_data="date:add")],
            [InlineKeyboardButton("📅 Ближайшие 10", callback_data="date:near")],
            [InlineKeyboardButton("📋 Все", callback_data="date:all")],
            [InlineKeyboardButton("🗑 Удалить", callback_data="date:del")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="back")]
        ])
        await update.message.reply_text("Даты:", reply_markup=kb); return

    await handle_input(update, context)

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
        if what == "today": await query.edit_message_text(build_today_text(user))
        elif what == "tomorrow": await query.edit_message_text(build_tomorrow_text(user))
        elif what == "week": await query.edit_message_text(build_week_text(user))
        return

    if data == "study:add":
        user["awaiting"] = "study_add"; save_user(chat_id, user)
        await query.edit_message_text(
            "📚 Введите день, время и название урока.\n"
            "Например: пн 08:30-09:10 Математика"
        ); return

    if data == "study:show":
        await cmd_study_view(update, context); return

    if data == "study:clear":
        user["awaiting"] = None; save_user(chat_id, user)
        await query.edit_message_text("Выбери день для очистки:", reply_markup=inline_days("clearstudy")); return

    if data == "rem:once":
        user["awaiting"] = "rem_once"; save_user(chat_id, user)
        await query.edit_message_text(
            "⏰ Введите дату, время и текст напоминания.\n"
            "Например: 23.12 13:00 репетитор"
        ); return

    if data == "rem:every":
        user["awaiting"] = "rem_every"; save_user(chat_id, user)
        await query.edit_message_text(
            "🔁 Введите дни, время и текст напоминания.\n"
            "Например: пн 17:00 собака"
        ); return

    if data == "rem:list":
        items = user.get("remind_once", [])
        if not items:
            await query.edit_message_text("Разовых напоминаний нет.")
        else:
            lines = ["⏰ Разовые:"]
            for r in items:
                lines.append(f"• {r.get('datetime_local', r['datetime'])} — {r['title']}")
            await query.edit_message_text("\n".join(lines))
        return

    if data == "date:add":
        user["awaiting"] = "date_add"; save_user(chat_id, user)
        await query.edit_message_text(
            "🎂 Введите дату и событие.\n"
            "Например: 01.01 Новый год"
        ); return

    if data == "date:near":
        items = user.get("dates", [])
        if not items:
            await query.edit_message_text("Сохранённых дат нет."); return
        now = user_now(user)
        enriched = []
        for it in items:
            try:
                target = datetime(now.year, it["month"], it["day"]).date()
                if target < now.date():
                    target = datetime(now.year + 1, it["month"], it["day"]).date()
                diff = (target - now.date()).days
                enriched.append((diff, it))
            except ValueError:
                pass
        enriched.sort(key=lambda x: x[0])
        lines = ["🎂 Ближайшие даты:"]
        for diff, it in enriched[:10]:
            lines.append(f"• {it['day']:02d}.{it['month']:02d} (через {diff} дн.) — {it['title']}")
        await query.edit_message_text("\n".join(lines)); return

    if data == "date:all":
        items = sorted(user.get("dates", []), key=lambda x: (x["month"], x["day"]))
        if not items:
            await query.edit_message_text("Сохранённых дат нет."); return
        lines = ["📋 Все даты:"]
        for it in items:
            lines.append(f"• {it['day']:02d}.{it['month']:02d} — {it['title']}")
        await query.edit_message_text("\n".join(lines)); return

    if data == "date:del":
        user["awaiting"] = "date_del"; save_user(chat_id, user)
        await query.edit_message_text(
            "🗑 Введите дату для удаления.\n"
            "Например: 01.01"
        ); return

    if data.startswith("deldate:"):
        idx = int(data.split(":")[1])
        if 0 <= idx < len(user.get("dates", [])):
            removed = user["dates"].pop(idx)
            save_user(chat_id, user)
            await query.edit_message_text(f"🗑 Удалено: {removed['title']}")
        return

    if data.startswith("clearstudy:"):
        val = data.split(":")[1]
        if val == "today": day = user_now(user).weekday()
        elif val == "tomorrow": day = (user_now(user) + timedelta(days=1)).weekday()
        else: day = int(val)
        user["study"].pop(str(day), None); save_user(chat_id, user)
        await query.edit_message_text(f"🗑 {DAYS_RU[day]} — уроки очищены."); return

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_duplicate(update.update_id):
        return
    text = update.message.text.strip()
    if text in ("🔔 Сейчас", "📅 Расписание", "📚 Учёба", "⏰ Напоминания", "🎂 Даты"):
        await on_button(update, context); return
    await handle_input(update, context)

# ---------- Перепланировка ----------
def replan_all(app, chat_id, user):
    tz = user.get("tz", 0) or 0
    for e in user.get("everyday", []):
        schedule_everyday_utc(app, chat_id, e["days"], e["time"], e["title"], tz)
    for r in user.get("remind_once", []):
        try:
            dt = datetime.strptime(r["datetime"], "%Y-%m-%d %H:%M")
            schedule_once_utc(app, chat_id, dt, r["title"])
        except Exception:
            pass
    plan_today_tasks(app, chat_id, user, user.get("today_tasks", []))

# ---------- Старт ----------
async def on_startup(app: Application):
    scheduler.start()
    data = load_data()
    for uid, user in data["users"].items():
        if not user.get("tz"):
            continue
        tz = user["tz"]
        for e in user.get("everyday", []):
            schedule_everyday_utc(app, uid, e["days"], e["time"], e["title"], tz)
        for r in user.get("remind_once", []):
            try:
                dt = datetime.strptime(r["datetime"], "%Y-%m-%d %H:%M")
                if dt > datetime.now(timezone.utc).replace(tzinfo=None):
                    schedule_once_utc(app, uid, dt, r["title"])
            except Exception:
                pass
        plan_today_tasks(app, uid, user, user.get("today_tasks", []))

    scheduler.add_job(morning_ask_loop, CronTrigger(minute="*"), args=[app], id="morning_loop", replace_existing=True)
    scheduler.add_job(midnight_reset_loop, CronTrigger(minute="*"), args=[app], id="midnight_loop", replace_existing=True)
    scheduler.add_job(dates_check_loop, CronTrigger(minute="*"), args=[app], id="dates_loop", replace_existing=True)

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
