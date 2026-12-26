FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data

WORKDIR /app

COPY requirements.lock ./
RUN pip install -r requirements.lock

COPY alembic.ini LICENSE ./
# Includes branding/assets (icons, Latin WOFF2 fonts and their OFL licenses).
COPY redlyn ./redlyn

# Run as a plain user. /data is created here so a new named volume inherits its owner.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin redlyn \
    && mkdir -p /data \
    && chown redlyn:redlyn /data
USER redlyn
VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4)"]

# Bring the database up to date, then serve. One process: SQLite has one writer anyway,
# and the rate limiter and job scheduler live in memory.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn --factory redlyn.main:create_app --host 0.0.0.0 --port 8080 --proxy-headers"]
