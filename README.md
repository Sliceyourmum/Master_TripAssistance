# Trip Budget Bot 🇨🇦

A private Telegram bot for two people to log trip spending, read receipt photos, see totals against the budget, and settle up who owes whom.

## What it does

- **Log by message:** `45 cad food poutine`, `12.50 sgd coffee`, `c$30 taxi to airport`. No currency means CAD.
- **Log by photo:** send a picture of a receipt. Claude reads the total, currency, shop and category, and you tap ✅ to log it. Caption `#solo` if it's just yours.
- **Shared or solo:** everything is split 50/50 unless you add `#solo`.
- **Converts to SGD** at rates you set (default 1 CAD = S$0.9013, from the Alamo confirmations).
- **Commands:**

| Command | What it does |
|---|---|
| `/summary` | Spending by category and how much budget is left |
| `/today` | Today's entries |
| `/days` | Spending per day |
| `/balance` | Who owes whom |
| `/list`, `/list 25` | Recent entries |
| `/undo`, `/delete 12` | Remove an entry |
| `/export` | Download everything as a CSV |
| `/rate cad 0.91` | Change the exchange rate |
| `/budget 20000` | Change the trip budget |
| `/currency sgd` | Change the default currency |
| `/tz pacific` | Count days in Vancouver time (default is Mountain time) |

## Setup (about 15 minutes)

### 1. Create the bot
1. In Telegram, open **@BotFather** and send `/newbot`.
2. Pick a name (e.g. "Canada Trip Budget") and a username ending in `bot`.
3. BotFather gives you a **token** like `123456:ABC-...`. Keep it secret.

### 2. Get an Anthropic API key (for receipt photos)
1. Go to console.anthropic.com, sign in, add a few dollars of credit, and create an API key.
2. Each receipt costs a fraction of a cent with the default model. You can skip this step: the bot works without it, just without photo reading.

### 3. Run it

You need Python 3.10 or newer.

```bash
pip install -r requirements.txt

export BOT_TOKEN="123456:ABC-..."
export ANTHROPIC_API_KEY="sk-ant-..."
python bot.py
```

### 4. Lock it to the two of you
1. Both of you open the bot in Telegram and send `/myid`.
2. Stop the bot, then start it again with both IDs:

```bash
export ALLOWED_USER_IDS="111111111,222222222"
python bot.py
```

Until `ALLOWED_USER_IDS` is set, **anyone who finds the bot can use it**, so do this before the trip.

**Tip:** make a Telegram group with the two of you and add the bot. Then you both see every entry as it's logged. The bot works in private chats too, and the data is shared either way.

### 5. Daily itinerary messages
Two settings decide who gets the plans:

```bash
export ITINERARY_USER_IDS="111111111"   # you: the full plan, the doc link, and look-ahead commands
export PARTNER_USER_IDS="222222222"     # your partner: today's plan only, on the day
```

- Each morning (06:30 local, later after the aurora nights) the bot sends the day's plan from `itinerary.json`. It switches to Pacific time automatically on 30 Dec.
- **You** get the full plan plus a link to the live doc. `/plan`, `/tomorrow` and `/day 31` show any day.
- **Your partner** gets each day's plan only that morning. `/plan` shows today again; `/tomorrow` and `/day` reply "No peeking!". Her messages never include the doc link.
- **Surprise days:** a day in `itinerary.json` can have a `"partner"` section that replaces what she sees. 31 Dec uses this: she's told when to leave and what to wear, with no mention of the helicopter or Abbotsford.
- The morning message shows the plan as it was when you deployed. Mid-trip changes go in the doc, which only you can see.

## Where to run it during the trip

The bot only answers while `python bot.py` is running somewhere.

- **Your laptop:** fine for testing, but it stops when the laptop sleeps.
- **A small cloud service (recommended for the trip),** such as Railway, Render or Fly.io:
  1. Upload this folder.
  2. Set the start command to `python bot.py`.
  3. Add `BOT_TOKEN`, `ANTHROPIC_API_KEY`, `ALLOWED_USER_IDS`, `ITINERARY_USER_IDS`, `PARTNER_USER_IDS` and `DB_PATH` as environment variables.
  4. Point `DB_PATH` at a persistent volume (e.g. `/data/trip_budget.db`). Otherwise the data is lost on every redeploy.
- **A Raspberry Pi or home server** that stays on.

## Notes

- Data lives in one SQLite file (`trip_budget.db` by default). Use `/export` now and then as a backup.
- Each entry keeps the exchange rate it was logged at. Changing `/rate` only affects new entries.
- Receipt photos are sent to Anthropic's API to be read, and are not stored by the bot.
- To use a different Claude model for receipts, set `RECEIPT_MODEL` (default `claude-haiku-5-5`).
