from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .config import Settings
from .db import ReminderRepository
from .models import to_storage_datetime
from .reminder_engine import ReminderEngine

EXPORT_TABLES: Sequence[str] = (
    "calendars",
    "source_events",
    "reminder_items",
    "telegram_messages",
    "sync_runs",
)


class OperationsError(RuntimeError):
    pass


def create_database_backup(
    database_path: Path,
    backup_dir: Path,
    now: datetime | None = None,
) -> Path:
    source_path = Path(database_path)
    if not source_path.is_file():
        raise OperationsError(f"Database file does not exist: {source_path}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"reminders-{_timestamp(now)}.sqlite3"
    try:
        with sqlite3.connect(source_path) as source:
            with sqlite3.connect(backup_path) as target:
                source.backup(target)
    except sqlite3.Error as exc:
        raise OperationsError(f"Could not create database backup: {exc}") from exc
    return backup_path


def export_database_json(
    database_path: Path,
    export_dir: Path,
    now: datetime | None = None,
) -> Path:
    source_path = Path(database_path)
    if not source_path.is_file():
        raise OperationsError(f"Database file does not exist: {source_path}")

    export_dir.mkdir(parents=True, exist_ok=True)
    export_path = export_dir / f"reminders-{_timestamp(now)}.json"
    try:
        with sqlite3.connect(source_path) as connection:
            connection.row_factory = sqlite3.Row
            payload: dict[str, Any] = {
                "exported_at": to_storage_datetime(_utc_now(now)),
                "database_path": str(source_path),
                "tables": {
                    table: [
                        dict(row)
                        for row in connection.execute(f"SELECT * FROM {table}")
                    ]
                    for table in EXPORT_TABLES
                },
            }
    except sqlite3.Error as exc:
        raise OperationsError(f"Could not export database: {exc}") from exc

    export_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return export_path


def build_health_report(
    settings: Settings,
    repository: ReminderRepository,
    scheduler_state: str | None = None,
    now: datetime | None = None,
) -> str:
    engine = ReminderEngine(repository, settings.timezone)
    now = now or engine.now()
    start, end = engine.local_day_bounds(now)
    lines = [
        "Health",
        f"Checked: {now.astimezone(settings.timezone).strftime('%Y-%m-%d %H:%M')}",
    ]
    if scheduler_state:
        lines.append(f"Scheduler: {scheduler_state}")
    lines.extend(
        [
            f"Database: {settings.database_path}",
            f"Database exists: {'yes' if settings.database_path.is_file() else 'no'}",
            f"Backup dir: {settings.backup_dir}",
            f"Log file: {settings.log_file_path if settings.log_file_path else 'console only'}",
            f"Open reminders: {len(repository.list_active(now))}",
            f"Due today: {len(repository.list_today(start, end))}",
            f"Overdue: {len(repository.list_overdue(start))}",
            *_google_health_lines(settings, repository),
        ]
    )
    return "\n".join(lines)


def _google_health_lines(
    settings: Settings,
    repository: ReminderRepository,
) -> list[str]:
    if not settings.google_sync_enabled:
        return ["Google sync: disabled"]

    missing = settings.google_sync_missing()
    if missing:
        return [
            "Google sync: not ready",
            f"Missing: {'; '.join(missing)}",
        ]

    lines = [
        f"Google sync: ready ({len(settings.google_calendar_ids)} calendar(s))",
        f"Google sync time: {settings.google_sync_time.strftime('%H:%M')}",
    ]
    last_run = repository.get_last_sync_run("google")
    if last_run:
        lines.append(
            f"Last Google sync: {last_run.get('status', 'unknown')} at {_format_storage_time(settings, last_run.get('finished_at'))}"
        )
    return lines


def _format_storage_time(settings: Settings, value: object) -> str:
    if not isinstance(value, str) or not value:
        return "n/a"
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(settings.timezone).strftime("%Y-%m-%d %H:%M")


def _timestamp(now: datetime | None = None) -> str:
    return _utc_now(now).strftime("%Y%m%d-%H%M%S")


def _utc_now(now: datetime | None = None) -> datetime:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
