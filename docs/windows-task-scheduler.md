# Windows Task Scheduler

Use Task Scheduler after the bot works from PowerShell.

## Create A Login Task

1. Open Task Scheduler.
2. Choose **Create Task**.
3. On **General**, name it `Calendar Reminder Bot`.
4. On **Triggers**, add `At log on`.
5. On **Actions**, add:

```text
Program/script: powershell.exe
Arguments: -ExecutionPolicy Bypass -File "C:\Users\Owner\source\repos\LiteObject\calendar-reminder-bot\scripts\run_dev.ps1"
Start in: C:\Users\Owner\source\repos\LiteObject\calendar-reminder-bot
```

6. On **Settings**, enable `Run task as soon as possible after a scheduled start is missed`.
7. Save the task.

## Reminder Timing

The Python process owns the digest and nag schedules through `APScheduler`. The Task Scheduler job only needs to keep the bot process running when Windows starts.

Configure message times in `.env`:

```text
DAILY_DIGEST_TIME=06:00
NAG_TIMES=08:00,13:00,19:00
```

Only run one instance of the bot. Multiple running instances can duplicate Telegram messages.

## Operations

For local Python runs, use the same virtual environment to run operations commands:

```powershell
$env:PYTHONPATH = "src"
& ".\.env\Scripts\python.exe" .\scripts\health_check.py
& ".\.env\Scripts\python.exe" .\scripts\backup_db.py
Remove-Item Env:\PYTHONPATH
```

If you set `LOG_FILE_PATH` in `.env`, the app also writes rotating logs to that path.
