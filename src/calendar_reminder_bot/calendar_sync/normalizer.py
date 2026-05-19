from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class NormalizedCalendarEvent:
    provider: str
    external_event_id: str
    external_calendar_id: str
    title: str
    start_at: datetime
    end_at: datetime | None = None
    description: str | None = None
    occurrence_id: str | None = None
    is_recurring: bool = False
