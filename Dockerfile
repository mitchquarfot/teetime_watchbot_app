FROM python:3.11-slim@sha256:a630a63cdb314e2d138a2fca3e375e319e8568346ffafac5b980f888630ac4f1

ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libnss3 libnspr4 libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 \
        libcups2 libdrm2 libxkbcommon0 libatspi2.0-0 libxcomposite1 \
        libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 \
        libcairo2 libasound2 && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && \
    playwright install chromium --with-deps

COPY . .

RUN groupadd --gid 10001 app && \
    useradd --uid 10001 --gid app --create-home app && \
    chown -R app:app /app /ms-playwright

ENV PYTHONUNBUFFERED=1

USER 10001:10001

HEALTHCHECK --interval=1m --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import pathlib,time,sys; p=pathlib.Path('/tmp/commonground-bot.heartbeat'); sys.exit(0 if p.exists() and time.time()-p.stat().st_mtime < 1200 else 1)"

ENTRYPOINT ["python", "main.py"]
CMD ["monitor"]
