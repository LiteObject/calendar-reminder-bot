from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ..config import Settings
from ..db import ReminderRepository
from ..models import ReminderItem, to_storage_datetime
from .normalizer import NormalizedCalendarEvent
from .rules import is_actionable_title

LOGGER = logging.getLogger(__name__)

GOOGLE_CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
ALL_CALENDARS_VALUE = "all"


class GoogleSyncConfigurationError(RuntimeError):
    pass


class GoogleSyncError(RuntimeError):
    pass


@dataclass(frozen=True)
class GoogleSyncResult:
    calendars_seen: int
    events_seen: int
    reminders_created: int
    reminders_existing: int
    events_deduplicated: int
    reminders_ignored: int
    created_reminders: tuple[ReminderItem, ...]
    reminders_updated: int = 0
    source_events_removed: int = 0

    def summary_text(self) -> str:
        lines = [
            "Google sync complete",
            f"Calendars scanned: {self.calendars_seen}",
            f"Events scanned: {self.events_seen}",
            f"New reminders: {self.reminders_created}",
            f"Existing reminders: {self.reminders_existing}",
            f"Updated reminders: {self.reminders_updated}",
            f"Duplicate events: {self.events_deduplicated}",
            f"Deleted/cancelled events: {self.source_events_removed}",
            f"Ignored events: {self.reminders_ignored}",
        ]
        return "\n".join(lines)


class GoogleCalendarSyncService:
    def __init__(
        self,
        settings: Settings,
        repository: ReminderRepository,
        service: Any | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self._service = service

    def list_available_calendars(
        self, service: Any | None = None
    ) -> list[tuple[str, str]]:
        service = service or self._service or self._build_service()
        calendar_list = getattr(service, "calendarList")
        calendars: list[tuple[str, str]] = []
        page_token: str | None = None
        while True:
            response = calendar_list().list(pageToken=page_token).execute()
            for item in response.get("items", []):
                calendar_id = item.get("id")
                if not calendar_id:
                    continue
                calendars.append((calendar_id, item.get("summary") or calendar_id))
            page_token = response.get("nextPageToken")
            if not page_token:
                return calendars

    def sync(self, now: datetime | None = None) -> GoogleSyncResult:
        if not self.settings.google_sync_enabled:
            raise GoogleSyncConfigurationError(
                "Google sync is disabled. Set GOOGLE_SYNC_ENABLED=1 to enable it."
            )

        require_files = self._service is None
        missing = self.settings.google_sync_missing(require_files=require_files)
        if missing:
            raise GoogleSyncConfigurationError(
                "Google sync is not ready: " + "; ".join(missing)
            )

        now_utc = _as_utc(now or datetime.now(timezone.utc))
        sync_run_id = self.repository.start_sync_run("google", now_utc)
        try:
            service = self._service or self._build_service()
            time_max = now_utc + timedelta(days=self.settings.google_lookahead_days)
            calendar_targets = self._calendar_targets(service)
            calendar_database_ids: list[int] = []
            created_reminders: list[ReminderItem] = []
            events_seen = 0
            reminders_existing = 0
            reminders_updated = 0
            events_deduplicated = 0
            reminders_ignored = 0
            source_events_removed = 0

            for calendar_external_id, calendar_name in calendar_targets:
                calendar_id = self.repository.upsert_calendar(
                    provider="google",
                    external_calendar_id=calendar_external_id,
                    name=calendar_name,
                    now=now_utc,
                )
                calendar_database_ids.append(calendar_id)
                for raw_event in self._iter_events(
                    service,
                    calendar_external_id,
                    time_min=now_utc,
                    time_max=time_max,
                ):
                    if raw_event.get("status") == "cancelled":
                        identity = self._source_identity(raw_event)
                        if identity is not None:
                            external_event_id, occurrence_id = identity
                            source_events_removed += (
                                self.repository.ignore_source_event_by_identity(
                                    provider="google",
                                    external_event_id=external_event_id,
                                    occurrence_id=occurrence_id,
                                    now=now_utc,
                                )
                            )
                        continue
                    if "start" not in raw_event:
                        continue
                    events_seen += 1
                    try:
                        normalized = self._normalize_event(
                            raw_event, calendar_external_id
                        )
                    except (KeyError, TypeError, ValueError) as exc:
                        LOGGER.warning(
                            "Skipping Google event %s because it could not be normalized: %s",
                            raw_event.get("id"),
                            exc,
                        )
                        continue

                    source_event_id = self.repository.upsert_source_event(
                        event=normalized,
                        calendar_id=calendar_id,
                        raw_json=json.dumps(raw_event, sort_keys=True),
                        now=now_utc,
                    )
                    if not is_actionable_title(normalized.title):
                        self.repository.ignore_source_reminder(source_event_id, now_utc)
                        reminders_ignored += 1
                        continue
                    existing = self.repository.get_reminder_by_source_event(
                        source_event_id
                    )
                    duplicate = self.repository.get_duplicate_synced_reminder(
                        provider=normalized.provider,
                        source_event_id=source_event_id,
                        ical_uid=self._ical_uid(raw_event),
                        title=normalized.title,
                        start_at=normalized.start_at,
                        occurrence_id=normalized.occurrence_id,
                    )
                    if existing is not None:
                        if duplicate is not None:
                            self._consolidate_existing_duplicate(
                                existing, duplicate, now_utc
                            )
                            events_deduplicated += 1
                            continue
                        if self._reminder_needs_source_update(existing, normalized):
                            updated = (
                                self.repository.update_synced_reminder_from_source(
                                    existing.id,
                                    title=normalized.title,
                                    due_at=normalized.start_at,
                                    notes=normalized.description,
                                    now=now_utc,
                                )
                            )
                            if updated:
                                reminders_updated += 1
                        reminders_existing += 1
                        continue
                    if duplicate is not None:
                        events_deduplicated += 1
                        continue
                    created_reminders.append(
                        self.repository.add_synced_reminder(
                            title=normalized.title,
                            notes=normalized.description,
                            due_at=normalized.start_at,
                            source_event_id=source_event_id,
                            source_provider=normalized.provider,
                            created_via="google_sync",
                            now=now_utc,
                        )
                    )

            source_events_removed += self.repository.ignore_missing_source_reminders(
                provider="google",
                calendar_ids=calendar_database_ids,
                seen_at=now_utc,
                time_min=now_utc,
                time_max=time_max,
                now=now_utc,
            )

            result = GoogleSyncResult(
                calendars_seen=len(calendar_targets),
                events_seen=events_seen,
                reminders_created=len(created_reminders),
                reminders_existing=reminders_existing,
                events_deduplicated=events_deduplicated,
                reminders_ignored=reminders_ignored,
                created_reminders=tuple(created_reminders),
                reminders_updated=reminders_updated,
                source_events_removed=source_events_removed,
            )
            self.repository.finish_sync_run(
                sync_run_id,
                status="success",
                message=result.summary_text(),
                finished_at=now_utc,
            )
            return result
        except GoogleSyncConfigurationError as exc:
            self.repository.finish_sync_run(
                sync_run_id,
                status="failed",
                message=str(exc),
                finished_at=now_utc,
            )
            raise
        except Exception as exc:
            LOGGER.exception("Google sync failed")
            self.repository.finish_sync_run(
                sync_run_id,
                status="failed",
                message=str(exc),
                finished_at=now_utc,
            )
            raise GoogleSyncError(
                "Google sync failed. Check logs for details."
            ) from exc

    def _build_service(self) -> Any:
        credentials = self._load_credentials()
        from googleapiclient.discovery import build

        return build("calendar", "v3", credentials=credentials, cache_discovery=False)

    def _load_credentials(self) -> Any:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        token_path = self.settings.google_token_path
        credentials = Credentials.from_authorized_user_file(
            str(token_path), GOOGLE_CALENDAR_SCOPES
        )
        if credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text(credentials.to_json(), encoding="utf-8")
        if not credentials.valid:
            raise GoogleSyncConfigurationError(
                "Google token is invalid. Re-run scripts/google_auth_init.py."
            )
        return credentials

    def _get_calendar(self, service: Any, calendar_id: str) -> dict[str, Any]:
        return service.calendars().get(calendarId=calendar_id).execute()

    def _calendar_targets(self, service: Any) -> list[tuple[str, str]]:
        if self._sync_all_calendars():
            return self.list_available_calendars(service)

        targets: list[tuple[str, str]] = []
        for calendar_id in self.settings.google_calendar_ids:
            calendar_meta = self._get_calendar(service, calendar_id)
            targets.append((calendar_id, calendar_meta.get("summary") or calendar_id))
        return targets

    def _sync_all_calendars(self) -> bool:
        return any(
            calendar_id.strip().lower() == ALL_CALENDARS_VALUE
            for calendar_id in self.settings.google_calendar_ids
        )

    def _iter_events(
        self,
        service: Any,
        calendar_id: str,
        time_min: datetime,
        time_max: datetime,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            response = (
                service.events()
                .list(
                    calendarId=calendar_id,
                    timeMin=time_min.isoformat().replace("+00:00", "Z"),
                    timeMax=time_max.isoformat().replace("+00:00", "Z"),
                    singleEvents=True,
                    showDeleted=True,
                    orderBy="startTime",
                    maxResults=2500,
                    pageToken=page_token,
                )
                .execute()
            )
            events.extend(response.get("items", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                return events

    def _normalize_event(
        self,
        raw_event: dict[str, Any],
        external_calendar_id: str,
    ) -> NormalizedCalendarEvent:
        identity = self._source_identity(raw_event)
        if identity is None:
            raise ValueError("Google event is missing an id.")
        external_event_id, occurrence_id = identity
        return NormalizedCalendarEvent(
            provider="google",
            external_event_id=external_event_id,
            external_calendar_id=external_calendar_id,
            title=raw_event.get("summary") or "(untitled)",
            description=raw_event.get("description"),
            start_at=self._parse_google_datetime(raw_event["start"]),
            end_at=self._parse_google_datetime(raw_event.get("end")),
            occurrence_id=occurrence_id,
            is_recurring=bool(
                raw_event.get("recurringEventId") or raw_event.get("recurrence")
            ),
        )

    def _parse_google_datetime(self, value: dict[str, Any] | None) -> datetime | None:
        if value is None:
            return None
        date_time = value.get("dateTime")
        if date_time:
            parsed = datetime.fromisoformat(date_time.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
            timezone_name = value.get("timeZone") or self.settings.timezone_name
            return parsed.replace(tzinfo=ZoneInfo(timezone_name))
        all_day = value.get("date")
        if all_day:
            parsed_date = date.fromisoformat(all_day)
            return datetime.combine(
                parsed_date,
                time(hour=9),
                tzinfo=self.settings.timezone,
            )
        raise ValueError("Google event is missing a valid date.")

    def _occurrence_id(self, raw_event: dict[str, Any]) -> str | None:
        original_start = raw_event.get("originalStartTime")
        if not original_start:
            if raw_event.get("recurringEventId"):
                start = raw_event.get("start") or {}
                return start.get("dateTime") or start.get("date") or raw_event.get("id")
            return None
        return original_start.get("dateTime") or original_start.get("date")

    def _source_identity(
        self, raw_event: dict[str, Any]
    ) -> tuple[str, str | None] | None:
        external_event_id = raw_event.get("recurringEventId") or raw_event.get("id")
        if not external_event_id:
            return None
        return str(external_event_id), self._occurrence_id(raw_event)

    def _ical_uid(self, raw_event: dict[str, Any]) -> str | None:
        value = raw_event.get("iCalUID")
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    def _consolidate_existing_duplicate(
        self,
        existing: ReminderItem,
        duplicate: ReminderItem,
        now: datetime,
    ) -> None:
        reminder_to_ignore = self._less_preferred_reminder(existing, duplicate)
        self.repository.ignore_reminder(reminder_to_ignore.id, now)

    def _less_preferred_reminder(
        self,
        first: ReminderItem,
        second: ReminderItem,
    ) -> ReminderItem:
        if self._reminder_preference_key(first) <= self._reminder_preference_key(
            second
        ):
            return second
        return first

    def _reminder_preference_key(
        self, reminder: ReminderItem
    ) -> tuple[int, datetime, int]:
        status_rank = {
            "complete": 0,
            "snoozed": 1,
            "open": 2,
            "ignored": 3,
        }
        return (status_rank.get(reminder.status, 4), reminder.created_at, reminder.id)

    def _reminder_needs_source_update(
        self,
        reminder: ReminderItem,
        event: NormalizedCalendarEvent,
    ) -> bool:
        if reminder.status not in {"open", "snoozed"}:
            return False
        return (
            reminder.title != event.title
            or reminder.notes != event.description
            or to_storage_datetime(reminder.due_at)
            != to_storage_datetime(event.start_at)
        )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
