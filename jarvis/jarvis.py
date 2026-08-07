#!/usr/bin/env python3
"""JARVIS — an offline-first voice assistant for macOS.

Modelled on GauravSingh9356/J.A.R.V.I.S (a skills-based voice assistant), but:
  * recognition is OFFLINE — faster-whisper on the CPU, not Google's web API
    (that one fails on this network; see voice.py in the parent project);
  * the voice is a British male ("Daniel") for the Iron-Man-JARVIS feel;
  * it plugs into the Cineplex bot, so it can answer "what's showing" and
    "is Spider-Man available" as well as the usual assistant skills;
  * an optional LLM brain answers anything the built-in skills don't, when an
    API key is present.

Run it:
    python jarvis.py            # voice: say "Jarvis", then your command
    python jarvis.py --text     # type commands (no mic needed)
    python jarvis.py --once "what's the weather in dhaka"

Mic capture uses ffmpeg's avfoundation input, so no extra Python audio library
is needed. Grant Terminal microphone access the first time (System Settings →
Privacy & Security → Microphone).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import re
import subprocess
import sys
import tempfile
import webbrowser

import httpx

# Reuse the parent project's offline Whisper model + wake-word matching.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import voice as V  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
VOICE_NAME = os.environ.get("JARVIS_VOICE", "Daniel")   # `say -v '?'` for options
SPEAK_RATE = os.environ.get("JARVIS_RATE", "180")
MIC_DEVICE = os.environ.get("JARVIS_MIC", ":2")          # ffmpeg avfoundation audio idx
FFMPEG = V.FFMPEG
WAKE_WINDOW = 3.0          # seconds recorded while listening for the wake word
CMD_WINDOW = 5.0          # seconds recorded for the command after waking
OWNER = os.environ.get("JARVIS_OWNER", "sir")

# Optional LLM brain — Gemini, GPT, or Claude, whichever key is set. Read from
# the environment or the parent project's config.py, so it persists without
# re-exporting each run. Without a key, JARVIS sticks to its built-in skills.
try:
    import config as _cfg
except Exception:
    _cfg = None

def _key(name):
    return os.environ.get(name) or (getattr(_cfg, name, "") if _cfg else "")

GEMINI_KEY = _key("GEMINI_API_KEY")
OPENAI_KEY = _key("OPENAI_API_KEY")
ANTHROPIC_KEY = _key("ANTHROPIC_API_KEY")

SITES = {
    "youtube": "https://youtube.com", "google": "https://google.com",
    "gmail": "https://mail.google.com", "github": "https://github.com",
    "stack overflow": "https://stackoverflow.com", "stackoverflow": "https://stackoverflow.com",
    "facebook": "https://facebook.com", "whatsapp": "https://web.whatsapp.com",
    "chatgpt": "https://chat.openai.com", "cineplex": "https://ticket.cineplexbd.com/home",
    "wikipedia": "https://wikipedia.org",
}

# ---------------------------------------------------------------------------
# Voice I/O
# ---------------------------------------------------------------------------
def say(text: str):
    print(f"🔊 JARVIS: {text}")
    try:
        subprocess.run(["say", "-v", VOICE_NAME, "-r", SPEAK_RATE, text],
                       timeout=40)
    except Exception:
        pass


async def record(seconds: float) -> str:
    """Record the mic to a 16k mono wav via ffmpeg; return the file path."""
    dst = tempfile.NamedTemporaryFile(suffix=".wav", delete=False).name
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "avfoundation", "-i", MIC_DEVICE, "-t", str(seconds),
        "-ar", "16000", "-ac", "1", dst,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await proc.wait()
    return dst


async def listen(seconds: float) -> str:
    """Record `seconds` of mic and return the transcript (offline Whisper)."""
    wav = await record(seconds)
    try:
        with open(wav, "rb") as fh:
            return await V.transcribe(fh.read())
    except Exception as e:
        print("listen error:", e)
        return ""
    finally:
        try:
            os.unlink(wav)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Skills — each returns a spoken response string
# ---------------------------------------------------------------------------
async def sk_time(_):
    return "It is " + dt.datetime.now().strftime("%-I:%M %p") + "."

async def sk_date(_):
    return "Today is " + dt.datetime.now().strftime("%A, %-d %B %Y") + "."

async def sk_greet(_):
    h = dt.datetime.now().hour
    part = "morning" if h < 12 else "afternoon" if h < 17 else "evening"
    return f"Good {part}, {OWNER}. JARVIS online. How can I help?"

async def sk_who(_):
    return ("I am JARVIS, your assistant. I can tell the time and weather, look "
            "things up, open sites, tell jokes, check Cineplex showtimes, and "
            "answer questions. Just say Jarvis, then ask.")

async def sk_open(cmd):
    for name, url in SITES.items():
        if name in cmd:
            webbrowser.open(url)
            return f"Opening {name}."
    m = re.search(r"open (.+)", cmd)
    if m:
        target = m.group(1).strip()
        webbrowser.open(f"https://{target.replace(' ', '')}.com")
        return f"Opening {target}."
    return "Which site should I open?"

async def sk_search(cmd):
    q = re.sub(r".*(search|google)( for)?\s*", "", cmd).strip()
    if not q:
        return "What should I search for?"
    webbrowser.open(f"https://www.google.com/search?q={httpx.QueryParams({'q': q})['q']}")
    return f"Here are the results for {q}."

async def sk_youtube(cmd):
    q = re.sub(r".*(play|youtube)\s*", "", cmd).strip()
    webbrowser.open(f"https://www.youtube.com/results?search_query={q.replace(' ', '+')}")
    return f"Searching YouTube for {q}." if q else "Opening YouTube."

# Wikipedia's bot policy 403s a UA without a contact, so include one.
WIKI_UA = "JarvisAssistant/1.0 (https://github.com/erfanulfarhan/cineplex-bot)"

async def sk_wiki(cmd):
    q = re.sub(r".*(wikipedia|who is|who was|what is|what are|tell me about)\s*",
               "", cmd).strip().rstrip("?.")
    if not q:
        return "What would you like me to look up?"
    try:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": WIKI_UA}) as c:
            r = await c.get("https://en.wikipedia.org/w/api.php", params={
                "action": "query", "prop": "extracts", "exintro": 1,
                "explaintext": 1, "redirects": 1, "format": "json", "titles": q})
            pages = r.json().get("query", {}).get("pages", {})
            for p in pages.values():
                ex = p.get("extract")
                if ex:
                    return ". ".join(ex.split(". ")[:2]).rstrip(".") + "."
    except Exception:
        pass
    return await sk_llm(cmd)   # no article — let the LLM brain try

async def sk_weather(cmd):
    m = re.search(r"weather(?: in| at| for)? (.+)", cmd)
    city = (m.group(1).strip() if m else "Dhaka").rstrip("?.")
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"https://wttr.in/{city}?format=%C,+%t,+feels+like+%f",
                            headers={"User-Agent": "curl"})
            if r.status_code == 200 and r.text.strip():
                return f"The weather in {city}: {r.text.strip()}."
    except Exception:
        pass
    return f"I couldn't get the weather for {city}."

async def sk_joke(_):
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            d = (await c.get("https://official-joke-api.appspot.com/random_joke")).json()
            return f"{d.get('setup')} ... {d.get('punchline')}"
    except Exception:
        return "My humour circuits are offline."

async def sk_news(_):
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            xml = (await c.get("https://feeds.bbci.co.uk/news/rss.xml")).text
        titles = re.findall(r"<title><!\[CDATA\[(.+?)\]\]></title>", xml)[1:6]
        if titles:
            return "Top headlines: " + ". ".join(titles) + "."
    except Exception:
        pass
    return "I couldn't fetch the news."

async def sk_cineplex(cmd):
    """Cineplex showtimes / availability, via the bot's own API helpers."""
    try:
        import telegram_bot as tb
    except Exception:
        return "The Cineplex system isn't available right now."
    headers = tb.read_published_session() or await tb.get_valid_headers()
    # which cinema?
    loc_id = 2
    for i, name in tb.LOCATIONS.items():
        if name.split(",")[0].split()[0].lower() in cmd:
            loc_id = i
            break
    try:
        sd = await tb.safe_api_post(tb.http(), f"{tb.API_BASE}/get-showdate", headers,
                                    {"location": loc_id})
        days = tb.api_list(sd)
        if not days:
            return f"Nothing is listed at {tb.LOCATIONS.get(loc_id)} yet."
        movies = {m["movie_title"] for d in days for m in d.get("availableMovies", [])}
        where = tb.LOCATIONS.get(loc_id)
        return f"At {where}: " + ", ".join(sorted(movies)[:6]) + "."
    except Exception:
        return "I couldn't reach the ticket system."

async def sk_llm(cmd):
    """Freeform answer via GPT or Claude, if a key is configured."""
    sysmsg = ("You are JARVIS, a concise, witty British AI assistant. "
              "Answer in at most three spoken sentences.")
    try:
        if GEMINI_KEY:
            async with httpx.AsyncClient(timeout=40) as c:
                r = await c.post(
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    "gemini-flash-latest:generateContent",
                    headers={"x-goog-api-key": GEMINI_KEY},
                    json={"systemInstruction": {"parts": [{"text": sysmsg}]},
                          "contents": [{"parts": [{"text": cmd}]}],
                          # flash-latest reasons internally before answering, so
                          # give a generous budget or the visible reply comes back
                          # empty/truncated.
                          "generationConfig": {"maxOutputTokens": 1200}})
                return r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if OPENAI_KEY:
            async with httpx.AsyncClient(timeout=40) as c:
                r = await c.post("https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {OPENAI_KEY}"},
                    json={"model": "gpt-4o-mini",
                          "messages": [{"role": "system", "content": sysmsg},
                                       {"role": "user", "content": cmd}],
                          "max_tokens": 200})
                return r.json()["choices"][0]["message"]["content"].strip()
        if ANTHROPIC_KEY:
            async with httpx.AsyncClient(timeout=40) as c:
                r = await c.post("https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": ANTHROPIC_KEY,
                             "anthropic-version": "2023-06-01"},
                    json={"model": "claude-sonnet-5", "max_tokens": 200,
                          "system": sysmsg,
                          "messages": [{"role": "user", "content": cmd}]})
                return r.json()["content"][0]["text"].strip()
    except Exception as e:
        print("llm error:", e)
    return ("I don't have that skill yet. Give me a Gemini, OpenAI, or Anthropic "
            "API key and I can answer anything.")


# (matcher keywords, handler). First match wins; order matters.
SKILLS = [
    (("hello", "hi ", "hey", "wake up"), sk_greet),
    (("who are you", "what can you do", "your name"), sk_who),
    (("time",), sk_time),
    (("date", "day is it", "today"), sk_date),
    (("weather", "temperature"), sk_weather),
    (("wikipedia", "who is", "what is", "tell me about"), sk_wiki),
    (("play", "youtube"), sk_youtube),
    (("search", "google"), sk_search),
    (("open",), sk_open),
    (("joke",), sk_joke),
    (("news", "headlines"), sk_news),
    (("showing", "cineplex", "movie", "showtime", "seats", "spider"), sk_cineplex),
]


async def handle(command: str) -> str:
    cmd = (command or "").lower().strip()
    if not cmd:
        return ""
    if any(w in cmd for w in ("stop", "exit", "quit", "goodbye", "shut down", "go to sleep")):
        return "__STOP__"
    for keys, fn in SKILLS:
        if any(k in cmd for k in keys):
            return await fn(cmd)
    return await sk_llm(command)   # fall back to the LLM brain


# ---------------------------------------------------------------------------
# Loops
# ---------------------------------------------------------------------------
async def voice_loop():
    say(await sk_greet(""))
    print('👂 Listening for the wake word "Jarvis"…  (Ctrl-C to quit)')
    while True:
        heard = await listen(WAKE_WINDOW)
        if not heard:
            continue
        awake, remainder = V.wake_match(heard)
        if not awake:
            continue
        # The wake utterance may already contain the command ("Jarvis, the time").
        command = remainder.strip()
        if not command:
            say("Yes?")
            command = await listen(CMD_WINDOW)
        if not command.strip():
            continue
        print(f"👤 you: {command}")
        resp = await handle(command)
        if resp == "__STOP__":
            say("Going offline. Goodbye.")
            return
        if resp:
            say(resp)


async def text_loop():
    say(await sk_greet(""))
    while True:
        try:
            cmd = input("\n👤 you> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not cmd:
            continue
        resp = await handle(cmd)
        if resp == "__STOP__":
            say("Goodbye.")
            break
        if resp:
            say(resp)


def main():
    args = sys.argv[1:]
    if args and args[0] == "--once":
        print(asyncio.run(handle(" ".join(args[1:]))))
    elif args and args[0] == "--text":
        asyncio.run(text_loop())
    else:
        try:
            asyncio.run(voice_loop())
        except KeyboardInterrupt:
            print("\n👋 JARVIS offline.")


if __name__ == "__main__":
    main()
