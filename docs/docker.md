# Docker Runtime

The bot can run as a long-lived Docker container. Telegram uses outbound long polling, so no inbound ports are required.

## Setup

1. Install Docker Desktop.
2. Copy `compose.env.example` to `compose.env`.
3. Fill in `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_USER_ID`, and `LOCAL_TIMEZONE`.
4. Start the bot:

```powershell
docker compose up -d --build
```

5. View logs:

```powershell
docker compose logs -f calendar-reminder-bot
```

If `LOG_FILE_PATH` is set in `compose.env`, logs are also written inside the mounted `data` folder.

6. Stop the bot:

```powershell
docker compose down
```

## Data Persistence

SQLite data is stored in the host `data` folder and mounted into the container at `/data`.

The compose file sets:

```text
DATABASE_PATH=/data/reminders.sqlite3
```

The compose file also mounts `compose.env` into the container so the local web UI can edit non-secret settings.

Keep `compose.env` and `data/reminders.sqlite3` private. Both are ignored by Git.

## Initialize The Database

The app creates the database on startup. You can also initialize it explicitly:

```powershell
docker compose run --rm calendar-reminder-bot python scripts/init_db.py
```

## Operations

Run a health check:

```powershell
docker compose exec -T calendar-reminder-bot python scripts/health_check.py
```

Create a SQLite backup and JSON export:

```powershell
docker compose exec -T calendar-reminder-bot python scripts/backup_db.py
```

From Telegram, `/health`, `/backup`, and `/export` expose the same operational checks to the configured owner.

## Web UI

Docker exposes the local management UI on the host only:

```text
http://localhost:8765
```

The UI can manage reminders and use the Admin page to run operations or edit non-secret settings in `compose.env`. Restart the container after changing settings:

```powershell
docker compose up -d --force-recreate
```

For optional Basic Auth, set `WEB_UI_TOKEN` in `compose.env`. See [web-ui.md](web-ui.md) for the full UI guide.

## Notes

- Start a Telegram chat with the bot and send `/start` before scheduled messages can reach you.
- Run only one bot instance at a time, whether local or Docker, because multiple pollers can duplicate messages.
- Docker does not need Windows Task Scheduler; `restart: unless-stopped` restarts the container when Docker starts.
- If `.env` already exists as a virtual environment directory, leave it alone for Docker and use `compose.env` for container configuration.
