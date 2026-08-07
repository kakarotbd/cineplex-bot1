#!/usr/bin/env python3
"""A public 'tell me when tickets go live' site for Star Cineplex.

The private Telegram bot books on the operator's own account. This is the
opposite: a page anyone can use, that never touches anyone's password and never
books for them. People say what they want and give an email; when matching seats
appear, they get a mail with a link to Cineplex's own site, where they log in as
themselves and pay. The server stores an email address and some preferences —
nothing that can spend money and no one's credentials.

Two things are load-bearing here and easy to get wrong:

  * Double opt-in. A public form that emails whoever you type into it is an
    open spam cannon. So a watch does nothing until the address confirms it by
    clicking a link only that inbox receives.

  * One read of the schedule serves every watch that wants it. Many people
    watching the same Friday show must not become many identical hits on a
    nine-cinema chain's API — the poller fetches each cinema/movie/date once per
    cycle and shares the result.

Reading the schedule still needs a logged-in Cineplex session (an anonymous
visit yields no API token at all). That session should be a DEDICATED, throwaway
account used only to read public showtimes — never the operator's real one and
never used to book. It's supplied the same way the bot's is, through login.json.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import secrets
import smtplib
import time
from datetime import datetime, timedelta
from email.message import EmailMessage

from aiohttp import web

import telegram_bot as tb   # reuse the API client, seat scoring and helpers
import config

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(message)s",
                    level=logging.INFO)
log = logging.getLogger("PublicWatch")


async def session_headers():
    """Reuse the session the bot publishes; never launch our own browser.

    Reading Cineplex needs a real browser to mint the token, and running a
    second Playwright alongside the bot exhausts the machine's process slots.
    So the bot (which is always running here) owns the browser and writes its
    session to a file; we just read it. Empty until the bot has published one.
    """
    return tb.read_published_session()

HERE = os.path.dirname(os.path.abspath(__file__))
WATCHES_PATH = os.path.join(HERE, "watches.json")
STATIC = os.path.join(HERE, "static")

PORT = int(os.environ.get("PUBLIC_WATCH_PORT", "8080"))
HOST = os.environ.get("PUBLIC_WATCH_HOST", "0.0.0.0")   # this one is meant to be public
# Where confirm / cancel links point. Set to your server's public URL in prod.
BASE_URL = os.environ.get("PUBLIC_BASE_URL", f"http://localhost:{PORT}").rstrip("/")
CINEPLEX_URL = getattr(config, "BASE_URL", "https://ticket.cineplexbd.com/home")

def base_url(request):
    """The public origin as the visitor reached us — so confirm/cancel links
    are correct behind whatever tunnel or hostname is in front, with no config
    to keep in sync. Cloudflare sets X-Forwarded-Proto/Host."""
    host = request.headers.get("X-Forwarded-Host") or request.host
    proto = request.headers.get("X-Forwarded-Proto") or ("https" if request.secure else "http")
    if host:
        return f"{proto}://{host}"
    return BASE_URL

POLL_INTERVAL = int(os.environ.get("PUBLIC_POLL_INTERVAL", "180"))
SEAT_LOOKUPS_PER_CYCLE = 80          # ceiling on /get-seat calls per cycle
MAX_WATCHES_PER_EMAIL = 25
MAX_TOTAL_WATCHES = 5000
CONFIRM_TTL_HOURS = 48               # unconfirmed watches expire

# Log instead of send, so the site can be exercised without mailing anyone.
DRY_RUN = os.environ.get("PUBLIC_WATCH_DRYRUN", "") == "1"

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# --------------------------------------------------------------------------
# Storage — a JSON list, written atomically. Same approach as orders.json.
# --------------------------------------------------------------------------
_lock = asyncio.Lock()

def _load():
    try:
        with open(WATCHES_PATH) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return []
    except Exception as e:
        log.error(f"watches.json unreadable, starting empty: {e}")
        return []

def _save(rows):
    tmp = WATCHES_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(rows, fh, indent=2)
    os.replace(tmp, WATCHES_PATH)

def _prune(rows):
    """Drop unconfirmed watches older than the TTL, so abandoned form
    submissions don't accumulate forever."""
    cutoff = datetime.now() - timedelta(hours=CONFIRM_TTL_HOURS)
    keep = []
    for w in rows:
        if not w.get("confirmed"):
            try:
                if datetime.fromisoformat(w["created"]) < cutoff:
                    continue
            except Exception:
                pass
        keep.append(w)
    return keep

# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------
def _send_email(to, subject, body):
    frm = getattr(config, "EMAIL_SENDER", None)
    pw = getattr(config, "EMAIL_APP_PASSWORD", None)
    if DRY_RUN or not (frm and pw):
        log.info(f"[dry-run email] to={to} subject={subject!r}\n{body}")
        return True
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Cineplex Watch <{frm}>"
    msg["To"] = to
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL(getattr(config, "SMTP_HOST", "smtp.gmail.com"),
                              int(getattr(config, "SMTP_PORT", 465)), timeout=30) as s:
            s.login(frm, pw)
            s.send_message(msg)
        log.info(f"email sent to {to}: {subject!r}")
        return True
    except Exception as e:
        log.error(f"email to {to} failed: {e}")
        return False

async def send_email(to, subject, body):
    return await asyncio.to_thread(_send_email, to, subject, body)

def _watch_summary(w):
    where = tb.LOCATIONS.get(w["loc_id"], w["loc_id"])
    when = tb.pretty_date(w["show_date"]) if w.get("show_date") else "any date"
    t = f" after {tb.format_time(w['time_after'])}" if w.get("time_after") else ""
    return (f"{w.get('movie_label') or 'any movie'} — {where} — {when}{t} — "
            f"{w['seat_count']} seat(s)")

# --------------------------------------------------------------------------
# Rate limiting: a sliding window per client IP, in memory.
# --------------------------------------------------------------------------
_hits: dict[str, list[float]] = {}
def _rate_ok(ip, limit=6, window=600):
    now = time.time()
    q = [t for t in _hits.get(ip, []) if now - t < window]
    q.append(now)
    _hits[ip] = q
    return len(q) <= limit

# --------------------------------------------------------------------------
# HTTP handlers
# --------------------------------------------------------------------------
def _json(data, status=200):
    return web.json_response(data, status=status)

async def page_index(request):
    return web.FileResponse(os.path.join(STATIC, "watch.html"))

async def api_cinemas(request):
    return _json({"cinemas": [{"id": i, "name": n} for i, n in tb.LOCATIONS.items()]})

_showdate_cache = {}          # loc_id -> (data, monotonic_ts)
_showdate_lock = asyncio.Lock()
_SHOWDATE_TTL = 45            # seconds

async def _showdate(loc_id):
    """Raw get-showdate list for a cinema, cached and serialized.

    The page fires several of these at once (dates + both movie dropdowns), and
    Cineplex rejects concurrent requests as 'busy' with an empty body — which
    surfaced as 'No films this date'. A short cache behind a lock means the
    first call fetches and the rest reuse it, and a transient empty response
    falls back to the last good one instead of blanking the UI."""
    now = time.monotonic()
    async with _showdate_lock:
        hit = _showdate_cache.get(loc_id)
        if hit and now - hit[1] < _SHOWDATE_TTL:
            return hit[0]
        headers = await session_headers()
        resp = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-showdate",
                                      headers, {"location": loc_id})
        data = tb.api_list(resp)
        if data:
            _showdate_cache[loc_id] = (data, now)
            return data
        return hit[0] if hit else []   # keep last good on a transient blank

async def api_movies(request):
    """Films listed at a cinema, as {id,title}. With ?date= it's the films on
    that date; without, the union across all published dates (for the watch
    form's suggestions — the film you want may not be listed yet, so the form
    also allows a free-typed title)."""
    try:
        loc_id = int(request.query.get("loc", "0"))
    except ValueError:
        return _json({"movies": []})
    date = request.query.get("date") or None
    try:
        movies = {}
        for day in await _showdate(loc_id):
            if date and day.get("showDate") != date:
                continue
            for m in day.get("availableMovies", []):
                if m.get("movie_id") and m.get("movie_title"):
                    movies[m["movie_id"]] = m["movie_title"]
        return _json({"movies": [{"id": i, "title": t}
                                 for i, t in sorted(movies.items(), key=lambda x: x[1])]})
    except Exception as e:
        log.error(f"/api/movies failed: {e}")
        return _json({"movies": []})

async def api_dates(request):
    """Dates currently published at a cinema."""
    try:
        loc_id = int(request.query.get("loc", "0"))
    except ValueError:
        return _json({"dates": []})
    try:
        out = []
        for day in await _showdate(loc_id):
            d = day.get("showDate")
            if d:
                out.append({"date": d, "label": tb.pretty_date(d),
                            "movies": len(day.get("availableMovies", []))})
        return _json({"dates": out})
    except Exception as e:
        log.error(f"/api/dates failed: {e}")
        return _json({"dates": []})

async def api_showtimes(request):
    """Showtimes for a movie on a date — fast, one get-shows call, NO seat
    lookups. Counts are fetched separately (api_seatcount) so the list appears
    instantly instead of blocking on a dozen serial ~5s /get-seat calls."""
    try:
        loc_id = int(request.query.get("loc", "0"))
        movie_id = int(request.query.get("movieId", "0"))
    except ValueError:
        return _json({"showtimes": []})
    date = request.query.get("date") or None
    if not (loc_id and movie_id and date):
        return _json({"showtimes": []})
    try:
        headers = await session_headers()
        sh = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-shows", headers,
                                    {"location": loc_id, "movieId": movie_id, "showDate": date})
        out = []
        for screen in tb.api_list(sh):
            for st in screen.get("showTimes", []):
                pid = st.get("programId")
                if not pid:
                    continue
                prices = [p.get("unitPrice") for p in (st.get("seatPrices") or [])
                          if p.get("unitPrice")]
                out.append({
                    "programId": pid,
                    "time": tb.format_time(st.get("showTime")),
                    "raw_time": st.get("showTime"),
                    "hall": screen.get("screenTitle"),
                    "type": screen.get("screenTypeName"),
                    "price": int(min(prices)) if prices else None,
                })
        out.sort(key=lambda s: s.get("raw_time") or "")
        return _json({"showtimes": out})
    except Exception as e:
        log.error(f"/api/showtimes failed: {e}")
        return _json({"showtimes": []})

async def api_seatcount(request):
    """Free/total for a single showtime — one get-seat. The frontend calls this
    per showtime (with limited concurrency) to fill the counts after the list
    is already on screen."""
    try:
        loc_id = int(request.query.get("loc", "0"))
        pid = int(request.query.get("programId", "0"))
    except ValueError:
        return _json({"free": None, "total": None})
    try:
        headers = await session_headers()
        seat = tb.api_dict(await tb.safe_api_post(
            tb.http(), f"{tb.API_BASE}/get-seat", headers,
            {"location": loc_id, "programId": pid}))
        seats = [s for t in seat.get("seatTypes", []) for s in t.get("seatStatus", [])]
        if not seats:
            return _json({"free": None, "total": None})
        return _json({"free": sum(1 for s in seats if s.get("seatStatus") == 1),
                      "total": len(seats)})
    except Exception as e:
        log.error(f"/api/seatcount failed: {e}")
        return _json({"free": None, "total": None})

async def api_seats(request):
    """Seat layout for one showtime as JSON, for the clickable grid: rows in
    display order, each seat with its title, column and free/taken state."""
    try:
        loc_id = int(request.query.get("loc", "0"))
        pid = int(request.query.get("programId", "0"))
    except ValueError:
        return _json({"rows": []})
    try:
        headers = await session_headers()
        seat = tb.api_dict(await tb.safe_api_post(
            tb.http(), f"{tb.API_BASE}/get-seat", headers,
            {"location": loc_id, "programId": pid}))
        seats = [s for t in seat.get("seatTypes", []) for s in t.get("seatStatus", [])]
        if not seats:
            return _json({"rows": [], "colMin": 0, "colMax": 0})
        cols = [s.get("colPosition", 1) for s in seats]
        col_min, col_max = min(cols), max(cols)
        by_row = {}
        for s in seats:
            by_row.setdefault(s.get("rowPosition", 0), []).append({
                "title": s.get("seatTitle"),
                "col": s.get("colPosition", 1),
                "free": s.get("seatStatus") == 1,
            })
        rows = []
        for rp in sorted(by_row):                      # ascending == back row first
            row_seats = sorted(by_row[rp], key=lambda x: x["col"])
            label = re.sub(r"[0-9].*$", "", row_seats[0]["title"] or "") if row_seats else ""
            rows.append({"label": label, "seats": row_seats})
        free = sum(1 for s in seats if s.get("seatStatus") == 1)
        return _json({"rows": rows, "colMin": col_min, "colMax": col_max,
                      "free": free, "total": len(seats)})
    except Exception as e:
        log.error(f"/api/seats failed: {e}")
        return _json({"rows": []})

DASHBOARD_BOOK_URL = os.environ.get("BOOK_ENDPOINT",
                                    "http://127.0.0.1:8808/api/book-guest")
# Auto-booking is gated by a secret. Empty = disabled for everyone (safe
# default). Only the owner, who has the key, can trigger a real hold+payment;
# the public gets the Cineplex hand-off instead. This keeps an automated
# booking endpoint off the open internet.
BOOK_KEY = os.environ.get("BOOK_KEY", "")
# Admins log in with this password and get booking unlocked for their browser.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

import hashlib
USERS_PATH = os.path.join(HERE, "users.json")

def _hash(pw):
    return hashlib.sha256(("cineplex-watch-salt::" + (pw or "")).encode()).hexdigest()

def load_users():
    try:
        with open(USERS_PATH) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.error(f"users.json unreadable: {e}")
        return {}

def save_users(u):
    tmp = USERS_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(u, fh, indent=2)
    os.replace(tmp, USERS_PATH)

def _valid_book_key(key):
    """A booking key is valid if it's the admin key or a current user's token.
    Because user tokens are read live, deleting a user revokes booking at once."""
    if not key:
        return False
    if BOOK_KEY and key == BOOK_KEY:
        return True
    return any(u.get("token") == key for u in load_users().values())

def _is_admin(request):
    return bool(BOOK_KEY) and request.headers.get("X-Book-Key", "") == BOOK_KEY

async def api_admin_login(request):
    """Unified login. Admin: username 'admin' + the admin password → the admin
    key (can manage users AND book). Allow-listed user: their username +
    password → their personal token (can book only). The password is never
    stored client-side; only the returned token is."""
    try:
        body = await request.json()
    except Exception:
        return _json({"error": "bad request"}, 400)
    username = (body.get("username") or "").strip().lower()
    password = body.get("password") or ""

    if username in ("", "admin"):
        if ADMIN_PASSWORD and password == ADMIN_PASSWORD:
            return _json({"ok": True, "key": BOOK_KEY, "admin": True, "name": "admin"})
        return _json({"ok": False, "error": "Wrong admin password."}, 401)

    u = load_users().get(username)
    if u and u.get("pw") == _hash(password):
        return _json({"ok": True, "key": u["token"], "admin": False, "name": username})
    return _json({"ok": False, "error": "Wrong username or password."}, 401)

async def api_users(request):
    """Admin-only: list / add / remove allow-listed users."""
    if not _is_admin(request):
        return _json({"error": "admin only"}, 403)
    if request.method == "GET":
        users = load_users()
        return _json({"users": [{"username": k, "added": v.get("added")}
                                for k, v in sorted(users.items())]})
    try:
        body = await request.json()
    except Exception:
        return _json({"error": "bad request"}, 400)
    action = body.get("action")
    username = (body.get("username") or "").strip().lower()
    users = load_users()
    if action == "add":
        password = body.get("password") or ""
        if not username or username == "admin" or len(password) < 4:
            return _json({"error": "Need a username (not 'admin') and a 4+ char password."}, 400)
        users[username] = {"pw": _hash(password), "token": secrets.token_urlsafe(18),
                           "added": datetime.now().strftime("%Y-%m-%d")}
        save_users(users)
    elif action == "delete":
        users.pop(username, None)
        save_users(users)
    else:
        return _json({"error": "bad action"}, 400)
    return _json({"ok": True, "users": [{"username": k, "added": v.get("added")}
                                        for k, v in sorted(users.items())]})

async def api_book(request):
    """Reserve the picked seats and hand back the payment-gateway URL.

    Booking is allow-listed: the caller must present the admin key or a current
    user's token (see _valid_book_key). This keeps real holds off the open
    internet — only people the admin added can trigger them. The site can't
    drive a browser itself (a second Playwright would exhaust the machine), so
    it forwards to the bot process, which runs the guest checkout and returns an
    SSLCommerz link."""
    if not _valid_book_key(request.headers.get("X-Book-Key", "")):
        return _json({"error": "You're not signed in, or your access was removed. "
                               "Ask the admin to add you, or use Cineplex directly."}, 403)
    ip = request.headers.get("X-Forwarded-For", request.remote or "?").split(",")[0].strip()
    if not _rate_ok(ip, limit=4, window=300):
        return _json({"error": "Too many booking attempts — wait a few minutes."}, 429)
    try:
        body = await request.json()
        seats = body.get("seats") or []
        int(body["loc"]); int(body["program"])
    except Exception:
        return _json({"error": "bad request"}, 400)
    if not seats or len(seats) > 10:
        return _json({"error": "Pick 1–10 seats."}, 400)

    import aiohttp
    try:
        async with aiohttp.ClientSession() as s:
            # Driving the whole guest checkout can take a couple of minutes; give
            # it room so a slow-but-succeeding booking isn't cut off as "service
            # unavailable" the way a 90s cap did.
            async with s.post(DASHBOARD_BOOK_URL, json=body,
                              timeout=aiohttp.ClientTimeout(total=170)) as r:
                data = await r.json()
                return _json(data, r.status)
    except Exception as e:
        log.error(f"/api/book forward failed: {e}")
        return _json({"error": "Booking service is unavailable right now."}, 503)

async def api_seatmap(request):
    """The seat map for one showtime, rendered as a PNG (same renderer the bot
    uses for Telegram)."""
    try:
        loc_id = int(request.query.get("loc", "0"))
        pid = int(request.query.get("programId", "0"))
    except ValueError:
        return web.Response(status=400, text="bad params")
    try:
        headers = await session_headers()
        seat = tb.api_dict(await tb.safe_api_post(
            tb.http(), f"{tb.API_BASE}/get-seat", headers,
            {"location": loc_id, "programId": pid}))
        buf = tb.draw_seat_map_image(seat)
        return web.Response(body=buf.getvalue(), content_type="image/png",
                            headers={"Cache-Control": "no-store"})
    except Exception as e:
        log.error(f"/api/seatmap failed: {e}")
        return web.Response(status=500, text="seat map unavailable")

async def api_watch(request):
    ip = request.headers.get("X-Forwarded-For", request.remote or "?").split(",")[0].strip()
    if not _rate_ok(ip):
        return _json({"error": "Too many requests — wait a few minutes."}, 429)
    try:
        body = await request.json()
    except Exception:
        return _json({"error": "bad request"}, 400)

    email = (body.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email):
        return _json({"error": "That doesn't look like an email address."}, 400)
    try:
        loc_id = int(body["loc_id"])
        if loc_id not in tb.LOCATIONS:
            raise ValueError
    except (KeyError, ValueError):
        return _json({"error": "Pick a cinema."}, 400)
    try:
        seat_count = max(1, min(10, int(body.get("seat_count") or 2)))
    except ValueError:
        seat_count = 2

    show_date = (body.get("show_date") or "").strip() or None
    if show_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", show_date):
        return _json({"error": "Date must be YYYY-MM-DD."}, 400)
    time_after = (body.get("time_after") or "").strip() or None
    if time_after and not re.match(r"^\d{2}:\d{2}(:\d{2})?$", time_after):
        return _json({"error": "Time must be HH:MM."}, 400)
    if time_after and len(time_after) == 5:
        time_after += ":00"
    movie_label = (body.get("movie") or "").strip()[:80]

    async with _lock:
        rows = _prune(_load())
        if len(rows) >= MAX_TOTAL_WATCHES:
            return _json({"error": "The watch list is full right now."}, 503)
        if sum(1 for w in rows if w["email"] == email) >= MAX_WATCHES_PER_EMAIL:
            return _json({"error": "You already have the maximum number of watches."}, 429)

        watch = {
            "id": secrets.token_hex(6),
            "email": email,
            "confirmed": False,
            "confirm_token": secrets.token_urlsafe(24),
            "cancel_token": secrets.token_urlsafe(24),
            "loc_id": loc_id,
            "movie_keyword": movie_label.lower(),
            "movie_label": movie_label,
            "show_date": show_date,
            "time_after": time_after,
            "seat_count": seat_count,
            "created": datetime.now().isoformat(timespec="seconds"),
            "notified": False,
            # Remember the origin this watch was created under, so the later
            # "tickets are live" email (sent from the poller, which has no
            # request) links back correctly even if the tunnel URL has changed.
            "base": base_url(request),
        }
        rows.append(watch)
        _save(rows)

    confirm = f"{watch['base']}/confirm?token={watch['confirm_token']}"
    await send_email(
        email, "Confirm your Cineplex ticket watch",
        f"You asked to be told when these tickets go on sale:\n\n"
        f"  {_watch_summary(watch)}\n\n"
        f"Confirm it by opening this link — the watch does nothing until you do:\n\n"
        f"  {confirm}\n\n"
        f"Didn't request this? Ignore this email and nothing happens.\n")
    return _json({"ok": True,
                  "message": "Check your email and click the confirmation link."})

def _html_page(title, body):
    return web.Response(content_type="text/html", text=(
        f"<!doctype html><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title>"
        f"<style>body{{font:16px/1.6 system-ui,sans-serif;background:#0b0d12;"
        f"color:#e7e9ee;display:grid;place-items:center;min-height:100vh;margin:0}}"
        f".card{{max-width:34rem;padding:2.5rem;background:#151922;border-radius:16px;"
        f"box-shadow:0 8px 40px #0006;margin:1rem}}h1{{margin:0 0 .5rem;font-size:1.4rem}}"
        f"a{{color:#7cc4ff}}</style>"
        f"<div class=card><h1>{html.escape(title)}</h1>{body}</div>"))

async def page_confirm(request):
    token = request.query.get("token", "")
    async with _lock:
        rows = _load()
        for w in rows:
            if w.get("confirm_token") == token:
                if not w["confirmed"]:
                    w["confirmed"] = True
                    w["confirmed_at"] = datetime.now().isoformat(timespec="seconds")
                    _save(rows)
                cancel = f"{base_url(request)}/cancel?token={w['cancel_token']}"
                return _html_page(
                    "✅ Watch confirmed",
                    f"<p>Watching for:</p><p><b>{html.escape(_watch_summary(w))}</b></p>"
                    f"<p>You'll get an email the moment matching seats are on sale, "
                    f"with a link to Cineplex where you log in and pay yourself.</p>"
                    f"<p style='margin-top:2rem'><a href='{cancel}'>Cancel this watch</a></p>")
    return _html_page("Link expired",
                      "<p>That confirmation link is invalid or already used.</p>"
                      f"<p><a href='{base_url(request)}/'>Create a new watch</a></p>")

async def page_cancel(request):
    token = request.query.get("token", "")
    async with _lock:
        rows = _load()
        new = [w for w in rows if w.get("cancel_token") != token]
        if len(new) != len(rows):
            _save(new)
            return _html_page("Watch cancelled",
                              f"<p>Done — you won't hear from us about it.</p>"
                              f"<p><a href='{base_url(request)}/'>Create another</a></p>")
    return _html_page("Nothing to cancel",
                      "<p>That link is invalid or the watch is already gone.</p>")

# --------------------------------------------------------------------------
# The poller
# --------------------------------------------------------------------------
def _matches(watch, movie_title, show_time):
    """Does this movie (and showtime, if given) satisfy the watch?

    show_time is None when we're only filtering by film — the showtimes aren't
    known yet. The time constraint must be skipped then, not treated as "before
    the cutoff", or every film gets rejected before its showtimes are even read.
    """
    if watch["movie_keyword"] and watch["movie_keyword"] not in (movie_title or "").lower():
        return False
    if show_time is not None and watch.get("time_after") and show_time < watch["time_after"]:
        return False
    return True

async def poll_once():
    """One sweep. Fetches each cinema/movie/date once and shares it across every
    watch that needs it, so N people watching one show cost one read, not N."""
    async with _lock:
        watches = [w for w in _prune(_load())
                   if w.get("confirmed") and not w.get("notified")]
    if not watches:
        return

    headers = await session_headers()
    if "authorization" not in (headers or {}):
        log.error("no valid Cineplex session — is login.json current?")
        return

    client = tb.http()
    schedule_cache: dict[int, list] = {}      # loc_id -> get-showdate
    shows_cache: dict[tuple, list] = {}        # (loc,movie,date) -> get-shows
    seat_budget = SEAT_LOOKUPS_PER_CYCLE
    fired = []

    for w in watches:
        loc = w["loc_id"]
        if loc not in schedule_cache:
            resp = await tb.safe_api_post(client, f"{tb.API_BASE}/get-showdate",
                                          headers, {"location": loc})
            schedule_cache[loc] = tb.api_list(resp)
        days = schedule_cache[loc]
        if w.get("show_date"):
            days = [d for d in days if d.get("showDate") == w["show_date"]]
        if not days:
            continue    # date not published yet — keep waiting, quietly

        hit = None
        for day in days:
            sd = day.get("showDate")
            movies = [m for m in day.get("availableMovies", [])
                      if _matches(w, m.get("movie_title"), None)]
            for mv in movies:
                key = (loc, mv["movie_id"], sd)
                if key not in shows_cache:
                    sh = await tb.safe_api_post(client, f"{tb.API_BASE}/get-shows",
                                                headers, {"location": loc,
                                                          "movieId": mv["movie_id"],
                                                          "showDate": sd})
                    shows_cache[key] = tb.api_list(sh)
                for screen in shows_cache[key]:
                    for st in screen.get("showTimes", []):
                        if not st.get("programId"):
                            continue
                        if not _matches(w, mv.get("movie_title"), st.get("showTime")):
                            continue
                        if seat_budget <= 0:
                            break
                        seat_budget -= 1
                        seat_resp = await tb.safe_api_post(
                            client, f"{tb.API_BASE}/get-seat", headers,
                            {"location": loc, "programId": st["programId"]})
                        await asyncio.sleep(tb.SEAT_LOOKUP_DELAY)
                        seat_json = tb.api_dict(seat_resp)
                        if not seat_json.get("seatTypes"):
                            continue
                        _, block = tb.score_best_block(seat_json, w["seat_count"])
                        if block:
                            hit = (mv, screen, st, sd, block)
                            break
                    if hit:
                        break
                if hit:
                    break
            if hit:
                break

        if hit:
            fired.append((w, hit))

    for w, (mv, screen, st, sd, block) in fired:
        show_time = tb.format_time(st["showTime"])
        summary = (f"{mv['movie_title']}\n"
                   f"  Cinema : {tb.LOCATIONS.get(w['loc_id'])}\n"
                   f"  Hall   : {screen.get('screenTitle')} ({screen.get('screenTypeName')})\n"
                   f"  Date   : {tb.pretty_date(sd)} at {show_time}\n"
                   f"  Seats  : {w['seat_count']} available now "
                   f"(e.g. {', '.join(block)})")
        cancel = f"{w.get('base') or BASE_URL}/cancel?token={w['cancel_token']}"
        await send_email(
            w["email"], f"🎟️ Tickets are live — {mv['movie_title']}",
            f"The tickets you were watching for are on sale:\n\n{summary}\n\n"
            f"Book them on Cineplex now — log in with YOUR account and pay:\n\n"
            f"  {CINEPLEX_URL}\n\n"
            f"Seats sell fast and this site doesn't hold them, so go now.\n\n"
            f"— you'll get no more emails for this watch.\n"
            f"Cancel any remaining watches: {cancel}\n")
        async with _lock:
            rows = _load()
            for r in rows:
                if r["id"] == w["id"]:
                    r["notified"] = True
                    r["notified_at"] = datetime.now().isoformat(timespec="seconds")
            _save(rows)
        log.info(f"notified {w['email']} — {mv['movie_title']} {tb.pretty_date(sd)}")

    if fired:
        log.info(f"sweep: notified {len(fired)}, {len(watches)} active watch(es)")

async def poller():
    log.info(f"poller running every {POLL_INTERVAL}s")
    while True:
        try:
            await poll_once()
        except Exception as e:
            log.error(f"poll cycle failed: {e}")
        await asyncio.sleep(POLL_INTERVAL)

# --------------------------------------------------------------------------
def build_app():
    app = web.Application()
    app.router.add_get("/", page_index)
    app.router.add_get("/confirm", page_confirm)
    app.router.add_get("/cancel", page_cancel)
    app.router.add_get("/api/cinemas", api_cinemas)
    app.router.add_get("/api/movies", api_movies)
    app.router.add_get("/api/dates", api_dates)
    app.router.add_get("/api/showtimes", api_showtimes)
    app.router.add_get("/api/seatcount", api_seatcount)
    app.router.add_get("/api/seats", api_seats)
    app.router.add_get("/api/seatmap", api_seatmap)
    app.router.add_post("/api/watch", api_watch)
    app.router.add_post("/api/admin-login", api_admin_login)
    app.router.add_get("/api/users", api_users)
    app.router.add_post("/api/users", api_users)
    app.router.add_post("/api/book", api_book)
    app.router.add_static("/static/", STATIC)
    return app

async def _main():
    app = build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, HOST, PORT)
    await site.start()
    log.info(f"🎟️  Public watch site on http://{HOST}:{PORT}  (links use {BASE_URL})")
    if DRY_RUN:
        log.warning("DRY RUN — emails are logged, not sent.")
    asyncio.create_task(poller())
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
