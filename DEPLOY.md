# Running the bot on a free Oracle Cloud server

Your laptop sleeps. A ticket drop doesn't care. This puts the bot on an
always-free VM so it keeps watching.

Read the two limitations at the bottom before you rely on it.

---

## 1. Get the machine

Oracle Cloud's **Always Free** tier is free indefinitely, not a trial. Sign up
at <https://cloud.oracle.com>. It asks for a card to verify identity; it isn't
charged while you stay inside the free allowances.

Create a **Compute → Instance** with:

| Setting | Value |
| --- | --- |
| Shape | **Ampere A1 (ARM)** — `VM.Standard.A1.Flex` |
| OCPUs / memory | 2 OCPU, 12 GB (inside the free allowance) |
| Image | Ubuntu 24.04 |
| Region | **Singapore or Mumbai** — see the latency note below |
| SSH key | upload your public key, or let it generate one |

Pick the ARM shape, not the AMD micro. The micro has 1 GB of RAM and Chromium
will be miserable in it.

If you get *"Out of host capacity"* — common for free ARM — try a different
availability domain, or retry over a few hours. It does eventually land.

## 2. Install Docker

SSH in (`ssh ubuntu@<public-ip>`), then:

```sh
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
exec su - $USER          # pick up the new group without logging out
```

## 3. Copy the bot up

From your Mac:

```sh
cd ~/cineplex-bot
rsync -av --exclude venv --exclude __pycache__ --exclude '*.log' \
      ./ ubuntu@<public-ip>:~/cineplex-bot/
```

`config.py` and `login.json` are excluded from the Docker image on purpose and
mounted at run time instead, so the image never contains your credentials —
but `rsync` does copy them to the server, which is what you want.

## 4. Start it

```sh
cd ~/cineplex-bot
echo '[]' > orders.json                 # compose mounts these as files
echo '[]' > watches.json
touch heartbeat.json
mkdir -p data
export PUBLIC_BASE_URL="http://<public-ip>:8080"   # for the confirm/cancel links
docker compose up -d --build
docker compose logs -f
```

First build takes 5–10 minutes: it downloads Chromium and its libraries.

This starts **two** services from one image:

- **`bot`** — the private Telegram bot. No public port; dashboard on loopback.
- **`public-watch`** — the public site on port **8080**, safe to expose because
  it never books and holds no credentials.

Open the firewall for 8080 so people can reach the public site. Oracle needs it
in **two** places — the VCN security list *and* the instance's own iptables:

```sh
# in the OCI console: VCN → Security List → add ingress 0.0.0.0/0 TCP 8080
sudo iptables -I INPUT -p tcp --dport 8080 -j ACCEPT
sudo netfilter-persistent save
```

The bot's dashboard (8808) stays closed — reach it only via the SSH tunnel.

You should see:

```
🎯 Standing-order watch every 120s — 0 armed. /watch to add one.
🤖 Telegram Bot is running...
```

## 5. Stop the Mac copy

**Only one process can poll Telegram.** Two produce `409 Conflict` and neither
works reliably. On your Mac:

```sh
launchctl unload ~/Library/LaunchAgents/com.erfanul.cineplexbot.plist
launchctl unload ~/Library/LaunchAgents/com.erfanul.cineplexbot-watchdog.plist
```

To move back later, reverse it: `docker compose down` on the server, then
`launchctl load` on the Mac.

## Reaching the dashboard

The container binds the panel to loopback and publishes no port, because it
has **no authentication** and its routes include `/api/book`. Tunnel to it:

```sh
ssh -L 8808:localhost:8808 ubuntu@<public-ip>
```

Then open <http://localhost:8808> on your own machine.

Do not "fix" this by setting `DASHBOARD_HOST=0.0.0.0` and opening the port. That
hands anyone who scans the IP a button that books tickets on your account.

## Keeping it alive

`restart: unless-stopped` covers crashes and host reboots — the job launchd did
on the Mac. The `HEALTHCHECK` reads `heartbeat.json`; if the bot stops ticking
for five minutes Docker marks the container unhealthy, which is the "running
but wedged" case the watchdog used to catch.

To have it actually restarted on unhealthy, add Watchtower or a small cron:

```sh
*/5 * * * * docker ps --filter health=unhealthy -q | xargs -r docker restart
```

## Updating

```sh
cd ~/cineplex-bot && git pull && docker compose up -d --build
```

---

## Two things this does not solve

**1. `login.json` expires.** It's a browser session, not an API key. When it
lapses, checkout fails at the login step and the bot can't book — it will still
alert you, but the reservation won't happen. There is no way to renew it from a
headless server, because renewing means logging in as you.

When you see `Could not find 'authorization' token` in the logs, refresh it on
your Mac and copy it up:

```sh
cd ~/cineplex-bot && ./venv/bin/python refresh_login.py
rsync -av login.json ubuntu@<public-ip>:~/cineplex-bot/
ssh ubuntu@<public-ip> 'cd cineplex-bot && docker compose restart'
```

Worth doing before any drop you actually care about.

**2. You lose iMessage and the alarm.** Both are macOS-only — `osascript`,
`afplay`, `say`. On Linux `send_alert()` falls through to Telegram, then email,
so you are still told; you just won't get a phone buzzing six times or a Mac
shouting at 3am.

If that matters, run both: the server as the reliable always-on watcher, and
the Mac copy when it's awake for the loud alerts. They must not both poll
Telegram, so give the Mac copy alert-only orders (`auto_book=False`) and let
the server do the booking.

**A note on region.** Cineplex is a Bangladeshi site, seats are held for about
two minutes, and checkout takes ~40 seconds. Every 100 ms of round-trip eats
that margin. Singapore or Mumbai are the closest free Oracle regions; a US or
European region will work but leaves you less room when it's tight.
