from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from calendar_reminder_bot.config import SettingsError, load_settings
from calendar_reminder_bot.db import ReminderRepository
from calendar_reminder_bot.operations import build_health_report


def main() -> int:
    try:
        settings = load_settings(require_bot=False)
    except SettingsError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if not settings.database_path.is_file():
        print(
            f"Database file does not exist: {settings.database_path}", file=sys.stderr
        )
        return 1

    repository = ReminderRepository(settings.database_path)
    print(build_health_report(settings, repository, scheduler_state="CLI check"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
