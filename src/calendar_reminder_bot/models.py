from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

ReminderStatus = Literal["open", "complete", "snoozed", "ignored", "deleted"]


def to_storage_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def from_storage_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@dataclass(frozen=True)
class ReminderItem:
    id: int
    title: str
    notes: str | None
    due_at: datetime
    status: ReminderStatus
    source_event_id: int | None
    source_provider: str | None
    created_via: str
    reminder_policy: str
    snoozed_until: datetime | None
    completed_at: datetime | None
    last_reminded_at: datetime | None
    created_at: datetime
    updated_at: datetime
