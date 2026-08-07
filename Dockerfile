# Playwright needs a real Chromium and its system libraries, which is most of
# what this image is. `--with-deps` pulls the correct apt packages for the base
# distro, and works on both x86_64 and the arm64 you get from Oracle's free
# Ampere instances.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=Asia/Dhaka

WORKDIR /app

# Dependencies first, so editing the bot doesn't reinstall Chromium every build.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY telegram_bot.py dashboard.py voice.py public_watch.py ./
COPY static/ ./static/

# faster-whisper is in requirements for the desktop build; the voice assistant
# needs a microphone and a browser, so it is dead weight on a server. It stays
# installed but nothing starts it.

# A live process is not a working one. The bot writes heartbeat.json every 60s;
# if that stops, the container is wedged and Docker should replace it rather
# than leave a silent bot watching nothing.
HEALTHCHECK --interval=2m --timeout=15s --start-period=3m --retries=3 \
  CMD python -c "import json,sys,datetime as d; \
h=json.load(open('/app/heartbeat.json')); \
age=(d.datetime.now()-d.datetime.fromisoformat(h['last_tick'])).total_seconds(); \
sys.exit(0 if age < 300 else 1)"

CMD ["python", "-u", "telegram_bot.py"]
