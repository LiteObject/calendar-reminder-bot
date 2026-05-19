from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from dotenv import load_dotenv
except (
    ImportError
):  # pragma: no cover - lets init_db give a useful message before deps are installed
    load_dotenv = None


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_telegram_user_id: int
    database_path: Path
    timezone_name: str
    daily_digest_time: time
    nag_times: tuple[time, ...]
    log_level: str = "INFO"
    google_sync_enabled: bool = False
    google_sync_time: time = time(hour=5, minute=30)
    google_lookahead_days: int = 90
    google_calendar_ids: tuple[str, ...] = ()
    google_credentials_path: Path = Path("secrets/google_credentials.json")
    google_token_path: Path = Path("secrets/google_token.json")
    backup_dir: Path = Path("data/backups")
    log_file_path: Path | None = None
    log_max_bytes: int = 1_048_576
    log_backup_count: int = 3
    web_ui_enabled: bool = False
    web_ui_host: str = "127.0.0.1"
    web_ui_port: int = 8765
    web_ui_token: str | None = None
    web_ui_config_path: Path | None = None

    @property
    def timezone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise SettingsError(
                f"Unknown LOCAL_TIMEZONE '{self.timezone_name}'. Use an IANA name like America/New_York."
            ) from exc

    def google_sync_missing(self, require_files: bool = True) -> tuple[str, ...]:
        missing: list[str] = []
        if not self.google_calendar_ids:
            missing.append("GOOGLE_CALENDAR_IDS")
        if require_files and not self.google_credentials_path.is_file():
            missing.append(f"Missing credentials file: {self.google_credentials_path}")
        if require_files and not self.google_token_path.is_file():
            missing.append(f"Missing token file: {self.google_token_path}")
        return tuple(missing)

    @property
    def google_sync_ready(self) -> bool:
        return self.google_sync_enabled and not self.google_sync_missing()


def load_settings(require_bot: bool = True) -> Settings:
    if load_dotenv is not None:
        dotenv_path = Path(".env")
        if dotenv_path.is_file():
            load_dotenv(dotenv_path=dotenv_path)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_user_text = os.getenv("ALLOWED_TELEGRAM_USER_ID", "").strip()

    if require_bot and not token:
        raise SettingsError(
            "TELEGRAM_BOT_TOKEN is required. Copy .env.example to .env for local runs or compose.env.example to compose.env for Docker."
        )
    if require_bot and not allowed_user_text:
        raise SettingsError(
            "ALLOWED_TELEGRAM_USER_ID is required. Use Telegram's userinfobot to find it."
        )

    allowed_user_id = (
        _parse_int(allowed_user_text, "ALLOWED_TELEGRAM_USER_ID")
        if allowed_user_text
        else 0
    )
    database_path = Path(
        os.getenv("DATABASE_PATH", "data/reminders.sqlite3")
    ).expanduser()
    backup_dir = Path(
        os.getenv("BACKUP_DIR", str(database_path.parent / "backups"))
    ).expanduser()
    timezone_name = os.getenv("LOCAL_TIMEZONE", "UTC").strip() or "UTC"

    return Settings(
        telegram_bot_token=token,
        allowed_telegram_user_id=allowed_user_id,
        database_path=database_path,
        timezone_name=timezone_name,
        daily_digest_time=_parse_time(
            os.getenv("DAILY_DIGEST_TIME", "06:00"), "DAILY_DIGEST_TIME"
        ),
        nag_times=_parse_time_list(os.getenv("NAG_TIMES", "08:00,13:00,19:00")),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        google_sync_enabled=_parse_bool(os.getenv("GOOGLE_SYNC_ENABLED", "0")),
        google_sync_time=_parse_time(
            os.getenv("GOOGLE_SYNC_TIME", "05:30"), "GOOGLE_SYNC_TIME"
        ),
        google_lookahead_days=_parse_positive_int(
            os.getenv("GOOGLE_LOOKAHEAD_DAYS", "90"),
            "GOOGLE_LOOKAHEAD_DAYS",
        ),
        google_calendar_ids=_parse_csv(os.getenv("GOOGLE_CALENDAR_IDS", "")),
        google_credentials_path=Path(
            os.getenv("GOOGLE_CREDENTIALS_PATH", "secrets/google_credentials.json")
        ).expanduser(),
        google_token_path=Path(
            os.getenv("GOOGLE_TOKEN_PATH", "secrets/google_token.json")
        ).expanduser(),
        backup_dir=backup_dir,
        log_file_path=_parse_optional_path(os.getenv("LOG_FILE_PATH", "")),
        log_max_bytes=_parse_positive_int(
            os.getenv("LOG_MAX_BYTES", "1048576"), "LOG_MAX_BYTES"
        ),
        log_backup_count=_parse_nonnegative_int(
            os.getenv("LOG_BACKUP_COUNT", "3"), "LOG_BACKUP_COUNT"
        ),
        web_ui_enabled=_parse_bool(os.getenv("WEB_UI_ENABLED", "0")),
        web_ui_host=os.getenv("WEB_UI_HOST", "127.0.0.1").strip() or "127.0.0.1",
        web_ui_port=_parse_port(os.getenv("WEB_UI_PORT", "8765"), "WEB_UI_PORT"),
        web_ui_token=_parse_optional_text(os.getenv("WEB_UI_TOKEN", "")),
        web_ui_config_path=_parse_optional_path(os.getenv("WEB_UI_CONFIG_PATH", "")),
    )


def _parse_int(value: str, name: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer.") from exc


def _parse_time_list(value: str) -> tuple[time, ...]:
    times = tuple(
        _parse_time(part.strip(), "NAG_TIMES")
        for part in value.split(",")
        if part.strip()
    )
    if not times:
        raise SettingsError("NAG_TIMES must include at least one HH:MM value.")
    return times


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


def _parse_positive_int(value: str, name: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer.") from exc
    if parsed <= 0:
        raise SettingsError(f"{name} must be greater than zero.")
    return parsed


def _parse_nonnegative_int(value: str, name: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer.") from exc
    if parsed < 0:
        raise SettingsError(f"{name} must be zero or greater.")
    return parsed


def _parse_optional_path(value: str) -> Path | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    return Path(cleaned).expanduser()


def _parse_optional_text(value: str) -> str | None:
    cleaned = value.strip()
    return cleaned or None


def _parse_port(value: str, name: str) -> int:
    parsed = _parse_positive_int(value, name)
    if parsed > 65535:
        raise SettingsError(f"{name} must be between 1 and 65535.")
    return parsed


def _parse_time(value: str, name: str) -> time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise SettingsError(f"{name} must use HH:MM format.")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        return time(hour=hour, minute=minute)
    except ValueError as exc:
        raise SettingsError(f"{name} must use a valid HH:MM time.") from exc
