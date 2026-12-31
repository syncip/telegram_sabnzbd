FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data \
    PUID=1000 PGID=1000
WORKDIR /app

# ffmpeg: 🎧 listening in; calibre (ebook-convert): 📚 books in the format the user wants
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg calibre && rm -rf /var/lib/apt/lists/*
ENV QT_QPA_PLATFORM=offscreen QTWEBENGINE_CHROMIUM_FLAGS=--no-sandbox

COPY requirements.txt .
# Patient with flaky networks (Unraid): longer timeout, more retries.
RUN pip install --no-cache-dir --timeout 60 --retries 10 -r requirements.txt

COPY arrbot ./arrbot
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /data

VOLUME /data
EXPOSE 8765

# The page answers (WEB=0: only Telegram, nothing to ask).
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s CMD ["python", "-c", "import os, sys, urllib.request as u; \
os.environ.get('WEB', '1').lower() in ('0', 'false', 'nein', 'aus', 'off', 'no') and sys.exit(0); \
u.urlopen('http://127.0.0.1:' + (os.environ.get('WEB_PORT') or '8765') + '/static/icon.svg', timeout=8)"]

# Starts as root only to fix ownership of /data, then runs everything as PUID:PGID.
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "arrbot"]
