# Local Operations

The bot can be operated either from Telegram or from command-line scripts. Docker is the recommended runtime, but the scripts also work with local Python.

## Health Checks

In Telegram:

```text
/health
```

In Docker:

```powershell
docker compose exec -T calendar-reminder-bot python scripts/health_check.py
```

Locally:

```powershell
$env:PYTHONPATH = "src"
& ".\.env\Scripts\python.exe" .\scripts\health_check.py
Remove-Item Env:\PYTHONPATH
```

The health report includes database status, reminder counts, backup location, log location, and Google sync status.

## Backups And Exports

In Telegram:

```text
/backup
/export
```

`/backup` creates a SQLite copy of the live database. `/export` creates a JSON export of the main tables. Both commands save the file under `BACKUP_DIR` and send it back to the configured Telegram owner.

In Docker:

```powershell
docker compose exec -T calendar-reminder-bot python scripts/backup_db.py
```

Locally:

```powershell
$env:PYTHONPATH = "src"
& ".\.env\Scripts\python.exe" .\scripts\backup_db.py
Remove-Item Env:\PYTHONPATH
```

Recommended Docker paths:

```dotenv
BACKUP_DIR=/data/backups
LOG_FILE_PATH=/data/logs/calendar-reminder-bot.log
```

Recommended local paths:

```dotenv
BACKUP_DIR=data/backups
LOG_FILE_PATH=data/logs/calendar-reminder-bot.log
```

The `data` folder is ignored by Git and should stay local because it contains reminder details.

## Logging

Logs always go to the console. Set `LOG_FILE_PATH` to also write rotating file logs:

```dotenv
LOG_LEVEL=INFO
LOG_FILE_PATH=/data/logs/calendar-reminder-bot.log
LOG_MAX_BYTES=1048576
LOG_BACKUP_COUNT=3
```

For Docker console logs:

```powershell
docker compose logs -f calendar-reminder-bot
```

## Windows Task Scheduler

Docker does not need Windows Task Scheduler because the compose service uses `restart: unless-stopped`. Use [docs/windows-task-scheduler.md](windows-task-scheduler.md) only for local Python runs.

## Web UI

The Docker runtime includes a local web UI at `http://localhost:8765`. It can manage reminders, review duplicate groups, and use the Admin page to run sync, create backups/exports, show health, and edit non-secret settings in `compose.env`.

See [web-ui.md](web-ui.md) for details.