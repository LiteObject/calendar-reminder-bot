from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from calendar_reminder_bot.config import SettingsError, load_settings
from calendar_reminder_bot.db import ReminderRepository
from calendar_reminder_bot.operations import (
    OperationsError,
    create_database_backup,
    export_database_json,
)


def main() -> int:
    try:
        settings = load_settings(require_bot=False)
    except SettingsError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    repository = ReminderRepository(settings.database_path)
    repository.initialize()
    try:
        backup_path = create_database_backup(
            settings.database_path,
            settings.backup_dir,
        )
        export_path = export_database_json(
            settings.database_path,
            settings.backup_dir,
        )
    except OperationsError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"SQLite backup: {backup_path}")
    print(f"JSON export: {export_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
