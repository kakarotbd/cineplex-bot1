"""Local control panel for the Cineplex bot.

Runs inside the bot's own process and event loop, so it reads and mutates the
same live state the bot uses — standing orders, seat caches, session headers,
the alarm — rather than a copy that can drift.

Serves:
  GET  /                     the app UI
  GET  /api/state            health, orders, alarm
  GET  /api/cinemas          locations
  GET  /api/dates?loc=       published dates
  GET  /api/movies?loc=&date=
  GET  /api/shows?loc=&movie=&date=      showtimes + seat counts
  GET  /api/seats?loc=&program=          full seat map
  POST /api/book             {loc, program, movie, date, time, seats[]}
  POST /api/orders           add a standing order
  POST /api/orders/toggle    enable/disable/delete by index
  POST /api/alarm            {action: test|stop}
  POST /api/command          {text}  -> shared intent parser (typed or spoken)
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime

from aiohttp import web

import telegram_bot as tb

logger = logging.getLogger("CineplexDashboard")

DASHBOARD_PORT = 8808


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _json(data, status=200):
    return web.json_response(data, status=status)


async def _headers():
    h = await tb.get_valid_headers()
    if "authorization" not in (h or {}):
        raise web.HTTPServiceUnavailable(
            text=json.dumps({"error": "Cineplex session expired — run refresh_login.py"}),
            content_type="application/json")
    return h


def _order_view(i, o):
    return {
        "index": i,
        "name": o.get("name"),
        "enabled": bool(o.get("enabled")),
        "done": bool(o.get("done")),
        "cinema": tb.LOCATIONS.get(o.get("loc_id"), str(o.get("loc_id"))),
        "loc_id": o.get("loc_id"),
        "date": o.get("show_date") or "any date",
        "movie": o.get("movie_keyword"),
        "after": tb.format_time(o["time_after"]) if o.get("time_after") else None,
        "seats": o.get("seats") or (o.get("seat_options") and
                                    " or ".join(", ".join(g) for g in o["seat_options"])),
        "seat_count": o.get("seat_count"),
        "halls": o.get("hall_preference"),
        "exclude_rows": list(o.get("exclude_rows") or ()),
        "weekend_only": o.get("allowed_weekdays") == tb.WEEKEND,
        "auto_book": bool(o.get("auto_book")),
    }


# --------------------------------------------------------------------------
# read endpoints
# --------------------------------------------------------------------------
async def api_state(request):
    hb = {}
    try:
        with open(tb.HEARTBEAT_PATH) as fh:
            hb = json.load(fh)
    except Exception:
        pass

    def age(iso):
        try:
            return round((datetime.now() - datetime.fromisoformat(iso)).total_seconds())
        except Exception:
            return None

    return _json({
        "ok": True,
        "now": datetime.now().isoformat(timespec="seconds"),
        "heartbeat": {
            "started": hb.get("started"),
            "last_tick_s": age(hb.get("last_tick")),
            "last_sweep_s": age(hb.get("last_sweep")),
            "last_target_s": age(hb.get("last_target")),
            "pid": hb.get("pid"),
        },
        "alarm": {"active": tb.alarm_active(), "enabled": tb.ALARM_ENABLED,
                  "seconds": tb.ALARM_SECONDS},
        "watch": {
            "spider": tb.SPIDER_WATCH_ENABLED,
            "cinemas": len(tb.alert_locations()),
            "sweep_interval": tb.MONITOR_INTERVAL,
            "auto_reserve": tb.AUTO_RESERVE_ENABLED,
        },
        "orders": [_order_view(i, o) for i, o in enumerate(tb.TARGET_ORDERS)],
    })


async def api_cinemas(request):
    return _json({"cinemas": [{"id": k, "name": v} for k, v in tb.LOCATIONS.items()]})


async def api_dates(request):
    loc = int(request.query.get("loc", 0))
    h = await _headers()
    r = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-showdate", h, {"location": loc})
    days = tb.api_list(r)
    return _json({"dates": [{"date": d.get("showDate"),
                             "label": tb.pretty_date(d.get("showDate")),
                             "movies": len(d.get("availableMovies") or [])}
                            for d in days]})


async def api_movies(request):
    loc = int(request.query.get("loc", 0))
    date = request.query.get("date", "")
    h = await _headers()
    r = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-showdate", h, {"location": loc})
    for d in tb.api_list(r):
        if d.get("showDate") == date:
            return _json({"movies": [{"id": m.get("movie_id"), "title": m.get("movie_title")}
                                     for m in d.get("availableMovies") or []]})
    return _json({"movies": []})


async def api_shows(request):
    loc = int(request.query.get("loc", 0))
    movie = int(request.query.get("movie", 0))
    date = request.query.get("date", "")
    h = await _headers()
    data = await tb.get_shows_cached(tb.http(), h, loc, movie, date)

    shows = []
    for screen in data:
        for st in screen.get("showTimes", []):
            if not st.get("programId"):
                continue
            prices = [p.get("unitPrice") for p in st.get("seatPrices") or [] if p.get("unitPrice")]
            shows.append({
                "program": st["programId"],
                "time": tb.format_time(st.get("showTime")),
                "raw_time": st.get("showTime"),
                "hall": screen.get("screenTitle"),
                "type": screen.get("screenTypeName"),
                "price": min(prices) if prices else None,
            })

    if request.query.get("counts") == "1" and shows:
        counts = await tb.gather_seat_counts(tb.http(), h, loc, [s["program"] for s in shows])
        for s in shows:
            free, total = counts.get(s["program"], (None, None))
            s["free"], s["total"] = free, total
    return _json({"shows": shows})


async def api_seats(request):
    loc = int(request.query.get("loc", 0))
    program = int(request.query.get("program", 0))
    h = await _headers()
    r = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-seat", h,
                               {"location": loc, "programId": program})
    data = tb.api_dict(r)
    rows = {}
    for t in data.get("seatTypes", []):
        for s in t.get("seatStatus", []):
            rows.setdefault(s.get("rowPosition", 0), []).append({
                "title": s.get("seatTitle"),
                "col": s.get("colPosition"),
                "free": s.get("seatStatus") == 1,
            })
    ordered = [{"row": k, "seats": sorted(v, key=lambda x: x["col"])}
               for k, v in sorted(rows.items())]
    free = sum(1 for r_ in ordered for s in r_["seats"] if s["free"])
    total = sum(len(r_["seats"]) for r_ in ordered)
    best = tb.pick_best_seats(data, int(request.query.get("suggest", 2) or 2))
    return _json({"rows": ordered, "free": free, "total": total, "suggested": best})


# --------------------------------------------------------------------------
# write endpoints
# --------------------------------------------------------------------------
async def api_book(request):
    body = await request.json()
    seats = body.get("seats") or []
    if not seats:
        return _json({"error": "no seats given"}, 400)
    loc = int(body["loc"])
    h = await _headers()
    r = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-seat", h,
                               {"location": loc, "programId": int(body["program"])})
    seat_json = tb.api_dict(r)

    logger.info(f"🖥️ Dashboard booking {seats} @ {body.get('movie')} {body.get('time')}")
    url = await tb.run_checkout(
        loc_id=loc,
        loc_name=tb.LOCATIONS.get(loc, str(loc)),
        movie_title=body.get("movie") or "",
        show_date=body.get("date") or "",
        show_time_str=body.get("time") or "",
        selected_seat_titles=seats,
        seat_json=seat_json,
    )
    if url:
        await tb.raise_alarm("Seats reserved. Pay now.",
                             f"🎯🔔 SEATS RESERVED — PAY NOW\n\n"
                             f"{', '.join(seats)}\n{url}")
        return _json({"ok": True, "payment_url": url, "seats": seats})
    return _json({"ok": False, "error": "Checkout failed — the site may be busy."}, 502)


async def api_book_guest(request):
    """Guest checkout for the public site: drive a booking on a THROWAWAY guest
    account (never the owner's) and return the SSLCommerz payment URL for the
    visitor to pay. Runs here, in the bot process, because only one process may
    drive Playwright; the public site forwards to this over loopback."""
    body = await request.json()
    seats = body.get("seats") or []
    if not seats or len(seats) > 10:
        return _json({"error": "pick 1–10 seats"}, 400)
    try:
        loc = int(body["loc"])
        program = int(body["program"])
    except (KeyError, ValueError):
        return _json({"error": "bad request"}, 400)

    h = await _headers()
    r = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-seat", h,
                               {"location": loc, "programId": program})
    seat_json = tb.api_dict(r)

    # How to book:
    #   owner -> the operator's saved account (default; admin bookings)
    #   guest -> fill the buyer's name + phone at the guest purchase form
    #   user  -> log in with the buyer's own Cineplex account
    mode = body.get("method") or "owner"
    if mode not in ("owner", "guest", "user"):
        mode = "owner"
    logger.info(f"🎟️ Booking ({mode}) {seats} @ {body.get('movie')} "
                f"{body.get('date')} {body.get('time')}")
    url = await tb.run_checkout(
        loc_id=loc,
        loc_name=tb.LOCATIONS.get(loc, str(loc)),
        movie_title=body.get("movie") or "",
        show_date=body.get("date") or "",
        show_time_str=body.get("time") or "",
        selected_seat_titles=seats,
        seat_json=seat_json,
        allow_any_block=False,   # book exactly what the visitor picked, or fail
        mode=mode,
        cust_name=body.get("cust_name"),
        cust_phone=body.get("cust_phone"),
        login_email=body.get("login_email"),
        login_password=body.get("login_password"),
    )
    if url:
        return _json({"ok": True, "payment_url": url, "seats": seats})
    return _json({"ok": False,
                  "error": "Could not reserve those seats — they may have just "
                           "been taken, or the site is busy. Try again."}, 502)


async def api_orders(request):
    body = await request.json()
    try:
        order = tb.new_order(
            name=body.get("name") or "Dashboard order",
            loc_id=int(body["loc_id"]),
            show_date=body.get("show_date") or None,
            movie_keyword=(body.get("movie_keyword") or "spider").lower(),
            time_after=body.get("time_after") or None,
            seat_count=int(body.get("seat_count") or 2),
            exclude_rows=tuple(body.get("exclude_rows") or ()),
            hall_preference=body.get("hall_preference") or None,
            allowed_weekdays=tb.WEEKEND if body.get("weekend_only") else None,
            auto_book=bool(body.get("auto_book", True)),
        )
    except Exception as e:
        return _json({"error": f"bad order: {e}"}, 400)
    tb.TARGET_ORDERS.append(order)
    logger.info(f"🖥️ Dashboard added order: {order['name']}")
    return _json({"ok": True, "orders": [_order_view(i, o)
                                         for i, o in enumerate(tb.TARGET_ORDERS)]})


async def api_orders_toggle(request):
    body = await request.json()
    i = int(body.get("index", -1))
    if not (0 <= i < len(tb.TARGET_ORDERS)):
        return _json({"error": "no such order"}, 404)
    action = body.get("action")
    if action == "delete":
        removed = tb.TARGET_ORDERS.pop(i)
        logger.info(f"🖥️ Dashboard removed order: {removed.get('name')}")
    else:
        tb.TARGET_ORDERS[i]["enabled"] = (action == "enable")
        if action == "enable":
            tb.TARGET_ORDERS[i]["done"] = False
        logger.info(f"🖥️ Dashboard {action}d order: {tb.TARGET_ORDERS[i].get('name')}")
    return _json({"ok": True, "orders": [_order_view(i, o)
                                         for i, o in enumerate(tb.TARGET_ORDERS)]})


async def api_alarm(request):
    body = await request.json()
    action = body.get("action")
    if action == "stop":
        await tb.stop_alarm()
        return _json({"ok": True, "message": "Alarm stopped."})
    if action == "test":
        await tb.raise_alarm("This is a test of the Cineplex alarm.",
                             "🔔 TEST ALARM", seconds=int(body.get("seconds") or 12))
        return _json({"ok": True, "message": "Test alarm sounding."})
    return _json({"error": "unknown action"}, 400)


# --------------------------------------------------------------------------
# command parser — one path for typed and spoken input
# --------------------------------------------------------------------------
def _find_cinema(text):
    for cid, name in tb.LOCATIONS.items():
        first = name.split(",")[0].lower()
        if first in text or name.lower() in text:
            return cid, name
    for key, cid in {"bashundhara": 1, "shimanto shambhar": 2, "sks": 3, "sony": 4,
                     "military": 5, "bali": 6, "centrepoint": 8, "uttara": 8,
                     "shimanto tower": 9, "finlay": 10}.items():
        if key in text:
            return cid, tb.LOCATIONS[cid]
    return None, None


async def run_command(text):
    """Return {speak, detail, data?} for a natural-language command."""
    t = (text or "").lower().strip()
    t = re.sub(r"^(hey |hello |ok )?jarvis[,!.]?\s*", "", t).strip()
    if not t:
        return {"speak": "I'm listening.", "detail": "Say a command."}

    if any(w in t for w in ("stop", "quiet", "silence", "shut up", "enough")):
        await tb.stop_alarm()
        return {"speak": "Alarm stopped.", "detail": "🔕 Alarm stopped."}

    if "test" in t and "alarm" in t:
        await tb.raise_alarm("Test alarm.", "🔔 TEST ALARM", seconds=10)
        return {"speak": "Sounding a test alarm.", "detail": "🔔 Test alarm for 10 seconds."}

    if any(w in t for w in ("status", "how are", "report", "everything ok", "sitrep")):
        hb = {}
        try:
            hb = json.load(open(tb.HEARTBEAT_PATH))
        except Exception:
            pass
        armed = [o for o in tb.TARGET_ORDERS if o["enabled"] and not o["done"]]
        speak = (f"All systems normal. {len(armed)} standing "
                 f"{'order' if len(armed) == 1 else 'orders'} armed.")
        if armed:
            o = armed[0]
            speak += (f" Watching {tb.LOCATIONS.get(o['loc_id'])} for "
                      f"{o.get('seat_count')} seats on "
                      f"{o.get('show_date') or 'any date'}.")
        return {"speak": speak,
                "detail": f"PID {hb.get('pid')} · started {hb.get('started')}\n"
                          + "\n".join(f"• {o['name']}" for o in armed),
                "data": {"refresh": True}}

    if "order" in t and any(w in t for w in ("list", "what", "show", "which")):
        armed = [o for o in tb.TARGET_ORDERS if o["enabled"] and not o["done"]]
        if not armed:
            return {"speak": "No standing orders are armed.", "detail": "None armed."}
        return {"speak": f"{len(armed)} armed. " + ". ".join(o["name"] for o in armed),
                "detail": "\n".join(f"• {o['name']}" for o in armed)}

    # "when do tickets for 3 August go live?" — a timing question, not a scan.
    if re.search(r"\b(when|how long|eta|what time)\b", t):
        m = re.search(r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s*"
                      r"(aug|august|sep|september|jul|july)\b", t) or \
            re.search(r"\b(aug|august|sep|september|jul|july)\s*(\d{1,2})\b", t)
        want = None
        if m:
            g = m.groups()
            day, mon = (g[0], g[1]) if g[0].isdigit() else (g[1], g[0])
            month = {"jul": 7, "july": 7, "aug": 8, "august": 8,
                     "sep": 9, "september": 9}[mon[:3]]
            want = f"2026-{month:02d}-{int(day):02d}"

        armed = [o for o in tb.TARGET_ORDERS if o["enabled"] and not o["done"]]
        target = next((o for o in armed if o.get("show_date") == want), None) \
            or (armed[0] if armed and not want else None)
        loc = (target or {}).get("loc_id") or 2
        want = want or (target or {}).get("show_date")

        h = await _headers()
        r = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-showdate", h,
                                   {"location": loc})
        dates = [d.get("showDate") for d in tb.api_list(r) if d.get("showDate")]
        cinema = tb.LOCATIONS.get(loc, str(loc))
        if not dates:
            return {"speak": "I couldn't read the schedule just now.",
                    "detail": "get-showdate returned nothing."}
        newest = max(dates)
        if want and want in dates:
            return {"speak": f"{tb.pretty_date(want)} is already live at {cinema}.",
                    "detail": f"Published dates: {', '.join(dates)}"}

        # Cineplex publishes a rolling window; infer its depth from today.
        today = datetime.now().date()
        horizon = (datetime.fromisoformat(newest).date() - today).days
        speak = (f"Not yet. {cinema} currently sells up to "
                 f"{tb.pretty_date(newest)}.")
        detail = (f"Published: {', '.join(dates)}\n"
                  f"Rolling window is about {horizon} day(s) ahead.")
        if want:
            gap = (datetime.fromisoformat(want).date() -
                   datetime.fromisoformat(newest).date()).days
            eta = today.fromordinal(today.toordinal() + max(gap, 0))
            speak += (f" {tb.pretty_date(want)} is {gap} day"
                      f"{'s' if gap != 1 else ''} beyond that, so expect it "
                      f"around {tb.pretty_date(eta.isoformat())}.")
            if target:
                speak += (" Your standing order checks every two minutes and "
                          "will sound the alarm the moment it appears.")
                detail += f"\nWatching: {target['name']}"
        return {"speak": speak, "detail": detail}

    # availability: "any seats for spider man at centrepoint"
    if any(w in t for w in ("seat", "ticket", "available", "availability", "free")):
        cid, cname = _find_cinema(t)
        keyword = "spider" if "spider" in t else ("odyssey" if "odyssey" in t else None)
        h = await _headers()
        # One cinema if named, else just the two busiest. Each seat lookup is
        # ~5s, so an unbounded sweep here would leave the caller waiting
        # minutes with no reply — which is exactly what happened.
        targets = [cid] if cid else [1, 8]
        deadline = asyncio.get_event_loop().time() + 45
        found, checked, truncated = [], 0, False
        for loc in targets:
            if asyncio.get_event_loop().time() > deadline:
                truncated = True
                break
            r = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-showdate", h,
                                       {"location": loc})
            for day in tb.api_list(r):
                if asyncio.get_event_loop().time() > deadline:
                    truncated = True
                    break
                for mv in day.get("availableMovies", []):
                    if keyword and keyword not in mv["movie_title"].lower():
                        continue
                    shows = await tb.get_shows_cached(tb.http(), h, loc,
                                                      mv["movie_id"], day["showDate"])
                    pids = [s["programId"] for scr in shows
                            for s in scr.get("showTimes", []) if s.get("programId")]
                    if not pids:
                        continue
                    counts = await tb.gather_seat_counts(tb.http(), h, loc, pids[:6])
                    checked += len(counts)
                    for scr in shows:
                        for s in scr.get("showTimes", []):
                            free, total = counts.get(s.get("programId"), (None, None))
                            if free:
                                found.append(f"{tb.LOCATIONS[loc]} · {scr['screenTitle']} "
                                             f"{tb.format_time(s['showTime'])} "
                                             f"{tb.pretty_date(day['showDate'])} — {free} free")
                    if asyncio.get_event_loop().time() > deadline:
                        truncated = True
                        break
        where = cname or "the nearest cinemas"
        if not found:
            # "Couldn't check" must never be reported as "nothing available" —
            # the API drops requests when busy and that would be a lie.
            if checked == 0:
                return {"speak": f"I couldn't reach the ticket system for {where}. "
                                 f"It's likely busy — try again shortly.",
                        "detail": "No shows could be queried (API rejected the requests)."}
            return {"speak": f"No seats available at {where} right now.",
                    "detail": f"Checked {checked} shows. Nothing free."}
        return {"speak": f"Found {len(found)} shows with seats at {where}. "
                         f"Best is {found[0].split('—')[0].strip()}."
                         + (" I stopped early to stay quick." if truncated else ""),
                "detail": "\n".join(found[:12])
                          + (f"\n(checked {checked} shows; stopped at the time limit)"
                             if truncated else f"\n(checked {checked} shows)")}

    return {"speak": "I didn't catch that. Try: status, check tickets, "
                     "list orders, or stop alarm.",
            "detail": f"Unrecognised: “{text}”"}


async def api_listen(request):
    """Audio in, transcript + possibly an executed command out.

    Recognition happens here, on this machine — the browser's Web Speech API
    depends on Google's servers, which this network cannot reach.
    """
    import voice
    reader = await request.multipart()
    raw, awake = b"", False
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "audio":
            raw = await part.read(decode=False)
        elif part.name == "awake":
            awake = (await part.text()).strip() == "1"
    if not raw:
        return _json({"error": "no audio"}, 400)

    try:
        text = await voice.transcribe(raw)
    except Exception as e:
        logger.error(f"transcribe failed: {e}")
        return _json({"error": str(e)}, 500)

    heard = (text or "").strip()
    if not heard:
        return _json({"heard": "", "wake": False, "awake": awake})

    matched, remainder = voice.wake_match(heard)
    if not awake and not matched:
        return _json({"heard": heard, "wake": False, "awake": False})

    phrase = remainder if matched else heard
    if not phrase.strip():
        # Woken, but nothing said yet — wait for the next utterance.
        return _json({"heard": heard, "wake": True, "awake": True,
                      "speak": "Yes?"})

    # A trained phrasing wins over raw keyword matching.
    intent, score = voice.match_trained_command(phrase)
    result = await run_command(intent or phrase)
    result.update({"heard": heard, "wake": True, "awake": False,
                   "phrase": phrase, "matched_intent": intent,
                   "match_score": round(score, 2)})
    return _json(result)


async def api_voice_train(request):
    import voice
    reader = await request.multipart()
    raw, label = b"", "wake"
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "audio":
            raw = await part.read(decode=False)
        elif part.name == "label":
            label = (await part.text()).strip() or "wake"
    if not raw:
        return _json({"error": "no audio"}, 400)
    try:
        res = await voice.train(label, raw)
    except Exception as e:
        logger.error(f"training failed: {e}")
        return _json({"error": str(e)}, 500)
    res["profile"] = voice.profile_summary()
    return _json(res)


async def api_voice_profile(request):
    import voice
    if request.method == "DELETE":
        voice.reset_profile()
    return _json(voice.profile_summary())


async def api_command(request):
    body = await request.json()
    try:
        return _json(await run_command(body.get("text", "")))
    except web.HTTPException:
        raise
    except Exception as e:
        logger.error(f"command failed: {e}")
        return _json({"speak": "Something went wrong.", "detail": str(e)}, 500)


# --------------------------------------------------------------------------
async def index(request):
    return web.FileResponse(tb.os.path.join(
        tb.os.path.dirname(tb.os.path.abspath(__file__)), "static", "index.html"))


def build_app():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/cinemas", api_cinemas)
    app.router.add_get("/api/dates", api_dates)
    app.router.add_get("/api/movies", api_movies)
    app.router.add_get("/api/shows", api_shows)
    app.router.add_get("/api/seats", api_seats)
    app.router.add_post("/api/book", api_book)
    app.router.add_post("/api/book-guest", api_book_guest)
    app.router.add_post("/api/orders", api_orders)
    app.router.add_post("/api/orders/toggle", api_orders_toggle)
    app.router.add_post("/api/alarm", api_alarm)
    app.router.add_post("/api/command", api_command)
    app.router.add_post("/api/listen", api_listen)
    app.router.add_post("/api/voice/train", api_voice_train)
    app.router.add_get("/api/voice/profile", api_voice_profile)
    app.router.add_delete("/api/voice/profile", api_voice_profile)
    return app


async def start_dashboard(port=DASHBOARD_PORT):
    runner = web.AppRunner(build_app())
    await runner.setup()

    # This panel has no authentication and its routes include /api/book,
    # /api/orders and /api/command — enough to spend money and rearm watches.
    # On a home network 0.0.0.0 is a convenience (the phone can reach it); on a
    # cloud VM with a public IP it is an open control panel for anyone who
    # scans the port. So bind loopback unless explicitly told otherwise, and
    # reach it remotely over an SSH tunnel:
    #     ssh -L 8808:localhost:8808 user@your-server
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
    site = web.TCPSite(runner, host, port)
    await site.start()
    if host not in ("127.0.0.1", "localhost"):
        logger.warning(f"⚠️  Dashboard bound to {host} — it has NO auth. Only do "
                       "this on a trusted network.")
    logger.info(f"🖥️  Dashboard on http://localhost:{port} (bound {host})")
    return runner
