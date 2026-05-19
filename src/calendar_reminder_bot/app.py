from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import Settings, SettingsError, load_settings
from .db import ReminderRepository
from .telegram_bot import ReminderTelegramBot
from .web_ui import WebUIHandle, start_web_ui


def configure_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level, logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if settings.log_file_path is not None:
        settings.log_file_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                settings.log_file_path,
                maxBytes=settings.log_max_bytes,
                backupCount=settings.log_backup_count,
                encoding="utf-8",
            )
        )

    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main() -> int:
    try:
        settings = load_settings(require_bot=True)
    except SettingsError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    configure_logging(settings)

    repository = ReminderRepository(settings.database_path)
    repository.initialize()

    web_ui: WebUIHandle | None = None
    if settings.web_ui_enabled:
        try:
            web_ui = start_web_ui(settings, repository)
        except OSError:
            logging.exception("Web UI could not start")

    bot = ReminderTelegramBot(settings, repository)
    try:
        bot.run()
    finally:
        if web_ui is not None:
            web_ui.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
