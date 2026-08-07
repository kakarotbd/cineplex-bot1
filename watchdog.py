#!/usr/bin/env python3
"""Watchdog for the Cineplex bot.

launchd restarts a dead process, but it cannot see a *wedged* one — a bot that
is running while its login has expired, or whose radar sweep is stuck, looks
perfectly healthy to the OS. This checks the bot's own heartbeat so "alive"
and "actually working" are distinguished, and iMessages when they diverge.

Run it on a timer (see com.erfanul.cineplexbot-watchdog.plist).
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
HEARTBEAT_PATH = os.path.join(HERE, "heartbeat.json")
STATE_PATH = os.path.join(HERE, ".watchdog_state.json")

# A tick is written every 60s and standing orders run every 120s, so a few
# minutes of silence is a genuine stall rather than normal jitter. Sweeps take
# ~20 min against a slow seat API, hence the far looser sweep budget.
TICK_STALE_MIN = 5
TARGET_STALE_MIN = 10
SWEEP_STALE_MIN = 75
# Don't repeat the same complaint every run; re-send only after this long.
REALERT_HOURS = 6


def applescript_string(text):
    escaped = str(text).replace("\\", "\\\\").replace('"', '\\"')
    return " & linefeed & ".join(f'"{p}"' for p in escaped.split("\n"))


def send_imessage(message):
    """Deliberately standalone: the watchdog must work when the bot cannot."""
    try:
        sys.path.insert(0, HERE)
        import config
        target = getattr(config, "IMESSAGE_TARGET", None)
    except Exception:
        target = None
    if not target or sys.platform != "darwin":
        print("no iMessage target / not macOS; skipping send")
        return False

    script = (
        'tell application "Messages"\n'
        f"    set targetBuddy to {applescript_string(target)}\n"
        "    set targetService to 1st service whose service type = iMessage\n"
        f"    send {applescript_string(message)} to buddy targetBuddy of targetService\n"
        "end tell"
    )
    r = subprocess.run(["osascript", "-e", script],
                       capture_output=True, text=True, timeout=30)
    if r.returncode == 0:
        print("iMessage sent")
        return True
    print(f"iMessage failed: {r.stderr.strip()}")
    return False


def bot_running():
    r = subprocess.run(["pgrep", "-f", "telegram_bot.py"],
                       capture_output=True, text=True)
    return bool(r.stdout.strip())


def age_minutes(iso):
    if not iso:
        return None
    try:
        return (datetime.now() - datetime.fromisoformat(iso)).total_seconds() / 60
    except Exception:
        return None


def load(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return default


def diagnose():
    """Return (problem_key, message) or (None, healthy_summary)."""
    running = bot_running()
    hb = load(HEARTBEAT_PATH, {})

    if not running:
        return "down", ("🔴 CINEPLEX BOT IS DOWN\n\n"
                        "The process is not running. macOS should restart it "
                        "within a minute; if this repeats, it is crash-looping.\n\n"
                        "Your standing orders are NOT being watched right now.")

    if not hb:
        return "noheartbeat", ("🟠 CINEPLEX BOT — NO HEARTBEAT\n\n"
                               "The process is running but has never written a "
                               "heartbeat. It may have failed during startup.")

    tick = age_minutes(hb.get("last_tick"))
    if tick is None or tick > TICK_STALE_MIN:
        return "hung", (f"🟠 CINEPLEX BOT IS HUNG\n\n"
                        f"Process alive but no heartbeat for "
                        f"{tick:.0f} min (expected every minute).\n\n"
                        f"It is not checking for tickets. Restart it.")

    target = age_minutes(hb.get("last_target"))
    if target is not None and target > TARGET_STALE_MIN:
        return "target", (f"🟠 STANDING ORDERS STALLED\n\n"
                          f"Last checked {target:.0f} min ago "
                          f"(expected every 2 min).\n\n"
                          f"Your seat watch may be stuck.")

    sweep = age_minutes(hb.get("last_sweep"))
    if sweep is not None and sweep > SWEEP_STALE_MIN:
        return "sweep", (f"🟠 TICKET RADAR STALLED\n\n"
                         f"Last completed sweep {sweep:.0f} min ago "
                         f"(expected well under {SWEEP_STALE_MIN} min).\n\n"
                         f"Availability alerts may be delayed or stopped.")

    parts = [f"tick {tick:.1f}m"]
    if target is not None:
        parts.append(f"orders {target:.1f}m")
    if sweep is not None:
        parts.append(f"sweep {sweep:.1f}m")
    return None, "healthy (" + ", ".join(parts) + ")"


def main():
    problem, message = diagnose()
    state = load(STATE_PATH, {})
    now = datetime.now()

    if problem is None:
        print(f"OK — {message}")
        # Tell them once when it comes back, but only if we complained before.
        if state.get("problem"):
            send_imessage("🟢 CINEPLEX BOT RECOVERED\n\n"
                          f"Back to normal — {message}.")
        state = {"problem": None, "last_alert": None}
    else:
        print(f"PROBLEM [{problem}] — {message.splitlines()[0]}")
        last = state.get("last_alert")
        same = state.get("problem") == problem
        recent = False
        if last:
            try:
                recent = datetime.fromisoformat(last) > now - timedelta(hours=REALERT_HOURS)
            except Exception:
                recent = False
        if same and recent:
            print("  (already alerted recently; staying quiet)")
        else:
            send_imessage(message)
            state = {"problem": problem, "last_alert": now.isoformat(timespec="seconds")}

    try:
        with open(STATE_PATH, "w") as fh:
            json.dump(state, fh)
    except Exception as e:
        print(f"could not write state: {e}")


if __name__ == "__main__":
    main()
