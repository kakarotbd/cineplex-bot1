"""Offline speech recognition with a personal voice profile.

Chrome's Web Speech API streams audio to Google and fails with `network` on
this machine, so recognition runs locally instead: faster-whisper on the CPU,
no internet, no account.

"Training" here is honest about what it is. It does not build a speaker model —
that needs far more data than anyone will record by hand. What it does do,
and what measurably helps:

  1. Learns how Whisper actually transcribes *you* saying the wake word.
     If your "Jarvis" comes out as "Java's" or "Jervis", that spelling is
     recorded as an alias and matched thereafter.
  2. Biases decoding with an `initial_prompt` built from your own phrases,
     which nudges Whisper toward your vocabulary and phrasing.
  3. Fuzzy-matches transcripts against the command phrasings you recorded, so
     your wording maps to the right intent even when transcription is imperfect.

The profile is a JSON file you can inspect and delete.
"""
import asyncio
import difflib
import json
import logging
import os
import re
import subprocess
import tempfile
import time

logger = logging.getLogger("CineplexVoice")

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE_PATH = os.path.join(HERE, "voice_profile.json")
SAMPLE_DIR = os.path.join(HERE, "voice_samples")

MODEL_NAME = os.environ.get("JARVIS_WHISPER_MODEL", "base.en")
WAKE_CANON = "jarvis"
# What speech engines commonly produce for "Jarvis" before any training.
WAKE_SEEDS = ["jarvis", "jervis", "jarviss", "javis", "java's", "jarvace",
              "travis", "harvest", "service", "jarv", "charmless", "jarvis's"]

_model = None
_model_lock = asyncio.Lock()


def _find_ffmpeg():
    """launchd gives the bot PATH=/usr/bin:/bin:/usr/sbin:/sbin, which excludes
    Homebrew — so resolve the binary absolutely rather than trusting PATH."""
    import shutil
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg",
                 "/opt/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if os.path.exists(cand):
            return cand
    return "ffmpeg"


FFMPEG = _find_ffmpeg()


# --------------------------------------------------------------------------
# profile
# --------------------------------------------------------------------------
def _blank():
    return {"wake_aliases": [], "commands": {}, "samples": 0, "updated": None}


def load_profile():
    try:
        with open(PROFILE_PATH) as fh:
            p = json.load(fh)
            for k, v in _blank().items():
                p.setdefault(k, v)
            return p
    except Exception:
        return _blank()


def save_profile(p):
    p["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = PROFILE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(p, fh, indent=2)
    os.replace(tmp, PROFILE_PATH)


def profile_summary():
    p = load_profile()
    return {
        "samples": p.get("samples", 0),
        "wake_aliases": p.get("wake_aliases", []),
        "commands": {k: len(v) for k, v in (p.get("commands") or {}).items()},
        "updated": p.get("updated"),
        "model": MODEL_NAME,
    }


# --------------------------------------------------------------------------
# audio + model
# --------------------------------------------------------------------------
async def _to_wav(raw: bytes) -> str:
    """Browser sends webm/ogg/mp4; Whisper wants 16k mono wav."""
    src = tempfile.NamedTemporaryFile(suffix=".bin", delete=False)
    src.write(raw)
    src.close()
    dst = src.name + ".wav"
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-loglevel", "error", "-y", "-i", src.name,
        "-ar", "16000", "-ac", "1", dst,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    try:
        os.unlink(src.name)
    except Exception:
        pass
    if proc.returncode != 0 or not os.path.exists(dst):
        raise RuntimeError("audio decode failed: " + err.decode()[:200])
    return dst


async def get_model():
    global _model
    async with _model_lock:
        if _model is None:
            from faster_whisper import WhisperModel
            logger.info(f"🧠 loading Whisper '{MODEL_NAME}' (first use is slow)…")
            _model = await asyncio.to_thread(
                WhisperModel, MODEL_NAME, device="cpu", compute_type="int8")
            logger.info("🧠 Whisper ready — recognition runs offline")
    return _model


def _prompt_from_profile(p):
    """Bias decoding toward the user's own vocabulary."""
    bits = ["Jarvis"]
    for phrases in (p.get("commands") or {}).values():
        bits.extend(phrases[:3])
    bits += ["Cineplex", "Shimanto Shambhar", "Centrepoint", "Bashundhara",
             "Spider-Man", "seats", "showtime", "standing order", "alarm"]
    seen, out = set(), []
    for b in bits:
        b = b.strip()
        if b and b.lower() not in seen:
            seen.add(b.lower()); out.append(b)
    return ", ".join(out)[:900]


async def transcribe(raw: bytes) -> str:
    wav = await _to_wav(raw)
    try:
        model = await get_model()
        prof = load_profile()

        def _run():
            segs, _ = model.transcribe(
                wav, beam_size=1, language="en", vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 400},
                initial_prompt=_prompt_from_profile(prof),
                condition_on_previous_text=False)
            return " ".join(s.text for s in segs).strip()

        return await asyncio.to_thread(_run)
    finally:
        try:
            os.unlink(wav)
        except Exception:
            pass


# --------------------------------------------------------------------------
# matching
# --------------------------------------------------------------------------
def _norm(t):
    return re.sub(r"[^a-z0-9 ]", " ", (t or "").lower()).strip()


def wake_match(text):
    """(matched, remainder) — does this utterance contain the wake word?"""
    words = _norm(text).split()
    if not words:
        return False, ""
    aliases = set(WAKE_SEEDS) | set(load_profile().get("wake_aliases", []))
    for i, w in enumerate(words[:6]):          # wake word comes first
        if w in aliases:
            return True, " ".join(words[i + 1:])
        # tolerate transcription drift
        if difflib.SequenceMatcher(None, w, WAKE_CANON).ratio() >= 0.72:
            return True, " ".join(words[i + 1:])
    return False, ""


def match_trained_command(text):
    """Map an utterance onto a trained intent, if one is close enough."""
    p = load_profile()
    t = _norm(text)
    if not t:
        return None, 0.0
    best, score = None, 0.0
    for intent, phrases in (p.get("commands") or {}).items():
        for ph in phrases:
            r = difflib.SequenceMatcher(None, t, _norm(ph)).ratio()
            if r > score:
                best, score = intent, r
    return (best, score) if score >= 0.62 else (None, score)


# --------------------------------------------------------------------------
# training
# --------------------------------------------------------------------------
async def train(label: str, raw: bytes):
    """Record one sample. label 'wake' teaches the wake word, anything else
    teaches a command phrasing."""
    text = await transcribe(raw)
    p = load_profile()
    os.makedirs(SAMPLE_DIR, exist_ok=True)

    heard = _norm(text)
    if not heard:
        return {"ok": False, "heard": "", "message": "Nothing was heard — try again, closer to the mic."}

    if label == "wake":
        # Record every distinct word Whisper produced, so however your "Jarvis"
        # comes out, it is recognised next time.
        added = []
        for w in heard.split()[:3]:
            if len(w) >= 3 and w not in p["wake_aliases"]:
                p["wake_aliases"].append(w)
                added.append(w)
        p["samples"] = p.get("samples", 0) + 1
        save_profile(p)
        return {"ok": True, "heard": text, "added": added,
                "message": f"Learned: {', '.join(added) if added else 'already known'}"}

    p.setdefault("commands", {}).setdefault(label, [])
    if heard not in [_norm(x) for x in p["commands"][label]]:
        p["commands"][label].append(text.strip())
    p["samples"] = p.get("samples", 0) + 1
    save_profile(p)
    return {"ok": True, "heard": text,
            "message": f"Learned “{text.strip()}” as {label}"}


def reset_profile():
    p = _blank()
    save_profile(p)
    return p
