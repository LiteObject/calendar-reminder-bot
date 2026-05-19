FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    DATABASE_PATH=/data/reminders.sqlite3 \
    WEB_UI_ENABLED=1 \
    WEB_UI_HOST=0.0.0.0 \
    WEB_UI_PORT=8765 \
    WEB_UI_CONFIG_PATH=/app/compose.env

WORKDIR /app

RUN adduser -D -h /home/appuser -s /sbin/nologin appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /data

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY scripts ./scripts

USER appuser

CMD ["python", "-m", "calendar_reminder_bot.app"]
