"""
Trip Budget Bot - a shared Telegram expense tracker for two travellers.

Log spending in CAD, SGD or USD, see totals in SGD against your budget,
and keep track of who owes whom for shared costs (split 50/50).

Run:  BOT_TOKEN=... ALLOWED_USER_IDS=111,222 python bot.py
"""

import csv
import io
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------- settings

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ALLOWED_USER_IDS = {
    int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x
}
DB_PATH = os.environ.get("DB_PATH", "trip_budget.db")

# Defaults; both can be changed from Telegram with /rate and /budget.
DEFAULT_RATES = {"SGD": 1.0, "CAD": 0.9013, "USD": 1.29}  # SGD per unit
DEFAULT_BUDGET_SGD = 20000.0

# Trip dates, used for the per-day view. Dates are in local trip time.
TRIP_START = datetime(2026, 12, 20)
TRIP_END = datetime(2027, 1, 2)
# Mountain time (Calgary, Banff, Yellowknife). Change with /tz pacific once in Vancouver.
TIMEZONES = {"mountain": -7, "pacific": -8, "singapore": 8}

CATEGORIES = {
    "food": ["food", "meal", "meals", "eat", "dinner", "lunch", "breakfast", "coffee", "drinks", "groceries"],
    "transport": ["transport", "taxi", "uber", "fuel", "gas", "petrol", "parking", "car", "train", "bus", "skytrain"],
    "lodging": ["lodging", "hotel", "airbnb", "stay", "accommodation"],
    "skiing": ["ski", "skiing", "lift", "lesson", "rental"],
    "activities": ["activity", "activities", "tour", "tickets", "ticket", "aurora", "gondola"],
    "flights": ["flight", "flights", "airfare", "bags", "baggage"],
    "shopping": ["shopping", "souvenir", "souvenirs", "gift", "gifts", "clothes"],
    "other": ["other", "misc"],
}
ALIASES = {alias: cat for cat, words in CATEGORIES.items() for alias in words}

CURRENCY_WORDS = {
    "sgd": "SGD", "s$": "SGD", "sg": "SGD",
    "cad": "CAD", "c$": "CAD", "ca": "CAD", "ca$": "CAD",
    "usd": "USD", "us$": "USD", "us": "USD",
}

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("tripbot")

# ---------------------------------------------------------------- database


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(db()) as conn, conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                amount REAL NOT NULL,
                currency TEXT NOT NULL,
                sgd REAL NOT NULL,
                category TEXT NOT NULL,
                note TEXT,
                shared INTEGER NOT NULL DEFAULT 1
            )"""
        )
        conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS people (user_id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        )


def get_setting(key, default):
    with closing(db()) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def rate(currency):
    return float(get_setting(f"rate_{currency}", DEFAULT_RATES[currency]))


def budget():
    return float(get_setting("budget", DEFAULT_BUDGET_SGD))


def tz_offset():
    return TIMEZONES.get(get_setting("tz", "mountain"), -7)


def local_now():
    return datetime.now(timezone.utc) + timedelta(hours=tz_offset())


def remember_person(user):
    name = user.first_name or user.username or str(user.id)
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO people(user_id, name) VALUES(?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name",
            (user.id, name),
        )
    return name


def people():
    with closing(db()) as conn:
        return {r["user_id"]: r["name"] for r in conn.execute("SELECT * FROM people")}


# ---------------------------------------------------------------- parsing

AMOUNT_RE = re.compile(r"^(?P<cur1>[a-zA-Z$]{1,3}\$?)?\s*(?P<amt>\d+(?:[.,]\d{1,2})?)\s*(?P<cur2>[a-zA-Z$]{1,3}\$?)?$")


def parse_expense(text):
    """
    Accepts things like:
      45 food poutine
      45.50 cad food poutine at Banff
      sgd 12 coffee
      c$30 taxi to airport #solo
    Returns dict or raises ValueError with a friendly message.
    """
    words = text.strip().split()
    if not words:
        raise ValueError("Tell me an amount, e.g. `45 cad food lunch`")

    solo_tags = {"#solo", "#mine", "#personal"}
    shared = not any(w.lower() in solo_tags for w in words)
    words = [w for w in words if w.lower() not in solo_tags]
    if not words:
        raise ValueError("Tell me an amount, e.g. `45 cad food lunch`")

    # "sgd 8 snacks": currency written first, as its own word
    if len(words) > 1 and words[0].lower() in CURRENCY_WORDS and re.match(r"^\d", words[1]):
        words[0], words[1] = words[1], words[0]

    # amount (possibly glued to a currency) is the first word, maybe with a currency word next
    first = words.pop(0)
    m = AMOUNT_RE.match(first)
    if not m:
        raise ValueError("Start with an amount, e.g. `45 cad food lunch`")
    amount = float(m.group("amt").replace(",", "."))
    currency = None
    for c in (m.group("cur1"), m.group("cur2")):
        if c:
            currency = CURRENCY_WORDS.get(c.lower())
            if not currency:
                raise ValueError(f"I don't know the currency '{c}'. Use CAD, SGD or USD.")
    if currency is None and words and words[0].lower() in CURRENCY_WORDS:
        currency = CURRENCY_WORDS[words.pop(0).lower()]
    if currency is None:
        currency = get_setting("default_currency", "CAD")

    category = "other"
    if words and words[0].lower() in ALIASES:
        category = ALIASES[words[0].lower()]
        if words[0].lower() == category:  # the bare category name isn't worth keeping in the note
            words.pop(0)
    elif words:
        # guess from any word in the note
        for w in words:
            if w.lower() in ALIASES:
                category = ALIASES[w.lower()]
                break

    note = " ".join(words)
    if amount <= 0:
        raise ValueError("The amount must be more than zero.")
    return {"amount": amount, "currency": currency, "category": category, "note": note, "shared": shared}


def fmt(x):
    return f"{x:,.2f}"


# ---------------------------------------------------------------- access


def allowed(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if not ALLOWED_USER_IDS:
        return True  # open while setting up; set ALLOWED_USER_IDS before the trip
    return user.id in ALLOWED_USER_IDS


async def guard(update: Update) -> bool:
    if allowed(update):
        remember_person(update.effective_user)
        return True
    await update.effective_message.reply_text(
        f"Sorry, this bot is private. (Your Telegram ID is {update.effective_user.id}.)"
    )
    return False


# ---------------------------------------------------------------- commands

HELP = """*Trip budget bot* 🇨🇦

*Log spending* - just send a message:
`45 cad food poutine`
`12.50 sgd coffee`
`c$30 taxi to airport`
Add `#solo` for something only for you (not split).
📸 Or send a photo of the receipt - I'll read it and ask you to confirm (caption `#solo` if it's just yours).
No currency → CAD (change with /currency).

*Commands*
/plan - today's plan
/summary - totals by category vs budget
/today - what we spent today
/days - spending per trip day
/balance - who owes whom (shared costs split 50/50)
/list - last 10 entries (/list 25 for more)
/undo - delete your last entry
/delete 12 - delete entry #12
/export - download everything as CSV
/rate cad 0.91 - set SGD per CAD
/budget 20000 - set the trip budget in SGD
/currency sgd - default currency for new entries
/tz pacific - switch day boundaries to Vancouver time
/myid - show your Telegram ID

Categories: food, transport, lodging, skiing, activities, flights, shopping, other"""


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    await update.message.reply_markdown(HELP)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your Telegram ID is {update.effective_user.id}")


def save_expense(user, e):
    """Store an expense dict. Returns (id, trip total in SGD, this entry in SGD)."""
    name = remember_person(user)
    sgd = e["amount"] * rate(e["currency"])
    with closing(db()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO expenses(ts, user_id, user_name, amount, currency, sgd, category, note, shared) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (local_now().strftime("%Y-%m-%d %H:%M"), user.id, name, e["amount"], e["currency"],
             sgd, e["category"], e["note"], int(e["shared"])),
        )
        spent = conn.execute("SELECT COALESCE(SUM(sgd),0) s FROM expenses").fetchone()["s"]
    return cur.lastrowid, spent, sgd


async def add_expense(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    try:
        e = parse_expense(text)
    except ValueError as err:
        await update.message.reply_markdown(str(err))
        return
    new_id, spent, sgd = save_expense(update.effective_user, e)
    left = budget() - spent
    split = "shared" if e["shared"] else "just you"
    extra = "" if e["currency"] == "SGD" else f" (S${fmt(sgd)})"
    await update.message.reply_text(
        f"✅ #{new_id} {e['currency']} {fmt(e['amount'])}{extra} · {e['category']} · {split}"
        + (f"\n{e['note']}" if e["note"] else "")
        + f"\n\nTrip total S${fmt(spent)} · {'left' if left >= 0 else 'over'} S${fmt(abs(left))}"
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    await add_expense(update, context, " ".join(context.args))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    text = update.message.text.strip()
    if re.match(r"^([a-zA-Z$]{1,3}\$?\s*)?\d", text):
        await add_expense(update, context, text)
    else:
        await update.message.reply_text("Send an amount to log it, e.g. `45 cad food lunch`, or /help.")


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT category, SUM(sgd) s, COUNT(*) n FROM expenses GROUP BY category ORDER BY s DESC"
        ).fetchall()
        total = conn.execute("SELECT COALESCE(SUM(sgd),0) s FROM expenses").fetchone()["s"]
    if not rows:
        await update.message.reply_text("Nothing logged yet.")
        return
    b = budget()
    lines = ["*Trip spending (SGD)*", ""]
    for r in rows:
        lines.append(f"{r['category'].title():<11} {fmt(r['s']):>10}  ({r['n']})")
    lines += ["", f"{'Total':<11} {fmt(total):>10}", f"{'Budget':<11} {fmt(b):>10}",
              f"{'Left' if total <= b else 'Over':<11} {fmt(abs(b - total)):>10}"]
    pct = total / b * 100 if b else 0
    bar = "█" * min(20, int(pct / 5)) + "░" * max(0, 20 - int(pct / 5))
    lines.append(f"\n{bar} {pct:.0f}%")
    await update.message.reply_markdown("```\n" + "\n".join(lines).replace("*", "") + "\n```")


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    day = local_now().strftime("%Y-%m-%d")
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT * FROM expenses WHERE ts LIKE ? ORDER BY id", (day + "%",)
        ).fetchall()
    if not rows:
        await update.message.reply_text("Nothing logged today yet.")
        return
    total = sum(r["sgd"] for r in rows)
    lines = [f"Today ({day}):"]
    for r in rows:
        lines.append(f"#{r['id']} {r['user_name']}: {r['currency']} {fmt(r['amount'])} {r['category']} {r['note'] or ''}".rstrip())
    lines.append(f"\nTotal S${fmt(total)}")
    await update.message.reply_text("\n".join(lines))


async def cmd_days(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT substr(ts,1,10) d, SUM(sgd) s FROM expenses GROUP BY d ORDER BY d"
        ).fetchall()
    if not rows:
        await update.message.reply_text("Nothing logged yet.")
        return
    lines = ["Spending per day (SGD)"]
    for r in rows:
        lines.append(f"{r['d']}  {fmt(r['s']):>10}")
    trip_days = (TRIP_END - TRIP_START).days + 1
    lines.append(f"\nBudget per day: S${fmt(budget() / trip_days)} over {trip_days} days")
    await update.message.reply_text("```\n" + "\n".join(lines) + "\n```", parse_mode="Markdown")


def balances():
    """Positive = this person is owed money."""
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT user_id, SUM(sgd) s FROM expenses WHERE shared=1 GROUP BY user_id"
        ).fetchall()
    paid = {r["user_id"]: r["s"] for r in rows}
    ppl = people()
    ids = set(ppl) | set(paid) | ALLOWED_USER_IDS
    if not ids:
        return {}, 0
    total = sum(paid.values())
    share = total / max(len(ids), 2)
    return {uid: paid.get(uid, 0) - share for uid in ids}, total


async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    bal, total = balances()
    if not total:
        await update.message.reply_text("No shared spending yet.")
        return
    ppl = people()
    lines = [f"Shared spending: S${fmt(total)}"]
    for uid, amt in bal.items():
        lines.append(f"{ppl.get(uid, uid)} paid S${fmt(amt + total / max(len(bal), 2))}")
    owed = [u for u, a in bal.items() if a > 0.005]
    owes = [u for u, a in bal.items() if a < -0.005]
    if owed and owes:
        lines.append(f"\n👉 {ppl.get(owes[0], owes[0])} owes {ppl.get(owed[0], owed[0])} S${fmt(bal[owed[0]])}")
        cad = bal[owed[0]] / rate("CAD")
        lines.append(f"   (≈ CAD {fmt(cad)})")
    else:
        lines.append("\nAll square 🙌")
    await update.message.reply_text("\n".join(lines))


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    n = 10
    if context.args and context.args[0].isdigit():
        n = min(int(context.args[0]), 100)
    with closing(db()) as conn:
        rows = conn.execute("SELECT * FROM expenses ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    if not rows:
        await update.message.reply_text("Nothing logged yet.")
        return
    lines = []
    for r in reversed(rows):
        solo = "" if r["shared"] else " (solo)"
        lines.append(
            f"#{r['id']} {r['ts'][5:]} {r['user_name']}: {r['currency']} {fmt(r['amount'])} "
            f"{r['category']}{solo} {r['note'] or ''}".rstrip()
        )
    await update.message.reply_text("\n".join(lines))


async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    with closing(db()) as conn, conn:
        row = conn.execute(
            "SELECT * FROM expenses WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (update.effective_user.id,),
        ).fetchone()
        if not row:
            await update.message.reply_text("You have nothing to undo.")
            return
        conn.execute("DELETE FROM expenses WHERE id=?", (row["id"],))
    await update.message.reply_text(
        f"🗑 Deleted #{row['id']}: {row['currency']} {fmt(row['amount'])} {row['category']} {row['note'] or ''}".rstrip()
    )


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.message.reply_text("Usage: /delete 12")
        return
    eid = int(context.args[0].lstrip("#"))
    with closing(db()) as conn, conn:
        row = conn.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
        if not row:
            await update.message.reply_text(f"No entry #{eid}.")
            return
        conn.execute("DELETE FROM expenses WHERE id=?", (eid,))
    await update.message.reply_text(f"🗑 Deleted #{eid} ({row['user_name']}: {row['currency']} {fmt(row['amount'])})")


async def cmd_rate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if len(context.args) != 2 or context.args[0].upper() not in ("CAD", "USD"):
        await update.message.reply_text(
            f"Current rates: 1 CAD = S${rate('CAD')}, 1 USD = S${rate('USD')}\nChange with /rate cad 0.91"
        )
        return
    try:
        value = float(context.args[1])
    except ValueError:
        await update.message.reply_text("Usage: /rate cad 0.91")
        return
    set_setting(f"rate_{context.args[0].upper()}", value)
    await update.message.reply_text(
        f"Set 1 {context.args[0].upper()} = S${value}. Applies to new entries; earlier ones keep the rate they were logged at."
    )


async def cmd_budget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not context.args:
        await update.message.reply_text(f"Budget is S${fmt(budget())}. Change with /budget 20000")
        return
    try:
        value = float(context.args[0].replace(",", ""))
    except ValueError:
        await update.message.reply_text("Usage: /budget 20000")
        return
    set_setting("budget", value)
    await update.message.reply_text(f"Budget set to S${fmt(value)}")


async def cmd_currency(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not context.args or context.args[0].lower() not in CURRENCY_WORDS:
        await update.message.reply_text(
            f"Default currency is {get_setting('default_currency', 'CAD')}. Change with /currency sgd"
        )
        return
    cur = CURRENCY_WORDS[context.args[0].lower()]
    set_setting("default_currency", cur)
    await update.message.reply_text(f"New entries without a currency will be in {cur}.")


async def cmd_tz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not context.args or context.args[0].lower() not in TIMEZONES:
        await update.message.reply_text(
            f"Days are counted in {get_setting('tz', 'mountain')} time. Options: mountain, pacific, singapore"
        )
        return
    set_setting("tz", context.args[0].lower())
    await update.message.reply_text(f"Days now counted in {context.args[0].lower()} time.")


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    with closing(db()) as conn:
        rows = conn.execute("SELECT * FROM expenses ORDER BY id").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "date", "who", "amount", "currency", "sgd", "category", "note", "shared"])
    for r in rows:
        w.writerow([r["id"], r["ts"], r["user_name"], r["amount"], r["currency"],
                    round(r["sgd"], 2), r["category"], r["note"], "yes" if r["shared"] else "no"])
    data = io.BytesIO(buf.getvalue().encode("utf-8"))
    data.name = "trip_expenses.csv"
    await update.message.reply_document(data, caption=f"{len(rows)} entries")


# ---------------------------------------------------------------- receipts

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
RECEIPT_MODEL = os.environ.get("RECEIPT_MODEL", "claude-haiku-5-5")

RECEIPT_PROMPT = """You are reading a photo of a receipt for a travel expense tracker.
The trip is in Canada (Calgary, Banff, Canmore, Yellowknife, Vancouver), so prices are
usually CAD unless the receipt clearly shows another currency.

Reply with ONLY a JSON object, no other text:
{"total": number,          // the final amount paid, including tax and tip
 "currency": "CAD" | "SGD" | "USD",
 "merchant": string,       // shop or restaurant name, short
 "category": one of ["food","transport","lodging","skiing","activities","flights","shopping","other"],
 "date": "YYYY-MM-DD" or null,
 "confident": true | false // false if the total is hard to read or there are several possible totals
}
If the image is not a receipt, reply {"error": "not a receipt"}."""


def read_receipt(image_bytes: bytes, media_type: str = "image/jpeg") -> dict:
    """Ask Claude to read the receipt. Returns the parsed JSON dict."""
    import base64
    import json

    import anthropic

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    msg = client.messages.create(
        model=RECEIPT_MODEL,
        max_tokens=300,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                             "data": base64.b64encode(image_bytes).decode()}},
                {"type": "text", "text": RECEIPT_PROMPT},
            ],
        }],
    )
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    text = text[text.find("{"): text.rfind("}") + 1]
    return json.loads(text)


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not ANTHROPIC_API_KEY:
        await update.message.reply_text(
            "Receipt reading isn't set up (no ANTHROPIC_API_KEY). Type the amount instead, e.g. `45 cad food lunch`."
        )
        return
    msg = update.message
    if msg.photo:
        tg_file = await msg.photo[-1].get_file()  # largest size
        media_type = "image/jpeg"
    else:  # sent as a file to keep full quality
        tg_file = await msg.document.get_file()
        media_type = msg.document.mime_type or "image/jpeg"
    image = bytes(await tg_file.download_as_bytearray())

    await msg.reply_chat_action("typing")
    try:
        import asyncio
        r = await asyncio.to_thread(read_receipt, image, media_type)
    except Exception as err:  # network, parsing, API errors
        log.warning("receipt read failed: %s", err)
        await msg.reply_text("I couldn't read that receipt. Type it in instead, e.g. `45 cad food lunch`.")
        return
    if "error" in r or not r.get("total"):
        await msg.reply_text("That doesn't look like a receipt I can read. Type it in instead.")
        return

    total = float(r["total"])
    currency = r.get("currency") if r.get("currency") in DEFAULT_RATES else "CAD"
    category = r.get("category") if r.get("category") in CATEGORIES else "other"
    merchant = (r.get("merchant") or "").strip()
    shared = not (msg.caption and "#solo" in msg.caption.lower())

    context.user_data["pending"] = {
        "amount": total, "currency": currency, "category": category,
        "note": merchant, "shared": shared,
    }
    warn = "\n⚠️ The total was hard to read, so double-check it." if r.get("confident") is False else ""
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Log it", callback_data="receipt:ok"),
        InlineKeyboardButton("✖️ Cancel", callback_data="receipt:cancel"),
    ]])
    await msg.reply_text(
        f"🧾 {merchant or 'Receipt'}\n{currency} {fmt(total)} · {category} · {'shared' if shared else 'just you'}"
        f"{warn}\n\nLog it? If something's wrong, cancel and type it, e.g. `{fmt(total)} {currency.lower()} {category} {merchant}`",
        reply_markup=keyboard,
    )


async def on_receipt_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not allowed(update):
        await query.answer("This bot is private.")
        return
    await query.answer()
    pending = context.user_data.pop("pending", None)
    if query.data == "receipt:cancel" or not pending:
        await query.edit_message_text("Cancelled. Nothing logged.")
        return
    new_id, spent, sgd = save_expense(update.effective_user, pending)
    left = budget() - spent
    extra = "" if pending["currency"] == "SGD" else f" (S${fmt(sgd)})"
    await query.edit_message_text(
        f"✅ #{new_id} {pending['currency']} {fmt(pending['amount'])}{extra} · {pending['category']} · {pending['note']}"
        f"\n\nTrip total S${fmt(spent)} · {'left' if left >= 0 else 'over'} S${fmt(abs(left))}"
    )


# ---------------------------------------------------------------- itinerary

# Full plans (with the doc link and look-ahead commands) go to these IDs: you.
ITINERARY_USER_IDS = {
    int(x) for x in os.environ.get("ITINERARY_USER_IDS", "").replace(" ", "").split(",") if x
}
# Your partner: gets each day's plan only on that day, in the "partner" version
# where itinerary.json has one (e.g. the 31 Dec surprise), and never the doc link.
PARTNER_USER_IDS = {
    int(x) for x in os.environ.get("PARTNER_USER_IDS", "").replace(" ", "").split(",") if x
} - ITINERARY_USER_IDS
ITINERARY_FILE = os.environ.get("ITINERARY_FILE", "itinerary.json")
DOC_URL = os.environ.get("DOC_URL", "https://claude.ai/artifact/7GbYoaNJtCEfeR33fhb3bK")
DEFAULT_SEND_TIME = "06:30"  # local time at that day's location


def load_itinerary():
    import json
    try:
        with open(ITINERARY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        log.warning("No %s found; daily plans are off.", ITINERARY_FILE)
        return []


def day_message(day, for_partner=False) -> str:
    from html import escape
    if for_partner:
        day = {**day, **day.get("partner", {})}  # surprise version overrides
    lines = [f"<b>{escape(day['title'])}</b>", ""]
    for time, plan in day["items"]:
        lines.append(f"<b>{escape(time)}</b>  {escape(plan)}")
    lines += ["", f"🛏 <b>Sleep:</b> {escape(day['sleep'])}",
              f"🎫 <b>Have ready:</b> {escape(day['ready'])}"]
    if not for_partner:
        lines += ["", f'<a href="{DOC_URL}">Latest version of the itinerary</a>']
    return "\n".join(lines)


def find_day(date_str):
    return next((d for d in load_itinerary() if d["date"] == date_str), None)


def today_at_trip_location(offset_days=0):
    """Today's date where we are, using the tz of whichever trip day matches."""
    from zoneinfo import ZoneInfo
    now = datetime.now(timezone.utc)
    tz = "America/Edmonton"
    for d in load_itinerary():
        if now.astimezone(ZoneInfo(d["tz"])).strftime("%Y-%m-%d") == d["date"]:
            tz = d["tz"]
            break
    return (now.astimezone(ZoneInfo(tz)) + timedelta(days=offset_days)).strftime("%Y-%m-%d")


def is_planner(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id in ITINERARY_USER_IDS


def is_partner(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id in PARTNER_USER_IDS


async def send_plan(update: Update, date_str: str, for_partner=False):
    day = find_day(date_str)
    if not day:
        msg = "No plan for today." if for_partner else f"No plan for {date_str}. The trip runs 20 Dec – 1 Jan."
        await update.message.reply_text(msg)
        return
    await update.message.reply_html(day_message(day, for_partner), disable_web_page_preview=True)


async def cmd_plan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_planner(update):
        await send_plan(update, today_at_trip_location())
    elif is_partner(update):
        await send_plan(update, today_at_trip_location(), for_partner=True)
    else:
        await update.message.reply_text("Sorry, that's not available.")


async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_planner(update):
        msg = "No peeking! 🤫 You'll get tomorrow's plan in the morning." if is_partner(update) else "Sorry, that's not available."
        await update.message.reply_text(msg)
        return
    await send_plan(update, today_at_trip_location(1))


async def cmd_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/day 31  or  /day 2026-12-31"""
    if not is_planner(update):
        msg = "No peeking! 🤫 Each day's plan arrives that morning." if is_partner(update) else "Sorry, that's not available."
        await update.message.reply_text(msg)
        return
    if not context.args:
        await update.message.reply_text("Usage: /day 31 (day of the month) or /day 2026-12-31")
        return
    arg = context.args[0]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg):
        date_str = arg
    elif arg.isdigit():
        n = int(arg)
        date_str = f"2027-01-{n:02d}" if n <= 2 else f"2026-12-{n:02d}"
    else:
        await update.message.reply_text("Usage: /day 31 or /day 2026-12-31")
        return
    await send_plan(update, date_str)


async def push_daily_plan(context: ContextTypes.DEFAULT_TYPE):
    day = context.job.data
    targets = [(uid, False) for uid in ITINERARY_USER_IDS] + [(uid, True) for uid in PARTNER_USER_IDS]
    for uid, for_partner in targets:
        greeting = "☀️ Good morning! Here's what's in store today:\n\n" if for_partner else "☀️ Good morning! Here's today:\n\n"
        try:
            await context.bot.send_message(uid, greeting + day_message(day, for_partner),
                                           parse_mode="HTML", disable_web_page_preview=True)
        except Exception as err:  # e.g. the user hasn't started a chat with the bot yet
            log.warning("Could not send the plan to %s: %s", uid, err)


def schedule_daily_plans(app: Application):
    from zoneinfo import ZoneInfo
    if not (ITINERARY_USER_IDS or PARTNER_USER_IDS):
        log.info("No ITINERARY_USER_IDS or PARTNER_USER_IDS set; daily plans are off.")
        return
    now = datetime.now(timezone.utc)
    count = 0
    for day in load_itinerary():
        hh, mm = map(int, day.get("send", DEFAULT_SEND_TIME).split(":"))
        y, m, d = map(int, day["date"].split("-"))
        when = datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(day["tz"]))
        if when > now:
            app.job_queue.run_once(push_daily_plan, when=when, data=day, name=f"plan-{day['date']}")
            count += 1
    log.info("Scheduled %d daily plan messages.", count)


# ---------------------------------------------------------------- main


def main():
    if not BOT_TOKEN:
        raise SystemExit("Set BOT_TOKEN (from @BotFather) before running.")
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("days", cmd_days))
    app.add_handler(CommandHandler("balance", cmd_balance))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("undo", cmd_undo))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("rate", cmd_rate))
    app.add_handler(CommandHandler("budget", cmd_budget))
    app.add_handler(CommandHandler("currency", cmd_currency))
    app.add_handler(CommandHandler("tz", cmd_tz))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("plan", cmd_plan))
    app.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    app.add_handler(CommandHandler("day", cmd_day))
    schedule_daily_plans(app)
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo))
    app.add_handler(CallbackQueryHandler(on_receipt_button, pattern=r"^receipt:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Bot running. Allowed users: %s", ALLOWED_USER_IDS or "anyone (set ALLOWED_USER_IDS!)")
    app.run_polling()


if __name__ == "__main__":
    main()
