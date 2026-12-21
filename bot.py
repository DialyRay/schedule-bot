import json
import os
import logging
from datetime import datetime, timedelta

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

BOT_TOKEN = "9297585458:AAEQKFH1AyOnyDoM5r144BP7aaZwpCfHqr0"
DATA_FILE = "/data/schedule.json"

logging.basicConfig(level=logging.WARNING)
scheduler = AsyncIOScheduler()

DAYS_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]

def default_data():
    return {
        "chat_id": None,
        "lessons": {},
        "tutor": None,
        "run": None,
        "kitchen": None,
        "today_tasks": [],
        "today_date": None,
        "awaiting_tasks": False
    }

def load_data():
    if not os.path.exists(DATA_FILE):
        return default_data()
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        d = json.load(f)
    base = default_data()
    for k, v in base.items():
        d.setdefault(k, v)
    return d

def save_data(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

async def send_text(app, text):
    data = load_data()
    if data.get("chat_id"):
        await app.bot.send_message(chat_id=data["chat_id"], text=text)

def clear_today_jobs():
    for job in scheduler.get_jobs():
        if job.id.startswith("today_"):
            job.remove()

def schedule_today_task(app, task):
    try:
        h, m = map(int, task["time"].split(":"))
    except Exception:
        return
    now = datetime.now()
    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= now:
        return

    before = target - timedelta(hours=1)
    if before > now:
        scheduler.add_job(
            send_text, "date", run_date=before,
            args=[app, f"⏰ Через час: {task['title']} (в {task['time']})"],
            id=f"today_{task['time']}_{task['title'][:10]}_before",
            replace_existing=True
        )
    scheduler.add_job(
        send_text, "date", run_date=target,
        args=[app, f"🔔 Пора: {task['title']}!"],
        id=f"today_{task['time']}_{task['title'][:10]}_now",
        replace_existing=True
    )

async def ask_today_tasks(app):
    data = load_data()
    if not data.get("chat_id"):
        return
    data["awaiting_tasks"] = True
    save_data(data)
    await app.bot.send_message(
        chat_id=data["chat_id"],
        text=(
            "☀️ Доброе утро! Не хочешь составить расписание на день?\n\n"
            "Напиши дела в формате:\n"
            "14:00 Встреча с другом\n"
            "16:30 Домашка по физике\n"
            "по одному в строке.\n\n"
            "Напомню за час и в момент начала. В 00:00 всё сотрётся.\n"
            "Или отправь /skip — пропустить."
        )
    )

async def reset_today(app):
    clear_today_jobs()
    data = load_data()
    data["today_tasks"] = []
    data["today_date"] = datetime.now().strftime("%Y-%m-%d")
    data["awaiting_tasks"] = False
    save_data(data)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = load_data()
    data["chat_id"] = update.effective_chat.id
    save_data(data)
    await update.message.reply_text(
        "Привет! Я помогу с расписанием и напоминаниями.\n\n"
        "📚 Уроки (постоянные, по дням недели):\n"
        "/day пн 08:30 Математика\n"
        "👨‍🏫 Репетитор: /tutor ср 16:00 Математика\n"
        "🏃 Бег: /run пн,ср,пт 07:30\n"
        "🧽 Кухня: /kitchen ежедневно 20:00\n\n"
        "☀️ Каждое утро в 8:00 я спрошу, какие дела на сегодня.\n"
        "Можешь прислать список дел в любой момент — просто напиши:\n"
        "14:00 Встреча\n"
        "17:30 Домашка\n"
        "Напомню за час и в момент начала.\n"
        "В 00:00 всё сотрётся.\n\n"
        "📅 /today — расписание на сегодня\n"
        "📋 /week — всё на неделю\n"
        "🗑 /clear_today — очистить сегодняшние задачи\n"
        "❌ /clear_all — сбросить всё"
    )

async def skip_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = load_data()
    data["awaiting_tasks"] = False
    save_data(data)
    await update.message.reply_text("Ок, пропустил. Если передумаешь — просто напиши список дел ещё раз.")

def parse_days(s):
    s = s.lower().strip()
    if s in ("ежедневно", "каждый", "all"):
        return list(range(7))
    mapping = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}
    result = []
    for part in s.split(","):
        part = part.strip()
        if part in mapping:
            result.append(mapping[part])
    return result

async def add_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        args = update.message.text.split(maxsplit=3)
        if len(args) < 4:
            raise ValueError
        _, day_s, time_s, title = args
        day = parse_days(day_s)
        if not day:
            raise ValueError
        datetime.strptime(time_s, "%H:%M")
    except Exception:
        await update.message.reply_text("Формат: /day пн 08:30 Математика")
        return
    data = load_data()
    key = str(day[0])
    data["lessons"].setdefault(key, []).append({"time": time_s, "title": title})
    data["lessons"][key].sort(key=lambda x: x["time"])
    save_data(data)
    await update.message.reply_text(f"✅ {DAYS_RU[day[0]]} {time_s} — {title}")

async def set_tutor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        args = update.message.text.split(maxsplit=3)
        if len(args) < 4:
            raise ValueError
        _, day_s, time_s, subject = args
        days = parse_days(day_s)
        if not days:
            raise ValueError
        datetime.strptime(time_s, "%H:%M")
    except Exception:
        await update.message.reply_text("Формат: /tutor ср 16:00 Математика")
        return
    data = load_data()
    data["tutor"] = {"days": days, "time": time_s, "subject": subject}
    save_data(data)
    schedule_tutor(context.application, days, time_s, subject)
    await update.message.reply_text(
        f"✅ Репетитор: {', '.join(DAYS_RU[d] for d in days)} в {time_s} ({subject})"
    )

def schedule_tutor(app, days, time_s, subject):
    for jid in ("tutor_before", "tutor_now"):
        if scheduler.get_job(jid):
            scheduler.remove_job(jid)
    h, m = map(int, time_s.split(":"))
    before_dt = datetime(2000, 1, 1, h, m) - timedelta(hours=1)
    dow = ",".join(str(d) for d in days)
    scheduler.add_job(
        send_text, CronTrigger(day_of_week=dow, hour=before_dt.hour, minute=before_dt.minute),
        args=[app, f"⏰ Через час репетитор ({subject}) в {time_s}!"], id="tutor_before"
    )
    scheduler.add_job(
        send_text, CronTrigger(day_of_week=dow, hour=h, minute=m),
        args=[app, f"📚 Пора на репетитора ({subject})!"], id="tutor_now"
    )

async def set_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        args = update.message.text.split(maxsplit=2)
        if len(args) == 2:
            days = list(range(7)); time_s = args[1]
        else:
            days = parse_days(args[1]); time_s = args[2]
        if not days: raise ValueError
        datetime.strptime(time_s, "%H:%M")
    except Exception:
        await update.message.reply_text("Формат: /run пн,ср,пт 07:30")
        return
    data = load_data()
    data["run"] = {"days": days, "time": time_s}
    save_data(data)
    if scheduler.get_job("run_job"):
        scheduler.remove_job("run_job")
    h, m = map(int, time_s.split(":"))
    dow = ",".join(str(d) for d in days)
    scheduler.add_job(
        send_text, CronTrigger(day_of_week=dow, hour=h, minute=m),
        args=[context.application, "🏃 Время бегать!"], id="run_job"
    )
    await update.message.reply_text(f"✅ Бег: {', '.join(DAYS_RU[d] for d in days)} в {time_s}")

async def set_kitchen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        args = update.message.text.split(maxsplit=2)
        if len(args) == 2:
            days = list(range(7)); time_s = args[1]
        else:
            days = parse_days(args[1]); time_s = args[2]
        if not days: raise ValueError
        datetime.strptime(time_s, "%H:%M")
    except Exception:
        await update.message.reply_text("Формат: /kitchen ежедневно 20:00")
        return
    data = load_data()
    data["kitchen"] = {"days": days, "time": time_s}
    save_data(data)
    if scheduler.get_job("kitchen_job"):
        scheduler.remove_job("kitchen_job")
    h, m = map(int, time_s.split(":"))
    dow = ",".join(str(d) for d in days)
    scheduler.add_job(
        send_text, CronTrigger(day_of_week=dow, hour=h, minute=m),
        args=[context.application, "🧽 Время убирать кухню!"], id="kitchen_job"
    )
    await update.message.reply_text(f"✅ Кухня: {', '.join(DAYS_RU[d] for d in days)} в {time_s}")

def build_today_text(data):
    today_idx = datetime.now().weekday()
    lines = [f"📅 {DAYS_RU[today_idx]} — расписание на сегодня:\n"]
    lessons = data.get("lessons", {}).get(str(today_idx), [])
    if lessons:
        lines.append("📚 Уроки (постоянные):")
        for l in lessons:
            lines.append(f"  • {l['time']} — {l['title']}")
    else:
        lines.append("📚 Уроков нет")
    tasks = data.get("today_tasks", [])
    if tasks:
        lines.append("\n✅ Дела на сегодня:")
        for t in tasks:
            lines.append(f"  • {t['time']} — {t['title']}")
    tutor = data.get("tutor")
    if tutor and today_idx in tutor["days"]:
        lines.append(f"\n👨‍🏫 Репетитор: {tutor['time']} — {tutor['subject']}")
    run = data.get("run")
    if run and today_idx in run["days"]:
        lines.append(f"\n🏃 Бег: {run['time']}")
    kitchen = data.get("kitchen")
    if kitchen and today_idx in kitchen["days"]:
        lines.append(f"\n🧽 Кухня: {kitchen['time']}")
    return "\n".join(lines)

async def today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = load_data()
    await update.message.reply_text(build_today_text(data))

async def week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = load_data()
    out = ["📋 Расписание на неделю:\n"]
    for i in range(7):
        lessons = data.get("lessons", {}).get(str(i), [])
        tutor_day = data.get("tutor") and i in data["tutor"]["days"]
        if not lessons and not tutor_day:
            continue
        out.append(f"{DAYS_RU[i]}")
        for l in lessons:
            out.append(f"  • {l['time']} — {l['title']}")
        if tutor_day:
            out.append(f"  👨‍🏫 {data['tutor']['time']} — {data['tutor']['subject']}")
        out.append("")
    if len(out) == 1:
        out.append("(пусто)")
    await update.message.reply_text("\n".join(out))

async def clear_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_today_jobs()
    data = load_data()
    data["today_tasks"] = []
    save_data(data)
    await update.message.reply_text("🗑 Сегодняшние дела очищены.")

async def clear_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        day_s = update.message.text.split()[1]
        day = parse_days(day_s)
        if not day: raise ValueError
    except Exception:
        await update.message.reply_text("Формат: /clear_day пн")
        return
    data = load_data()
    data["lessons"].pop(str(day[0]), None)
    save_data(data)
    await update.message.reply_text(f"🗑 {DAYS_RU[day[0]]} очищен")

async def clear_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = load_data()
    data["lessons"] = {}
    data["tutor"] = None
    data["run"] = None
    data["kitchen"] = None
    data["today_tasks"] = []
    save_data(data)
    clear_today_jobs()
    for job in scheduler.get_jobs():
        if job.id.startswith(("tutor", "run", "kitchen")):
            job.remove()
    await update.message.reply_text("🗑 Всё очищено")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = load_data()
    text = update.message.text.strip()

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    tasks = []
    bad = []
    for line in lines:
        try:
            time_s, title = line.split(" ", 1)
            datetime.strptime(time_s, "%H:%M")
            tasks.append({"time": time_s, "title": title.strip()})
        except Exception:
            bad.append(line)

    if not tasks:
        await update.message.reply_text(
            "Не понял. Напиши дела в формате:\n14:00 Встреча\n17:30 Домашка\n"
            "Или используй команды из /start."
        )
        return

    data["today_tasks"] = sorted(tasks, key=lambda x: x["time"])
    data["today_date"] = datetime.now().strftime("%Y-%m-%d")
    data["awaiting_tasks"] = False
    save_data(data)

    clear_today_jobs()
    for t in data["today_tasks"]:
        schedule_today_task(context.application, t)

    msg = "✅ Записал дела на сегодня:\n"
    for t in data["today_tasks"]:
        msg += f"• {t['time']} — {t['title']}\n"
    if bad:
        msg += "\n⚠️ Не разобрал:\n" + "\n".join(f"• {b}" for b in bad)
    msg += "\nНапомню за час и в момент начала."
    await update.message.reply_text(msg)

async def on_startup(app: Application):
    scheduler.start()
    data = load_data()

    if data.get("tutor"):
        t = data["tutor"]
        schedule_tutor(app, t["days"], t["time"], t["subject"])

    if data.get("run"):
        r = data["run"]
        h, m = map(int, r["time"].split(":"))
        dow = ",".join(str(d) for d in r["days"])
        scheduler.add_job(send_text, CronTrigger(day_of_week=dow, hour=h, minute=m),
                          args=[app, "🏃 Время бегать!"], id="run_job")

    if data.get("kitchen"):
        k = data["kitchen"]
        h, m = map(int, k["time"].split(":"))
        dow = ",".join(str(d) for d in k["days"])
        scheduler.add_job(send_text, CronTrigger(day_of_week=dow, hour=h, minute=m),
                          args=[app, "🧽 Время убирать кухню!"], id="kitchen_job")

    scheduler.add_job(ask_today_tasks, CronTrigger(hour=8, minute=0),
                      args=[app], id="morning_ask", replace_existing=True)

    scheduler.add_job(reset_today, CronTrigger(hour=0, minute=0),
                      args=[app], id="midnight_reset", replace_existing=True)

    today_str = datetime.now().strftime("%Y-%m-%d")
    if data.get("today_date") == today_str and data.get("today_tasks"):
        clear_today_jobs()
        for t in data["today_tasks"]:
            schedule_today_task(app, t)

def main():
    app = Application.builder().token(BOT_TOKEN).post_init(on_startup).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("day", add_lesson))
    app.add_handler(CommandHandler("tutor", set_tutor))
    app.add_handler(CommandHandler("run", set_run))
    app.add_handler(CommandHandler("kitchen", set_kitchen))
    app.add_handler(CommandHandler("today", today))
    app.add_handler(CommandHandler("week", week))
    app.add_handler(CommandHandler("clear_today", clear_today))
    app.add_handler(CommandHandler("clear_day", clear_day))
    app.add_handler(CommandHandler("clear_all", clear_all))
    app.add_handler(CommandHandler("skip", skip_today))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()

if __name__ == "__main__":
    main()
