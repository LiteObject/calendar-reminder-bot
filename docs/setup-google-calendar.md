# Google Calendar Setup

Google Calendar sync uses OAuth and a local token file.

## 1. Create Google API Credentials

1. Open Google Cloud Console.
2. Create or select a project.
3. Enable the Google Calendar API for that project.
4. Create an **OAuth client ID** for a **Desktop app**.
5. Download the client secret JSON file.
6. Save it as `secrets/google_credentials.json` in the project root.

## 2. Generate The Token In The UI

Start the Docker container and open the local UI:

```powershell
docker compose up -d --build
```

```text
http://localhost:8765/google
```

Choose **Authorize Google**. After Google sign-in, the callback saves `secrets/google_token.json`. Use **Check Calendars** on the same page to verify access and view calendar IDs.

## 2b. Generate The Token From PowerShell

The CLI bootstrap remains available if you prefer the terminal flow.

Run the one-time auth bootstrap on the host machine:

```powershell
& ".\.env\Scripts\python.exe" .\scripts\google_auth_init.py
```

If you use a different virtual environment path, use that Python instead. The script opens a browser, asks you to sign in to Google, saves `secrets/google_token.json`, and prints the available calendar ids.

The auth script starts a temporary local callback server at `http://127.0.0.1:8080/`. Keep the terminal running until the browser approval finishes. If port `8080` is already in use, choose another port for that run:

```powershell
$env:GOOGLE_AUTH_PORT = "8090"
& ".\.env\Scripts\python.exe" .\scripts\google_auth_init.py
Remove-Item Env:\GOOGLE_AUTH_PORT
```

If you see `localhost refused to connect`, rerun the script and use the new URL it prints. That usually means the temporary callback server was no longer running when the browser redirected back.

## 3. Configure Sync

Add these values to `compose.env` or `.env`:

```dotenv
GOOGLE_SYNC_ENABLED=1
GOOGLE_SYNC_TIME=05:30
GOOGLE_LOOKAHEAD_DAYS=90
GOOGLE_CALENDAR_IDS=primary
GOOGLE_CREDENTIALS_PATH=secrets/google_credentials.json
GOOGLE_TOKEN_PATH=secrets/google_token.json
```

For multiple calendars:

```dotenv
GOOGLE_CALENDAR_IDS=primary,work@example.com,another-calendar-id@group.calendar.google.com
```

To pull from every Google calendar visible to the authorized account:

```dotenv
GOOGLE_CALENDAR_IDS=all
```

Use this carefully. It can include holiday calendars, shared calendars, and other low-signal calendars if they are visible to your Google account. If that gets noisy, switch back to explicit calendar IDs or put `[no-reminder]`, `[calendar-only]`, or `[ignore]` in event titles you do not want imported.

When the same Google invitation appears on multiple synced calendars, the bot consolidates those event copies into one reminder. It uses Google's `iCalUID` when available and falls back to matching title plus start/end time for events without an `iCalUID`.

## 4. Restart And Test

```powershell
docker compose up -d --build
```

Then in Telegram:

```text
/health
/sync
```

## Sync Rules

- Events from configured Google calendars become reminders unless the title contains `[no-reminder]`, `[calendar-only]`, or `[ignore]`.
- Existing ignored reminders stay ignored on future sync runs.
- Recurring Google events are expanded into one reminder per occurrence.
- Open synced reminders update when the Google event title, description, or start time changes.
- Open synced reminders are marked ignored if a future Google event is deleted, cancelled, or no longer appears in the synced window.
- Scheduled Google sync failures send a Telegram alert to the configured owner.
