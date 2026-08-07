# JARVIS — offline voice assistant

A voice assistant in the spirit of [GauravSingh9356/J.A.R.V.I.S](https://github.com/GauravSingh9356/J.A.R.V.I.S),
rebuilt to run **offline** and to plug into the Cineplex bot next to it.

- **Recognition is offline** — [`faster-whisper`](https://github.com/SYSTRAN/faster-whisper)
  on the CPU, reusing the parent project's `voice.py`. No Google web API (which
  fails on this network), no account, no audio leaving the machine.
- **Voice is a British male** ("Daniel" via macOS `say`) for the Iron-Man feel.
- **Mic capture is via ffmpeg** (avfoundation), so there's no extra audio
  library to install.
- **Optional LLM brain** — anything the built-in skills don't cover is answered
  by GPT or Claude when an API key is present.

## Run it

```sh
# from the cineplex-bot folder (so it can import voice.py / telegram_bot.py)
./venv/bin/python jarvis/jarvis.py           # voice: say "Jarvis", then a command
./venv/bin/python jarvis/jarvis.py --text    # type commands (no mic)
./venv/bin/python jarvis/jarvis.py --once "what's the weather in dhaka"
```

Say **"Jarvis"** (it tolerates "Java's", "Jarvis", "Hey Jarvis", …), then your
command — or say it in one breath: *"Jarvis, what's the time?"*

First voice run: grant **Terminal** microphone access (System Settings → Privacy
& Security → Microphone). If it hears nothing, your mic isn't device `:2`;
list devices and set `JARVIS_MIC`:

```sh
ffmpeg -f avfoundation -list_devices true -i ""      # find the audio index
JARVIS_MIC=":0" ./venv/bin/python jarvis/jarvis.py   # e.g. an external mic
```

## What it can do

| Say… | It does |
| --- | --- |
| "hello" / "who are you" | greeting, capabilities |
| "what's the time / date" | clock & calendar |
| "weather in Dhaka" | current conditions (wttr.in) |
| "who is Einstein" / "tell me about X" | Wikipedia summary |
| "search for X" / "google X" | opens a Google search |
| "play X" / "youtube X" | opens a YouTube search |
| "open youtube / github / gmail…" | opens the site |
| "tell me a joke" | a joke |
| "news" / "headlines" | top BBC headlines |
| **"what's showing at Shimanto"** | live Cineplex movies (via the bot) |
| **"is Spider-Man available"** | Cineplex availability |
| anything else | the LLM brain (if a key is set) |
| "stop" / "go to sleep" | exits |

## The AI brain (optional)

Without a key, JARVIS handles the skills above and politely declines the rest.
Give it a key and it answers anything:

```sh
export OPENAI_API_KEY="sk-..."      # the GPT token — uses gpt-4o-mini
# or
export ANTHROPIC_API_KEY="sk-ant-..."   # uses Claude
```

Wikipedia misses also fall through to the brain, so "who is Tony Stark" (no
exact article) still gets answered when a key is present.

## Tuning

| Env var | Default | |
| --- | --- | --- |
| `JARVIS_VOICE` | `Daniel` | any `say -v '?'` voice |
| `JARVIS_RATE` | `180` | words per minute |
| `JARVIS_MIC` | `:2` | ffmpeg avfoundation audio index |
| `JARVIS_OWNER` | `sir` | how it addresses you |

## Notes / limits

- It's turn-based: it records a short window for the wake word, then a longer
  one for the command. It isn't a always-streaming listener — that needs a
  native background service, which a Python script on macOS can't do cleanly.
- Skills that "open" things use your default browser.
- The Cineplex skills need the bot running next door (they read the session it
  publishes); everything else works standalone.
