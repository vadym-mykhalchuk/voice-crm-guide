# Names the Debian release because each Playwright version supports only certain ones.
FROM python:3.11-slim-trixie
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/browsers
WORKDIR /srv
# Playwright's bundled Node.js does not start without libatomic1, so "playwright install" cannot add it by itself.
# tini clears up the processes a closed Chromium leaves behind.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 tini && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*
COPY app app
RUN useradd --create-home guide
USER guide
ENTRYPOINT ["tini", "--"]
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --ws-max-size 65536"]
