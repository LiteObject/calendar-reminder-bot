from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import dateparser
from dateparser.search import search_dates

from .db import ReminderRepository
from .models import ReminderItem


class ReminderParseError(ValueError):
    pass


DATEPARSER_LANGUAGES = ["en"]
EXPLICIT_DATE_SEPARATORS = (" | ", " -- ", " @ ")
DURATION_PATTERN = re.compile(
    r"^\s*(?:in\s+)?(?P<amount>\d+)\s*(?P<unit>m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|week|weeks)\s*$",
    re.IGNORECASE,
)


class ReminderEngine:
    def __init__(self, repository: ReminderRepository, timezone: ZoneInfo) -> None:
        self.repository = repository
        self.timezone = timezone

    def now(self) -> datetime:
        return datetime.now(self.timezone)

    def create_reminder_from_text(
        self, text: str, now: datetime | None = None
    ) -> ReminderItem:
        now = now or self.now()
        title, due_at = self.parse_add_text(text, now)
        return self.repository.add_manual_reminder(title=title, due_at=due_at, now=now)

    def parse_add_text(self, text: str, now: datetime) -> tuple[str, datetime]:
        cleaned = text.strip()
        if not cleaned:
            raise ReminderParseError(
                "Use /add followed by a title and due date, like /add Pay electric bill May 20."
            )

        explicit = self._parse_explicit_add_text(cleaned, now)
        if explicit is not None:
            return explicit

        try:
            matches = search_dates(
                cleaned,
                languages=DATEPARSER_LANGUAGES,
                settings=self._dateparser_settings(now),
            )
        except Exception as exc:
            raise ReminderParseError(
                "I hit a date parsing error. Try /add Pay electric bill May 20."
            ) from exc
        if not matches:
            raise ReminderParseError(
                "I could not find a due date. Try /add Pay electric bill May 20."
            )

        date_phrase, parsed_due = matches[-1]
        due_at = self._normalize_parsed_datetime(
            parsed_due, date_phrase, default_time=time(hour=9)
        )
        title = _remove_phrase(cleaned, date_phrase).strip(" -,:;")
        if not title:
            raise ReminderParseError("I found a date, but not a reminder title.")
        return title, due_at

    def parse_snooze_text(self, text: str, now: datetime) -> datetime:
        expression = text.strip() or "tomorrow"
        duration = _parse_duration_expression(expression, now, self.timezone)
        if duration is not None:
            return duration
        try:
            parsed = dateparser.parse(
                expression,
                languages=DATEPARSER_LANGUAGES,
                settings=self._dateparser_settings(now),
            )
        except Exception as exc:
            raise ReminderParseError(
                "I hit a date parsing error. Try /snooze 4 tomorrow."
            ) from exc
        if parsed is None:
            raise ReminderParseError(
                "I could not understand that snooze time. Try /snooze 4 tomorrow."
            )
        return self._normalize_parsed_datetime(
            parsed, expression, default_time=time(hour=8)
        )

    def parse_due_text(self, text: str, now: datetime) -> datetime:
        expression = text.strip()
        if not expression:
            raise ReminderParseError("Due date is required.")
        due_at = self._try_parse_datetime_expression(
            expression, now, default_time=time(hour=9)
        )
        if due_at is None:
            raise ReminderParseError(
                "I could not understand that due date. Try May 20 5pm."
            )
        return due_at

    def _parse_explicit_add_text(
        self, text: str, now: datetime
    ) -> tuple[str, datetime] | None:
        for title, expression in _explicit_date_candidates(text):
            due_at = self._try_parse_datetime_expression(
                expression, now, default_time=time(hour=9)
            )
            title = title.strip(" -,:;")
            if due_at is not None and title:
                return title, due_at
        return None

    def _try_parse_datetime_expression(
        self, expression: str, now: datetime, default_time: time
    ) -> datetime | None:
        duration = _parse_duration_expression(expression, now, self.timezone)
        if duration is not None:
            return duration
        try:
            parsed = dateparser.parse(
                expression,
                languages=DATEPARSER_LANGUAGES,
                settings=self._dateparser_settings(now),
            )
        except (AttributeError, OverflowError, TypeError, ValueError):
            return None
        if parsed is None:
            return None
        return self._normalize_parsed_datetime(parsed, expression, default_time)

    def build_list_message(
        self, title: str, items: list[ReminderItem], now: datetime | None = None
    ) -> str:
        now = now or self.now()
        if not items:
            return f"{title}\nNo reminders found."
        lines = [title]
        lines.extend(self.format_item(item, now) for item in items)
        return "\n".join(lines)

    def build_daily_digest(
        self, now: datetime | None = None, include_empty: bool = True
    ) -> str | None:
        now = now or self.now()
        start, end = self.local_day_bounds(now)
        overdue = self.repository.list_overdue(start)
        today = self.repository.list_today(start, end)

        if not overdue and not today:
            return (
                "Daily digest\nNo due or overdue reminders." if include_empty else None
            )

        sections: list[str] = ["Daily digest"]
        if today:
            sections.append(self.build_list_message("Today", today, now))
        if overdue:
            sections.append(self.build_list_message("Overdue", overdue, now))
        sections.append(
            "Reply with /done <id>, /snooze <id> tomorrow, /ignore <id>, or /add <title> <date>."
        )
        return "\n\n".join(sections)

    def build_nag_message(
        self, now: datetime | None = None
    ) -> tuple[str | None, list[int]]:
        now = now or self.now()
        due_items = self.repository.list_due_for_nag(now)
        if not due_items:
            return None, []
        message = self.build_list_message("Still open", due_items, now)
        message += "\n\nReply with /done <id> when handled or /snooze <id> tomorrow."
        return message, [item.id for item in due_items]

    def format_item(self, item: ReminderItem, now: datetime | None = None) -> str:
        now = now or self.now()
        due_local = item.due_at.astimezone(self.timezone)
        parts = [f"{item.id}. {item.title}", self._due_label(due_local, now)]
        if item.status == "snoozed" and item.snoozed_until:
            snoozed_local = item.snoozed_until.astimezone(self.timezone)
            parts.append(f"snoozed until {self._format_datetime(snoozed_local)}")
        return " - ".join(parts)

    def build_card_text(
        self,
        item: ReminderItem,
        now: datetime | None = None,
        heading: str | None = None,
    ) -> str:
        now = now or self.now()
        due_local = item.due_at.astimezone(self.timezone)
        lines: list[str] = []
        if heading:
            lines.append(heading)
        lines.append(f"{item.id}. {item.title}")
        lines.append(f"Due: {self._due_label(due_local, now)}")
        if item.status == "snoozed" and item.snoozed_until:
            snoozed_local = item.snoozed_until.astimezone(self.timezone)
            lines.append(f"Snoozed until: {self._format_datetime(snoozed_local)}")
        elif item.status == "complete":
            lines.append("Status: complete")
        elif item.status == "ignored":
            lines.append("Status: ignored")
        return "\n".join(lines)

    def _dateparser_settings(self, now: datetime) -> dict[str, object]:
        local_now = now.astimezone(self.timezone).replace(tzinfo=None)
        return {
            "PREFER_DATES_FROM": "future",
            "RELATIVE_BASE": local_now,
            "RETURN_AS_TIMEZONE_AWARE": False,
        }

    def _normalize_parsed_datetime(
        self, parsed: datetime, expression: str, default_time: time
    ) -> datetime:
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=self.timezone)
        else:
            parsed = parsed.astimezone(self.timezone)

        if not _has_time_expression(expression):
            parsed = parsed.replace(
                hour=default_time.hour,
                minute=default_time.minute,
                second=0,
                microsecond=0,
            )
        return parsed

    def local_day_bounds(self, now: datetime) -> tuple[datetime, datetime]:
        local_now = now.astimezone(self.timezone)
        start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return start, end

    def _due_label(self, due_local: datetime, now: datetime) -> str:
        today = now.astimezone(self.timezone).date()
        due_date = due_local.date()
        if due_date == today:
            return "due today"
        if due_date < today:
            days = (today - due_date).days
            suffix = "day" if days == 1 else "days"
            return f"overdue by {days} {suffix}"
        if due_date == today + timedelta(days=1):
            return "due tomorrow"
        return f"due {_format_month_day(due_local)}"

    def _format_datetime(self, value: datetime) -> str:
        date_text = _format_month_day(value)
        time_text = value.strftime("%I:%M %p").lstrip("0")
        return f"{date_text} {time_text}"


def _remove_phrase(text: str, phrase: str) -> str:
    return re.sub(re.escape(phrase), "", text, count=1, flags=re.IGNORECASE).strip()


def _explicit_date_candidates(text: str) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    for separator in EXPLICIT_DATE_SEPARATORS:
        if separator in text:
            title, expression = text.rsplit(separator, maxsplit=1)
            candidates.append((title, expression))

    connector_matches = list(
        re.finditer(r"\b(?:due|by|on|at)\b", text, flags=re.IGNORECASE)
    )
    for match in reversed(connector_matches):
        title = text[: match.start()]
        expression = text[match.end() :]
        if title.strip() and expression.strip():
            candidates.append((title, expression))
    return candidates


def _parse_duration_expression(
    expression: str, now: datetime, timezone: ZoneInfo
) -> datetime | None:
    match = DURATION_PATTERN.match(expression)
    if not match:
        return None
    amount = int(match.group("amount"))
    unit = match.group("unit").lower()
    if unit.startswith("m"):
        delta = timedelta(minutes=amount)
    elif unit.startswith("h"):
        delta = timedelta(hours=amount)
    elif unit.startswith("d"):
        delta = timedelta(days=amount)
    else:
        delta = timedelta(weeks=amount)
    return now.astimezone(timezone).replace(second=0, microsecond=0) + delta


def _has_time_expression(expression: str) -> bool:
    lowered = expression.lower()
    return bool(
        re.search(r"\b\d{1,2}:\d{2}\b", lowered)
        or re.search(r"\b\d{1,2}\s*(am|pm)\b", lowered)
        or re.search(r"\b(noon|midnight)\b", lowered)
    )


def _format_month_day(value: datetime) -> str:
    return f"{value.strftime('%b')} {value.day}"
