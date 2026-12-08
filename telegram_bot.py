import logging
import asyncio
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters, ConversationHandler, ContextTypes
from playwright.async_api import async_playwright, expect
import httpx

import os

try:
    import config
except ModuleNotFoundError:
    from types import SimpleNamespace

    config = SimpleNamespace(
        BOT_TOKEN=os.environ["CINEPLEX_BOT_TOKEN"],
        CHAT_ID=os.environ.get("CINEPLEX_CHAT_ID")
    )

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s", 
    level=logging.INFO
)
logger = logging.getLogger("CineplexTelegramBot")

# httpx logs a line per request — with a 10s Telegram poll that is ~8,600
# lines/day of noise that buries the events worth reading and grows the log
# without bound. APScheduler's per-job chatter is the same story.
for _noisy in ("httpx", "httpcore", "apscheduler.executors.default",
               "apscheduler.scheduler", "telegram.ext.Updater"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

API_BASE = "https://cineplex-ticket-api.cineplexbd.com/api/v1"

LOCATIONS = {
    1: "Bashundhara Shopping Mall", 2: "Shimanto Shambhar", 3: "SKS Tower",
    4: "Sony Square", 5: "Military Museum", 6: "Bali Arcade",
    8: "Centrepoint, Uttara", 9: "Shimanto Tower", 10: "Finlay Square"
}

# The website labels locations differently from the API. These are the
# distinctive substrings to match against entries in the site's dropdown.
SITE_LOCATION_NAMES = {
    1: "Bashundhara Shopping Mall", 2: "Shimanto Shambhar", 3: "SKS Tower",
    4: "Sony Square", 5: "Military Museum", 6: "Bali Arcade",
    8: "Centrepoint", 9: "Shimanto Tower", 10: "Finlay Square"
}

SELECT_SEATS = range(1)

CACHED_HEADERS = None

# --- Background movie radar ---------------------------------------------
# Cinemas the alerts cover. Set to None for all of LOCATIONS. Narrowing this
# also cuts the number of rate-limited /get-seat calls per sweep.
ALERT_LOCATIONS = None          # None = every cinema in LOCATIONS
# A sweep takes ~20 min (120+ seat lookups at ~10s each), so a 300s tick just
# produced three skipped ticks for every one that ran. Findings are flushed
# mid-sweep now, so alert latency no longer depends on this.
MONITOR_INTERVAL = 600          # seconds between sweeps
SEAT_SCAN_DELAY = 3.5           # pause between /get-seat calls (Cloudflare)
SEAT_SCAN_MAX_SHOWS = 40        # ceiling on seat lookups per new movie
KNOWN_MOVIES = set()            # movie_ids seen on a previous sweep
_monitor_lock = asyncio.Lock()  # a sweep can outlive its interval; don't overlap

# --- Seat availability lookups -------------------------------------------
SEAT_LOOKUP_DELAY = 0.8         # gap between /get-seat calls; they must be serial
SEAT_COUNT_TTL = 90             # seconds a cached seat count stays fresh
SEAT_COUNT_CACHE = {}           # program_id -> (free, total, monotonic_ts)

# --- Spider-Man availability watch ---------------------------------------
# Off since 2026-07-30: it alerted once per showtime (16 messages for one
# cinema) and the 3 Aug standing order covers what's actually wanted. Flip to
# True to resume per-showtime availability alerts.
SPIDER_WATCH_ENABLED = True
SPIDER_KEYWORD = "spider"
SPIDER_ALERTED = set()          # program_ids already alerted on this run
# Spider-Man spans ~110 programs across ~21 halls. Scan generously, and keep a
# cursor so that if the cap does bite, later sweeps cover the rest instead of
# restarting from the top and never reaching the tail.
SPIDER_SCAN_MAX_SHOWS = 120
SPIDER_SCAN_CURSOR = 0
# A sweep runs ~20 minutes, so findings are flushed on this timer rather than
# held to the end — bounds how stale an alert can be.
SPIDER_FLUSH_AFTER = 90           # seconds

# Unattended booking when Spider-Man seats open. The site holds seats for only
# ~2 minutes, so the payment link this produces expires almost immediately.
# Disarmed 2026-07-30 once tickets were secured — otherwise the bot would keep
# buying Spider-Man seats you no longer need. Alerts still fire; only the
# unattended spending is off. Flip to True to re-arm.
AUTO_RESERVE_ENABLED = False
AUTO_RESERVE_SEATS = 4
# Hard ceiling on unattended bookings per sweep. On general release dozens of
# shows go live at once; without this the bot would book 4 seats on every one
# of them and leave a trail of expired holds.
AUTO_RESERVE_MAX_PER_SWEEP = 1
# Ceiling across the whole run. "Reserve the seat for me" is a one-shot intent;
# once a booking succeeds the bot keeps alerting but stops spending. Raise it
# (or restart the bot) if you want another attempt.
AUTO_RESERVE_MAX_TOTAL = 1
AUTO_RESERVED_COUNT = 0
# Failed attempts don't consume the success budget, so cap them separately —
# otherwise a site outage makes the bot retry on every show, forever.
AUTO_RESERVE_MAX_FAILURES = 3
AUTO_RESERVE_FAILURES = 0

# Only one Playwright checkout at a time. The radar and the standing order run
# on separate timers; two browsers driving the same account trip each other's
# clicks and produce "Selecting Location" timeouts.
_checkout_lock = asyncio.Lock()

# --- Targeted standing orders ---------------------------------------------
# Each entry is watched on its own fast timer and booked the instant matching
# seats appear. Independent of the Spider-Man alert budget above.
#
#   loc_id / show_date      cinema and date; show_date None = any published date
#   movie_keyword           lowercase substring of the title
#   hall_preference         hall names in priority order; first with a fitting
#                           block wins (e.g. VIP before Royal)
#   time_after / show_time  earliest acceptable time, or an exact one
#   exclude_rows            row letters to refuse (e.g. front rows)
#   allowed_weekdays        Mon=0 … Sun=6; None = any day
#   seat_count / seats      how many to auto-pick, or explicit seat names
#   seat_options            named blocks in priority order; the first block
#                           fully free anywhere wins. Beats `seats`.
WEEKEND = (4, 5)                  # Friday & Saturday

def new_order(**kw):
    base = {
        "name": "order", "enabled": True, "loc_id": None, "show_date": None,
        "movie_keyword": "spider", "hall_type": None, "hall_preference": None,
        "show_time": None, "time_after": None, "exclude_rows": (),
        "allowed_weekdays": None,
        "seats": None, "seat_options": None, "seat_count": 1, "auto_book": True,
        "done": False, "seen_live": False,
        "notified_onsale": False, "notified_seats": False,
    }
    base.update(kw)
    return base

def day_allowed(order, show_date):
    """Whether a date passes the order's weekday filter."""
    allowed = order.get("allowed_weekdays")
    if not allowed:
        return True
    try:
        return datetime.strptime(show_date, "%Y-%m-%d").weekday() in allowed
    except Exception:
        return False

TARGET_ORDERS = [
    # Fulfilled 2026-08-01 — ticket bought manually, watch retired.
    # Set enabled=True to re-arm.
    new_order(
        name="Shimanto · 3 Aug · 4 seats",
        enabled=False,
        loc_id=2, show_date="2026-08-03",
        movie_keyword="spider", time_after="14:00:00", seat_count=4,
        # Prefer the K block; fall back to L. Both are the central four in
        # every Shimanto hall. Nothing else is accepted.
        seat_options=[
            ["K09", "K10", "K11", "K12"],
            ["L09", "L10", "L11", "L12"],
        ],
    ),
    # Fulfilled 2026-07-30 — tickets obtained, order closed. Set enabled=True
    # to re-arm.
    new_order(
        name="Centrepoint · Spider-Man 2D · 2 seats",
        enabled=False,
        loc_id=8, show_date=None,               # any published date
        movie_keyword="brand new day (2d)",     # the 2D listing specifically
        hall_preference=["VIP", "Royal"],       # VIP first, Royal as fallback
        exclude_rows=("A", "B"),
        allowed_weekdays=WEEKEND,               # Fri/Sat showings only
        seat_count=2,
    ),
]
TARGET_POLL_INTERVAL = 120        # seconds; slower than 60s to stay clear of the rate limiter
_target_lock = asyncio.Lock()     # a booking outlasts the poll interval

# --- Orders created from Telegram -----------------------------------------
# The list above is seeded in source and belongs to whoever edits the file.
# Orders placed through /watch are owned by the user instead, so they have to
# outlive a restart — a standing order that evaporates when launchd bounces the
# process is worse than useless, because you'd still be counting on it.
ORDERS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "orders.json")

# Only these keys are written back. Anything else on an order is either derived
# or per-run state that must not be resurrected from an old file.
PERSIST_FIELDS = (
    "id", "name", "enabled", "loc_id", "show_date", "movie_keyword",
    "hall_type", "hall_preference", "show_time", "time_after", "exclude_rows",
    "allowed_weekdays", "seats", "seat_options", "seat_count", "auto_book",
    "alarm", "done", "created",
)

def save_user_orders():
    """Persist every user-created order. Called after any change."""
    rows = []
    for o in TARGET_ORDERS:
        if not o.get("user"):
            continue                      # built-ins live in source, not here
        rows.append({k: (list(v) if isinstance(v, tuple) else v)
                     for k, v in o.items() if k in PERSIST_FIELDS})
    tmp = ORDERS_PATH + ".tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(rows, fh, indent=2)
        os.replace(tmp, ORDERS_PATH)      # atomic: a crash mid-write can't truncate
    except Exception as e:
        logger.error(f"🎯 could not save orders: {e}")

def load_user_orders():
    """Restore saved orders into TARGET_ORDERS at startup."""
    try:
        with open(ORDERS_PATH) as fh:
            rows = json.load(fh)
    except FileNotFoundError:
        return 0
    except Exception as e:
        logger.error(f"🎯 could not read {ORDERS_PATH}: {e}")
        return 0

    loaded = 0
    for row in rows:
        try:
            # Re-flow through new_order so a file written by an older build
            # still gets every field the current code expects.
            o = new_order(**{k: v for k, v in row.items() if k in PERSIST_FIELDS})
            o["user"] = True
            # Notification latches are deliberately not persisted: after a
            # restart you want to be told again that the show is live.
            o["notified_onsale"] = False
            o["notified_seats"] = False
            o["seen_live"] = False
            TARGET_ORDERS.append(o)
            loaded += 1
        except Exception as e:
            logger.error(f"🎯 skipping bad saved order {row.get('name')!r}: {e}")
    return loaded

def add_user_order(order):
    """Register a new user order and write it to disk."""
    order["user"] = True
    order.setdefault("id", f"o{int(time.time() * 1000) % 1_000_000_000}")
    order.setdefault("created", datetime.now().isoformat(timespec="seconds"))
    TARGET_ORDERS.append(order)
    save_user_orders()
    return order

def describe_order(o, short=False):
    """One-line-per-fact summary, shared by Telegram, /orders and the log."""
    when = (format_time(o["show_time"]) if o.get("show_time")
            else f"after {format_time(o['time_after'])}" if o.get("time_after")
            else "any time")
    if o.get("seat_options"):
        what = " or ".join("+".join(g) for g in o["seat_options"])
    elif o.get("seats"):
        what = ", ".join(o["seats"])
    else:
        what = f"{o.get('seat_count', 1)} together"
    bits = [
        f"📍 {LOCATIONS.get(o['loc_id'], o['loc_id'])}",
        f"🎬 {o.get('movie_keyword') or 'any movie'}",
        f"📅 {pretty_date(o['show_date']) if o.get('show_date') else 'any date'}"
        + (" · Fri/Sat only" if o.get("allowed_weekdays") else ""),
        f"🕒 {when}",
        f"💺 {what}"
        + (f" · not rows {'/'.join(o['exclude_rows'])}" if o.get("exclude_rows") else ""),
        ("🤖 books automatically" if o.get("auto_book") else "🔔 alerts only"),
    ]
    return " · ".join(bits) if short else "\n".join(bits)

def normalize_seat(title):
    """'E04' / 'E4' / 'e 4' all collapse to 'E4'.

    Halls are inconsistent about zero padding — the API returned 'J1' at one
    cinema and 'H09' at another — so target seats are matched on this form.
    """
    t = re.sub(r"[^A-Za-z0-9]", "", str(title)).upper()
    m = re.match(r"^([A-Z]+)0*(\d+)$", t)
    return f"{m.group(1)}{int(m.group(2))}" if m else t

# --- Heartbeat ------------------------------------------------------------
# A live process is not the same as a working one: a wedged sweep or an
# expired login leaves the bot running but useless. The watchdog reads these
# timestamps, so it can tell "alive" from "actually doing its job".
HEARTBEAT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "heartbeat.json")
HEARTBEAT = {
    "started": None,       # process start, so a restart is visible
    "last_tick": None,     # event loop / job queue alive
    "last_sweep": None,    # radar completed a full pass
    "last_target": None,   # standing orders were evaluated
    "pid": None,
}

def write_heartbeat(**updates):
    HEARTBEAT.update(updates)
    HEARTBEAT["pid"] = os.getpid()
    try:
        with open(HEARTBEAT_PATH, "w") as fh:
            json.dump(HEARTBEAT, fh)
    except Exception as e:
        logger.warning(f"Could not write heartbeat: {e}")

async def heartbeat_job(context: ContextTypes.DEFAULT_TYPE):
    write_heartbeat(last_tick=datetime.now().isoformat(timespec="seconds"))

async def get_valid_headers(force_refresh=False):
    global CACHED_HEADERS
    if CACHED_HEADERS and not force_refresh:
        return CACHED_HEADERS

    logger.info("Fetching fresh API tokens from hidden browser...")
    async with async_playwright() as p:
        # These flags keep headless Chromium from dying with "GPU process isn't
        # usable" on constrained machines (a strained laptop, a 1 GB VM, a Pi)
        # and are the standard set for headless/containerised runs.
        browser = await p.chromium.launch(headless=True, args=[
            "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-software-rasterizer"])
        # Restore only Cineplex origins from the saved session. login.json also
        # captures a www.google.com origin (reCAPTCHA localStorage); restoring it
        # makes Playwright navigate to google.com to set that storage, and when
        # that navigation is refused the whole context creation fails with
        # ERR_ABORTED. We never need google's storage, so drop it.
        try:
            _ss = json.load(open("login.json"))
            _ss["origins"] = [o for o in _ss.get("origins", [])
                              if "cineplexbd.com" in (o.get("origin") or "")]
            context = await browser.new_context(storage_state=_ss)
        except Exception:
            context = await browser.new_context(storage_state="login.json")
        page = await context.new_page()
        
        captured = {}
        async def handle_request(request):
            if "api/v1/" in request.url and request.method == "POST":
                hdrs = await request.all_headers()
                if "authorization" in hdrs and "device-key" in hdrs:
                    captured.update(hdrs)

        page.on("request", handle_request)
        try:
            # NOT networkidle: this site keeps a background connection open
            # (analytics / long-poll), so it never goes idle and goto would
            # time out at 30s — before the token XHR we actually want fires.
            # Wait only for the document, then poll for the captured token,
            # and reload once if the first load didn't trigger it. This is the
            # difference between the fetch working close to the site and timing
            # out from a distant server.
            await page.goto("https://ticket.cineplexbd.com/home",
                            wait_until="domcontentloaded", timeout=45000)
            for attempt in range(2):
                for _ in range(40):                 # up to ~20s per attempt
                    if "authorization" in captured:
                        break
                    await asyncio.sleep(0.5)
                if "authorization" in captured:
                    break
                if attempt == 0:
                    logger.info("token not seen yet — reloading once…")
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=45000)
                    except Exception:
                        pass
        except Exception as e:
            logger.warning(f"Error fetching headers: {e}")

        await browser.close()
        
        clean_headers = {}
        for key, value in captured.items():
            if not key.startswith(":") and key not in ['content-length', 'accept-encoding']:
                clean_headers[key] = value
                
        CACHED_HEADERS = clean_headers
        
    if "authorization" not in CACHED_HEADERS:
        logger.error("❌ CRITICAL: Could not find 'authorization' token! Your login.json session has expired. Please run playwright codegen again.")
    else:
        logger.info("✅ Successfully acquired fresh API tokens.")
        # NOTE: the operator session is deliberately NOT published to the public
        # site — that would let strangers browse (and potentially book) on the
        # owner's account. The public site gets its own GUEST session instead,
        # via fetch_guest_session() below.

    return CACHED_HEADERS

async def fetch_guest_session():
    """Mint a fresh GUEST session on ticket.cineplexbd.com and publish it for
    the public watch site.

    Guest-login is gated by reCAPTCHA, which only runs on Cineplex's own domain,
    so it can't be called from a server or our own page — but a real browser on
    their site passes it. So the bot (which already drives Playwright) clicks
    'GUEST LOGIN', reads the guest token from the response, and publishes it.
    This keeps the owner's account out of the public site entirely: the site
    reads showtimes and seats as an anonymous guest."""
    got = {}
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=[
                "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-software-rasterizer"])
            page = await (await browser.new_context()).new_page()

            async def on_req(r):
                if r.url.endswith("/guest-login"):
                    h = await r.all_headers()
                    got["device-key"] = h.get("device-key")
                    got["appsource"] = h.get("appsource", "web")

            async def on_resp(resp):
                if resp.url.endswith("/guest-login"):
                    try:
                        got["token"] = (await resp.json()).get("data", {}).get("token")
                    except Exception:
                        pass

            page.on("request", on_req)
            page.on("response", on_resp)
            try:
                await page.goto("https://ticket.cineplexbd.com/home",
                                wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(4)
                await page.get_by_text("GUEST LOGIN", exact=False).first.click(timeout=10000)
                for _ in range(30):
                    if got.get("token"):
                        break
                    await asyncio.sleep(0.5)
            finally:
                await browser.close()
    except Exception as e:
        logger.warning(f"👤 guest session fetch failed: {e}")
        return False

    if not (got.get("token") and got.get("device-key")):
        logger.warning("👤 guest session: no token captured; keeping previous.")
        return False

    headers = {
        "authorization": "Bearer " + got["token"],
        "device-key": got["device-key"],
        "appsource": got.get("appsource", "web"),
        "content-type": "application/json",
    }
    publish_session(headers)
    logger.info("👤 Published a fresh GUEST session for the public site.")
    return True

async def guest_session_job(context: ContextTypes.DEFAULT_TYPE):
    await fetch_guest_session()

# The bot is the only process that should ever drive a browser — two Playwright
# instances on one machine exhaust its process slots. So the bot publishes the
# session it holds to a file, and side-processes (the public watch site) read
# it instead of launching their own browser.
SESSION_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "session_headers.json")

def publish_session(headers):
    if not headers or "authorization" not in headers:
        return
    try:
        tmp = SESSION_CACHE_PATH + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"headers": headers, "at": time.time()}, fh)
        os.replace(tmp, SESSION_CACHE_PATH)
    except Exception as e:
        logger.warning(f"could not publish session: {e}")

def read_published_session():
    """Latest session the bot published, or {} if none/unreadable."""
    try:
        with open(SESSION_CACHE_PATH) as fh:
            return (json.load(fh).get("headers")) or {}
    except Exception:
        return {}

async def safe_api_post(client, url, headers, json_data):
    try:
        resp = await client.post(url, headers=headers, json=json_data, timeout=15.0)
        if resp.status_code == 200:
            text = resp.text.strip()
            if text.startswith("{") or text.startswith("["):
                json_resp = resp.json()
                if isinstance(json_resp, dict) and json_resp.get("status") == "error":
                    msg = str(json_resp.get("message"))
                    # Cineplex answers HTTP 200 with this payload when it's just
                    # busy. It's transient and already handled by the callers,
                    # so keep it at WARNING — otherwise routine load noise looks
                    # identical to a real failure.
                    if "invalid data" in msg.lower():
                        logger.warning(f"⚠️ Cineplex busy, request rejected: {msg}")
                    else:
                        logger.error(f"❌ API returned an error: {msg}")
                return json_resp
        elif resp.status_code in [401, 403]:
            logger.warning("Token expired or rejected! Forcing a token refresh...")
            global CACHED_HEADERS
            CACHED_HEADERS = None
            
    except Exception as e:
        logger.warning(f"API request warning: {e}")
    return None

def alert_locations():
    """Location ids the alerts are scoped to."""
    if not ALERT_LOCATIONS:
        return list(LOCATIONS)
    return [l for l in LOCATIONS if l in ALERT_LOCATIONS]

def api_list(resp):
    """resp['data'] when it's a list, else []. On failures the API puts an
    error string in `data`, which crashes anything that iterates it."""
    d = (resp or {}).get("data")
    return d if isinstance(d, list) else []

def api_dict(resp):
    """resp['data'] when it's an object, else {}. See api_list."""
    d = (resp or {}).get("data")
    return d if isinstance(d, dict) else {}

async def count_program_seats(client, headers, loc_id, program_id,
                              use_cache=True, parallel=False):
    """(free, total) seats for one show, or (None, None) if the API refused.

    The endpoint answers in ~4.7s, so callers that need many counts should go
    through gather_seat_counts() and pass parallel=True — the pacing delay is
    then handled by the semaphore instead of a sleep after every call.
    """
    now = asyncio.get_event_loop().time()
    if use_cache:
        hit = SEAT_COUNT_CACHE.get(program_id)
        if hit and now - hit[2] < SEAT_COUNT_TTL:
            return hit[0], hit[1]

    # Cineplex intermittently rejects this call when busy (HTTP 200 with an
    # "invalid data" body). One retry turns most of those into a real count
    # instead of a "seats ?" button.
    seat_types = None
    for attempt in range(2):
        resp = await safe_api_post(client, f"{API_BASE}/get-seat", headers, {
            "location": loc_id, "programId": program_id
        })
        # On an API error `data` comes back as a string, not an object.
        seat_types = api_dict(resp).get("seatTypes")
        if seat_types:
            break
        if attempt == 0:
            await asyncio.sleep(1.5)
    if not seat_types:
        return None, None

    free = total = 0
    for s_type in seat_types:
        for seat in s_type.get("seatStatus", []):
            total += 1
            if seat.get("seatStatus") == 1:
                free += 1

    SEAT_COUNT_CACHE[program_id] = (free, total, now)
    if not parallel:
        await asyncio.sleep(SEAT_LOOKUP_DELAY)
    return free, total

SEAT_FETCH_CONCURRENCY = 5    # measured: 5-way is ~3x faster and still 100% reliable

# One client for the whole app: a fresh AsyncClient per handler threw away the
# connection pool, paying a TLS handshake on every tap.
_HTTP = None

def http():
    global _HTTP
    if _HTTP is None or _HTTP.is_closed:
        _HTTP = httpx.AsyncClient(
            timeout=30.0,
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=12),
            headers={"Connection": "keep-alive"},
        )
    return _HTTP

# get-shows takes ~3.5s, which is the entire delay between tapping a date and
# seeing showtimes. Prefetching every date as soon as a movie is picked means
# the tap usually hits a warm cache.
SHOWS_CACHE = {}              # (loc_id, movie_id, date) -> (data, monotonic_ts)
SHOWS_TTL = 180

async def get_shows_cached(client, headers, loc_id, movie_id, show_date):
    key = (loc_id, movie_id, show_date)
    now = asyncio.get_event_loop().time()
    hit = SHOWS_CACHE.get(key)
    if hit and now - hit[1] < SHOWS_TTL:
        return hit[0]
    resp = await safe_api_post(client, f"{API_BASE}/get-shows", headers, {
        "location": loc_id, "movieId": movie_id, "showDate": show_date
    })
    data = api_list(resp)
    if data:
        SHOWS_CACHE[key] = (data, now)
    return data

async def prefetch_shows(headers, loc_id, movie_id, dates):
    """Warm the cache in the background; failures are irrelevant."""
    try:
        client = http()
        await asyncio.gather(*(
            get_shows_cached(client, headers, loc_id, movie_id, d) for d in dates
        ), return_exceptions=True)
        logger.info(f"⚡ Prefetched showtimes for {len(dates)} date(s)")
    except Exception as e:
        logger.warning(f"prefetch failed: {e}")

async def gather_seat_counts(client, headers, loc_id, program_ids,
                             concurrency=SEAT_FETCH_CONCURRENCY):
    """{program_id: (free, total)} fetched with bounded concurrency."""
    sem = asyncio.Semaphore(concurrency)
    results = {}

    async def one(pid):
        async with sem:
            try:
                results[pid] = await count_program_seats(
                    client, headers, loc_id, pid, parallel=True)
            except Exception as e:
                logger.warning(f"seat count failed for {pid}: {e}")
                results[pid] = (None, None)

    await asyncio.gather(*(one(p) for p in program_ids))
    return results

async def safe_edit_message(query, text, reply_markup=None, parse_mode="Markdown"):
    try:
        if query.message.photo:
            await query.edit_message_caption(caption=text, reply_markup=reply_markup, parse_mode=parse_mode)
        else:
            await query.edit_message_text(text=text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception as e:
        logger.warning(f"Edit message fallback error: {e}")
        await query.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)

# --- Message chrome ------------------------------------------------------
BRAND = "✦ *STAR CINEPLEX*"
RULE = "━━━━━━━━━━━━━━━━━━━━"
STEPS = ["Cinema", "Movie", "Date", "Showtime", "Seats"]

def panel(step=None, facts=None, prompt=None, note=None):
    """Compose a screen with consistent branding, breadcrumb and hierarchy.

    Every screen shares one shape — brand, rule, breadcrumb, the facts chosen
    so far, then the single action being asked for — so the flow reads as one
    product instead of five differently-worded messages.
    """
    out = [BRAND, RULE]
    if step:
        crumb = " › ".join(
            f"*{name}*" if i + 1 == step else name
            for i, name in enumerate(STEPS)
        )
        out.append(f"_{crumb}_")
        out.append("")
    for line in (facts or []):
        out.append(line)
    if facts:
        out.append("")
    if note:
        out.append(note)
        out.append("")
    if prompt:
        out.append(prompt)
    return "\n".join(out).strip()

SEAT_BUTTON_LIMIT = 15            # quick-pick buttons; the rest via typing

def seat_panel(context, selected, available_list):
    """Caption for the seat screen — shared by the first render and each toggle."""
    price = context.user_data.get("seat_price")
    total = f"  ·  *৳{int(price) * len(selected)}*" if price and selected else ""
    chosen = f"`{', '.join(selected)}`" if selected else "_none yet_"
    return panel(
        step=5,
        facts=[f"🎬 *{context.user_data.get('movie_title','')}*",
               f"📍 {context.user_data.get('loc_name','')}",
               f"🏛️ {context.user_data.get('hall_label') or '—'}",
               f"📅 {pretty_date(context.user_data.get('show_date',''))}"
               f"  ·  🕒 {context.user_data.get('show_time_str','')}"],
        note=(f"💺 Selected: {chosen}  ({len(selected)}/10){total}\n"
              f"🟢 {len(available_list)} seats available"),
        prompt="Tap a seat below, or type names like `F10, F11`",
    )

def seat_keyboard(available_list, selected, show_date):
    """Quick-pick seat grid plus confirm / back."""
    keyboard, row = [], []
    for seat_title in available_list[:SEAT_BUTTON_LIMIT]:
        mark = "✓ " if seat_title in selected else ""
        row.append(InlineKeyboardButton(f"{mark}{seat_title}",
                                        callback_data=f"seat_{seat_title}"))
        if len(row) == 3:
            keyboard.append(row); row = []
    if row:
        keyboard.append(row)

    confirm = (f"✓  Confirm {len(selected)} seat{'s' if len(selected) != 1 else ''}"
               if selected else "Select a seat to continue")
    keyboard.append([InlineKeyboardButton(confirm, callback_data="confirm_seats")])
    keyboard.append([InlineKeyboardButton("‹  Back to showtimes",
                                          callback_data=f"date_{show_date}")])
    return InlineKeyboardMarkup(keyboard)

def pretty_date(date_str):
    """'2026-08-01' -> 'Sat 1 Aug' for display."""
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").strftime("%a %-d %b")
    except Exception:
        return date_str

def format_time(time_str):
    try:
        t = datetime.strptime(time_str, "%H:%M:%S")
        return t.strftime("%I:%M %p")
    except Exception:
        return time_str

# --- Seat map rendering ---------------------------------------------------
# Colours, geometry and wording below are sampled directly from
# ticket.cineplexbd.com's own seat plan so the image matches what the user
# sees on the site. Do not "improve" these values — they are ground truth.
SM_PAGE_BG     = (248, 239, 244)   # light pink page
SM_CARD        = (255, 255, 255)
SM_INK         = (6, 15, 25)       # "Select Seats" heading
SM_NAVY        = (43, 58, 109)     # legend + scroll hint
SM_MUTED       = (149, 157, 182)
SM_RULE        = (233, 233, 240)

SM_FREE_FILL   = (255, 255, 255)   # available: white, green border
SM_FREE_EDGE   = (168, 219, 176)
SM_FREE_INK    = (40, 172, 70)

SM_SEL_FILL    = (192, 232, 198)   # selected: light green, strong green edge
SM_SEL_EDGE    = (40, 172, 70)
SM_SEL_INK     = (18, 110, 47)

SM_TAKEN_FILL  = (219, 221, 229)   # unavailable: grey, no border
SM_TAKEN_INK   = (70, 70, 70)

SM_SCREEN      = (171, 122, 200)
SM_GLOW        = (232, 222, 238)
SM_SCREEN_INK  = (192, 159, 212)

SM_SCALE       = 2                 # site renders 20px seats; 2x keeps them legible
SM_SEAT        = 20 * SM_SCALE
SM_RADIUS      = 4 * SM_SCALE
SM_PITCH_X     = 25 * SM_SCALE     # seat + the site's 2px/3px side margins
SM_PITCH_Y     = 30 * SM_SCALE     # seat + the site's 10px bottom margin

_FONT_CACHE = {}
# Site uses Poppins, which macOS lacks; Avenir Next is the nearest geometric sans.
_FONT_CANDIDATES = [
    "/System/Library/Fonts/Avenir Next.ttc",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]

# Avenir Next .ttc face indices — picking the wrong one silently yields italics.
_AVENIR_FACE = {"bold": 0, "demi": 2, "medium": 5, "regular": 7}

def sm_font(size, weight="bold"):
    key = (size, weight)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    font = None
    for path in _FONT_CANDIDATES:
        try:
            if path.endswith(".ttc"):
                font = ImageFont.truetype(path, size,
                                          index=_AVENIR_FACE.get(weight, 0))
            else:
                font = ImageFont.truetype(path, size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font

def sm_text(draw, xy, text, size=16, fill=SM_INK, anchor="la", weight="bold"):
    draw.text(xy, text, font=sm_font(size, weight), fill=fill, anchor=anchor)

def sm_tracked(draw, center_x, y, text, size, fill, tracking):
    """Letter-spaced text, as the site sets on THEATER SCREEN."""
    f = sm_font(size, "demi")
    widths = [draw.textlength(ch, font=f) for ch in text]
    total = sum(widths) + tracking * (len(text) - 1)
    x = center_x - total / 2
    for ch, w in zip(text, widths):
        draw.text((x, y), ch, font=f, fill=fill, anchor="lm")
        x += w + tracking

def draw_seat_map_image(seat_data, selected_seats=None, movie_title=None,
                        hall=None, show_date=None, show_time=None, price=None):
    """Render the seat map to match ticket.cineplexbd.com's own plan."""
    selected = set(selected_seats or [])
    S = SM_SCALE

    seats = [s for t in (seat_data or {}).get("seatTypes", [])
             for s in t.get("seatStatus", [])]

    if not seats:
        img = Image.new("RGB", (900, 300), SM_PAGE_BG)
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([20, 20, 880, 280], radius=12, fill=SM_CARD)
        sm_text(d, (450, 140), "No seat map available", 26, SM_NAVY, anchor="mm")
        sm_text(d, (450, 178), "This show may not be on sale yet", 16, SM_MUTED,
                anchor="mm", weight="regular")
        buf = io.BytesIO(); img.save(buf, format="PNG"); buf.seek(0)
        return buf

    rows = {}
    for s in seats:
        rows.setdefault(s.get("rowPosition", 0), []).append(s)
    row_keys = sorted(rows)                       # ascending == back row first, as on site
    cols = [s.get("colPosition", 1) for s in seats]
    col_min, col_max = min(cols), max(cols)
    n_cols = col_max - col_min + 1

    free_n = sum(1 for s in seats if s.get("seatStatus") == 1)

    pad = 18 * S
    head_h = (124 if movie_title else 86) * S
    grid_w = n_cols * SM_PITCH_X
    grid_h = len(row_keys) * SM_PITCH_Y
    screen_h = 74 * S

    card_w = max(grid_w + pad * 2, 560 * S)
    width = card_w + pad * 2
    height = pad * 2 + head_h + grid_h + screen_h + 16 * S

    img = Image.new("RGB", (width, height), SM_PAGE_BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([pad, pad, width - pad, height - pad],
                           radius=12 * S, fill=SM_CARD)

    # ---- heading + context -------------------------------------------------
    x0 = pad + 20 * S
    y = pad + 16 * S
    sm_text(draw, (x0, y), "Select Seats", 22 * S, SM_INK)
    y += 30 * S
    if movie_title:
        sm_text(draw, (x0, y), movie_title[:44], 13 * S, SM_NAVY)
        y += 19 * S
        meta = "  ·  ".join(p for p in [hall, show_date, show_time,
                                        f"BDT {int(price)}" if price else None] if p)
        if meta:
            sm_text(draw, (x0, y), meta, 11 * S, SM_MUTED, weight="medium")

    # ---- legend: its own row beneath the header, centred like the site -----
    box = 15 * S
    gap = 8 * S
    spacing = 26 * S
    items = [("Available for online purchase", SM_FREE_FILL, SM_FREE_EDGE),
             ("Check at ticket counter for availability", SM_TAKEN_FILL, SM_TAKEN_FILL)]
    fnt = sm_font(11 * S, "demi")
    widths = [box + gap + draw.textlength(t, font=fnt) for t, _, _ in items]
    lx = (width - (sum(widths) + spacing * (len(items) - 1))) / 2
    ly = pad + head_h - 34 * S
    for (label, fill, edge), w in zip(items, widths):
        draw.rounded_rectangle([lx, ly, lx + box, ly + box],
                               radius=3 * S, fill=fill, outline=edge, width=2)
        sm_text(draw, (lx + box + gap, ly + box / 2), label, 11 * S, SM_NAVY,
                anchor="lm", weight="demi")
        lx += w + spacing

    draw.line([pad + 16 * S, pad + head_h - 6 * S,
               width - pad - 16 * S, pad + head_h - 6 * S], fill=SM_RULE, width=2)

    # ---- seats -------------------------------------------------------------
    grid_x = (width - grid_w) // 2
    grid_y = pad + head_h
    for r_i, r_key in enumerate(row_keys):
        cy = grid_y + r_i * SM_PITCH_Y
        for s in rows[r_key]:
            title = s.get("seatTitle", "")
            cx = grid_x + (s.get("colPosition", 1) - col_min) * SM_PITCH_X
            box = [cx, cy, cx + SM_SEAT, cy + SM_SEAT]

            if title in selected:
                draw.rounded_rectangle(box, radius=SM_RADIUS, fill=SM_SEL_FILL,
                                       outline=SM_SEL_EDGE, width=2 * S)
                ink = SM_SEL_INK
            elif s.get("seatStatus") == 1:
                draw.rounded_rectangle(box, radius=SM_RADIUS, fill=SM_FREE_FILL,
                                       outline=SM_FREE_EDGE, width=1 * S)
                ink = SM_FREE_INK
            else:
                draw.rounded_rectangle(box, radius=SM_RADIUS, fill=SM_TAKEN_FILL)
                ink = SM_TAKEN_INK

            # Site sets weight 500 on seat labels.
            sm_text(draw, (cx + SM_SEAT / 2, cy + SM_SEAT / 2 + 0.5 * S),
                    title, 8 * S, ink, anchor="mm", weight="medium")

    # ---- screen: soft glow fading up into a solid bar ----------------------
    bar_y = grid_y + grid_h + 20 * S
    glow_h = 26 * S
    for i in range(glow_h):
        t = i / glow_h
        col = tuple(round(SM_CARD[c] + (SM_GLOW[c] - SM_CARD[c]) * t) for c in range(3))
        draw.line([pad + 16 * S, bar_y - glow_h + i,
                   width - pad - 16 * S, bar_y - glow_h + i], fill=col)

    bar_h = 12 * S
    draw.rounded_rectangle([pad + 16 * S, bar_y, width - pad - 16 * S, bar_y + bar_h],
                           radius=bar_h // 2, fill=SM_SCREEN)
    sm_tracked(draw, width / 2, bar_y + 34 * S, "THEATER SCREEN",
               13 * S, SM_SCREEN_INK, tracking=4 * S)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    keyboard = []
    row = []
    for loc_id, loc_name in LOCATIONS.items():
        row.append(InlineKeyboardButton(loc_name, callback_data=f"loc_{loc_id}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    # Booking a show that exists is the top half of this bot; waiting for one
    # that doesn't yet is the other half, so it gets a door on the front screen.
    armed = sum(1 for o in TARGET_ORDERS if o.get("enabled") and not o.get("done"))
    keyboard.append([InlineKeyboardButton("🎯  Watch for future tickets",
                                          callback_data="w_new")])
    if TARGET_ORDERS:
        keyboard.append([InlineKeyboardButton(
            f"📋  My standing orders ({armed} watching)",
            callback_data="ord_list")])

    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(
        panel(step=1, prompt="Choose your cinema 👇",
              note="_Tickets not on sale yet? Tap *Watch for future tickets* and\n"
                   "I'll book them the moment they go live._"),
        reply_markup=reply_markup,
        parse_mode="Markdown"
    )
    return ConversationHandler.END

async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Fetching movies... ⏳")
    
    loc_id = int(query.data.split("_")[1])
    context.user_data["loc_id"] = loc_id
    loc_name = LOCATIONS[loc_id]
    context.user_data["loc_name"] = loc_name

    headers = await get_valid_headers()

    if True:
        client = http()
        json_resp = await safe_api_post(client, f"{API_BASE}/get-showdate", headers, {"location": loc_id})
        data = api_list(json_resp)

        movies_map = {}
        for day in data:
            for movie in day.get("availableMovies", []):
                m_id = movie.get("movie_id")
                m_title = movie.get("movie_title")
                movies_map[m_id] = m_title

        context.user_data["movies_map"] = movies_map

        if not movies_map:
            movies_map = {1713: "The Odyssey"}
            context.user_data["movies_map"] = movies_map

        keyboard = []
        for m_id, m_title in movies_map.items():
            keyboard.append([InlineKeyboardButton(m_title, callback_data=f"movie_{m_id}")])
        keyboard.append([InlineKeyboardButton("« Back to Locations", callback_data="back_loc")])

        await safe_edit_message(
            query,
            panel(step=2, facts=[f"📍 {loc_name}"], prompt="Choose a movie 👇"),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

async def handle_movie(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    movie_id = int(query.data.split("_")[1])
    context.user_data["movie_id"] = movie_id
    movie_title = context.user_data["movies_map"].get(movie_id, "Movie")
    context.user_data["movie_title"] = movie_title

    loc_id = context.user_data["loc_id"]
    loc_name = context.user_data["loc_name"]
    
    headers = await get_valid_headers()

    if True:
        client = http()
        json_resp = await safe_api_post(client, f"{API_BASE}/get-showdate", headers, {"location": loc_id})
        data = api_list(json_resp)

        dates_available = []
        for day in data:
            show_date = day.get("showDate")
            for movie in day.get("availableMovies", []):
                if movie.get("movie_id") == movie_id:
                    dates_available.append(show_date)

        if not dates_available:
            dates_available = [datetime.now().strftime("%Y-%m-%d")]

        context.user_data["dates_available"] = dates_available

        keyboard = []
        for d in dates_available:
            keyboard.append([InlineKeyboardButton(f"📅  {pretty_date(d)}", callback_data=f"date_{d}")])
        keyboard.append([InlineKeyboardButton("« Back to Movies", callback_data=f"loc_{loc_id}")])

        await safe_edit_message(
            query,
            panel(step=3,
                  facts=[f"🎬 *{movie_title}*", f"📍 {loc_name}"],
                  prompt="Choose a date 👇"),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

        # Fetch showtimes for every date while the user is still choosing one.
        asyncio.create_task(prefetch_shows(headers, loc_id, movie_id, dates_available))

async def handle_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Loading showtimes... ⏳")

    show_date = query.data.split("_")[1]
    context.user_data["show_date"] = show_date

    loc_id = context.user_data["loc_id"]
    movie_id = context.user_data["movie_id"]
    movie_title = context.user_data["movie_title"]
    loc_name = context.user_data["loc_name"]
    
    headers = await get_valid_headers()

    if True:
        client = http()
        # Usually a cache hit thanks to the prefetch started on the date screen.
        shows_data = await get_shows_cached(client, headers, loc_id, movie_id, show_date)

        # Flatten to a list of shows first so we can price and count them.
        shows = []
        for screen in shows_data:
            hall_type = screen.get("screenTypeName", "Regular")
            screen_title = screen.get("screenTitle", "Hall")
            for st in screen.get("showTimes", []):
                raw_time = st.get("showTime")
                program_id = st.get("programId")
                if not (raw_time and program_id):
                    continue
                # get-shows carries the real unit price; no need to guess.
                prices = [sp.get("unitPrice") for sp in st.get("seatPrices") or [] if sp.get("unitPrice")]
                shows.append({
                    "program_id": program_id,
                    "time": format_time(raw_time),
                    "hall": screen_title,
                    "type": hall_type,
                    "price": min(prices) if prices else None,
                })

        if not shows:
            await safe_edit_message(query, panel(
                step=4, facts=[f"🎬 *{movie_title}*", f"📍 {loc_name}"],
                note="⚠️ No showtimes released for this date yet.",
                prompt="_Try another date._"))
            return

        for s in shows:
            context.user_data.setdefault("program_time_map", {})[s["program_id"]] = s["time"]
            # Kept so the seat-map header can name the hall and price.
            context.user_data.setdefault("program_meta_map", {})[s["program_id"]] = {
                "hall": f"{s['hall']} ({s['type']})", "price": s["price"]
            }

        def build(shows, counting):
            """Keyboard + caption for the current knowledge of seat counts."""
            kb = []
            for s in shows:
                free, total = s.get("free"), s.get("total")
                if "free" not in s:
                    seats_str = "· …"           # not looked up yet
                elif free is None:
                    seats_str = "· seats ?"
                elif free == 0:
                    seats_str = "· SOLD OUT"
                else:
                    ratio = free / max(total, 1)
                    dot = "🟢" if ratio > 0.4 else "🟡" if ratio > 0.12 else "🔴"
                    seats_str = f"{dot} {free} left"
                price_str = f" ৳{int(s['price'])}" if s["price"] else ""
                kb.append([InlineKeyboardButton(
                    f"{s['time']}  ·  {s['hall']} {s['type']}{price_str}  {seats_str}",
                    callback_data=f"prog_{s['program_id']}")])
            kb.append([InlineKeyboardButton("‹  Back to dates",
                                            callback_data=f"movie_{movie_id}")])
            known = sum(s["free"] for s in shows if s.get("free"))
            note = (f"🔎 _Checking availability… ({len(shows)} shows)_" if counting
                    else f"💺 *{known}* seats open across *{len(shows)}* showtimes")
            return panel(step=4,
                         facts=[f"🎬 *{movie_title}*", f"📍 {loc_name}",
                                f"📅 {pretty_date(show_date)}"],
                         note=note, prompt="Choose a showtime 👇"), InlineKeyboardMarkup(kb)

        # Draw the list straight away — the showtimes are already known, and
        # seat counts take ~5s each. Waiting for them made every tap feel slow.
        text, markup = build(shows, counting=True)
        await safe_edit_message(query, text, reply_markup=markup)

        counts = await gather_seat_counts(
            client, headers, loc_id, [s["program_id"] for s in shows])
        for s in shows:
            s["free"], s["total"] = counts.get(s["program_id"], (None, None))

        text, markup = build(shows, counting=False)
        await safe_edit_message(query, text, reply_markup=markup)

async def handle_program(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Loading all available seats... ⏳")

    program_id = int(query.data.split("_")[1])
    context.user_data["program_id"] = program_id
    context.user_data["selected_seats"] = []
    context.user_data["show_time_str"] = context.user_data.get("program_time_map", {}).get(program_id, "")

    loc_id = context.user_data["loc_id"]
    movie_title = context.user_data["movie_title"]
    loc_name = context.user_data["loc_name"]
    show_date = context.user_data["show_date"]
    
    headers = await get_valid_headers()

    if True:
        client = http()
        json_resp = await safe_api_post(client, f"{API_BASE}/get-seat", headers, {
            "location": loc_id,
            "programId": program_id
        })

        seat_json = api_dict(json_resp)
        context.user_data["seat_json"] = seat_json
        seat_types = seat_json.get("seatTypes", [])

        available_seats_map = {}
        available_seats_list = []
        for s_type in seat_types:
            for seat in s_type.get("seatStatus", []):
                if seat.get("seatStatus") == 1:
                    title = seat.get("seatTitle")
                    available_seats_list.append(title)
                    available_seats_map[title] = seat

        context.user_data["available_seats_list"] = available_seats_list
        context.user_data["available_seats_map"] = available_seats_map

        meta = context.user_data.get("program_meta_map", {}).get(program_id, {})
        context.user_data["hall_label"] = meta.get("hall")
        context.user_data["seat_price"] = meta.get("price")

        image_bytes = draw_seat_map_image(
            seat_json, [],
            movie_title=movie_title, hall=meta.get("hall"),
            show_date=pretty_date(show_date),
            show_time=context.user_data["show_time_str"], price=meta.get("price"),
        )

        msg = seat_panel(context, [], available_seats_list)

        keyboard = seat_keyboard(available_seats_list, [], show_date)

        await query.message.reply_photo(
            photo=image_bytes,
            caption=msg,
            reply_markup=keyboard,
            parse_mode="Markdown"
        )
        return SELECT_SEATS

async def seat_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data

    if data == "confirm_seats":
        selected = context.user_data.get("selected_seats", [])
        if not selected:
            await query.answer("⚠️ Please select at least one seat first!", show_alert=True)
            return SELECT_SEATS
        
        await query.answer()
        status_msg = await query.message.reply_text(
            panel(facts=[f"💺 *{', '.join(selected)}*"],
                  note="🔒 Securing your seats…",
                  prompt="_This takes about 15 seconds. Please don't tap anything._"),
            parse_mode="Markdown"
        )
        context.user_data["status_msg"] = status_msg
        return await open_browser_window(update, context)

    if data.startswith("seat_"):
        seat_title = data.split("_")[1]
        selected = context.user_data.get("selected_seats", [])
        
        if seat_title in selected:
            selected.remove(seat_title)
            await query.answer(f"Deselected {seat_title}")
        else:
            if len(selected) >= 10:
                await query.answer("⚠️ Maximum 10 tickets allowed per booking!", show_alert=True)
                return SELECT_SEATS
            selected.append(seat_title)
            await query.answer(f"Selected {seat_title}")

        context.user_data["selected_seats"] = selected

        movie_title = context.user_data.get("movie_title", "Movie")
        show_date = context.user_data.get("show_date", "")
        seat_json = context.user_data.get("seat_json", {})
        available_seats_list = context.user_data.get("available_seats_list", [])

        image_bytes = draw_seat_map_image(
            seat_json, selected,
            movie_title=movie_title,
            hall=context.user_data.get("hall_label"),
            show_date=pretty_date(show_date),
            show_time=context.user_data.get("show_time_str"),
            price=context.user_data.get("seat_price"),
        )

        try:
            # Redraw the map so the selection is visible, not just described.
            await query.edit_message_media(
                media=InputMediaPhoto(
                    media=image_bytes,
                    caption=seat_panel(context, selected, available_seats_list),
                    parse_mode="Markdown",
                ),
                reply_markup=seat_keyboard(available_seats_list, selected, show_date),
            )
        except Exception as e:
            logger.warning(f"Seat map redraw failed ({e}); updating caption only.")
            try:
                await query.edit_message_caption(
                    caption=seat_panel(context, selected, available_seats_list),
                    reply_markup=seat_keyboard(available_seats_list, selected, show_date),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        return SELECT_SEATS

async def receive_seat_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip().upper()
    entered_seats = [s.strip() for s in text.replace(",", " ").split() if s.strip()]
    
    if len(entered_seats) > 10:
        await update.message.reply_text("⚠️ Maximum 10 tickets allowed. Please enter up to 10 seat numbers:")
        return SELECT_SEATS

    context.user_data["selected_seats"] = entered_seats
    status_msg = await update.message.reply_text(
        panel(facts=[f"💺 *{', '.join(entered_seats)}*"],
              note="🔒 Securing your seats…",
              prompt="_This takes about 15 seconds. Please don't tap anything._"),
        parse_mode="Markdown"
    )
    context.user_data["status_msg"] = status_msg
    return await open_browser_window(update, context)

def site_date_label(show_date):
    """'2026-07-30' -> '30 Jul', matching the site's date cards."""
    try:
        return datetime.strptime(show_date, "%Y-%m-%d").strftime("%d %b").lstrip("0")
    except Exception:
        return show_date

def site_time_label(time_str):
    """'07:00 PM' -> '7:00 PM'. The site drops the leading zero."""
    return re.sub(r"^0", "", (time_str or "").strip())

async def run_checkout(loc_id, loc_name, movie_title, show_date, show_time_str,
                       selected_seat_titles, seat_json, on_status=None,
                       alternative_blocks=None, allow_any_block=True,
                       booked_seats=None, mode="owner", cust_name=None,
                       cust_phone=None, login_email=None, login_password=None):
    """Drive the site to an SSLCommerz payment link.

    Returns the gateway URL on success, or None if any step failed.

    On a hot release the requested seats can be taken during the ~40s it takes
    to drive the site. Rather than abandoning a browser already sitting on the
    seat map, `alternative_blocks` and `allow_any_block` let it grab the next
    best seats in the same session. Pass a list as `booked_seats` to find out
    which ones it actually got.
    """
    if not selected_seat_titles:
        logger.error("run_checkout called with no seats — refusing to drive the flow.")
        return None

    # Serialise browser sessions — see _checkout_lock.
    if _checkout_lock.locked():
        logger.info("⏳ Another checkout is in flight; waiting for it to finish.")
    async with _checkout_lock:
        return await _run_checkout_locked(
            loc_id, loc_name, movie_title, show_date, show_time_str,
            selected_seat_titles, seat_json, on_status,
            alternative_blocks or [], allow_any_block,
            booked_seats if booked_seats is not None else [],
            mode, cust_name, cust_phone, login_email, login_password
        )

async def _run_checkout_locked(loc_id, loc_name, movie_title, show_date, show_time_str,
                               selected_seat_titles, seat_json, on_status=None,
                               alternative_blocks=(), allow_any_block=True,
                               booked_seats=None, mode="owner", cust_name=None,
                               cust_phone=None, login_email=None, login_password=None):
    booked_seats = booked_seats if booked_seats is not None else []
    site_loc = SITE_LOCATION_NAMES.get(loc_id, loc_name.split(",")[0].strip())
    date_label = site_date_label(show_date)
    time_label = site_time_label(show_time_str)
    seat_type_titles = [t.get("seatTypeTitle") for t in (seat_json or {}).get("seatTypes", []) if t.get("seatTypeTitle")]

    async def update_status(text):
        if on_status:
            try:
                await on_status(text)
            except Exception:
                pass

    TOTAL_STEPS = 7
    step_no = 0

    async def run_step(step_name, func):
        """Runs a step. `func` must raise if it did not achieve its goal —
        every step asserts a post-condition rather than trusting the click.
        """
        nonlocal step_no
        step_no += 1
        filled = "▰" * step_no + "▱" * (TOTAL_STEPS - step_no)
        await update_status(
            f"{BRAND}\n{RULE}\n`{filled}`  {step_no}/{TOTAL_STEPS}\n\n⏳ {step_name}…"
        )
        try:
            await func()
            logger.info(f"✅ Step completed: {step_name}")
            return True
        except Exception as e:
            msg = str(e).split("\n")[0][:200]
            logger.error(f"❌ Step failed: {step_name} | {msg}")
            await update_status(
                f"{BRAND}\n{RULE}\n\n❌ *Could not complete booking*\n"
                f"Stopped at: _{step_name}_\n\n`{msg}`\n\n"
                f"Your card was not charged. Send /start to try again."
            )
            return False

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-software-rasterizer"])
        # owner   -> restore the saved account session (login.json)
        # guest   -> clean context, click GUEST LOGIN, fill name/phone at purchase
        # user    -> clean context, log in with the user's own Cineplex account
        if mode == "owner":
            browser_context = await browser.new_context(
                storage_state="login.json", viewport={"width": 1440, "height": 2200})
        else:
            browser_context = await browser.new_context(
                viewport={"width": 1440, "height": 2200})
        page = await browser_context.new_page()
        page.set_default_timeout(20000)

        async def auto_dismiss_errors():
            """Cineplex throws transient 'Request Failed' dialogs; clear them."""
            while True:
                try:
                    if not browser.is_connected() or page.is_closed():
                        break
                    error_ok = page.get_by_role("button", name="OK", exact=True)
                    if await error_ok.count() > 0 and await error_ok.first.is_visible():
                        logger.warning("⚠️ Dismissing a Cineplex error dialog (clicked OK).")
                        await error_ok.first.click(timeout=1000)
                except Exception:
                    pass
                await asyncio.sleep(1.5)

        dismisser = asyncio.create_task(auto_dismiss_errors())

        try:
            await update_status(f"{BRAND}\n{RULE}\n\n🌐 Connecting to Star Cineplex…")
            await page.goto("https://ticket.cineplexbd.com/home", wait_until="domcontentloaded")

            # Guest login: the site shows LOGIN / GUEST LOGIN before it will
            # let you browse. Click GUEST LOGIN so the booking runs on a
            # throwaway guest account, never the owner's.
            async def do_guest_login():
                try:
                    btn = page.get_by_text("GUEST LOGIN", exact=False).first
                    await btn.click(timeout=15000)
                    # Let the guest session establish and the app fetch its
                    # location list before anything touches the dropdown —
                    # clicking too early is what left it "never loaded".
                    await page.wait_for_timeout(3500)
                except Exception as e:
                    logger.warning(f"guest login click failed: {e}")

            async def do_user_login(email, password):
                """Log in with the user's own Cineplex account. reCAPTCHA on the
                login form is the same invisible one guest login passes."""
                await page.get_by_role("button", name=re.compile("^LOGIN$", re.I)).first.click(timeout=15000)
                await page.locator("input[name=email]").fill(email, timeout=15000)
                await page.locator("input[name=password]").fill(password)
                await page.get_by_role("button", name=re.compile("^LOGIN$", re.I)).last.click()
                # Logged-in state: the location bar appears and no login form remains.
                await page.locator(".theater_location").wait_for(state="visible", timeout=30000)
                await page.wait_for_timeout(2500)

            if mode == "guest":
                await do_guest_login()
            elif mode == "user":
                await do_user_login(login_email, login_password)

            # Pre-select the cinema in localStorage so the app loads with it
            # already chosen — skipping Cineplex's flaky location dropdown. Runs
            # for both flows: it's what lets any cinema (not just the saved
            # one) go through reliably.
            try:
                lheaders = await get_valid_headers() or read_published_session()
                lr = await safe_api_post(http(), f"{API_BASE}/get-location", lheaders, {})
                locobj = next((x for x in api_list(lr) if x.get("id") == loc_id), None)
                if locobj:
                    ticket = json.dumps({"locationDetail": locobj,
                                         "locationId": loc_id, "showDate": show_date})
                    await page.evaluate("t => localStorage.setItem('ticketData', t)", ticket)
                    await page.goto("https://ticket.cineplexbd.com/home",
                                    wait_until="domcontentloaded")
                    await page.wait_for_timeout(2500)
                    logger.info(f"pre-selected {locobj.get('locationTitle')}")
            except Exception as e:
                logger.warning(f"location preseed failed: {e}")

            await page.locator(".theater_location").wait_for(state="visible", timeout=30000)

            # --- 1. Location -------------------------------------------------
            async def step_location():
                header = page.locator(".theater_location > a")
                current = (await header.inner_text()).strip()
                if site_loc.lower() in current.lower():
                    return
                # The dropdown opens showing "Please wait while generating
                # Location List" and fetches the real list asynchronously —
                # 12s when idle, sometimes never under release-day load. A
                # stuck list is only recoverable by reloading the page.
                option = page.locator(".location_list li a").filter(
                    has_text=re.compile(re.escape(site_loc), re.IGNORECASE)
                ).first
                for attempt in range(3):
                    try:
                        await page.locator(".theater_location h3 i").click()
                        await option.wait_for(state="visible", timeout=30000)
                        await option.click()
                        break
                    except Exception:
                        if attempt == 2:
                            raise RuntimeError(
                                "Location list never loaded — the Cineplex site "
                                "is not responding (it is under heavy load)."
                            )
                        logger.warning(
                            f"Location list stuck (try {attempt + 1}/3); reloading page."
                        )
                        await page.goto("https://ticket.cineplexbd.com/home",
                                        wait_until="domcontentloaded")
                        await page.locator(".theater_location").wait_for(
                            state="visible", timeout=30000)
                # Post-condition: the header now names the chosen cinema.
                # Switching location is a router navigation: ~16s when idle,
                # far slower when the site is under load.
                await expect(header).to_contain_text(
                    re.compile(re.escape(site_loc), re.IGNORECASE), timeout=120000
                )

            if not await run_step("Selecting Location", step_location):
                await browser.close(); return None

            # --- 2. Date -----------------------------------------------------
            async def step_date():
                card = page.locator(".movie_show_date li").filter(has_text=date_label).first
                await card.click()
                # Post-condition: the movie list is populated for this date.
                await expect(page.locator(".movie_list_show h3")).to_contain_text(
                    re.compile(r"Select Movie \((?!0\))\d+\)"), timeout=25000
                )

            if not await run_step("Selecting Date", step_date):
                await browser.close(); return None

            # --- 3. Movie ----------------------------------------------------
            async def step_movie():
                # Exact title match — 'Spider-Man: Brand New Day' and its '(2D)'
                # variant are separate listings that a substring would conflate.
                exact = page.locator(".movie_list_show li").filter(
                    has=page.locator("p", has_text=re.compile(rf"^\s*{re.escape(movie_title)}\s*$"))
                ).first
                if await exact.count() == 0:
                    exact = page.locator(".movie_list_show li").filter(has_text=movie_title).first
                await exact.click()
                # The section heading renders before its showtimes finish
                # loading, so wait for an actual clickable slot.
                await expect(page.locator(".movie_show_time li a").first).to_be_visible(timeout=30000)

            if not await run_step("Selecting Movie", step_movie):
                await browser.close(); return None

            # --- 4. Showtime -------------------------------------------------
            async def step_showtime():
                slot = page.locator(".movie_show_time li a").filter(
                    has_text=re.compile(rf"^\s*{re.escape(time_label)}\s*$", re.IGNORECASE)
                ).first
                await slot.click()
                await expect(page.locator(".seat_type label").first).to_be_visible(timeout=30000)

            if time_label:
                if not await run_step("Selecting Showtime", step_showtime):
                    await browser.close(); return None

            # --- 5. Seat type ------------------------------------------------
            async def step_seat_type():
                labels = page.locator(".seat_type label")
                await expect(labels.first).to_be_visible(timeout=20000)
                target = labels.first
                if await labels.count() > 1 and seat_type_titles:
                    for title in seat_type_titles:
                        m = labels.filter(has_text=re.compile(re.escape(title), re.IGNORECASE))
                        if await m.count() > 0:
                            target = m.first
                            break
                    else:
                        logger.warning(
                            f"Seat type {seat_type_titles} not on page; using the first option."
                        )
                await target.click()
                await expect(
                    page.locator(".ticket_qty_view > div:nth-child(3) > img")
                ).to_be_visible(timeout=30000)

            if not await run_step("Selecting Seat Type", step_seat_type):
                await browser.close(); return None

            # --- 6. Quantity ---------------------------------------------------
            async def step_quantity():
                want = len(selected_seat_titles)
                plus = page.locator(".ticket_qty_view > div:nth-child(3) > img")
                counter = page.locator(".ticket_qty_view h4")
                await expect(plus).to_be_visible(timeout=20000)
                for _ in range(want):
                    await plus.click()
                    await page.wait_for_timeout(350)
                # Post-condition: the counter actually reads the number we wanted.
                await expect(counter).to_contain_text(
                    re.compile(rf"\b{want}\b"), timeout=15000
                )

            if not await run_step("Adding Ticket Quantity", step_quantity):
                await browser.close(); return None

            # --- 7. Seats ------------------------------------------------------
            async def step_seats():
                plan = page.locator(".responsive-seat-plan")
                await expect(plan).to_be_visible(timeout=25000)
                # The grid renders behind a spinner; wait for real seats.
                await expect(page.locator(".seat-plan a").first).to_be_visible(timeout=30000)
                # The grid re-renders once more just after it first appears;
                # clicking into that window loses the selection silently.
                await page.wait_for_timeout(1500)

                # The summary panel is the source of truth. The seat grid itself
                # contains these labels, so checking the page body proves nothing.
                summary = page.locator(".ticket_booking_right")
                await expect(summary).to_be_visible(timeout=10000)

                async def seats_in_order():
                    """Seats the site has actually accepted, from the summary.

                    Read via inner_text and parsed exactly: expect().to_contain_text
                    compares against textContent, where the panel collapses to
                    '...Selected SeatJ1Total Amount...' with no separators — so
                    substring and \\b checks there are unreliable.
                    """
                    txt = await summary.inner_text()
                    m = re.search(r"Selected Seat\s*\n\s*([^\n]+)", txt)
                    if not m or m.group(1).strip() in ("--", ""):
                        return []
                    return [s.strip() for s in m.group(1).split(",") if s.strip()]

                async def wait_for_seat(seat_title, timeout=8.0):
                    deadline = asyncio.get_event_loop().time() + timeout
                    while asyncio.get_event_loop().time() < deadline:
                        if seat_title in await seats_in_order():
                            return True
                        await asyncio.sleep(0.4)
                    return False

                async def live_free_seats():
                    """Seats currently selectable, read from the page itself."""
                    out = []
                    for el in await page.locator(".seat-plan a.default").all():
                        t = (await el.inner_text()).strip()
                        if t:
                            out.append(t)
                    return out

                def blocks_from(free):
                    """Adjacent runs of the required size, most central first.

                    Derived from the live DOM rather than the API snapshot,
                    which by now is seconds stale.
                    """
                    want = len(selected_seat_titles)
                    rows = {}
                    for t in free:
                        m = re.match(r"^([A-Za-z]+)(\d+)$", t)
                        if m:
                            rows.setdefault(m.group(1), []).append((int(m.group(2)), t))
                    letters = sorted(rows)
                    if not letters:
                        return []
                    mid = (len(letters) - 1) / 2
                    out = []
                    for li, L in enumerate(letters):
                        nums = sorted(rows[L])
                        cols = [n for n, _ in nums]
                        mid_col = (min(cols) + max(cols)) / 2
                        for i in range(len(nums) - want + 1):
                            run = nums[i:i + want]
                            if run[-1][0] - run[0][0] != want - 1:
                                continue
                            score = (2 * abs(li - mid)
                                     + abs(sum(c for c, _ in run) / want - mid_col))
                            out.append((score, [t for _, t in run]))
                    return [b for _, b in sorted(out, key=lambda x: x[0])]

                async def take(block):
                    """Try to place one block. False if any seat is gone."""
                    for seat_title in block:
                        seat = page.locator(".seat-plan a").filter(
                            has_text=re.compile(rf"^{re.escape(seat_title)}$")).first
                        if await seat.count() == 0:
                            logger.warning(f"{seat_title} is not on this map")
                            return False
                        cls = (await seat.get_attribute("class")) or ""
                        if "disabled" in cls:
                            logger.warning(f"{seat_title} was taken moments ago")
                            return False
                        if "selected" in cls:
                            continue
                        # Confirm each seat reaches the order before the next —
                        # a click during a grid re-render is dropped silently.
                        placed = False
                        for attempt in range(3):
                            await seat.click()
                            if await wait_for_seat(seat_title):
                                placed = True
                                break
                            await page.wait_for_timeout(900)
                        if not placed:
                            return False
                    return True

                async def clear_selection():
                    for el in await page.locator(".seat-plan a.selected").all():
                        try:
                            await el.click()
                            await page.wait_for_timeout(250)
                        except Exception:
                            pass

                # Candidates in priority order: what was asked for, then the
                # order's own alternates, then whatever is centrally available.
                candidates = [list(selected_seat_titles)]
                for alt in (alternative_blocks or []):
                    if list(alt) != list(selected_seat_titles):
                        candidates.append(list(alt))

                got = None
                for block in candidates:
                    if await take(block):
                        got = block
                        break
                    logger.warning(f"Could not take {block}; clearing and trying next.")
                    await clear_selection()

                if got is None and allow_any_block:
                    # Still on the seat page with quantity set — re-picking here
                    # costs seconds, whereas restarting the whole flow costs the
                    # ~40s that lost the seats in the first place.
                    free_now = await live_free_seats()
                    logger.info(f"↻ Falling back to best available "
                                f"({len(free_now)} seats free right now)")
                    for block in blocks_from(free_now)[:6]:
                        if block in candidates:
                            continue
                        if await take(block):
                            got = block
                            logger.warning(f"⚠️ Requested seats gone — took {block} instead")
                            break
                        await clear_selection()

                if got is None:
                    raise RuntimeError(
                        f"Could not secure {len(selected_seat_titles)} seats — "
                        f"requested block taken and no adjacent alternative free")

                booked_seats.clear()
                booked_seats.extend(got)
                logger.info(f"🎟️ Seats confirmed in order: {await seats_in_order()}")

            if not await run_step("Selecting Map Seats", step_seats):
                await browser.close(); return None

            # Set CINEPLEX_DRY_RUN=1 to exercise the whole flow without buying.
            if os.environ.get("CINEPLEX_DRY_RUN") == "1":
                logger.info("🧪 DRY RUN — stopping before purchase. Summary panel:")
                try:
                    panel = await page.locator(".ticket_booking_right").inner_text()
                except Exception as e:
                    panel = f"(summary panel not found: {e})"
                logger.info(panel.replace("\n", " | "))
                await browser.close()
                return None

            # --- 8. Terms + purchase --------------------------------------------
            await update_status(f"{BRAND}\n{RULE}\n\n🔐 Preparing secure payment…")

            # Guest checkout asks for the buyer's name + phone before payment
            # (a logged-in account has these on file, so it skips this).
            if mode == "guest":
                try:
                    await page.fill("input[name=customer_name]", cust_name or "Guest")
                    await page.fill("input[name=msisdn]", cust_phone or "")
                    await page.fill("input[name=msisdn_confirm]", cust_phone or "")
                    logger.info("guest: filled name/phone on purchase form")
                except Exception as e:
                    logger.warning(f"guest purchase form fill failed: {e}")

            try:
                chk = page.locator("input[type=checkbox]").first
                if not await chk.is_checked():
                    await chk.check(force=True)
            except Exception as e:
                logger.warning(f"Could not tick T&C normally ({e}); falling back to JS.")
                await page.evaluate("""() => {
                    const c = document.querySelector('input[type="checkbox"]');
                    if (c && !c.checked) {
                        c.click();
                        c.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }""")

            gateway_url = None
            try:
                purchase_btn = page.get_by_role(
                    "button", name=re.compile("Purchase Ticket", re.IGNORECASE)
                ).first
                await expect(purchase_btn).to_be_enabled(timeout=15000)
                await purchase_btn.click()
                await update_status(f"{BRAND}\n{RULE}\n\n⏳ Confirming with the box office…")

                for _ in range(30):
                    await asyncio.sleep(2)
                    if not browser.is_connected() or page.is_closed():
                        break
                    if "sslcommerz" in page.url.lower():
                        gateway_url = page.url
                        break

                if gateway_url:
                    logger.info(f"✅ Gateway link acquired: {gateway_url}")
                    await update_status(
                        f"{BRAND}\n{RULE}\n\n🎉 *SEATS RESERVED*\n\n"
                        f"👉 **[CLICK HERE TO PAY SECURELY]({gateway_url})**\n\n"
                        f"_Complete the payment on your phone to issue the tickets._"
                    )
                else:
                    body = ""
                    try:
                        body = (await page.locator("body").inner_text())[:600].replace("\n", " ")
                    except Exception:
                        pass
                    # Detailed diagnostics: what does the guest see after clicking
                    # Purchase Ticket? (buttons, inputs, any toast/error).
                    try:
                        btns = await page.eval_on_selector_all(
                            "button, a.btn, .btn", "els=>els.map(e=>(e.innerText||'').trim()).filter(Boolean).slice(0,20)")
                        inputs = await page.eval_on_selector_all(
                            "input, select", "els=>els.map(e=>e.name||e.type||e.placeholder||'?').slice(0,20)")
                        toast = await page.eval_on_selector_all(
                            ".toast, .alert, .swal2-title, .swal2-html-container, [class*=error], [class*=modal]",
                            "els=>els.map(e=>(e.innerText||'').trim()).filter(Boolean).slice(0,8)")
                        logger.error(f"GUEST purchase stuck. URL={page.url}")
                        logger.error(f"  buttons={btns}")
                        logger.error(f"  inputs={inputs}")
                        logger.error(f"  toast/modal={toast}")
                        logger.error(f"  bodytext={body}")
                    except Exception as ee:
                        logger.error(f"diag failed: {ee}")
                    logger.error(f"Timeout waiting for SSLCommerz. URL={page.url} | page={body}")
                    await update_status(
                        f"{BRAND}\n{RULE}\n\n⌛ *Payment page didn't load in time*\n\n"
                        "Your seats were not booked and nothing was charged. "
                        "The site is likely busy — send /start to try again."
                    )

            except Exception as e:
                logger.error(f"Failed to reach gateway: {e}")
                await update_status(
                    f"{BRAND}\n{RULE}\n\n❌ *Payment page failed to load*\n\n"
                    "Nothing was charged. Send /start to try again.")

            await browser.close()
            return gateway_url

        except Exception as e:
            logger.error(f"Critical browser crash: {e}")
            await update_status(
                f"{BRAND}\n{RULE}\n\n❌ *Something went wrong*\n\n"
                "Nothing was charged. Send /start to try again.")
            try:
                await browser.close()
            except Exception:
                pass
        finally:
            dismisser.cancel()

    return None

async def open_browser_window(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Telegram wrapper around run_checkout — reports progress into the chat."""
    status_msg = context.user_data.get("status_msg")

    async def on_status(text):
        if status_msg:
            await status_msg.edit_text(text, parse_mode="Markdown", disable_web_page_preview=True)

    gateway_url = await run_checkout(
        loc_id=context.user_data["loc_id"],
        loc_name=context.user_data["loc_name"],
        movie_title=context.user_data["movie_title"],
        show_date=context.user_data["show_date"],
        show_time_str=context.user_data.get("show_time_str", ""),
        selected_seat_titles=context.user_data["selected_seats"],
        seat_json=context.user_data.get("seat_json", {}),
        on_status=on_status,
        # Hand-picked in Telegram — never substitute silently.
        allow_any_block=False,
    )

    if gateway_url:
        logger.info("✅ Interactive booking reached the payment gateway.")
    return ConversationHandler.END

def score_best_block(seat_json, count, exclude_rows=()):
    """Best consecutive block of `count` free seats: (score, titles).

    Score is distance from the centre of the auditorium — lower is better — so
    blocks from different showtimes can be compared directly. Row distance is
    weighted double the column offset, since "middle rows" is the stronger
    preference. Returns (None, []) when no single row can seat the group.
    """
    # Every row in the hall, not just rows with free seats, so the auditorium
    # midpoint is not skewed by which rows happen to be sold out.
    banned = {str(r).upper() for r in (exclude_rows or ())}
    all_rows, free_rows = set(), {}
    for s_type in (seat_json or {}).get("seatTypes", []):
        for seat in s_type.get("seatStatus", []):
            all_rows.add(seat.get("rowPosition", 0))
            # Excluded rows still count toward the auditorium midpoint — they
            # exist, we just refuse to sit there.
            if str(seat.get("seatTitle", ""))[:1].upper() in banned:
                continue
            if seat.get("seatStatus") == 1:
                free_rows.setdefault(seat.get("rowPosition", 0), []).append(seat)
    if not free_rows or not all_rows:
        return None, []

    mid_row = (min(all_rows) + max(all_rows)) / 2
    best = (None, [])
    for row_pos, seats in free_rows.items():
        seats.sort(key=lambda s: s.get("colPosition", 0))
        cols = [s.get("colPosition", 0) for s in seats]
        mid_col = (min(cols) + max(cols)) / 2
        # Slide a window looking for `count` seats with consecutive columns.
        for i in range(len(seats) - count + 1):
            block = seats[i:i + count]
            b_cols = [s.get("colPosition", 0) for s in block]
            if b_cols[-1] - b_cols[0] != count - 1:
                continue
            score = 2 * abs(row_pos - mid_row) + abs(sum(b_cols) / count - mid_col)
            if best[0] is None or score < best[0]:
                best = (score, [s.get("seatTitle") for s in block])

    return best

def pick_best_seats(seat_json, count):
    """Titles of the best consecutive block, or [] if none fits."""
    return score_best_block(seat_json, count)[1]

async def auto_reserve(client, headers, loc_id, movie_title, show_date,
                       show_time_str, program_id, seat_count):
    """Book `seat_count` seats unattended and return the payment link.

    The site only holds seats for about two minutes, so this link has to be
    paid almost immediately or the reservation lapses.
    """
    resp = await safe_api_post(client, f"{API_BASE}/get-seat", headers, {
        "location": loc_id, "programId": program_id
    })
    seat_json = api_dict(resp)
    seats = pick_best_seats(seat_json, seat_count)
    if not seats:
        logger.warning(f"🎟️ No block of {seat_count} adjacent seats free; skipping auto-reserve.")
        return None, []

    logger.info(f"🤖 Auto-reserving {seats} for {movie_title} @ {show_time_str}...")
    url = await run_checkout(
        loc_id=loc_id,
        loc_name=LOCATIONS.get(loc_id, str(loc_id)),
        movie_title=movie_title,
        show_date=show_date,
        show_time_str=show_time_str,
        selected_seat_titles=seats,
        seat_json=seat_json,
    )
    return url, seats

async def cmd_quiet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/quiet — silence a ringing alarm."""
    was = alarm_active()
    await stop_alarm()
    await update.message.reply_text(
        panel(note="🔕 Alarm stopped." if was else "🔕 Nothing was ringing.",
              prompt="_Future alerts will still sound._"),
        parse_mode="Markdown")

async def cmd_testalarm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/testalarm — 15s dry run so the alarm is proven before it matters."""
    await update.message.reply_text(
        panel(note="🔔 Test alarm — 15 seconds.",
              prompt="_Send /quiet to stop it early._"),
        parse_mode="Markdown")
    await raise_alarm("This is a test of the Cineplex ticket alarm.",
                      "🔔 TEST ALARM — this is only a test.", seconds=15)

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        panel(note="❌ Booking cancelled.", prompt="Send /start to begin again."),
        parse_mode="Markdown")
    return ConversationHandler.END

async def back_to_locations(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    keyboard = []
    row = []
    for loc_id, loc_name in LOCATIONS.items():
        row.append(InlineKeyboardButton(loc_name, callback_data=f"loc_{loc_id}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    await safe_edit_message(
        query,
        panel(step=1, prompt="Choose your cinema 👇"),
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

def applescript_string(text):
    """Render text as an AppleScript string expression.

    Quotes and backslashes are escaped — an unescaped `"` in a movie title
    is a syntax error that silently kills the alert. Newlines are joined via
    `linefeed` so the emitted script stays one statement per line.
    """
    escaped = str(text).replace("\\", "\\\\").replace('"', '\\"')
    return " & linefeed & ".join(f'"{part}"' for part in escaped.split("\n"))

# --- Audible alarm --------------------------------------------------------
# A silent iMessage is easy to sleep through. When the thing you have been
# waiting for actually happens, make noise on the Mac and keep the phone
# buzzing until it is acknowledged.
ALARM_ENABLED = True
ALARM_SECONDS = 180               # how long the Mac keeps sounding
ALARM_SOUND = "/System/Library/Sounds/Sosumi.aiff"
ALARM_VOLUME = 70                 # forced output volume (0-100) so mute can't hide it
ALARM_SPEAK_EVERY = 20            # seconds between spoken announcements
ALARM_PHONE_PINGS = 6             # iMessages, so the phone keeps buzzing
ALARM_PHONE_GAP = 15              # seconds between them
_alarm_task = None
_phone_task = None


async def _run(*args, timeout=30):
    try:
        p = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(p.wait(), timeout=timeout)
        return p.returncode == 0
    except Exception:
        return False


async def _alarm_loop(spoken_text, seconds):
    """Ring until `seconds` elapse. Runs as its own task so the bot keeps working."""
    loop = asyncio.get_event_loop()
    end = loop.time() + seconds
    prev_volume = None
    try:
        out = await asyncio.create_subprocess_exec(
            "osascript", "-e", "output volume of (get volume settings)",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        raw, _ = await out.communicate()
        prev_volume = int(raw.decode().strip())
    except Exception:
        pass

    await _run("osascript", "-e", f"set volume output volume {ALARM_VOLUME}")
    await _run("osascript", "-e", "set volume without output muted")

    logger.warning(f"🔔 ALARM: {spoken_text} — sounding for {seconds}s")
    last_spoke = 0.0
    try:
        while loop.time() < end:
            await _run("afplay", ALARM_SOUND, timeout=10)
            if loop.time() - last_spoke >= ALARM_SPEAK_EVERY:
                last_spoke = loop.time()
                await _run("say", "-r", "180", spoken_text, timeout=25)
            await asyncio.sleep(0.4)
    except asyncio.CancelledError:
        logger.info("🔕 Alarm stopped.")
        raise
    finally:
        if prev_volume is not None:
            await _run("osascript", "-e", f"set volume output volume {prev_volume}")
        logger.info("🔕 Alarm finished.")


async def _phone_loop(text, pings, gap):
    for i in range(pings):
        await send_alert(f"{text}\n\n🔔 alert {i + 1}/{pings}")
        if i < pings - 1:
            await asyncio.sleep(gap)


async def raise_alarm(spoken_text, phone_text, seconds=None):
    """Sound the Mac and buzz the phone. Safe to call from any handler."""
    global _alarm_task, _phone_task
    if not ALARM_ENABLED:
        return
    if sys.platform == "darwin" and (_alarm_task is None or _alarm_task.done()):
        _alarm_task = asyncio.create_task(
            _alarm_loop(spoken_text, seconds or ALARM_SECONDS))
    if _phone_task is None or _phone_task.done():
        _phone_task = asyncio.create_task(
            _phone_loop(phone_text, ALARM_PHONE_PINGS, ALARM_PHONE_GAP))


def alarm_active():
    return bool(_alarm_task and not _alarm_task.done()) or \
           bool(_phone_task and not _phone_task.done())


async def stop_alarm():
    for t in (_alarm_task, _phone_task):
        if t and not t.done():
            t.cancel()
    await _run("osascript", "-e", "set volume output volume 40")


async def _send_imessage(message):
    """iMessage via the Messages app. macOS only, by definition."""
    target = getattr(config, "IMESSAGE_TARGET", None)
    if not target or sys.platform != "darwin":
        return False

    apple_script = (
        'tell application "Messages"\n'
        f"    set targetBuddy to {applescript_string(target)}\n"
        "    set targetService to 1st service whose service type = iMessage\n"
        f"    send {applescript_string(message)} to buddy targetBuddy of targetService\n"
        "end tell"
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e", apple_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await proc.communicate()
        if proc.returncode == 0:
            logger.info("💬 iMessage alert delivered.")
            return True
        logger.error(f"❌ iMessage failed: {stderr.decode().strip()}")
    except Exception as e:
        logger.error(f"❌ iMessage exception: {e}")
    return False


async def _send_telegram(message):
    """Push straight to the chat, without going through the Application."""
    chat = getattr(config, "CHAT_ID", None)
    token = getattr(config, "BOT_TOKEN", None)
    if not (chat and token):
        return False
    try:
        r = await http().post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": message[:4000],
                  "disable_web_page_preview": False},
            timeout=20.0)
        if r.status_code == 200:
            logger.info("💬 Telegram alert delivered.")
            return True
        logger.error(f"❌ Telegram alert failed: HTTP {r.status_code}")
    except Exception as e:
        logger.error(f"❌ Telegram alert exception: {e}")
    return False


async def _send_email(message):
    """Last resort. Blocking smtplib, so it runs off the event loop."""
    to = getattr(config, "EMAIL_RECEIVER", None)
    frm = getattr(config, "EMAIL_SENDER", None)
    pw = getattr(config, "EMAIL_APP_PASSWORD", None)
    if not (to and frm and pw):
        return False

    def _blocking():
        import smtplib
        from email.message import EmailMessage
        m = EmailMessage()
        m["Subject"] = message.strip().split("\n")[0][:120] or "Cineplex alert"
        m["From"], m["To"] = frm, to
        m.set_content(message)
        with smtplib.SMTP_SSL(getattr(config, "SMTP_HOST", "smtp.gmail.com"),
                              int(getattr(config, "SMTP_PORT", 465)),
                              timeout=30) as s:
            s.login(frm, pw)
            s.send_message(m)

    try:
        await asyncio.to_thread(_blocking)
        logger.info(f"📧 Email alert delivered to {to}.")
        return True
    except Exception as e:
        logger.error(f"❌ Email alert failed: {e}")
        return False


async def send_alert(message):
    """Get `message` to the user by whatever channel is available.

    Every alert in this bot funnels through here. It used to be iMessage only,
    which was fine on a Mac and silently useless anywhere else — on a Linux
    host the bot would find your seats and tell nobody. So the channels are
    tried in order of how likely they are to wake you up, and the first success
    wins; the fallbacks only fire when the one above actually failed.
    """
    for channel in (_send_imessage, _send_telegram, _send_email):
        try:
            if await channel(message):
                return True
        except Exception as e:
            logger.error(f"❌ alert channel {channel.__name__} blew up: {e}")
    logger.error("❌ No alert channel worked — the user was NOT told.")
    return False

async def count_movie_tickets(client, headers, movie_id, locations):
    """Total seats with seatStatus == 1 across every show of this movie.

    Throttled and capped — the seat endpoint sits behind Cloudflare and a
    popular release can span hundreds of programs.
    """
    total_seats = 0
    shows_scanned = 0

    for loc_id, dates in locations.items():
        for show_date in sorted(d for d in dates if d):
            shows_resp = await safe_api_post(client, f"{API_BASE}/get-shows", headers, {
                "location": loc_id,
                "movieId": movie_id,
                "showDate": show_date
            })
            for screen in api_list(shows_resp):
                for st in screen.get("showTimes", []):
                    program_id = st.get("programId")
                    if not program_id:
                        continue
                    if shows_scanned >= SEAT_SCAN_MAX_SHOWS:
                        return total_seats, shows_scanned, True

                    await asyncio.sleep(SEAT_SCAN_DELAY)
                    seat_resp = await safe_api_post(client, f"{API_BASE}/get-seat", headers, {
                        "location": loc_id,
                        "programId": program_id
                    })
                    seat_data = api_dict(seat_resp)
                    for s_type in seat_data.get("seatTypes") or []:
                        for seat in s_type.get("seatStatus", []):
                            if seat.get("seatStatus") == 1:
                                total_seats += 1
                    shows_scanned += 1

    return total_seats, shows_scanned, False

def build_alert_message(title, locations, total_seats, shows_scanned, capped):
    loc_names = ", ".join(LOCATIONS.get(l, str(l)) for l in sorted(locations))
    all_dates = sorted({d for dates in locations.values() for d in dates if d})

    if not all_dates:
        date_line = "TBA"
    elif len(all_dates) == 1:
        date_line = all_dates[0]
    else:
        date_line = f"{all_dates[0]} → {all_dates[-1]}"

    if shows_scanned == 0:
        seat_line = "🎟️ Seat count unavailable (seat API didn't respond)"
    elif capped:
        seat_line = f"🎟️ {total_seats} seats open in the first {shows_scanned} shows"
    else:
        seat_line = f"🎟️ {total_seats} seats open across {shows_scanned} shows"

    if "spider" in title.lower():
        header = f"🚨🕷️ SPIDERMAN ALERT! 🕷️🚨\n\n{title} IS LIVE!"
    else:
        header = f"🎬 NEW MOVIE ON SALE!\n\n{title}"

    return (
        f"{header}\n\n"
        f"📍 {loc_names}\n"
        f"📅 {date_line}\n"
        f"{seat_line}\n\n"
        f"Book now: {getattr(config, 'BASE_URL', 'https://ticket.cineplexbd.com/home')}"
    )

async def check_spiderman_availability(client, headers, found):
    """Alert as soon as any Spider-Man show has seats on sale.

    Distinct from the new-movie sweep: Spider-Man is already a known title,
    so it never counts as 'new' — what matters is seats becoming buyable.
    """
    global SPIDER_SCAN_CURSOR, AUTO_RESERVED_COUNT, AUTO_RESERVE_FAILURES

    if not SPIDER_WATCH_ENABLED:
        return

    spider_ids = {
        m_id: info for m_id, info in found.items()
        if SPIDER_KEYWORD in info["title"].lower()
    }
    if not spider_ids:
        return

    # Collect every show first so the scan can be rotated across sweeps.
    candidates = []
    for m_id, info in spider_ids.items():
        for loc_id, dates in info["locations"].items():
            if ALERT_LOCATIONS and loc_id not in ALERT_LOCATIONS:
                continue
            for show_date in sorted(d for d in dates if d):
                shows = await safe_api_post(client, f"{API_BASE}/get-shows", headers, {
                    "location": loc_id, "movieId": m_id, "showDate": show_date
                })
                for screen in api_list(shows):
                    for st in screen.get("showTimes", []):
                        if st.get("programId"):
                            candidates.append((info, loc_id, show_date, screen, st))

    if not candidates:
        return

    start = SPIDER_SCAN_CURSOR % len(candidates)
    order = candidates[start:] + candidates[:start]
    logger.info(f"🕷️ Scanning {min(len(order), SPIDER_SCAN_MAX_SHOWS)} of {len(candidates)} Spider-Man shows (from #{start}).")

    # Take the slice this sweep will cover, skipping already-alerted shows.
    todo = [c for c in order if c[4]["programId"] not in SPIDER_ALERTED]
    checked = min(len(todo), SPIDER_SCAN_MAX_SHOWS)
    if len(todo) > SPIDER_SCAN_MAX_SHOWS:
        todo = todo[:SPIDER_SCAN_MAX_SHOWS]
        SPIDER_SCAN_CURSOR = start + checked
        logger.warning(f"🕷️ Spider scan cap reached; next sweep resumes at #{SPIDER_SCAN_CURSOR % len(candidates)}.")

    reserved = 0
    findings = []          # batched availability lines, flushed on a timer
    last_flush = asyncio.get_event_loop().time()

    # Fetched in parallel chunks rather than one-by-one: at ~4.7s per lookup
    # a sequential sweep of 120 shows took ~20 minutes.
    async def counts_for(chunk):
        sem = asyncio.Semaphore(SEAT_FETCH_CONCURRENCY)
        out = {}
        async def one(item):
            _, l_id, _, _, s_t = item
            async with sem:
                try:
                    out[s_t["programId"]] = await count_program_seats(
                        client, headers, l_id, s_t["programId"],
                        use_cache=False, parallel=True)
                except Exception as e:
                    logger.warning(f"seat count failed: {e}")
                    out[s_t["programId"]] = (None, None)
        await asyncio.gather(*(one(i) for i in chunk))
        return out

    chunk_size = SEAT_FETCH_CONCURRENCY * 2
    pending = []
    for i in range(0, len(todo), chunk_size):
        chunk = todo[i:i + chunk_size]
        chunk_counts = await counts_for(chunk)
        pending.extend((item, chunk_counts.get(item[4]["programId"], (None, None)))
                       for item in chunk)
        # Flush between chunks so alerts are never a whole sweep stale.
        if (asyncio.get_event_loop().time() - last_flush) >= SPIDER_FLUSH_AFTER and findings:
            await flush_findings(findings)
            findings.clear()
            last_flush = asyncio.get_event_loop().time()

    for (info, loc_id, show_date, screen, st), (free, total) in pending:
        pid = st["programId"]
        if not free:
            continue

        SPIDER_ALERTED.add(pid)
        prices = [p.get("unitPrice") for p in st.get("seatPrices") or [] if p.get("unitPrice")]
        show_time = format_time(st.get("showTime"))
        where = (
            f"📍 {LOCATIONS.get(loc_id, loc_id)}\n"
            f"🏛️ {screen.get('screenTitle','Hall')} ({screen.get('screenTypeName','')})\n"
            f"📅 {show_date} at {show_time}\n"
            f"🎟️ {free} of {total} seats free"
            + (f" — ৳{int(min(prices))} each" if prices else "")
        )
        logger.info(f"🕷️ Spider-Man seats found: {free} at {LOCATIONS.get(loc_id)} {show_date}")

        gateway_url, booked = (None, [])
        if AUTO_RESERVE_ENABLED and free >= AUTO_RESERVE_SEATS:
            if AUTO_RESERVE_FAILURES >= AUTO_RESERVE_MAX_FAILURES:
                logger.info(
                    f"🛑 Auto-reserve disabled after {AUTO_RESERVE_FAILURES} failed "
                    f"attempts — alerting only. Restart the bot to retry."
                )
            elif AUTO_RESERVED_COUNT >= AUTO_RESERVE_MAX_TOTAL:
                logger.info(
                    f"🛑 Auto-reserve budget spent ({AUTO_RESERVED_COUNT}/"
                    f"{AUTO_RESERVE_MAX_TOTAL}) — alerting only from here."
                )
            elif reserved >= AUTO_RESERVE_MAX_PER_SWEEP:
                logger.info(
                    f"🛑 Already reserved {reserved} this sweep "
                    f"(cap {AUTO_RESERVE_MAX_PER_SWEEP}) — alerting only."
                )
            else:
                try:
                    gateway_url, booked = await auto_reserve(
                        client, headers, loc_id, info["title"], show_date,
                        show_time, pid, AUTO_RESERVE_SEATS
                    )
                    if gateway_url:
                        reserved += 1
                        AUTO_RESERVED_COUNT += 1
                        logger.info(
                            f"💳 Auto-reserve budget used: "
                            f"{AUTO_RESERVED_COUNT}/{AUTO_RESERVE_MAX_TOTAL}"
                        )
                    else:
                        AUTO_RESERVE_FAILURES += 1
                        logger.warning(
                            f"⚠️ Auto-reserve attempt failed "
                            f"({AUTO_RESERVE_FAILURES}/{AUTO_RESERVE_MAX_FAILURES})"
                        )
                except Exception as e:
                    AUTO_RESERVE_FAILURES += 1
                    logger.error(
                        f"❌ Auto-reserve failed ({AUTO_RESERVE_FAILURES}/"
                        f"{AUTO_RESERVE_MAX_FAILURES}): {e}"
                    )

        if gateway_url:
            # A reservation is time-critical, so it always goes out on its own.
            await send_alert(
                f"🚨🕷️ SPIDERMAN — SEATS RESERVED! 🕷️🚨\n\n"
                f"{info['title']}\n\n{where}\n\n"
                f"✅ Held for you: {', '.join(booked)}\n\n"
                f"⚠️ PAY WITHIN ~2 MINUTES OR THE HOLD EXPIRES:\n{gateway_url}"
            )
        else:
            # Availability findings are batched — one showtime per line — and
            # sent as a single digest below. Sending per showtime produced a
            # 16-message burst the first time this ran.
            # Cinema name only when more than one is in scope — otherwise it
            # repeats on every line and crowds out the date.
            venue = (f"{LOCATIONS.get(loc_id, loc_id)} · "
                     if len(alert_locations()) > 1 else "")
            findings.append((
                show_date, st.get("showTime") or "",
                f"• {pretty_date(show_date)} · {venue}"
                f"{screen.get('screenTitle','Hall')} {show_time}"
                f" · {free} seat{'s' if free != 1 else ''}"
                + (f" · ৳{int(min(prices))}" if prices else "")
            ))
            # A full sweep takes ~20 minutes (the seat endpoint answers in
            # ~10s and there are 120+ shows), so holding findings until the
            # end made alerts arrive up to 20 minutes stale. Flush on a timer
            # instead: still batched, but never more than SPIDER_FLUSH_AFTER
            # seconds behind reality.
            if (asyncio.get_event_loop().time() - last_flush) >= SPIDER_FLUSH_AFTER:
                await flush_findings(findings)
                findings.clear()
                last_flush = asyncio.get_event_loop().time()

    await flush_findings(findings)

async def flush_findings(findings):
    """Send one digest for the findings gathered so far."""
    if not findings:
        return
    findings.sort()
    lines = [f for _, _, f in findings]
    where = (LOCATIONS.get(next(iter(alert_locations())), "")
             if len(alert_locations()) == 1 else "")
    head = (f"🚨🕷️ SPIDER-MAN SEATS AVAILABLE 🕷️🚨\n\n"
            f"{len(lines)} show{'s' if len(lines) != 1 else ''}"
            + (f" at {where}" if where else "") + ":")
    await send_alert(
        f"{head}\n\n" + "\n".join(lines[:20])
        + (f"\n…and {len(lines) - 20} more" if len(lines) > 20 else "")
        + f"\n\nBook now: {getattr(config, 'BASE_URL', 'https://ticket.cineplexbd.com/home')}"
    )

async def run_target_order(client, headers, tgt):
    """Evaluate one standing order and book it if its criteria are met."""
    loc_id = tgt["loc_id"]
    want_seats = tgt.get("seats")
    # seat_options is the general form; a bare `seats` list is one group.
    seat_groups = tgt.get("seat_options") or ([want_seats] if want_seats else None)
    seat_count = (len(seat_groups[0]) if seat_groups
                  else tgt.get("seat_count") or 1)
    exclude_rows = tgt.get("exclude_rows") or ()
    label = tgt.get("name", "order")

    sd = await safe_api_post(client, f"{API_BASE}/get-showdate", headers,
                             {"location": loc_id})
    all_days = api_list(sd)
    if tgt.get("show_date"):
        days = [d for d in all_days if d.get("showDate") == tgt["show_date"]]
        if not days:
            logger.info(f"🎯 [{label}] {tgt['show_date']} not published yet; waiting.")
            return
    else:
        days = all_days           # any published date
        if not days:
            logger.info(f"🎯 [{label}] no dates published yet; waiting.")
            return

    days = [d for d in days if day_allowed(tgt, d.get("showDate"))]
    if not days:
        logger.info(f"🎯 [{label}] no published date matches the weekday filter; waiting.")
        return

    # Gather every showtime satisfying movie / time / hall constraints.
    shows, seen = [], []
    for day in days:
        show_date = day.get("showDate")
        movies = [m for m in day.get("availableMovies", [])
                  if not tgt["movie_keyword"]
                  or tgt["movie_keyword"] in (m.get("movie_title") or "").lower()]
        for mv in movies:
            sh = await safe_api_post(client, f"{API_BASE}/get-shows", headers, {
                "location": loc_id, "movieId": mv["movie_id"], "showDate": show_date
            })
            for screen in api_list(sh):
                title = (screen.get("screenTitle") or "")
                type_name = (screen.get("screenTypeName") or "")
                for st in screen.get("showTimes", []):
                    seen.append(f"{pretty_date(show_date)} {title} "
                                f"({type_name}) {format_time(st.get('showTime'))}")
                    if not st.get("programId"):
                        continue
                    if tgt.get("hall_type"):
                        w = tgt["hall_type"].lower()
                        if w not in title.lower() and w not in type_name.lower():
                            continue
                    if tgt.get("show_time") and st.get("showTime") != tgt["show_time"]:
                        continue
                    if tgt.get("time_after") and (st.get("showTime") or "") < tgt["time_after"]:
                        continue
                    shows.append((mv, screen, st, show_date))

    if not shows:
        logger.info(f"🎯 [{label}] no qualifying show yet ({len(seen)} in schedule).")
        if seen and not tgt["seen_live"]:
            tgt["seen_live"] = True
            await send_alert(
                f"🎯 STANDING ORDER — no matching show\n\n{label}\n\n"
                f"Nothing matches your criteria at {LOCATIONS.get(loc_id)} yet.\n\n"
                "Showtimes listed:\n" + "\n".join(f"• {s}" for s in seen[:12])
            )
        return

    if not tgt["notified_onsale"]:
        tgt["notified_onsale"] = True
        await send_alert(
            f"🎬 WATCHING FOR YOUR SEATS\n\n{label}\n"
            f"📍 {LOCATIONS.get(loc_id)}\n\n"
            f"{len(shows)} qualifying show(s):\n"
            + "\n".join(f"• {pretty_date(d)} {s['screenTitle']} {format_time(t['showTime'])}"
                        for _, s, t, d in shows[:8])
            + f"\n\n💺 Need {seat_count} together"
            + (f", not rows {'/'.join(exclude_rows)}" if exclude_rows else "")
            + (". Will book automatically." if tgt.get("auto_book") else ". Will alert you.")
        )
        # The date going live is the moment worth waking up for.
        if tgt.get("alarm", True):
            await raise_alarm(
                f"Tickets are live. {pretty_date(tgt.get('show_date') or '')} "
                f"at {LOCATIONS.get(loc_id)} is now on sale.",
                f"🚨🔔 TICKETS ARE LIVE!\n\n{label}\n"
                f"📍 {LOCATIONS.get(loc_id)}\n"
                f"📅 {tgt.get('show_date') or 'any date'}\n\n"
                f"{len(shows)} qualifying show(s). Booking automatically."
                if tgt.get("auto_book") else f"{len(shows)} qualifying show(s)."
            )

    # Hall preference: exhaust the first-choice hall before considering the
    # next, so "VIP, else Royal" never settles for Royal while VIP has seats.
    prefs = tgt.get("hall_preference") or [None]
    best = None
    for pref in prefs:
        for mv, screen, st, show_date in shows:
            if pref:
                # Match the hall's NAME only. "Hall 2 (Royal)" also reports
                # screenTypeName "VIP", so including the type would make the
                # VIP tier swallow the Royal hall and defeat the preference.
                # Word-bounded so "Hall 1" cannot match "Hall 10".
                if not re.search(rf"\b{re.escape(pref)}\b",
                                 screen.get("screenTitle") or "", re.IGNORECASE):
                    continue
            seat_resp = await safe_api_post(client, f"{API_BASE}/get-seat", headers, {
                "location": loc_id, "programId": st["programId"]
            })
            seat_json = api_dict(seat_resp)
            if not seat_json.get("seatTypes"):
                continue

            if seat_groups:
                free_map = {
                    normalize_seat(s.get("seatTitle")): s.get("seatTitle")
                    for t in seat_json["seatTypes"]
                    for s in t.get("seatStatus", [])
                    if s.get("seatStatus") == 1
                }
                # Group index doubles as the score, so the first-choice block
                # wins even if a later show offers the second-choice one.
                for gi, group in enumerate(seat_groups):
                    norm = [normalize_seat(s) for s in group]
                    if all(n in free_map for n in norm):
                        if best is None or gi < best[0]:
                            best = (gi, [free_map[n] for n in norm], mv, screen,
                                    st, seat_json, show_date)
                        break
                if best is not None and best[0] == 0:
                    break             # first choice found; nothing can beat it
                continue

            score, block = score_best_block(seat_json, seat_count, exclude_rows)
            if block and (best is None or score < best[0]):
                best = (score, block, mv, screen, st, seat_json, show_date)
        if best:
            break                 # this preference tier delivered; stop here

    if best is None:
        logger.info(f"🎯 [{label}] {len(shows)} show(s), no block of "
                    f"{seat_count} seats yet.")
        return

    score, block, mv, screen, st, seat_json, show_date = best
    prices = [p.get("unitPrice") for p in st.get("seatPrices") or [] if p.get("unitPrice")]
    show_time = format_time(st["showTime"])
    where = (f"{mv['movie_title']}\n"
             f"📍 {LOCATIONS.get(loc_id)}\n"
             f"🏛️ {screen.get('screenTitle')} ({screen.get('screenTypeName')})\n"
             f"📅 {pretty_date(show_date)} at {show_time}\n"
             f"💺 {', '.join(block)}"
             + (f"\n💰 ৳{int(min(prices))} × {len(block)} = "
                f"৳{int(min(prices)) * len(block)}" if prices else ""))

    logger.info(f"🎯 [{label}] FOUND {block} in {screen.get('screenTitle')} "
                f"{pretty_date(show_date)} {show_time} (score {score:.1f})")

    if not tgt["notified_seats"]:
        tgt["notified_seats"] = True
        await send_alert(
            f"🚨 {len(block)} SEATS FOUND!\n\n{where}\n\n"
            + ("Booking now — payment link to follow."
               if tgt.get("auto_book") else "Book via Telegram now.")
        )

    if not tgt.get("auto_book"):
        tgt["done"] = True
        return

    # Everything after the first choice, in order, so a taken seat can be
    # replaced in-session instead of losing the show entirely.
    alternates = [g for g in (tgt.get("seat_options") or []) if list(g) != list(block)]
    actually_got = []
    url = await run_checkout(
        loc_id=loc_id,
        loc_name=LOCATIONS.get(loc_id, str(loc_id)),
        movie_title=mv["movie_title"],
        show_date=show_date,
        show_time_str=show_time,
        selected_seat_titles=block,
        seat_json=seat_json,
        alternative_blocks=alternates,
        allow_any_block=True,
        booked_seats=actually_got,
    )
    if actually_got and list(actually_got) != list(block):
        logger.warning(f"🎯 [{label}] got {actually_got} instead of {block}")
        where = where.replace(", ".join(block), ", ".join(actually_got))
        where += f"\n(⚠️ {', '.join(block)} were taken — these were secured instead)"

    if url:
        tgt["done"] = True
        logger.info(f"🎯 [{label}] BOOKED — {url}")
        await send_alert(
            f"🎯✅ YOUR SEATS ARE RESERVED!\n\n{where}\n\n"
            f"⚠️ PAY WITHIN ~2 MINUTES OR THE HOLD EXPIRES:\n{url}"
        )
        # Only ~2 minutes to pay, so this is the loudest moment of all.
        if tgt.get("alarm", True):
            await raise_alarm(
                "Seats reserved. Pay now. You have about two minutes.",
                f"🎯🔔 SEATS RESERVED — PAY NOW\n\n{where}\n\n{url}",
            )
    else:
        # Leave `done` False so the next tick retries — the seats may still be
        # there, or a better block may appear.
        tgt["notified_seats"] = False
        logger.error(f"🎯 [{label}] seats free but checkout failed; will retry.")
        await send_alert(
            f"🎯⚠️ SEATS FOUND BUT BOOKING FAILED\n\n{where}\n\n"
            f"Book manually now: {getattr(config,'BASE_URL','https://ticket.cineplexbd.com/home')}"
        )

async def target_booking_job(context: ContextTypes.DEFAULT_TYPE):
    """Run every armed standing order, one at a time."""
    if _target_lock.locked():
        return
    async with _target_lock:
        pending = [o for o in TARGET_ORDERS if o["enabled"] and not o["done"]]
        if not pending:
            return

        headers = await get_valid_headers()
        if "authorization" not in (headers or {}):
            logger.error("🎯 Target watch: no valid session.")
            return

        async with httpx.AsyncClient(timeout=30.0) as client:
            for tgt in pending:
                try:
                    await run_target_order(client, headers, tgt)
                except Exception as e:
                    # One bad order must not stop the others.
                    logger.error(f"🎯 [{tgt.get('name')}] failed: {e}")
        write_heartbeat(last_target=datetime.now().isoformat(timespec="seconds"))

async def monitor_movies_job(context: ContextTypes.DEFAULT_TYPE):
    if _monitor_lock.locked():
        logger.info("⏭️  Previous radar sweep still running — skipping this tick.")
        return

    async with _monitor_lock:
        headers = await get_valid_headers()
        if "authorization" not in (headers or {}):
            logger.error("📡 Radar sweep aborted — no valid session. Run refresh_login.py.")
            return

        seeding = not KNOWN_MOVIES
        found = {}  # movie_id -> {"title": str, "locations": {loc_id: {dates}}}

        async with httpx.AsyncClient(timeout=30.0) as client:
            for loc_id in alert_locations():
                json_resp = await safe_api_post(
                    client, f"{API_BASE}/get-showdate", headers, {"location": loc_id}
                )
                for day in api_list(json_resp):
                    show_date = day.get("showDate")
                    for movie in day.get("availableMovies", []):
                        m_id = movie.get("movie_id")
                        if m_id is None:
                            continue
                        entry = found.setdefault(m_id, {
                            "title": movie.get("movie_title") or "Unknown Movie",
                            "locations": {}
                        })
                        entry["locations"].setdefault(loc_id, set()).add(show_date)

            if not found:
                logger.warning("📡 Radar saw 0 movies — login.json has likely expired.")
                return

            new_ids = [m_id for m_id in found if m_id not in KNOWN_MOVIES]
            KNOWN_MOVIES.update(found)

            # Spider-Man is watched for *availability*, not novelty, so this
            # runs on every sweep including the first.
            try:
                await check_spiderman_availability(client, headers, found)
            except Exception as e:
                logger.error(f"❌ Spider-Man availability check failed: {e}")

            # Marks a completed scan pass. Written here rather than at each of
            # the returns below, so a stalled sweep shows up as a stale value.
            write_heartbeat(last_sweep=datetime.now().isoformat(timespec="seconds"))

            # First sweep only establishes the baseline, otherwise every movie
            # currently on sale would fire an alert on startup.
            if seeding:
                logger.info(f"📡 Radar seeded with {len(found)} movies — alerts begin next sweep.")
                return

            if not new_ids:
                logger.info(f"📡 Sweep clean — {len(found)} movies on sale, nothing new.")
                return

            logger.info(f"🎉 Radar found {len(new_ids)} new movie(s)! Counting tickets...")
            for m_id in new_ids:
                info = found[m_id]
                try:
                    total, scanned, capped = await count_movie_tickets(
                        client, headers, m_id, info["locations"]
                    )
                except Exception as e:
                    logger.error(f"❌ Ticket count failed for {info['title']}: {e}")
                    total, scanned, capped = 0, 0, False

                await send_alert(
                    build_alert_message(info["title"], info["locations"], total, scanned, capped)
                )

# ---------------------------------------------------------------------------
# Standing orders, placed from Telegram
# ---------------------------------------------------------------------------
# The point of this flow is to describe a ticket that does not exist yet. So
# every step has to work when the show isn't published: the movie can be typed
# rather than picked, and the date can be one the site hasn't listed. The order
# then sits on the poll timer until reality catches up with it.

W_CINEMA, W_MOVIE, W_DATE, W_TIME, W_COUNT, W_SEATS, W_CONFIRM = range(10, 17)

WATCH_STEPS = ["Cinema", "Movie", "Date", "Time", "Seats", "Confirm"]

def watch_panel(step, facts=None, prompt=None, note=None):
    """Same shape as the booking panel, but with this flow's own breadcrumb."""
    out = ["🎯 *STANDING ORDER*", RULE,
           "_" + " › ".join(f"*{n}*" if i + 1 == step else n
                            for i, n in enumerate(WATCH_STEPS)) + "_", ""]
    out += list(facts or [])
    if facts:
        out.append("")
    if note:
        out += [note, ""]
    if prompt:
        out.append(prompt)
    return "\n".join(out).strip()

def clean_input(text, limit=60):
    """Strip Markdown control characters out of anything the user typed.

    Their text is echoed back inside a Markdown message; an unpaired `*` or `_`
    breaks the parse and Telegram rejects the whole send.
    """
    return re.sub(r"[*_`\[\]()~>#+=|{}.!\\-]", " ", str(text))[:limit].strip()

def draft(context):
    return context.user_data.setdefault("watch", {})

def draft_facts(context):
    """Show the choices made so far, so the flow never loses its place."""
    d = draft(context)
    facts = []
    if d.get("loc_id"):
        facts.append(f"📍 {LOCATIONS.get(d['loc_id'])}")
    if "movie_keyword" in d:
        facts.append(f"🎬 {clean_input(d.get('movie_label') or 'any movie')}")
    if "show_date" in d:
        facts.append(f"📅 {pretty_date(d['show_date']) if d['show_date'] else 'any date'}"
                     + (" · Fri/Sat" if d.get("weekend_only") else ""))
    if "time_after" in d:
        facts.append(f"🕒 {'after ' + format_time(d['time_after']) if d['time_after'] else 'any time'}")
    if d.get("seat_count"):
        facts.append(f"💺 {d['seat_count']} seat{'s' if d['seat_count'] != 1 else ''}")
    return facts

async def watch_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/watch — begin building a standing order."""
    context.user_data["watch"] = {}
    rows, row = [], []
    for loc_id, loc_name in LOCATIONS.items():
        row.append(InlineKeyboardButton(loc_name, callback_data=f"w_loc_{loc_id}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("✖  Cancel", callback_data="w_cancel")])

    text = watch_panel(
        1,
        note="I'll watch for tickets that aren't on sale yet and grab them the\n"
             "moment they appear — even at 3am.",
        prompt="Which cinema? 👇")
    target = update.message or update.callback_query.message
    if update.callback_query:
        await update.callback_query.answer()
        await safe_edit_message(update.callback_query, text,
                                reply_markup=InlineKeyboardMarkup(rows))
    else:
        await target.reply_text(text, reply_markup=InlineKeyboardMarkup(rows),
                                parse_mode="Markdown")
    return W_CINEMA

async def watch_cinema(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Loading what's showing… ⏳")
    d = draft(context)
    d["loc_id"] = int(query.data.rsplit("_", 1)[1])

    # Whatever is listed today, offered as shortcuts. The film you're actually
    # waiting for is usually NOT here yet — that's what the typed option is for.
    movies = {}
    try:
        headers = await get_valid_headers()
        resp = await safe_api_post(http(), f"{API_BASE}/get-showdate", headers,
                                   {"location": d["loc_id"]})
        for day in api_list(resp):
            for m in day.get("availableMovies", []):
                if m.get("movie_title"):
                    movies[m["movie_title"]] = m["movie_title"]
    except Exception as e:
        logger.error(f"🎯 /watch could not list movies: {e}")

    rows = []
    for title in list(movies)[:12]:
        rows.append([InlineKeyboardButton(f"🎬 {title[:50]}",
                                          callback_data=f"w_mv_{title[:40]}")])
    rows.append([InlineKeyboardButton("✏️  Type a title (not listed yet)",
                                      callback_data="w_mv_TYPE")])
    rows.append([InlineKeyboardButton("🍿  Any movie", callback_data="w_mv_ANY")])
    rows.append([InlineKeyboardButton("✖  Cancel", callback_data="w_cancel")])

    await safe_edit_message(query, watch_panel(
        2, facts=draft_facts(context),
        note=("Showing now at this cinema:" if movies
              else "_Nothing is listed at this cinema right now._"),
        prompt="Pick a film, or type the name of one that isn't out yet 👇"),
        reply_markup=InlineKeyboardMarkup(rows))
    return W_MOVIE

async def watch_movie(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    d = draft(context)
    choice = query.data[len("w_mv_"):]

    if choice == "TYPE":
        await safe_edit_message(query, watch_panel(
            2, facts=draft_facts(context),
            note="Part of the title is enough — matching is on a substring, so\n"
                 "`spider` catches every Spider-Man listing.",
            prompt="Send me the film's name 👇"))
        return W_MOVIE

    if choice == "ANY":
        d["movie_keyword"], d["movie_label"] = "", "any movie"
    else:
        d["movie_keyword"], d["movie_label"] = choice.lower(), choice
    return await ask_date(update, context)

async def watch_movie_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = draft(context)
    raw = clean_input(update.message.text)
    if not raw:
        await update.message.reply_text("That came through empty — try again?")
        return W_MOVIE
    d["movie_keyword"], d["movie_label"] = raw.lower(), raw
    return await ask_date(update, context)

async def ask_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Offer the next three weeks, published or not."""
    rows, row = [], []
    today = datetime.now().date()
    for i in range(21):
        day = today + timedelta(days=i)
        label = "Today" if i == 0 else "Tomorrow" if i == 1 else day.strftime("%a %-d %b")
        row.append(InlineKeyboardButton(label,
                                        callback_data=f"w_date_{day.isoformat()}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("📅  Any date", callback_data="w_date_ANY"),
                 InlineKeyboardButton("🗓  Any weekend", callback_data="w_date_WEEKEND")])
    rows.append([InlineKeyboardButton("✖  Cancel", callback_data="w_cancel")])

    text = watch_panel(
        3, facts=draft_facts(context),
        note="Dates the site hasn't published yet are fine — that's the point.",
        prompt="Which date? 👇")
    if update.callback_query:
        await safe_edit_message(update.callback_query, text,
                                reply_markup=InlineKeyboardMarkup(rows))
    else:
        await update.message.reply_text(text, parse_mode="Markdown",
                                        reply_markup=InlineKeyboardMarkup(rows))
    return W_DATE

async def watch_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    d = draft(context)
    choice = query.data[len("w_date_"):]
    if choice == "ANY":
        d["show_date"], d["weekend_only"] = None, False
    elif choice == "WEEKEND":
        d["show_date"], d["weekend_only"] = None, True
    else:
        d["show_date"], d["weekend_only"] = choice, False

    rows = [
        [InlineKeyboardButton("🕐  Any time", callback_data="w_time_ANY")],
        [InlineKeyboardButton("After 12 PM", callback_data="w_time_12:00:00"),
         InlineKeyboardButton("After 3 PM", callback_data="w_time_15:00:00")],
        [InlineKeyboardButton("After 6 PM", callback_data="w_time_18:00:00"),
         InlineKeyboardButton("After 9 PM", callback_data="w_time_21:00:00")],
        [InlineKeyboardButton("✖  Cancel", callback_data="w_cancel")],
    ]
    await safe_edit_message(query, watch_panel(
        4, facts=draft_facts(context),
        prompt="Earliest showtime you'd accept? 👇"),
        reply_markup=InlineKeyboardMarkup(rows))
    return W_TIME

async def watch_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    d = draft(context)
    choice = query.data[len("w_time_"):]
    d["time_after"] = None if choice == "ANY" else choice

    rows, row = [], []
    for n in range(1, 7):
        row.append(InlineKeyboardButton(str(n), callback_data=f"w_cnt_{n}"))
    rows.append(row)
    rows.append([InlineKeyboardButton("✖  Cancel", callback_data="w_cancel")])
    await safe_edit_message(query, watch_panel(
        5, facts=draft_facts(context),
        note="They'll be booked side by side, as close to the middle as the\n"
             "hall allows.",
        prompt="How many seats? 👇"),
        reply_markup=InlineKeyboardMarkup(rows))
    return W_COUNT

async def watch_count(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    d = draft(context)
    d["seat_count"] = int(query.data.rsplit("_", 1)[1])

    rows = [
        [InlineKeyboardButton("🎯  Best available, near the middle",
                              callback_data="w_seat_BEST")],
        [InlineKeyboardButton("🚫  Best, but never rows A–C",
                              callback_data="w_seat_NOFRONT")],
        [InlineKeyboardButton("✏️  Name exact seats", callback_data="w_seat_TYPE")],
        [InlineKeyboardButton("✖  Cancel", callback_data="w_cancel")],
    ]
    await safe_edit_message(query, watch_panel(
        5, facts=draft_facts(context),
        prompt="Which seats? 👇"), reply_markup=InlineKeyboardMarkup(rows))
    return W_SEATS

async def watch_seats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    d = draft(context)
    choice = query.data[len("w_seat_"):]

    if choice == "TYPE":
        await safe_edit_message(query, watch_panel(
            5, facts=draft_facts(context),
            note="Give me a block of exactly "
                 f"{d['seat_count']} — e.g. `K09, K10, K11, K12`.\n"
                 "Add a second block after a `/` and it becomes the fallback:\n"
                 "`K09,K10 / L09,L10`",
            prompt="Send the seat names 👇"))
        return W_SEATS

    d["exclude_rows"] = ("A", "B", "C") if choice == "NOFRONT" else ()
    d["seat_options"] = None
    return await watch_review(update, context)

async def watch_seats_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = draft(context)
    groups = []
    for chunk in update.message.text.split("/"):
        names = [s.strip().upper() for s in re.split(r"[,\s]+", chunk) if s.strip()]
        if names:
            groups.append(names)
    if not groups:
        await update.message.reply_text("I couldn't read any seat names — try `K09, K10`.",
                                        parse_mode="Markdown")
        return W_SEATS
    bad = [g for g in groups if len(g) != d["seat_count"]]
    if bad:
        await update.message.reply_text(
            f"Each block needs exactly {d['seat_count']} seat"
            f"{'s' if d['seat_count'] != 1 else ''}; "
            f"`{', '.join(bad[0])}` has {len(bad[0])}.\n\nTry again 👇",
            parse_mode="Markdown")
        return W_SEATS
    d["seat_options"] = groups
    d["exclude_rows"] = ()
    return await watch_review(update, context)

async def watch_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = draft(context)
    preview = new_order(**_draft_to_order(d, auto_book=True))
    rows = [
        [InlineKeyboardButton("✅  Arm it — book automatically",
                              callback_data="w_go_BOOK")],
        [InlineKeyboardButton("🔔  Just alert me, don't book",
                              callback_data="w_go_ALERT")],
        [InlineKeyboardButton("✖  Cancel", callback_data="w_cancel")],
    ]
    text = watch_panel(
        6, facts=[describe_order(preview)],
        note="Checked every 2 minutes. Auto-booking stops at the payment page —\n"
             "it reserves the seats and sends you the link. It never pays.",
        prompt="Arm this order? 👇")
    if update.callback_query:
        await safe_edit_message(update.callback_query, text,
                                reply_markup=InlineKeyboardMarkup(rows))
    else:
        await update.message.reply_text(text, parse_mode="Markdown",
                                        reply_markup=InlineKeyboardMarkup(rows))
    return W_CONFIRM

def _draft_to_order(d, auto_book):
    """Translate the collected answers into new_order() keyword arguments."""
    label = d.get("movie_label") or "any movie"
    where = LOCATIONS.get(d["loc_id"], d["loc_id"])
    when = pretty_date(d["show_date"]) if d.get("show_date") else "any date"
    return {
        "name": f"{where} · {label} · {when} · {d['seat_count']} seat"
                f"{'s' if d['seat_count'] != 1 else ''}",
        "loc_id": d["loc_id"],
        "show_date": d.get("show_date"),
        "movie_keyword": d.get("movie_keyword", ""),
        "time_after": d.get("time_after"),
        "seat_count": d["seat_count"],
        "seat_options": d.get("seat_options"),
        "exclude_rows": tuple(d.get("exclude_rows") or ()),
        "allowed_weekdays": WEEKEND if d.get("weekend_only") else None,
        "auto_book": auto_book,
    }

async def watch_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("Arming…")
    d = draft(context)
    auto = query.data.endswith("BOOK")
    order = add_user_order(new_order(**_draft_to_order(d, auto_book=auto)))
    context.user_data.pop("watch", None)

    logger.info(f"🎯 new standing order via Telegram: {order['name']} "
                f"| {describe_order(order, short=True)}")
    await safe_edit_message(query, watch_panel(
        6, facts=[describe_order(order)],
        note="✅ *Armed.* I'm watching from now on.",
        prompt="`/orders` to see or cancel it  ·  `/watch` to add another"),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("➕  Add another", callback_data="w_new")],
            [InlineKeyboardButton("📋  My orders", callback_data="ord_list")],
        ]))
    return ConversationHandler.END

async def watch_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("watch", None)
    if update.callback_query:
        await update.callback_query.answer("Cancelled")
        await safe_edit_message(update.callback_query,
                                "🎯 *Standing order cancelled.*\n\n"
                                "`/watch` to start over.")
    else:
        await update.message.reply_text("🎯 Standing order cancelled.",
                                        parse_mode="Markdown")
    return ConversationHandler.END

# --- Managing existing orders ----------------------------------------------

def orders_screen():
    """The /orders list, rebuilt from live state on every render."""
    if not TARGET_ORDERS:
        return ("🎯 *STANDING ORDERS*\n" + RULE +
                "\n\n_None yet._\n\nUse `/watch` to add one.", None)

    lines, rows = ["🎯 *STANDING ORDERS*", RULE, ""], []
    for i, o in enumerate(TARGET_ORDERS):
        state = ("✅ booked" if o.get("done") else
                 "🟢 watching" if o.get("enabled") else "⏸ paused")
        origin = "" if o.get("user") else "  _(built-in)_"
        lines.append(f"*{i + 1}. {clean_input(o.get('name','order'), 80)}*{origin}")
        lines.append(f"   {state} · {describe_order(o, short=True)}")
        lines.append("")
        rows.append([
            InlineKeyboardButton(
                f"{'⏸ Pause' if o.get('enabled') else '▶️ Resume'} {i + 1}",
                callback_data=f"ord_toggle_{i}"),
            InlineKeyboardButton(f"🗑 Delete {i + 1}",
                                 callback_data=f"ord_del_{i}"),
        ])
    rows.append([InlineKeyboardButton("➕  New standing order",
                                      callback_data="w_new")])
    return "\n".join(lines).strip(), InlineKeyboardMarkup(rows)

async def cmd_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = orders_screen()
    if update.callback_query:
        await update.callback_query.answer()
        await safe_edit_message(update.callback_query, text, reply_markup=markup)
    else:
        await update.message.reply_text(text, reply_markup=markup,
                                        parse_mode="Markdown")

async def orders_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action, _, idx = query.data[len("ord_"):].rpartition("_")
    try:
        i = int(idx)
        order = TARGET_ORDERS[i]
    except (ValueError, IndexError):
        await query.answer("That order is gone — refreshing.")
        return await cmd_orders(update, context)

    if action == "del":
        TARGET_ORDERS.pop(i)
        await query.answer("Deleted")
        logger.info(f"🎯 order deleted via Telegram: {order.get('name')}")
    else:
        order["enabled"] = not order.get("enabled")
        if order["enabled"]:
            # Re-arming a fulfilled order has to clear the latch, or the poller
            # skips it forever.
            order["done"] = False
        await query.answer("Watching" if order["enabled"] else "Paused")
        logger.info(f"🎯 order {'resumed' if order['enabled'] else 'paused'} "
                    f"via Telegram: {order.get('name')}")
    save_user_orders()
    return await cmd_orders(update, context)

def main():
    write_heartbeat(started=datetime.now().isoformat(timespec="seconds"),
                    last_tick=datetime.now().isoformat(timespec="seconds"))

    restored = load_user_orders()
    if restored:
        logger.info(f"🎯 Restored {restored} standing order(s) from {ORDERS_PATH}")

    app = Application.builder().token(config.BOT_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[CallbackQueryHandler(handle_program, pattern="^prog_")],
        states={
            SELECT_SEATS: [
                CallbackQueryHandler(seat_button_handler, pattern="^(seat_|confirm_seats)"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_seat_text)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        # Back-navigation (loc_/movie_/date_) is served by top-level handlers
        # registered before this one, so the conversation never learns the user
        # left the seat screen and stays stuck in SELECT_SEATS. Without
        # re-entry, tapping a showtime afterwards matches no handler at all and
        # the button spins forever.
        allow_reentry=True,
    )

    # Standing-order builder. Registered before the booking conversation so its
    # own w_* callbacks are never swallowed by that one's re-entry.
    watch_conv = ConversationHandler(
        entry_points=[
            CommandHandler("watch", watch_start),
            CallbackQueryHandler(watch_start, pattern="^w_new$"),
        ],
        states={
            W_CINEMA: [CallbackQueryHandler(watch_cinema, pattern="^w_loc_")],
            W_MOVIE: [
                CallbackQueryHandler(watch_movie, pattern="^w_mv_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, watch_movie_text),
            ],
            W_DATE: [CallbackQueryHandler(watch_date, pattern="^w_date_")],
            W_TIME: [CallbackQueryHandler(watch_time, pattern="^w_time_")],
            W_COUNT: [CallbackQueryHandler(watch_count, pattern="^w_cnt_")],
            W_SEATS: [
                CallbackQueryHandler(watch_seats, pattern="^w_seat_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, watch_seats_text),
            ],
            W_CONFIRM: [CallbackQueryHandler(watch_confirm, pattern="^w_go_")],
        },
        fallbacks=[
            CallbackQueryHandler(watch_cancel, pattern="^w_cancel$"),
            CommandHandler("cancel", watch_cancel),
        ],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("quiet", cmd_quiet))
    app.add_handler(CommandHandler("testalarm", cmd_testalarm))
    app.add_handler(CommandHandler("orders", cmd_orders))
    app.add_handler(watch_conv)
    app.add_handler(CallbackQueryHandler(cmd_orders, pattern="^ord_list$"))
    app.add_handler(CallbackQueryHandler(orders_action, pattern="^ord_(toggle|del)_"))
    app.add_handler(CallbackQueryHandler(handle_location, pattern="^loc_"))
    app.add_handler(CallbackQueryHandler(handle_movie, pattern="^movie_"))
    app.add_handler(CallbackQueryHandler(handle_date, pattern="^date_"))
    app.add_handler(conv_handler)
    app.add_handler(CallbackQueryHandler(back_to_locations, pattern="^back_loc$"))

    if app.job_queue:
        app.job_queue.run_repeating(
            monitor_movies_job,
            interval=MONITOR_INTERVAL,
            first=10,
            name="movie_radar"
        )
        logger.info(f"📡 Movie radar armed — sweeping every {MONITOR_INTERVAL}s.")

        app.job_queue.run_repeating(heartbeat_job, interval=60, first=1,
                                    name="heartbeat")
        logger.info(f"💓 Heartbeat every 60s -> {HEARTBEAT_PATH}")

        # Refresh the GUEST session the public site reads with. Guest tokens
        # expire, so re-mint one on a timer; the owner's account is never
        # published to the site.
        app.job_queue.run_repeating(guest_session_job, interval=1200, first=3,
                                    name="guest_session")
        logger.info("👤 Guest session for public site — refreshing every 1200s.")

        # The control panel shares this process, so it sees live state rather
        # than a copy. Started via post_init so it joins the running loop.
        async def _boot_dashboard(_app):
            try:
                import dashboard
                await dashboard.start_dashboard()
            except Exception as e:
                logger.error(f"🖥️ Dashboard failed to start: {e}")
        app.post_init = _boot_dashboard

        # Always scheduled, even with nothing armed: orders are now created at
        # runtime from /watch, and a job that only exists when the list was
        # non-empty at boot would silently never run for them. The job itself
        # returns immediately when there is nothing pending.
        app.job_queue.run_repeating(
            target_booking_job,
            interval=TARGET_POLL_INTERVAL,
            first=5,
            name="target_booking"
        )
        armed = [o for o in TARGET_ORDERS if o["enabled"] and not o["done"]]
        logger.info(f"🎯 Standing-order watch every {TARGET_POLL_INTERVAL}s "
                    f"— {len(armed)} armed. /watch to add one.")
        if armed:
            for t in armed:
                when = (format_time(t["show_time"]) if t.get("show_time")
                        else f"after {format_time(t['time_after'])}" if t.get("time_after")
                        else "any time")
                what = (", ".join(t["seats"]) if t.get("seats")
                        else f"{t.get('seat_count', 1)} consecutive middle seats")
                halls = (" > ".join(t["hall_preference"]) if t.get("hall_preference")
                         else (t.get("hall_type") or "any hall"))
                logger.info(
                    f"   • {t['name']} — {LOCATIONS.get(t['loc_id'])} "
                    f"{t.get('show_date') or 'any date'} | {halls} | {when} | {what}"
                    + (f" | not rows {'/'.join(t['exclude_rows'])}" if t.get("exclude_rows") else "")
                    + (" | Fri/Sat only" if t.get("allowed_weekdays") == WEEKEND
                       else f" | weekdays {t['allowed_weekdays']}" if t.get("allowed_weekdays") else "")
                    + f" | {'auto-book' if t.get('auto_book') else 'alert only'}"
                )
    else:
        logger.warning(
            "⚠️ JobQueue unavailable — reinstall with "
            "'pip install \"python-telegram-bot[job-queue]\"' to enable the radar."
        )

    logger.info("🤖 Telegram Bot is running in FULL INVISIBLE AUTO-CHECKOUT mode...")
    app.run_polling()

if __name__ == "__main__":
    main()
