# Cineplex Bot

A Telegram bot that browses [Star Cineplex](https://ticket.cineplexbd.com)
(Bangladesh), shows live seat availability, renders the seat plan as an image,
and drives the checkout flow far enough that all you have to do is pay.

It also watches for tickets that aren't on sale yet and grabs them the moment
they are — which is the part it actually exists for. Star Cineplex releases a
date's showtimes without announcement, popular shows sell out in minutes, and
refreshing the site by hand at 3am is a bad plan.

Runs on macOS under `launchd`. Everything is local; there is no server.

---

## What it does

**Browse and book, in Telegram**

- All 9 cinemas → films → showtimes, each annotated with how many seats are
  actually free (fetched in parallel, so the list appears in about a second).
- The seat plan rendered as an image, laid out and coloured to match the
  official site — the same row letters, aisles, and class bands.
- Pick seats, and Playwright drives the real checkout in a headless browser and
  hands back the payment link. It stops at payment. It never pays.

**Standing orders — the main event**

Describe a ticket that doesn't exist yet — *Shimanto Shambhar, 3 August, after
2pm, four consecutive middle seats* — and the bot polls until it does, then
books it. Each order can name fallback seat blocks and a preferred hall class;
if the first block is taken mid-checkout it tries the next one inside the same
browser session rather than starting over.

Send `/watch` and it walks you through it: cinema → film → date → earliest
showtime → how many seats → which seats. Every step works for a show that isn't
listed yet, which is the whole point — you can type a film the site has never
heard of and pick a date three weeks out that hasn't been published. The order
sits on a 2-minute timer until reality catches up with it.

```
🎯 STANDING ORDER
Cinema › Movie › Date › Time › Seats › Confirm

📍 Shimanto Shambhar
🎬 avatar fire and ash
📅 Fri 19 Dec
🕒 after 06:00 PM
💺 3 together · not rows A/B/C
🤖 books automatically
```

`/orders` lists them with pause, resume and delete. Orders made this way are
saved to `orders.json` and restored on restart — a standing order that
evaporated when launchd bounced the process would be worse than not having one,
because you'd still be counting on it.

Seats can be "best available near the middle", "best but never rows A–C", or an
exact block with a fallback: `K09,K10,K11,K12 / L09,L10,L11,L12`. Each order is
either auto-booking or alert-only, chosen at the confirm step.

**Radar and alerts**

- New films appearing on the portal → iMessage.
- Seats opening for a film you're watching → iMessage digest.
- An audible alarm (`afplay` + spoken announcement) that repeats until you run
  `/quiet`, for the case where the tickets go live while you're asleep.

**Staying alive**

`launchd` restarts the bot if it dies. `watchdog.py` runs separately and checks
the heartbeat file the bot writes, so it can tell the difference between *dead*,
*hung*, and *running but the jobs have stalled* — and iMessages you about it.
The bot crashing silently is the one failure mode that costs you the ticket.

**Dashboard and voice**

`dashboard.py` serves a control panel on <http://localhost:8808> — system state,
standing orders, a clickable seat map, and a console. It includes a voice
assistant with a "Jarvis" wake word, using `faster-whisper` locally rather than
the browser's speech API, which streams audio to Google and is unusable offline.

**A public watch site (`public_watch.py`)**

The bot is private — it books on your account. `public_watch.py` is the opposite:
a page anyone can use that never touches a password and never books for anyone.
People pick a show (even one not on sale yet) and give an email; when matching
seats open, they get a mail with a link to Cineplex, where they log in as
themselves and pay. The server stores only an email and some preferences.

Two things make it safe to expose publicly:

- **Double opt-in.** A watch does nothing until the address confirms it by
  clicking a link only that inbox receives — otherwise the form is a spam cannon
  for mailing arbitrary strangers.
- **It can't spend money.** No booking, no checkout, no credentials — so unlike
  the dashboard it's fine on a public port.

One read of each cinema/movie/date serves every watch that wants it, so a
thousand people waiting on one show cost one API call per cycle, not a thousand.

```sh
python public_watch.py          # serves on :8080
PUBLIC_WATCH_DRYRUN=1 python public_watch.py    # log emails instead of sending
```

**It must run on a home connection, not a cloud server.** Cineplex is behind
Cloudflare, which blocks datacenter IPs — every cloud VM (AWS/GCP/Oracle) gets a
challenge and can't read the API at all (confirmed: the API itself returns
`cf-mitigated: challenge` to a cloud box). Only a residential IP gets through.
So the site runs on the Mac (or a home device) and is exposed with a tunnel:

```sh
cloudflared tunnel --url http://localhost:8080     # gives a public https URL
```

The site never launches its own browser — it reads the Cineplex session the
**bot** publishes to `session_headers.json`, so only one process ever drives
Chromium (two Playwrights on one machine exhaust its process slots). The bot
must be running for the site to have a session to use. Confirm/cancel links are
built from the incoming request host, so a changing tunnel URL needs no
reconfiguration. The `launchd/` folder has agents for both the site and tunnel.

## Commands

| Command | |
| --- | --- |
| `/start` | open the browse-and-book menu |
| `/watch` | place a standing order for tickets that aren't on sale yet |
| `/orders` | list standing orders; pause, resume or delete them |
| `/cancel` | abandon the current selection |
| `/quiet` | silence a firing alarm |
| `/testalarm` | check the alarm actually makes noise |

Most interaction is inline buttons rather than typed commands.

---

## Setup

```sh
git clone https://github.com/<you>/cineplex-bot.git
cd cineplex-bot

python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/playwright install chromium

cp config.example.py config.py   # then fill it in
```

`config.py` needs, at minimum, a bot token from
[@BotFather](https://t.me/BotFather) and your own Telegram user id. Every field
is commented in `config.example.py`.

Booking also needs a logged-in Cineplex session:

```sh
./venv/bin/python save_login.py   # opens a browser; log in; session saved to login.json
```

`login.json` holds live session cookies and is gitignored. It expires — rerun
`refresh_login.py` when checkout starts failing at the login step.

For voice, also `brew install ffmpeg`.

### Run it

```sh
./venv/bin/python -u telegram_bot.py
```

### Run it on a server

A laptop that sleeps misses ticket drops. [`DEPLOY.md`](DEPLOY.md) walks through
putting it on a free Oracle Cloud VM with Docker — including the two things
hosting doesn't solve (`login.json` expires, and iMessage/alarm are macOS-only).

```sh
docker compose up -d --build
```

The dashboard binds to loopback and no port is published, because it has no
authentication and can book tickets. Reach it over an SSH tunnel.

### Run it permanently (on the Mac)

```sh
cp launchd/*.plist ~/Library/LaunchAgents/
# edit both files: replace /Users/YOURNAME with your home directory
launchctl load ~/Library/LaunchAgents/com.erfanul.cineplexbot.plist
launchctl load ~/Library/LaunchAgents/com.erfanul.cineplexbot-watchdog.plist
```

`KeepAlive` restarts it on any exit; `ThrottleInterval` keeps a crash loop from
hammering Cineplex. Logs go to `bot.log`, rotated at 5 MB.

Note that `launchd` gives the process `PATH=/usr/bin:/bin:/usr/sbin:/sbin`,
which excludes Homebrew — anything from `/opt/homebrew/bin` has to be resolved
absolutely, as `voice.py` does for `ffmpeg`.

---

## Layout

| File | |
| --- | --- |
| `telegram_bot.py` | the bot: UI, API client, seat rendering, checkout, standing orders, radar, alarm |
| `public_watch.py` | public "tell me when tickets go live" site; no login, no booking |
| `static/watch.html` | the public site's front-end |
| `orders.json` | standing orders placed via `/watch`, so they survive a restart (gitignored) |
| `watches.json` | public-site subscribers — emails + prefs (gitignored) |
| `dashboard.py` | aiohttp control panel on `:8808`, running in the bot's own event loop |
| `voice.py` | offline speech recognition and the learned voice profile |
| `static/index.html` | the dashboard front-end |
| `watchdog.py` | separate process; detects down / hung / stalled and alerts |
| `save_login.py`, `refresh_login.py` | capture and renew the Cineplex session |
| `launchd/` | the two `launchd` agents |

## Notes on the site

Things that cost time to discover and are worth knowing before changing the
automation:

- It's a single-page kiosk. The URL never changes during checkout, so URL
  assertions are useless as progress checks — assert on visible state instead.
- Waiting for `state="attached"` and clicking with `force=True` will happily
  click invisible elements and report success while booking nothing. Wait for
  *visible*, and check a post-condition after every step.
- The API returns HTTP 200 with an error **string** in `data` where a list or
  object is expected. Type-check before indexing.
- `/get-seat` takes ~5s and rejects requests when the site is busy. Concurrency
  is capped at 5.
- A held seat is released after roughly two minutes. Checkout takes ~40s, so
  there is not much room.
- "Hall 2 (Royal)" reports `screenTypeName = VIP`. Match on `screenTitle`.

## Scope

It stops at the payment page — it does not pay, and it does not store card
details. Standing orders are the only thing that acts without you, they're
capped per sweep, and both were shipped disabled.

Rate limits are respected. Don't raise the concurrency cap; a ticketing site
for one chain of cinemas in one city is not built for it.
