# Calendar Reminder Bot

This is a local reminder bot backed by SQLite and controlled through Telegram. It supports manually adding reminders, listing open work, completing, snoozing, ignoring, deleting, Google Calendar sync, a morning digest, and repeated nag reminders for due or recently overdue items.

Google Calendar sync is available when configured. Outlook sync remains planned for a later phase.

## Features

- Local SQLite database initialized from the planned schema
- Owner-only Telegram access
- `/start`, `/add`, `/list`, `/today`, `/overdue`, `/upcoming`, `/health`, `/done`, `/snooze`, `/delete`, `/ignore`, `/sync`, `/help`
- `/backup` creates and sends a SQLite backup; `/export` creates and sends a JSON export
- Inline Telegram buttons for `Done`, `Snooze 1 day`, `Snooze 3 days`, and `Ignore`
- Google Calendar sync through `/sync` and an optional daily scheduled sync
- Google sync deduplicates matching events across calendars and existing reminders
- Synced reminders update when Google event title or time changes
- Future reminders are ignored if their synced Google event is deleted or cancelled
- Daily digest for due and overdue reminders
- Configurable nag times for items due today through seven days overdue
- Snoozed reminders pause nags until the snooze expires
- Open reminders remain visible until completed, ignored, or deleted
- Scheduled Google sync failures send a Telegram alert to the configured owner
- Local Docker web UI for reminder management, duplicate cleanup, Google auth, and Admin controls

## Telegram Bot Setup

The app talks to Telegram through a bot token and restricts commands to one allowed Telegram user id.

1. Open Telegram and start a chat with `@BotFather`.
2. Send `/newbot`.
3. Choose a display name, such as `Calendar Reminder Bot`.
4. Choose a bot username ending in `bot`, such as `my_calendar_reminder_bot`.
5. Copy the token BotFather gives you. It looks like `123456789:AA...` and should be kept private.
6. Open Telegram and message `@userinfobot`.
7. Copy your numeric user id from its response.

For Docker, copy the container env template and fill in the token and user id:

```powershell
Copy-Item .\compose.env.example .\compose.env
notepad .\compose.env
```

Use this shape:

```env
TELEGRAM_BOT_TOKEN=your-token-from-botfather
ALLOWED_TELEGRAM_USER_ID=your-numeric-telegram-user-id
LOCAL_TIMEZONE=America/New_York
DAILY_DIGEST_TIME=06:00
NAG_TIMES=08:00,13:00,19:00
LOG_LEVEL=INFO
LOG_FILE_PATH=/data/logs/calendar-reminder-bot.log
LOG_MAX_BYTES=1048576
LOG_BACKUP_COUNT=3
BACKUP_DIR=/data/backups
WEB_UI_ENABLED=1
WEB_UI_PORT=8765
WEB_UI_TOKEN=
GOOGLE_SYNC_ENABLED=0
GOOGLE_SYNC_TIME=05:30
GOOGLE_LOOKAHEAD_DAYS=90
GOOGLE_CALENDAR_IDS=primary
GOOGLE_CREDENTIALS_PATH=secrets/google_credentials.json
GOOGLE_TOKEN_PATH=secrets/google_token.json
```

Docker Compose fixes `DATABASE_PATH=/data/reminders.sqlite3` for the container, and the image sets `WEB_UI_CONFIG_PATH=/app/compose.env` so the Admin page can edit non-secret settings in `compose.env`.

Set `GOOGLE_CALENDAR_IDS=all` to sync every Google calendar visible to the authorized account.
If the same Google invitation appears on more than one synced calendar, the bot consolidates those copies into one reminder.

Before scheduled messages can reach you, open a direct chat with your new bot and send:

```text
/start
```

Telegram does not allow bots to initiate direct conversations until you start the chat first. The app silently ignores commands from any Telegram user whose id does not match `ALLOWED_TELEGRAM_USER_ID`.

Once the bot is running, reminder messages sent by `/add`, `/list`, `/today`, `/overdue`, `/upcoming`, and scheduled reminders include inline action buttons so you can manage items without typing commands.

## Docker Setup

Docker is the recommended runtime if you want the bot to run independently of a Windows login session. Telegram polling is outbound-only, so the container does not need any exposed ports.

1. Complete the Telegram bot setup above.
2. Start the bot:

```powershell
docker compose up -d --build
```

3. Watch logs:

```powershell
docker compose logs -f calendar-reminder-bot
```

SQLite data is persisted in the host `data` folder. See [docs/docker.md](docs/docker.md) for more container runtime details.

For Google Calendar OAuth setup and calendar IDs, see [docs/setup-google-calendar.md](docs/setup-google-calendar.md).

## Docker Web UI

The Docker runtime exposes a local management UI at:

```text
http://localhost:8765
```

The UI is bound to `127.0.0.1` on the host, so it is only reachable from this computer by default. It can list and manage reminders, help authorize Google Calendar, and use the Admin page to run sync, create backups/exports, show health, and edit non-secret settings in `compose.env`. Settings changes require a container restart:

```powershell
docker compose up -d --force-recreate
```

For optional Basic Auth, set `WEB_UI_TOKEN` in `compose.env`; use username `admin` and that token as the password. See [docs/web-ui.md](docs/web-ui.md) for details.

## Local Python Setup

1. Complete the Telegram bot setup above.
2. Create `.env` from `.env.example` and fill in the same token, allowed user id, and timezone. The template also includes local-only settings such as `DATABASE_PATH`, `WEB_UI_HOST`, and `WEB_UI_CONFIG_PATH=.env` if you want the local web UI Admin page to edit non-secret settings.
3. From PowerShell, run:

```powershell
.\scripts\run_dev.ps1
```

The script creates `.venv`, installs dependencies, sets `PYTHONPATH`, and starts the bot.

If `.env` already exists as a virtual environment directory, remove that directory or recreate the virtual environment as `.venv` before using local Python setup. Docker uses `compose.env`, so it is not affected by that conflict.

## Manual Database Initialization

The app initializes the database on startup. To initialize it without starting Telegram polling, run:

```powershell
$env:PYTHONPATH = "src"
python .\scripts\init_db.py
```

## Example Commands

```text
/add Pay electric bill May 20
/add Pay electric bill | May 20 5pm
/add Submit report due Friday
/add Renew car insurance tomorrow
/list
/today
/overdue
/health
/backup
/export
/done 4
/snooze 5 tomorrow
/ignore 6
/sync
```

If you prefer not to type follow-up commands, use the inline buttons shown under reminder cards in Telegram.

Date parsing is intentionally friendly, but simple phrases work best. Use `|`, `--`, `@`, `due`, `by`, `on`, or `at` to separate the reminder title from the date when a message is ambiguous. If no time is included, new reminders default to 9:00 AM and snoozes default to 8:00 AM in `LOCAL_TIMEZONE`. Snooze also accepts compact durations like `/snooze 5 2h`, `/snooze 5 3d`, and `/snooze 5 1w`.

## Runtime Notes

- Keep `.env`, `compose.env`, and `data/reminders.sqlite3` local; they are ignored by Git and may contain machine-specific or secret configuration.
- Keep `secrets/google_credentials.json` and `secrets/google_token.json` local; both are ignored by Git.
- Telegram scheduled messages require that the user has started a chat with the bot at least once.
- The app uses long polling, so only one instance should be running at a time.
- Docker uses `restart: unless-stopped` instead of Windows Task Scheduler.
- See [docs/windows-task-scheduler.md](docs/windows-task-scheduler.md) only if you choose the local Python runtime.
- See [docs/operations.md](docs/operations.md) for backup, export, health check, and logging commands.
- See [docs/web-ui.md](docs/web-ui.md) for the local Docker management UI.
