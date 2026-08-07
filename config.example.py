"""Copy this file to `config.py` and fill in your own values.

`config.py` is gitignored. Never commit it — it holds a bot token and an
email app password.

Every value can also come from the environment, which is the better habit if
you ever run this somewhere you don't control:

    BOT_TOKEN = os.environ["CINEPLEX_BOT_TOKEN"]
"""

# --- Telegram ---------------------------------------------------------------
# From @BotFather. Looks like "1234567890:AAF...".
BOT_TOKEN = "your-telegram-bot-token"

# Your own Telegram user id. Message @userinfobot to get it. The bot ignores
# everyone else.
CHAT_ID = "000000000"

# --- Radar ------------------------------------------------------------------
# Lower-case substrings. A new film whose title contains any of these is
# treated as interesting and alerted on immediately.
MOVIE_KEYWORDS = ["odyssey"]

# --- Email alerts (optional) -------------------------------------------------
# EMAIL_APP_PASSWORD is a Google *app password*, not your account password:
# myaccount.google.com -> Security -> 2-Step Verification -> App passwords.
EMAIL_SENDER = "you@gmail.com"
EMAIL_APP_PASSWORD = "xxxx xxxx xxxx xxxx"
EMAIL_RECEIVER = "you@gmail.com"

# --- iMessage alerts (macOS only) --------------------------------------------
# Phone number or Apple ID email to send iMessages to. Requires the Messages
# app to be signed in, and Terminal to have Automation permission for it.
IMESSAGE_TARGET = "you@example.com"

# --- Polling ------------------------------------------------------------------
CHECK_INTERVAL = 30                              # seconds between radar sweeps
BASE_URL = "https://ticket.cineplexbd.com/home"
