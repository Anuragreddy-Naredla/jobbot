"""Version 2: fill Greenhouse forms. Nothing is submitted until Confirm."""
import os
import re

from playwright.async_api import async_playwright
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (CallbackQueryHandler, CommandHandler, ContextTypes,
                          ConversationHandler, MessageHandler, filters)

from bot import RESUMES, allowed_ids, run

NAME, LAST, EMAIL, PHONE = range(4)
sessions = {}  # user_id -> the form that is waiting for Confirm


def owner_id():
    """The first ID in ALLOWED_IDS is the person who owns this laptop."""
    first = os.environ.get("ALLOWED_IDS", "").split(",")[0].strip()
    return int(first) if first else None


def form_url(url, company):
    """Return the Greenhouse form address for a job link, or None."""
    job = re.search(r"gh_jid=(\d+)", url)
    if not job and "greenhouse.io" in url:
        job = re.search(r"/jobs/(\d+)", url)
    if not job:
        return None
    return (f"https://job-boards.greenhouse.io/embed/job_app"
            f"?for={company}&token={job.group(1)}")


# ---- /details: name, email and phone ----
async def details(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in allowed_ids():
        return ConversationHandler.END
    await update.message.reply_text("Your first name?")
    return NAME


async def first_name(update, context):
    context.user_data["first"] = update.message.text.strip()
    await update.message.reply_text("Your last name?")
    return LAST


async def last_name(update, context):
    context.user_data["last"] = update.message.text.strip()
    await update.message.reply_text("Your email address?")
    return EMAIL


async def email(update, context):
    value = update.message.text.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        await update.message.reply_text("That doesn't look like an email. Try again.")
        return EMAIL
    context.user_data["email"] = value
    await update.message.reply_text("Your phone number?")
    return PHONE


async def phone(update, context):
    data = context.user_data
    run("INSERT OR REPLACE INTO details VALUES (?,?,?,?,?)",
        (update.effective_user.id, data["first"], data["last"], data["email"],
         update.message.text.strip()))
    await update.message.reply_text("Saved. Apply will now fill Greenhouse forms.")
    return ConversationHandler.END


# ---- the form ----
async def close(user_id):
    session = sessions.pop(user_id, None)
    if session:
        for stop in (session["browser"].close, session["playwright"].stop):
            try:
                await stop()
            except Exception:
                pass  # the window may already be closed


async def fill(user_id, address, person, headless):
    """Open the form, fill the basic fields and keep the page open."""
    await close(user_id)
    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.launch(headless=headless)
    except Exception:
        await playwright.stop()
        raise
    sessions[user_id] = {"playwright": playwright, "browser": browser}
    page = await browser.new_page()
    await page.goto(address, wait_until="domcontentloaded", timeout=45000)
    await page.locator("#first_name").wait_for(timeout=20000)
    first, last, mail, number = person
    for selector, value in (("#first_name", first), ("#last_name", last),
                            ("#email", mail), ("#phone", number)):
        if await page.locator(selector).count():
            await page.locator(selector).fill(value)
    await page.locator("input[type=file]").first.set_input_files(
        RESUMES / f"{user_id}.pdf")
    await page.wait_for_timeout(2000)  # let the resume finish uploading
    sessions[user_id]["page"] = page
    return page


async def submit(page):
    """Click Submit. True only if the site shows that it received it."""
    await page.get_by_role("button", name=re.compile("submit", re.I)).click()
    thanks = re.compile(r"thank you for (applying|your application)|"
                        r"application (has been )?(received|submitted)", re.I)
    for _ in range(20):
        if "/confirmation" in page.url or await page.get_by_text(thanks).count():
            return True
        await page.wait_for_timeout(1000)
    return False


async def send_screenshot(message, page, caption, rowid):
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("Confirm", callback_data=f"confirm:{rowid}"),
        InlineKeyboardButton("Cancel", callback_data=f"cancel:{rowid}")]])
    image = await page.screenshot(full_page=True)
    # sent as a file, because long pages are too tall to send as a photo
    await message.reply_document(image, filename="form.png", caption=caption,
                                 reply_markup=buttons)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    action, rowid = query.data.split(":")
    rowid = int(rowid)
    rows = run("SELECT url, title, company, status FROM jobs "
               "WHERE rowid=? AND user_id=?", (rowid, user_id))
    if not rows or user_id not in allowed_ids():
        await query.message.reply_text("This job is no longer saved.")
        return
    url, title, company, status = rows[0]
    link = f"{title} at {company}\nApply here: {url}"

    if action == "apply":
        address = form_url(url, company)
        person = run("SELECT first, last, email, phone FROM details WHERE id=?",
                     (user_id,))
        run("UPDATE jobs SET status='approved' WHERE rowid=?", (rowid,))
        await query.edit_message_reply_markup(None)
        # the browser window is on the owner's laptop, so only the owner uses it
        if not address or user_id != owner_id():
            await query.message.reply_text(link)
            return
        if not person:
            await query.message.reply_text(f"{link}\n\nSend /details once, so I "
                                           "can fill forms for you next time.")
            return
        await query.message.reply_text("Filling the form...")
        try:
            headless = os.environ.get("HEADLESS", "false").lower() == "true"
            page = await fill(user_id, address, person[0], headless)
            sessions[user_id]["rowid"] = rowid
            await send_screenshot(
                query.message, page,
                f"{title} at {company}\nAnswer the remaining questions in the "
                "browser window on your laptop, then tap Confirm.", rowid)
        except Exception as error:
            print(f"form failed: {error}")
            await close(user_id)
            await query.message.reply_text(f"I couldn't fill this form.\n{link}")
        return

    session = sessions.get(user_id)
    if not session or session.get("rowid") != rowid:
        await query.message.reply_text(f"That form is no longer open.\n{link}")
        return
    if action == "cancel":
        await close(user_id)
        await query.message.reply_text(f"Cancelled, nothing was sent by me.\n{link}")
        return
    try:
        page = session["page"]
        if await submit(page):
            run("UPDATE jobs SET status='applied' WHERE rowid=?", (rowid,))
            await close(user_id)
            await query.message.reply_text(f"Submitted: {title} at {company}")
        else:
            await send_screenshot(
                query.message, page,
                "NOT confirmed as submitted. Check the browser window for missing "
                "answers or a code request, then tap Confirm again.", rowid)
    except Exception as error:
        print(f"submit failed: {error}")
        await close(user_id)
        await query.message.reply_text(
            f"I can't tell if this was submitted. Check your email first.\n{link}")


def register(app):
    text = filters.TEXT & ~filters.COMMAND
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("details", details)],
        states={NAME: [MessageHandler(text, first_name)],
                LAST: [MessageHandler(text, last_name)],
                EMAIL: [MessageHandler(text, email)],
                PHONE: [MessageHandler(text, phone)]},
        fallbacks=[CommandHandler("cancel", lambda u, c: _end())],
        allow_reentry=True))
    app.add_handler(CallbackQueryHandler(on_button,
                                         pattern=r"^(apply|confirm|cancel):"))


async def _end():
    return ConversationHandler.END
