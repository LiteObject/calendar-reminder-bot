from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterable, Sequence

from .calendar_sync.normalizer import NormalizedCalendarEvent
from .models import ReminderItem, from_storage_datetime, to_storage_datetime

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS calendars (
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

CREATE TABLE IF NOT EXISTS source_events (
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

CREATE TABLE IF NOT EXISTS reminder_items (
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

CREATE TABLE IF NOT EXISTS deleted_reminders (
    reminder_id INTEGER PRIMARY KEY,
    previous_status TEXT NOT NULL,
    previous_snoozed_until TEXT,
    deleted_at TEXT NOT NULL,
    FOREIGN KEY(reminder_id) REFERENCES reminder_items(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS telegram_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_item_id INTEGER,
    telegram_message_id TEXT,
    sent_at TEXT NOT NULL,
    FOREIGN KEY(reminder_item_id) REFERENCES reminder_items(id)
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    message TEXT
);

CREATE INDEX IF NOT EXISTS idx_reminder_items_status_due
ON reminder_items(status, due_at);

CREATE INDEX IF NOT EXISTS idx_reminder_items_snooze
ON reminder_items(status, snoozed_until);
"""


class ReminderRepository:
    def __init__(self, database_path: Path | str) -> None:
        self.database_path = Path(database_path)

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA_SQL)

    def upsert_calendar(
        self,
        provider: str,
        external_calendar_id: str,
        name: str,
        now: datetime,
    ) -> int:
        now = _coerce_now(now)
        now_text = to_storage_datetime(now)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id FROM calendars
                WHERE provider = ? AND external_calendar_id = ?
                """,
                (provider, external_calendar_id),
            ).fetchone()
            if row:
                connection.execute(
                    """
                    UPDATE calendars
                    SET name = ?, enabled = 1, actionable_mode = 'calendar', updated_at = ?
                    WHERE id = ?
                    """,
                    (name, now_text, int(row["id"])),
                )
                return int(row["id"])
            cursor = connection.execute(
                """
                INSERT INTO calendars (
                    provider, external_calendar_id, name, enabled, actionable_mode, created_at, updated_at
                )
                VALUES (?, ?, ?, 1, 'calendar', ?, ?)
                """,
                (provider, external_calendar_id, name, now_text, now_text),
            )
            return int(cursor.lastrowid)

    def upsert_source_event(
        self,
        event: NormalizedCalendarEvent,
        calendar_id: int,
        raw_json: str,
        now: datetime,
    ) -> int:
        now = _coerce_now(now)
        now_text = to_storage_datetime(now)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id FROM source_events
                WHERE provider = ?
                  AND external_event_id = ?
                  AND ((occurrence_id IS NULL AND ? IS NULL) OR occurrence_id = ?)
                """,
                (
                    event.provider,
                    event.external_event_id,
                    event.occurrence_id,
                    event.occurrence_id,
                ),
            ).fetchone()
            values = (
                calendar_id,
                event.title,
                event.description,
                to_storage_datetime(event.start_at),
                to_storage_datetime(event.end_at),
                1 if event.is_recurring else 0,
                now_text,
                raw_json,
            )
            if row:
                connection.execute(
                    """
                    UPDATE source_events
                    SET calendar_id = ?, title = ?, description = ?, start_at = ?, end_at = ?,
                        is_recurring = ?, last_seen_at = ?, raw_json = ?
                    WHERE id = ?
                    """,
                    (*values, int(row["id"])),
                )
                return int(row["id"])
            cursor = connection.execute(
                """
                INSERT INTO source_events (
                    provider, external_event_id, calendar_id, occurrence_id, title, description,
                    start_at, end_at, is_recurring, last_seen_at, raw_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.provider,
                    event.external_event_id,
                    calendar_id,
                    event.occurrence_id,
                    event.title,
                    event.description,
                    to_storage_datetime(event.start_at),
                    to_storage_datetime(event.end_at),
                    1 if event.is_recurring else 0,
                    now_text,
                    raw_json,
                ),
            )
            return int(cursor.lastrowid)

    def get_reminder_by_source_event(self, source_event_id: int) -> ReminderItem | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM reminder_items
                WHERE source_event_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (source_event_id,),
            ).fetchone()
        return _row_to_item(row) if row else None

    def get_duplicate_synced_reminder(
        self,
        *,
        provider: str,
        source_event_id: int,
        ical_uid: str | None,
        title: str,
        start_at: datetime,
        occurrence_id: str | None,
    ) -> ReminderItem | None:
        ical_uid = _clean_optional_text(ical_uid)
        if ical_uid:
            reminder = self._find_duplicate_by_ical_uid(
                provider=provider,
                source_event_id=source_event_id,
                ical_uid=ical_uid,
                start_at=start_at,
                occurrence_id=occurrence_id,
            )
            if reminder is not None:
                return reminder

        return self._find_duplicate_by_title_time(
            provider=provider,
            source_event_id=source_event_id,
            title=title,
            start_at=start_at,
        )

    def add_synced_reminder(
        self,
        title: str,
        due_at: datetime,
        source_event_id: int,
        source_provider: str,
        notes: str | None = None,
        created_via: str = "google_sync",
        now: datetime | None = None,
    ) -> ReminderItem:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO reminder_items (
                    title, notes, due_at, status, source_event_id, source_provider, created_via,
                    reminder_policy, snoozed_until, completed_at, last_reminded_at, created_at, updated_at
                )
                VALUES (?, ?, ?, 'open', ?, ?, ?, 'daily_until_complete', NULL, NULL, NULL, ?, ?)
                """,
                (
                    title,
                    notes,
                    to_storage_datetime(due_at),
                    source_event_id,
                    source_provider,
                    created_via,
                    to_storage_datetime(now),
                    to_storage_datetime(now),
                ),
            )
            reminder_id = int(cursor.lastrowid)
        reminder = self.get_reminder(reminder_id)
        if reminder is None:
            raise RuntimeError("Inserted synced reminder could not be read back.")
        return reminder

    def update_synced_reminder_from_source(
        self,
        reminder_id: int,
        *,
        title: str,
        due_at: datetime,
        notes: str | None,
        now: datetime,
    ) -> bool:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET title = ?, notes = ?, due_at = ?, updated_at = ?
                WHERE id = ? AND source_event_id IS NOT NULL AND status IN ('open', 'snoozed')
                """,
                (
                    title,
                    notes,
                    to_storage_datetime(due_at),
                    to_storage_datetime(now),
                    reminder_id,
                ),
            )
            return cursor.rowcount > 0

    def ignore_source_reminder(self, source_event_id: int, now: datetime) -> bool:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET status = 'ignored', snoozed_until = NULL, updated_at = ?
                WHERE source_event_id = ? AND status IN ('open', 'snoozed')
                """,
                (to_storage_datetime(now), source_event_id),
            )
            return cursor.rowcount > 0

    def ignore_source_event_by_identity(
        self,
        *,
        provider: str,
        external_event_id: str,
        occurrence_id: str | None,
        now: datetime,
    ) -> int:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET status = 'ignored', snoozed_until = NULL, updated_at = ?
                WHERE status IN ('open', 'snoozed')
                  AND source_event_id IN (
                    SELECT id FROM source_events
                    WHERE provider = ?
                      AND external_event_id = ?
                      AND ((occurrence_id IS NULL AND ? IS NULL) OR occurrence_id = ?)
                  )
                """,
                (
                    to_storage_datetime(now),
                    provider,
                    external_event_id,
                    occurrence_id,
                    occurrence_id,
                ),
            )
            return cursor.rowcount

    def ignore_missing_source_reminders(
        self,
        *,
        provider: str,
        calendar_ids: Sequence[int],
        seen_at: datetime,
        time_min: datetime,
        time_max: datetime,
        now: datetime,
    ) -> int:
        if not calendar_ids:
            return 0
        placeholders = ",".join("?" for _ in calendar_ids)
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                f"""
                UPDATE reminder_items
                SET status = 'ignored', snoozed_until = NULL, updated_at = ?
                WHERE status IN ('open', 'snoozed')
                  AND source_event_id IN (
                    SELECT id FROM source_events
                    WHERE provider = ?
                      AND calendar_id IN ({placeholders})
                      AND start_at >= ?
                      AND start_at < ?
                      AND last_seen_at < ?
                  )
                """,
                (
                    to_storage_datetime(now),
                    provider,
                    *calendar_ids,
                    to_storage_datetime(time_min),
                    to_storage_datetime(time_max),
                    to_storage_datetime(seen_at),
                ),
            )
            return cursor.rowcount

    def start_sync_run(self, provider: str, started_at: datetime) -> int:
        started_at = _coerce_now(started_at)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO sync_runs (provider, started_at, status, message)
                VALUES (?, ?, 'running', NULL)
                """,
                (provider, to_storage_datetime(started_at)),
            )
            return int(cursor.lastrowid)

    def finish_sync_run(
        self,
        sync_run_id: int,
        status: str,
        message: str | None,
        finished_at: datetime,
    ) -> None:
        finished_at = _coerce_now(finished_at)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE sync_runs
                SET finished_at = ?, status = ?, message = ?
                WHERE id = ?
                """,
                (to_storage_datetime(finished_at), status, message, sync_run_id),
            )

    def get_last_sync_run(self, provider: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM sync_runs
                WHERE provider = ?
                ORDER BY started_at DESC, id DESC
                LIMIT 1
                """,
                (provider,),
            ).fetchone()
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

    def add_manual_reminder(
        self,
        title: str,
        due_at: datetime,
        notes: str | None = None,
        now: datetime | None = None,
    ) -> ReminderItem:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO reminder_items (
                    title, notes, due_at, status, source_event_id, source_provider, created_via,
                    reminder_policy, snoozed_until, completed_at, last_reminded_at, created_at, updated_at
                )
                VALUES (?, ?, ?, 'open', NULL, NULL, 'telegram', 'daily_until_complete', NULL, NULL, NULL, ?, ?)
                """,
                (
                    title,
                    notes,
                    to_storage_datetime(due_at),
                    to_storage_datetime(now),
                    to_storage_datetime(now),
                ),
            )
            reminder_id = int(cursor.lastrowid)
        reminder = self.get_reminder(reminder_id)
        if reminder is None:
            raise RuntimeError(
                "Inserted reminder could not be read back from the database."
            )
        return reminder

    def update_reminder(
        self,
        reminder_id: int,
        *,
        title: str,
        due_at: datetime,
        notes: str | None,
        now: datetime,
    ) -> bool:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET title = ?, notes = ?, due_at = ?, updated_at = ?
                WHERE id = ? AND status IN ('open', 'snoozed')
                """,
                (
                    title,
                    notes,
                    to_storage_datetime(due_at),
                    to_storage_datetime(now),
                    reminder_id,
                ),
            )
            return cursor.rowcount > 0

    def list_active_duplicate_groups(
        self,
        now: datetime,
        display_timezone: tzinfo | None = None,
    ) -> list[list[ReminderItem]]:
        self.release_expired_snoozes(now)
        items = self._fetch_items(
            """
            SELECT * FROM reminder_items
            WHERE status IN ('open', 'snoozed')
            ORDER BY due_at ASC, title ASC, id ASC
            """,
            [],
        )
        grouped: dict[tuple[str, str], list[ReminderItem]] = {}
        for item in items:
            title_key = _duplicate_title_key(item.title)
            if not title_key:
                continue
            key = (title_key, _duplicate_due_date_key(item.due_at, display_timezone))
            grouped.setdefault(key, []).append(item)

        duplicate_groups = [group for group in grouped.values() if len(group) > 1]
        return [sorted(group, key=_duplicate_keep_key) for group in duplicate_groups]

    def get_reminder(self, reminder_id: int) -> ReminderItem | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM reminder_items WHERE id = ?", (reminder_id,)
            ).fetchone()
        return _row_to_item(row) if row else None

    def list_active(
        self, now: datetime, limit: int | None = None
    ) -> list[ReminderItem]:
        self.release_expired_snoozes(now)
        sql = """
            SELECT * FROM reminder_items
            WHERE status IN ('open', 'snoozed')
            ORDER BY due_at ASC, id ASC
        """
        params: list[object] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self._fetch_items(sql, params)

    def list_today(
        self, start_of_day: datetime, end_of_day: datetime
    ) -> list[ReminderItem]:
        self.release_expired_snoozes(start_of_day)
        return self._fetch_items(
            """
            SELECT * FROM reminder_items
            WHERE status IN ('open', 'snoozed')
              AND due_at >= ?
              AND due_at < ?
            ORDER BY due_at ASC, id ASC
            """,
            [to_storage_datetime(start_of_day), to_storage_datetime(end_of_day)],
        )

    def list_overdue(self, start_of_day: datetime) -> list[ReminderItem]:
        self.release_expired_snoozes(start_of_day)
        return self._fetch_items(
            """
            SELECT * FROM reminder_items
            WHERE status IN ('open', 'snoozed')
              AND due_at < ?
            ORDER BY due_at ASC, id ASC
            """,
            [to_storage_datetime(start_of_day)],
        )

    def list_upcoming(self, start: datetime, end: datetime) -> list[ReminderItem]:
        self.release_expired_snoozes(start)
        return self._fetch_items(
            """
            SELECT * FROM reminder_items
            WHERE status IN ('open', 'snoozed')
              AND due_at >= ?
              AND due_at < ?
            ORDER BY due_at ASC, id ASC
            """,
            [to_storage_datetime(start), to_storage_datetime(end)],
        )

    def list_due_for_nag(
        self, now: datetime, recently_overdue_days: int = 7
    ) -> list[ReminderItem]:
        self.release_expired_snoozes(now)
        now_utc = _as_utc(now)
        earliest = now_utc - timedelta(days=recently_overdue_days)
        reminder_cutoff = now_utc - timedelta(hours=3)
        return self._fetch_items(
            """
            SELECT * FROM reminder_items
            WHERE status = 'open'
              AND due_at <= ?
              AND due_at >= ?
              AND (last_reminded_at IS NULL OR last_reminded_at <= ?)
            ORDER BY due_at ASC, id ASC
            """,
            [
                to_storage_datetime(now_utc),
                to_storage_datetime(earliest),
                to_storage_datetime(reminder_cutoff),
            ],
        )

    def complete_reminder(self, reminder_id: int, now: datetime) -> bool:
        return self._update_status(reminder_id, "complete", now, completed_at=now)

    def ignore_reminder(self, reminder_id: int, now: datetime) -> bool:
        return self._update_status(reminder_id, "ignored", now)

    def snooze_reminder(
        self, reminder_id: int, snoozed_until: datetime, now: datetime
    ) -> bool:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET status = 'snoozed', snoozed_until = ?, updated_at = ?
                WHERE id = ? AND status IN ('open', 'snoozed')
                """,
                (
                    to_storage_datetime(snoozed_until),
                    to_storage_datetime(now),
                    reminder_id,
                ),
            )
            return cursor.rowcount > 0

    def delete_reminder(self, reminder_id: int, now: datetime | None = None) -> bool:
        now = _coerce_now(now)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status, snoozed_until FROM reminder_items WHERE id = ?",
                (reminder_id,),
            ).fetchone()
            if row is None or row["status"] == "deleted":
                return False
            connection.execute(
                """
                INSERT INTO deleted_reminders (
                    reminder_id, previous_status, previous_snoozed_until, deleted_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    reminder_id,
                    row["status"],
                    row["snoozed_until"],
                    to_storage_datetime(now),
                ),
            )
            connection.execute(
                """
                UPDATE reminder_items
                SET status = 'deleted', snoozed_until = NULL, updated_at = ?
                WHERE id = ?
                """,
                (to_storage_datetime(now), reminder_id),
            )
            return True

    def restore_reminder(self, reminder_id: int, now: datetime | None = None) -> bool:
        now = _coerce_now(now)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT previous_status, previous_snoozed_until
                FROM deleted_reminders
                WHERE reminder_id = ?
                """,
                (reminder_id,),
            ).fetchone()
            if row is None:
                return False
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET status = ?, snoozed_until = ?, updated_at = ?
                WHERE id = ? AND status = 'deleted'
                """,
                (
                    row["previous_status"],
                    row["previous_snoozed_until"],
                    to_storage_datetime(now),
                    reminder_id,
                ),
            )
            if cursor.rowcount == 0:
                return False
            connection.execute(
                "DELETE FROM deleted_reminders WHERE reminder_id = ?",
                (reminder_id,),
            )
            return True

    def record_reminded(self, reminder_ids: Sequence[int], now: datetime) -> None:
        if not reminder_ids:
            return
        now_text = to_storage_datetime(now)
        placeholders = ",".join("?" for _ in reminder_ids)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE reminder_items SET last_reminded_at = ?, updated_at = ? WHERE id IN ({placeholders})",
                [now_text, now_text, *reminder_ids],
            )

    def release_expired_snoozes(self, now: datetime) -> int:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET status = 'open', snoozed_until = NULL, updated_at = ?
                WHERE status = 'snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?
                """,
                (to_storage_datetime(now), to_storage_datetime(now)),
            )
            return cursor.rowcount

    def log_telegram_message(
        self, reminder_id: int | None, telegram_message_id: str, sent_at: datetime
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO telegram_messages (reminder_item_id, telegram_message_id, sent_at)
                VALUES (?, ?, ?)
                """,
                (reminder_id, telegram_message_id, to_storage_datetime(sent_at)),
            )

    def _find_duplicate_by_ical_uid(
        self,
        *,
        provider: str,
        source_event_id: int,
        ical_uid: str,
        start_at: datetime,
        occurrence_id: str | None,
    ) -> ReminderItem | None:
        start_text = to_storage_datetime(start_at)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT reminder_items.*, source_events.raw_json AS source_raw_json
                FROM reminder_items
                JOIN source_events ON reminder_items.source_event_id = source_events.id
                WHERE source_events.provider = ?
                  AND source_events.id != ?
                  AND reminder_items.source_provider = ?
                  AND reminder_items.status != 'deleted'
                  AND (
                    source_events.start_at = ?
                    OR (? IS NOT NULL AND source_events.occurrence_id = ?)
                  )
                ORDER BY
                  CASE reminder_items.status
                                        WHEN 'complete' THEN 0
                                        WHEN 'snoozed' THEN 1
                                        WHEN 'open' THEN 2
                    WHEN 'ignored' THEN 3
                    ELSE 4
                  END,
                  reminder_items.created_at ASC,
                  reminder_items.id ASC
                """,
                (
                    provider,
                    source_event_id,
                    provider,
                    start_text,
                    occurrence_id,
                    occurrence_id,
                ),
            ).fetchall()

        for row in rows:
            if _source_event_ical_uid(row["source_raw_json"]) == ical_uid:
                return _row_to_item(row)
        return None

    def _find_duplicate_by_title_time(
        self,
        *,
        provider: str,
        source_event_id: int,
        title: str,
        start_at: datetime,
    ) -> ReminderItem | None:
        title_key = _duplicate_title_key(title)
        if not title_key:
            return None
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM reminder_items
                WHERE due_at = ?
                  AND (source_event_id IS NULL OR source_event_id != ?)
                  AND status != 'deleted'
                  AND (
                    source_provider IS NULL
                    OR source_provider = ?
                    OR created_via = 'telegram'
                  )
                ORDER BY
                  CASE status
                    WHEN 'complete' THEN 0
                    WHEN 'snoozed' THEN 1
                    WHEN 'open' THEN 2
                    WHEN 'ignored' THEN 3
                    ELSE 4
                  END,
                  created_at ASC,
                  id ASC
                """,
                (
                    to_storage_datetime(start_at),
                    source_event_id,
                    provider,
                ),
            ).fetchall()

        for row in rows:
            if _duplicate_title_key(row["title"]) == title_key:
                return _row_to_item(row)
        return None

    def _update_status(
        self,
        reminder_id: int,
        status: str,
        now: datetime,
        completed_at: datetime | None = None,
    ) -> bool:
        now = _coerce_now(now)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE reminder_items
                SET status = ?, completed_at = ?, snoozed_until = NULL, updated_at = ?
                WHERE id = ? AND status IN ('open', 'snoozed')
                """,
                (
                    status,
                    to_storage_datetime(completed_at),
                    to_storage_datetime(now),
                    reminder_id,
                ),
            )
            return cursor.rowcount > 0

    def _fetch_items(self, sql: str, params: Iterable[object]) -> list[ReminderItem]:
        with self._connect() as connection:
            rows = connection.execute(sql, tuple(params)).fetchall()
        return [_row_to_item(row) for row in rows]

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection


def _row_to_item(row: sqlite3.Row) -> ReminderItem:
    due_at = from_storage_datetime(row["due_at"])
    created_at = from_storage_datetime(row["created_at"])
    updated_at = from_storage_datetime(row["updated_at"])
    if due_at is None or created_at is None or updated_at is None:
        raise ValueError("Reminder item has invalid datetime fields.")
    return ReminderItem(
        id=int(row["id"]),
        title=str(row["title"]),
        notes=row["notes"],
        due_at=due_at,
        status=row["status"],
        source_event_id=row["source_event_id"],
        source_provider=row["source_provider"],
        created_via=str(row["created_via"]),
        reminder_policy=str(row["reminder_policy"]),
        snoozed_until=from_storage_datetime(row["snoozed_until"]),
        completed_at=from_storage_datetime(row["completed_at"]),
        last_reminded_at=from_storage_datetime(row["last_reminded_at"]),
        created_at=created_at,
        updated_at=updated_at,
    )


def _coerce_now(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    return _as_utc(value)


def _clean_optional_text(value: object | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _duplicate_title_key(value: object) -> str:
    text = str(value).casefold().replace("'s", " ").replace("\u2019s", " ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _duplicate_keep_key(reminder: ReminderItem) -> tuple[int, datetime, int]:
    status_rank = {
        "snoozed": 0,
        "open": 1,
        "complete": 2,
        "ignored": 3,
    }
    return (status_rank.get(reminder.status, 4), reminder.created_at, reminder.id)


def _duplicate_due_date_key(value: datetime, display_timezone: tzinfo | None) -> str:
    if display_timezone is not None:
        return value.astimezone(display_timezone).date().isoformat()
    return _as_utc(value).date().isoformat()


def _source_event_ical_uid(raw_json: object) -> str | None:
    if not isinstance(raw_json, str) or not raw_json:
        return None
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    return _clean_optional_text(payload.get("iCalUID"))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
