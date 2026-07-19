# Docker Web UI

The Docker runtime includes a local management UI for reminders, Google auth, and admin tasks.

## Open The UI

Start or rebuild the container:

```powershell
docker compose up -d --build
```

Open:

```text
http://localhost:8765
```

The compose file binds the port to `127.0.0.1`, so it is only reachable from this Windows machine by default.

## What It Can Do

- View open, due today, overdue, and upcoming reminder counts.
- Add reminders with the same parser used by Telegram.
- Edit reminder title, due date, and notes, or mark reminders done, snooze, ignore, or delete. Deletes require confirmation and can be reversed with the immediate Undo action.
- Review duplicate reminder groups and delete extra rows with the same confirmation and Undo flow.
- Authorize Google Calendar and check available calendar IDs.
- Use the Admin page to run Google sync, create SQLite backups, and export JSON.
- Download generated backup/export files from Admin.
- View health and runtime status from Admin.
- Edit non-secret settings in `compose.env` from Admin.

## Duplicates

The Duplicates page groups open and snoozed reminders with the same normalized title and local due date. The first row is kept by default, preferring snoozed reminders over open reminders, then older reminders over newer reminders. Extra rows can be removed with the Delete button.

Google sync also checks for matching existing reminders before creating a new reminder, including title/date matches when a calendar-specific event ID differs. Soft-deleted reminders are excluded from that matching so a later calendar import can recreate them.

## Google Authorization

The Google page shows whether the credentials file and token file are present. After saving the Google OAuth client JSON at `secrets/google_credentials.json`, open the Google page and choose **Authorize Google**. The browser will send you through Google sign-in and return to the UI callback, which saves `secrets/google_token.json`.

After authorization, choose **Check Calendars** to verify access and see calendar IDs for `GOOGLE_CALENDAR_IDS`.

## Admin

The Admin page combines operations, health, runtime details, and settings. It edits non-secret settings only when `WEB_UI_CONFIG_PATH` points to a writable configuration file; otherwise it shows the current runtime values as read-only. It does not expose Telegram bot tokens or Google OAuth token contents.

Most settings are read only at container startup. After saving settings in the UI, restart the container:

```powershell
docker compose up -d --force-recreate
```

Editable settings include timezone, digest/nag times, Google sync settings, backup/log paths, and web UI options. The same page can run sync, create backups/exports, and show a health report.

## Optional Authentication

The UI is local-only by default. To add Basic Auth, set a token in `compose.env`:

```dotenv
WEB_UI_TOKEN=choose-a-local-password
```

Restart the container. When prompted by the browser, use:

```text
Username: admin
Password: the WEB_UI_TOKEN value
```

## Disable The UI

Set this in `compose.env`:

```dotenv
WEB_UI_ENABLED=0
```

Restart the container:

```powershell
docker compose up -d --force-recreate
```

## Port

The default host URL is `http://localhost:8765`. The compose port mapping is intentionally fixed to localhost. If port `8765` conflicts with another local app, change the `ports` mapping in `docker-compose.yml` and restart the container.

## Security Notes

- Keep the UI bound to localhost unless you add stronger network controls.
- Keep `compose.env`, `data`, and `secrets` private.
- The UI can modify reminders and create exports, so treat browser access as owner access.