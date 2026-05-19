# Calendar Reminder Bot Plan

## Goal

Build a local Windows 11 reminder system that consolidates actionable items from Outlook and Google Calendar, keeps reminders active until explicitly completed, and sends notifications to an Android phone through a Telegram bot.

The core idea is simple:

- Calendars describe when something happens.
- Reminder items track what still needs to be done.
- Anything actionable remains open until marked complete.

## Target User Setup

- Calendar providers: Outlook and Google Calendar
- Computer: Windows 11
- Phone: Android
- Current workflow: check multiple calendars manually in an email client each morning
- Reminder needs: fixed-date bills and other actionable items
- Desired behavior: daily calendar pull, all synced events treated as reminders unless explicitly excluded, persistent reminders, direct item entry, repeated Telegram notifications

## High-Level Architecture

```text
Google Calendar API       Microsoft Graph API
        |                         |
        v                         v
+-----------------------------------------+
| Calendar Sync Service                   |
| - Pulls selected calendars daily        |
| - Normalizes events                     |
| - Detects actionable items              |
+-----------------------------------------+
                    |
                    v
+-----------------------------------------+
| Local SQLite Database                   |
| - Source calendar events                |
| - Persistent reminder items             |
| - Completion and snooze state           |
| - Sync history                          |
+-----------------------------------------+
                    |
                    v
+-----------------------------------------+
| Reminder Engine                         |
| - Finds due, overdue, upcoming items    |
| - Sends daily digest                    |
| - Keeps nagging until complete          |
+-----------------------------------------+
                    |
                    v
+-----------------------------------------+
| Telegram Bot                            |
| - Sends reminders to Android            |
| - Supports add/list/done/snooze/sync    |
| - Restricts access to the owner         |
+-----------------------------------------+
```

## Recommended Tech Stack

- Language: Python
- Bot framework: `python-telegram-bot`
- Google Calendar: `google-api-python-client`, `google-auth-oauthlib`
- Outlook Calendar: `msal` plus Microsoft Graph API
- Database: SQLite
- Scheduling: `APScheduler`
- Date parsing: `dateparser`
- Configuration: `.env` file for local secrets
- Runtime: Windows Task Scheduler starts the app on login

## Core Concepts

### Calendar Events

Calendar events are source data. They may disappear from view after their date passes, so they should not be used as the only record for obligations.

### Reminder Items

Reminder items are the system of record. They persist until completed, even if the original calendar event is in the past.

Example:

```text
Title: Pay electric bill
Due date: 2026-05-20
Status: open
Source: Google Calendar / Bills
Reminder policy: daily_until_complete
Completed at: null
```

## MVP Scope

The first useful version should include:

1. Local SQLite database
2. Telegram bot connection
3. Owner-only bot access
4. Manual reminder creation through Telegram
5. `/list`, `/today`, `/overdue`, `/done`, `/snooze`, and `/add` commands
6. Daily morning reminder digest
7. Open reminders stay visible until completed
8. Google Calendar sync from selected calendars
9. Explicit opt-out support for calendar events that should not become reminders
10. Outlook Calendar sync is deferred for now

Current MVP direction: finish and use the Telegram plus Google workflow before starting Outlook sync.

## Calendar Sync Rules

Default behavior: every event from every enabled synced calendar becomes a persistent reminder item.

The system should use an explicit opt-out model. Events are treated as reminders unless they are marked otherwise.

Recommended opt-out options:

1. Title tags
  - `[no-reminder] Team lunch`
  - `[calendar-only] Vacation day`
  - `[ignore] Optional webinar`

2. Calendar-level exclusions
  - Disable an entire calendar if none of its events should become reminders.
  - Example: a holiday calendar or read-only public calendar.

3. Bot command exclusions
  - `/ignore 12` marks one imported reminder as ignored.
  - `/ignore-source 12` can optionally ignore future reminders from that exact source event series.

The first implementation should support title tags and manual `/ignore`. Calendar-level exclusions can be configured during setup by enabling only the calendars that should be synced.

## Sync Behavior

The sync job should run at least once per day, preferably early morning.

Suggested daily sync:

```text
Every day at 6:00 AM:
1. Pull selected Google Calendar events for the next 90 days.
2. Pull selected Outlook Calendar events for the next 90 days.
3. Normalize event data into a common shape.
4. Decide whether each event is actionable.
5. Create or update reminder items.
6. Avoid duplicate reminders for the same calendar event occurrence.
7. Send a Telegram summary if anything is due, overdue, or newly imported.
```

The sync must be idempotent. Running it repeatedly should not create duplicate reminder items.

When an event is excluded through a tag or bot command, the app should preserve that exclusion so future sync runs do not recreate it as an open reminder.

## Recurring Events

Recurring calendar events should create one reminder item per occurrence.

Example:

```text
Calendar event: Pay mortgage, repeats monthly
May occurrence: Pay mortgage, due May 1, completed May 1
June occurrence: Pay mortgage, due June 1, open
```

Completing one occurrence should not complete future occurrences.

## Reminder Policy

Default reminder behavior:

- 7 days before due date: optional early reminder
- 3 days before due date: optional early reminder
- Due date through 7 days overdue: nag multiple times per day
- More than 7 days overdue: keep the item open and include it in the daily digest until complete

Recommended nag schedule for the first week:

- Morning: 8:00 AM
- Afternoon: 1:00 PM
- Evening: 7:00 PM

For fixed bills, the most important rule is:

```text
If status is open and due date is today or earlier, keep reminding until complete.
```

Optional later behavior:

- Per-item reminder schedules
- Snooze until a chosen date/time
- Priority levels

## Telegram Bot Commands

Minimum command set:

```text
/start
/help
/add Pay electric bill May 20
/list
/today
/overdue
/upcoming
/done 4
/snooze 4 tomorrow
/delete 4
/ignore 4
/sync
```

Recommended message format:

```text
Today
1. Pay electric bill - due today
2. Renew car insurance - due today

Overdue
3. Pay credit card - overdue by 2 days

Reply with:
/done 1
/snooze 2 tomorrow
/ignore 2
/add Call dentist May 22
```

Later improvement: use Telegram inline buttons.

```text
Pay electric bill
Due: May 20

[Done] [Snooze 1 day] [Snooze 3 days]
```

## Data Model

Initial SQLite schema:

```sql
CREATE TABLE calendars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    external_calendar_id TEXT NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    actionable_mode TEXT NOT NULL DEFAULT 'calendar',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(provider, external_calendar_id)
);

CREATE TABLE source_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    external_event_id TEXT NOT NULL,
    calendar_id INTEGER NOT NULL,
    occurrence_id TEXT,
    title TEXT NOT NULL,
    description TEXT,
    start_at TEXT NOT NULL,
    end_at TEXT,
    is_recurring INTEGER NOT NULL DEFAULT 0,
    last_seen_at TEXT NOT NULL,
    raw_json TEXT,
    FOREIGN KEY(calendar_id) REFERENCES calendars(id),
    UNIQUE(provider, external_event_id, occurrence_id)
);

CREATE TABLE reminder_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    notes TEXT,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    source_event_id INTEGER,
    source_provider TEXT,
    created_via TEXT NOT NULL,
    reminder_policy TEXT NOT NULL DEFAULT 'daily_until_complete',
    snoozed_until TEXT,
    completed_at TEXT,
    last_reminded_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(source_event_id) REFERENCES source_events(id)
);

  -- Suggested reminder item statuses:
  -- open, complete, snoozed, ignored

CREATE TABLE telegram_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_item_id INTEGER,
    telegram_message_id TEXT,
    sent_at TEXT NOT NULL,
    FOREIGN KEY(reminder_item_id) REFERENCES reminder_items(id)
);

CREATE TABLE sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    message TEXT
);
```

## Security Requirements

The bot should only respond to the owner.

Required controls:

- Store Telegram bot token in `.env` or Windows Credential Manager.
- Store Google and Microsoft OAuth tokens locally.
- Restrict bot commands to a single allowed Telegram user ID.
- Ignore messages from unknown users.
- Avoid logging sensitive calendar details unless debugging is enabled.
- Keep SQLite database local.

Example access rule:

```python
if update.effective_user.id != settings.allowed_telegram_user_id:
    return
```

## Local Runtime Plan

For the first version:

1. Install Python on Windows 11.
2. Create a virtual environment in the project folder.
3. Install dependencies from `requirements.txt`.
4. Configure `.env` with Telegram, Google, and Microsoft settings.
5. Run the app manually during development.
6. Add a Windows Task Scheduler entry to start the app on login and at scheduled reminder times.
7. Enable Task Scheduler's "Run task as soon as possible after a scheduled start is missed" option so missed runs are attempted when the machine is on again.

Later options:

- Package as a Windows service
- Add a tray icon
- Add a local web dashboard
- Run on an always-on mini PC or cloud host if the Windows machine is not always available

## Proposed Project Structure

```text
calendar-reminder-bot/
  README.md
  .env.example
  requirements.txt
  src/
    calendar_reminder_bot/
      __init__.py
      app.py
      config.py
      db.py
      models.py
      reminder_engine.py
      telegram_bot.py
      calendar_sync/
        __init__.py
        google_calendar.py
        outlook_calendar.py
        normalizer.py
        rules.py
  scripts/
    init_db.py
    run_dev.ps1
  docs/
    setup-telegram.md
    setup-google-calendar.md
    setup-outlook-calendar.md
```

## Build Phases

### Phase 1: Manual Reminder Bot

Deliverables:

- SQLite database setup
- Telegram bot startup
- Owner-only access
- Manual `/add`
- `/list`, `/today`, `/overdue`, `/done`, `/snooze`, `/ignore`
- Daily reminder digest
- Multiple daily nag reminders for due and recently overdue items

This phase proves the persistent reminder behavior before calendar integrations are added.

### Phase 2: Google Calendar Sync - Complete

Deliverables:

- [x] Google OAuth setup
- [x] List available calendars
- [x] Select actionable calendars
- [x] Pull future events
- [x] Convert actionable events into reminder items
- [x] Avoid duplicates

Completed notes:

- Google sync supports selected calendar IDs and `GOOGLE_CALENDAR_IDS=all`.
- Calendar events become reminders unless excluded with `[no-reminder]`, `[calendar-only]`, or `[ignore]`.
- Duplicate Google invitations across calendars are consolidated into one reminder.
- `/sync` and scheduled Google sync both use the same sync service.

### Phase 3: Outlook Calendar Sync - Deferred

Status: intentionally skipped for now. Do not start Microsoft Graph or Outlook OAuth work until this phase is explicitly resumed.

Deliverables:

- Microsoft Graph OAuth setup
- List Outlook calendars
- Select actionable calendars
- Pull future events
- Convert actionable events into reminder items
- Avoid duplicates

### Phase 4: Recurrence and Polish - Complete

Deliverables:

- [x] Better recurring event handling
- [x] Update reminders when source events change
- [x] Handle deleted source events safely
- [x] Telegram inline buttons
- [x] Better natural language parsing
- [x] Error alerts through Telegram

Completed notes:

- Google recurring events are expanded into one reminder per occurrence, including a fallback occurrence key for recurring instances that lack `originalStartTime`.
- Open and snoozed synced reminders follow Google event title, description, and start-time changes without reopening completed or ignored reminders.
- Future synced reminders are marked ignored when their source Google event is cancelled, deleted, or missing from the synced window.
- Telegram inline buttons are available on reminder cards.
- `/add` supports explicit separators like `|`, `--`, `@`, `due`, `by`, `on`, and `at`; `/snooze` supports compact durations like `2h`, `3d`, and `1w`.
- Scheduled Google sync failures send Telegram alerts to the configured owner.

### Phase 5: Local Operations - Complete

Deliverables:

- [x] Windows Task Scheduler setup guide
- [x] Logging
- [x] Backup/export command
- [x] Health check command
- [x] Optional local dashboard decision

Completed notes:

- Docker remains the recommended runtime; Windows Task Scheduler guidance is documented for local Python runs.
- Logs go to the console and optionally to a rotating file through `LOG_FILE_PATH`, `LOG_MAX_BYTES`, and `LOG_BACKUP_COUNT`.
- `/backup` creates a live SQLite backup and sends it to the configured Telegram owner.
- `/export` creates a JSON export of the main database tables and sends it to the configured Telegram owner.
- `scripts/backup_db.py` creates both a SQLite backup and JSON export from the command line.
- `/health` and `scripts/health_check.py` report database, backup, log, reminder, and Google sync status.
- A local dashboard was initially deferred, then implemented as a Docker-local management UI after the core phases were complete.

### Post-Phase Docker Web UI - Complete

Deliverables:

- [x] Local Docker UI for reminder management
- [x] Settings editor for non-secret `compose.env` values
- [x] Operations controls for health, sync, backup, and export
- [x] Localhost-only Docker port binding
- [x] Optional Basic Auth through `WEB_UI_TOKEN`

Completed notes:

- Docker exposes the UI at `http://localhost:8765` through a host-local port binding.
- The UI reuses existing reminder, sync, backup, export, and health logic.
- Settings edits are written to mounted `compose.env`; a container restart is required to apply runtime changes.
- Sensitive values such as Telegram bot tokens and Google OAuth token contents are not editable in the UI.

## Confirmed Design Decisions

1. Treat all events from enabled synced calendars as reminders unless explicitly excluded.
2. Nag multiple times per day for one week when an item is due or overdue.
3. Track completion only inside this app; do not update the original calendar event.
4. Run locally on Windows 11 whenever the machine is on or wakes up.

Recommended starting decisions:

- Use `[no-reminder]`, `[calendar-only]`, or `[ignore]` in calendar titles for explicit opt-out.
- Use `/ignore <id>` in Telegram to stop tracking an imported item.
- Use three daily nag windows: morning, afternoon, and evening.
- Keep overdue items in the daily digest after the one-week high-frequency nag window ends.
- Configure Windows Task Scheduler to run at login, at reminder times, and as soon as possible after missed runs.

## Definition of Done for MVP

The MVP is done when:

- The app runs locally on Windows 11.
- Telegram messages reach the Android phone.
- A reminder can be added directly through Telegram.
- Open reminders appear in `/list`.
- Due and overdue reminders are sent daily.
- Due and recently overdue reminders nag multiple times per day for one week.
- A reminder remains open after its due date.
- `/done <id>` marks an item complete and stops future reminders.
- `/ignore <id>` marks an item as ignored and stops future reminders without marking it complete.
- Calendar sync can create reminders from at least one selected calendar source.
