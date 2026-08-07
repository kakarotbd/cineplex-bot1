# Running the bot on a free cloud VM

Your laptop sleeps. A ticket drop doesn't care. This puts things on an
always-free VM so they keep running.

Three clouds are covered: **Google Cloud** (free forever, US only), **AWS**
(free 12 months, Singapore/Mumbai), and **Oracle** (free forever, bigger box).
Read the two limitations at the bottom before you rely on any of them.

---

## Google Cloud — free `e2-micro` (recommended)

The `e2-micro` is in Google's Always Free tier — **free forever, not a trial** —
but it has only **1 GB of RAM**, so two rules matter:

1. **Run only the public watch site here.** Leave the interactive booking bot on
   your Mac. One Chromium fits 1 GB with swap; two do not.
2. **Add swap**, or Chromium will be OOM-killed mid-check.

**Create the VM** — console.cloud.google.com → Compute Engine → Create instance:

| Setting | Value |
| --- | --- |
| Machine type | **`e2-micro`** |
| Region | **`us-west1`, `us-central1` or `us-east1`** — only these are free |
| Boot disk | Ubuntu 24.04, 30 GB standard (free allowance) |
| Firewall | tick **Allow HTTP** (and add a rule for 8080, below) |

The US region is fine: the watch site only sends email, it isn't latency-
critical. (The booking bot, which is, stays on your Mac.)

**Open port 8080** — VPC network → Firewall → Create rule: ingress, source
`0.0.0.0/0`, TCP `8080`.

**On the VM:**

```sh
# swap first — without it Chromium dies on a 1 GB box
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && exec su - $USER
```

Then copy the code up (from your Mac) and start **only** the watch service:

```sh
rsync -av --exclude venv --exclude __pycache__ --exclude '*.log' \
      ~/cineplex-bot/ <user>@<vm-ip>:~/cineplex-bot/

# on the VM:
cd ~/cineplex-bot && echo '[]' > watches.json
export PUBLIC_BASE_URL="http://<vm-ip>:8080"
docker compose up -d --build public-watch      # just this one service
docker compose logs -f public-watch
```

Your public site is then `http://<vm-ip>:8080`. The booking bot keeps running
on your Mac, untouched — nothing to stop, no 409, because the watch site
doesn't touch Telegram.

---

## AWS — free `t2.micro` in Singapore (12 months)

Free for **12 months**, then it starts charging — set a calendar reminder.
Closest free region to Cineplex, so it's the pick if you want the watch site
(or later, booking) near Bangladesh. The free instance is **`t3.micro`** or
`t2.micro` depending on your account — both have **1 GB RAM**, so the two rules
still hold: **watch site only** here, and **add swap**.

**Launch the instance** — EC2 → Launch instance, with the region selector
top-right set to **Asia Pacific (Singapore) `ap-southeast-1`** (or Mumbai
`ap-south-1`, a touch closer):

| Setting | Value |
| --- | --- |
| AMI | **Ubuntu Server 24.04 LTS** |
| Instance type | whichever says **Free tier eligible** — **`t3.micro`** or `t2.micro` (both 1 GB RAM) |
| Key pair | create one, **download the `.pem`** |
| Storage | 30 GB gp3 (free allowance) |
| Security group | allow **SSH 22** (your IP) and **TCP 8080** (0.0.0.0/0) |

Do **not** open 8808 — the dashboard is unauthenticated and stays private.

**On the box** (`ssh -i your-key.pem ubuntu@<public-ip>`):

```sh
# swap first — 1 GB alone will OOM-kill Chromium
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && exec su - $USER
```

Copy the code up and start **only** the watch service:

```sh
# from your Mac:
rsync -av -e "ssh -i your-key.pem" --exclude venv --exclude __pycache__ \
      --exclude '*.log' ~/cineplex-bot/ ubuntu@<public-ip>:~/cineplex-bot/

# on the instance:
cd ~/cineplex-bot && echo '[]' > watches.json
export PUBLIC_BASE_URL="http://<public-ip>:8080"
docker compose up -d --build public-watch
docker compose logs -f public-watch
```

Public site: `http://<public-ip>:8080`. The booking bot stays on your Mac —
nothing to stop, no Telegram conflict.

If you later want a stable address, an Elastic IP is free *while attached* to a
running instance (AWS charges for unattached ones — so release it if you tear
the box down).

---

## Oracle Cloud — free ARM VM (alternative)

Oracle's **Always Free** tier is also free indefinitely. It gives a much bigger
box (ARM, up to 4 OCPU / 24 GB), enough to run *everything* — bot and watch
site both — if you'd rather move the whole thing off the Mac. Sign up at
<https://cloud.oracle.com>; it asks for a card to verify identity but isn't
charged inside the free allowances.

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
