"""Telegram bot: asks each person for a profile and handles Apply / Skip."""
import json
import os
import re
import sqlite3
from importlib.util import find_spec
from pathlib import Path

from telegram import (KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove,
                      Update, WebAppInfo)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, ConversationHandler, MessageHandler,
                          filters)

BASE = Path(__file__).resolve().parent
RESUMES = BASE / "resumes"

QUESTIONS = [
    ("role", "Which roles? Separate with commas, e.g. backend engineer, python developer"),
    ("location", "Which locations? e.g. bengaluru, bangalore, hyderabad, remote"),
    ("experience", "How many years of experience do you have?"),
    ("ctc", "What is your expected CTC?"),
    ("notice", "What is your notice period?"),
    ("companies", "Which companies? Paste their careers page links "
                  "(Greenhouse, Lever or Ashby), or send all for the default list."),
]
ASK, RESUME = range(2)

LINKS = {
    "greenhouse": r"(?:job-boards|boards)\.greenhouse\.io/([\w-]+)",
    "lever": r"jobs\.lever\.co/([\w.-]+)",
    "lever-eu": r"jobs\.eu\.lever\.co/([\w.-]+)",
    "ashby": r"jobs\.ashbyhq\.com/([\w.%-]+)",
}


def parse_companies(text):
    """Turn pasted careers links into 'system:name' entries."""
    if text.strip().lower() == "all":
        return "all"
    found = []
    for system, pattern in LINKS.items():
        for name in re.findall(pattern, text, re.IGNORECASE):
            name = name.rstrip(".")
            if name and name.lower() != "embed":
                found.append(f"{system}:{name}")
    return " ".join(dict.fromkeys(found))


def load_env():
    env = BASE / ".env"
    if env.exists():
        # utf-8-sig also handles the hidden marker some Windows editors add
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def allowed_ids():
    return {int(x) for x in os.environ.get("ALLOWED_IDS", "").split(",") if x.strip()}


def run(sql, args=()):
    con = sqlite3.connect(BASE / "jobs.db", timeout=30)
    try:
        with con:
            return con.execute(sql, args).fetchall()
    finally:
        con.close()


def init_db():
    run("""CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY, role TEXT, location TEXT,
        experience TEXT, ctc TEXT, notice TEXT)""")
    if "companies" not in [column[1] for column in run("PRAGMA table_info(users)")]:
        run("ALTER TABLE users ADD COLUMN companies TEXT DEFAULT 'all'")
    run("""CREATE TABLE IF NOT EXISTS details(
        id INTEGER PRIMARY KEY, first TEXT, last TEXT, email TEXT, phone TEXT)""")
    run("""CREATE TABLE IF NOT EXISTS jobs(
        user_id INTEGER, url TEXT, title TEXT, company TEXT,
        status TEXT DEFAULT 'new', UNIQUE(user_id, url))""")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in allowed_ids():
        await update.message.reply_text(
            f"Your Telegram ID is {user_id}. Ask the owner to add it.")
        return ConversationHandler.END
    context.user_data.clear()
    form_url = os.environ.get("FORM_URL", "")
    if form_url:
        keyboard = ReplyKeyboardMarkup(
            [[KeyboardButton("Open form", web_app=WebAppInfo(form_url))]],
            resize_keyboard=True)
        await update.message.reply_text(
            "Tap Open form, at the bottom of the chat.", reply_markup=keyboard)
        return ConversationHandler.END
    context.user_data["step"] = 0
    await update.message.reply_text(QUESTIONS[0][1])
    return ASK


async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    step = context.user_data["step"]
    key = QUESTIONS[step][0]
    value = update.message.text.strip()
    if key == "companies":
        value = parse_companies(value)
        if not value:
            await update.message.reply_text(
                "I couldn't read a supported link. Paste one like "
                "https://jobs.lever.co/company, or send all.")
            return ASK
        if value != "all":
            names = ", ".join(item.split(":", 1)[1] for item in value.split())
            await update.message.reply_text(
                f"I'll watch: {names}. Any other links are not supported yet.")
    context.user_data[key] = value
    step += 1
    context.user_data["step"] = step
    if step < len(QUESTIONS):
        await update.message.reply_text(QUESTIONS[step][1])
        return ASK
    await update.message.reply_text("Last step: send your resume as a PDF.")
    return RESUME


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    RESUMES.mkdir(exist_ok=True)
    file = await update.message.document.get_file()
    await file.download_to_drive(RESUMES / f"{user_id}.pdf")
    values = [context.user_data[key] for key, _ in QUESTIONS]
    columns = ", ".join(key for key, _ in QUESTIONS)
    marks = ",".join("?" * (len(values) + 1))
    run(f"INSERT OR REPLACE INTO users(id, {columns}) VALUES ({marks})",
        (user_id, *values))
    await update.message.reply_text(
        "Saved. Matches arrive after the next search. "
        "/start changes your answers, /delete removes your data.")
    return ConversationHandler.END


async def form_saved(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Save what the person typed in the form (form.html)."""
    user_id = update.effective_user.id
    if user_id not in allowed_ids():
        return
    try:
        data = json.loads(update.message.web_app_data.data)
        clean = {key: str(data.get(key, "")).strip() for key in
                 ("role", "location", "experience", "ctc", "notice",
                  "companies", "first", "last", "email", "phone")}
    except (ValueError, AttributeError):
        await update.message.reply_text("I couldn't read the form. Send /start again.")
        return
    if not clean["role"] or not clean["location"]:
        await update.message.reply_text("Role and location are needed. Send /start.")
        return
    companies = parse_companies(clean["companies"] or "all")
    if not companies:
        await update.message.reply_text(
            "I couldn't read those company links. Open the form again and use "
            "Greenhouse, Lever or Ashby links, or leave the box empty.")
        return
    clean["companies"] = companies
    columns = [key for key, _ in QUESTIONS]
    run(f"INSERT OR REPLACE INTO users(id, {', '.join(columns)}) "
        f"VALUES ({','.join('?' * (len(columns) + 1))})",
        (user_id, *[clean[key] for key in columns]))
    run("INSERT OR REPLACE INTO details VALUES (?,?,?,?,?)",
        (user_id, clean["first"], clean["last"], clean["email"], clean["phone"]))
    watching = ("the default companies" if companies == "all" else
                ", ".join(item.split(":", 1)[1] for item in companies.split()))
    next_step = ("Your earlier resume is kept. Send a new PDF to replace it."
                 if (RESUMES / f"{user_id}.pdf").exists()
                 else "Now send your resume as a PDF.")
    await update.message.reply_text(
        f"Saved. Watching {watching}.\n{next_step}",
        reply_markup=ReplyKeyboardRemove())


async def new_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in allowed_ids():
        return
    RESUMES.mkdir(exist_ok=True)
    file = await update.message.document.get_file()
    await file.download_to_drive(RESUMES / f"{user_id}.pdf")
    await update.message.reply_text("Resume saved.")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


async def delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    run("DELETE FROM users WHERE id=?", (user_id,))
    run("DELETE FROM details WHERE id=?", (user_id,))
    run("DELETE FROM jobs WHERE user_id=?", (user_id,))
    (RESUMES / f"{user_id}.pdf").unlink(missing_ok=True)
    await update.message.reply_text("Your data is deleted.")


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action, rowid = query.data.split(":")
    rows = run("SELECT url, title, company FROM jobs WHERE rowid=? AND user_id=?",
               (int(rowid), query.from_user.id))
    if not rows:
        await query.edit_message_text("This job is no longer saved.")
        return
    url, title, company = rows[0]
    if action == "apply":
        status, text = "approved", f"{title} at {company}\nApply here: {url}"
    else:
        status, text = "skipped", f"Skipped: {title} at {company}"
    run("UPDATE jobs SET status=? WHERE rowid=?", (status, int(rowid)))
    await query.edit_message_text(text)


def build_app(token):
    app = Application.builder().token(token).build()
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            ASK: [MessageHandler(filters.TEXT & ~filters.COMMAND, answer)],
            RESUME: [MessageHandler(filters.Document.PDF, resume)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    ))
    app.add_handler(CommandHandler("delete", delete))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, form_saved))
    app.add_handler(MessageHandler(filters.Document.PDF, new_resume))
    if find_spec("apply"):  # version 2 only. Must come before button()
        import apply
        apply.register(app)
    app.add_handler(CallbackQueryHandler(button))
    return app


if __name__ == "__main__":
    load_env()
    init_db()
    build_app(os.environ["BOT_TOKEN"]).run_polling()
