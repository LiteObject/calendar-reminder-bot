from __future__ import annotations

import logging
from datetime import timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from .calendar_sync.google_calendar import (
    GoogleCalendarSyncService,
    GoogleSyncConfigurationError,
    GoogleSyncError,
)
from .config import Settings
from .db import ReminderRepository
from .operations import (
    OperationsError,
    build_health_report,
    create_database_backup,
    export_database_json,
)
from .reminder_engine import ReminderEngine, ReminderParseError

LOGGER = logging.getLogger(__name__)

CALLBACK_PREFIX = "rem"
INLINE_SNOOZE_OPTIONS = ((1, "Snooze 1 day"), (3, "Snooze 3 days"))

HELP_TEXT = """Commands
/add Pay electric bill May 20
/list
/today
/overdue
/upcoming
/health
/backup
/export
/done 4
/snooze 4 tomorrow
/delete 4
/ignore 4
/sync
/help"""


class ReminderTelegramBot:
    def __init__(self, settings: Settings, repository: ReminderRepository) -> None:
        self.settings = settings
        self.repository = repository
        self.engine = ReminderEngine(repository, settings.timezone)
        self.google_sync_service = GoogleCalendarSyncService(settings, repository)
        self.scheduler: AsyncIOScheduler | None = None

    def run(self) -> None:
        application = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        self._register_handlers(application)
        LOGGER.info("Starting Telegram polling")
        application.run_polling(allowed_updates=Update.ALL_TYPES)

    def _register_handlers(self, application: Application) -> None:
        application.add_handler(CommandHandler("start", self.start))
        application.add_handler(CommandHandler("help", self.help))
        application.add_handler(CommandHandler("add", self.add))
        application.add_handler(CommandHandler("list", self.list_open))
        application.add_handler(CommandHandler("today", self.today))
        application.add_handler(CommandHandler("overdue", self.overdue))
        application.add_handler(CommandHandler("upcoming", self.upcoming))
        application.add_handler(CommandHandler("health", self.health))
        application.add_handler(CommandHandler("backup", self.backup))
        application.add_handler(CommandHandler("export", self.export))
        application.add_handler(CommandHandler("done", self.done))
        application.add_handler(CommandHandler("snooze", self.snooze))
        application.add_handler(CommandHandler("delete", self.delete))
        application.add_handler(CommandHandler("ignore", self.ignore))
        application.add_handler(CommandHandler("sync", self.sync))
        application.add_handler(
            CallbackQueryHandler(
                self.handle_inline_action, pattern=rf"^{CALLBACK_PREFIX}:"
            )
        )
        application.add_error_handler(self.handle_error)

    async def _post_init(self, application: Application) -> None:
        self.scheduler = AsyncIOScheduler(timezone=self.settings.timezone)
        digest_time = self.settings.daily_digest_time
        self.scheduler.add_job(
            self._send_daily_digest,
            CronTrigger(
                hour=digest_time.hour,
                minute=digest_time.minute,
                timezone=self.settings.timezone,
            ),
            args=[application],
            id="daily_digest",
            replace_existing=True,
            misfire_grace_time=60 * 60,
        )
        for nag_time in self.settings.nag_times:
            job_id = f"nag_{nag_time.hour:02d}_{nag_time.minute:02d}"
            self.scheduler.add_job(
                self._send_nag,
                CronTrigger(
                    hour=nag_time.hour,
                    minute=nag_time.minute,
                    timezone=self.settings.timezone,
                ),
                args=[application],
                id=job_id,
                replace_existing=True,
                misfire_grace_time=60 * 60,
            )
        if self.settings.google_sync_enabled:
            missing = self.settings.google_sync_missing()
            if missing:
                LOGGER.warning(
                    "Google sync is enabled but not ready: %s",
                    "; ".join(missing),
                )
            else:
                sync_time = self.settings.google_sync_time
                self.scheduler.add_job(
                    self._run_google_sync_job,
                    CronTrigger(
                        hour=sync_time.hour,
                        minute=sync_time.minute,
                        timezone=self.settings.timezone,
                    ),
                    args=[application],
                    id="google_sync",
                    replace_existing=True,
                    misfire_grace_time=60 * 60,
                )
        self.scheduler.start()
        LOGGER.info("Scheduler started")

    async def _post_shutdown(self, _application: Application) -> None:
        _ = _application
        if self.scheduler and self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            LOGGER.info("Scheduler stopped")

    async def start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        await self._reply(update, "Reminder bot is ready.\n\n" + HELP_TEXT)

    async def help(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        await self._reply(update, HELP_TEXT)

    async def add(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        text = self._command_text(update)
        try:
            reminder = self.engine.create_reminder_from_text(text)
        except ReminderParseError as exc:
            await self._reply(update, str(exc))
            return
        await self._reply_with_reminder(update, reminder, heading="Added")

    async def list_open(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        now = self.engine.now()
        items = self.repository.list_active(now)
        await self._reply_with_reminder_list(update, "Open reminders", items, now)

    async def today(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        now = self.engine.now()
        start, end = self.engine.local_day_bounds(now)
        items = self.repository.list_today(start, end)
        await self._reply_with_reminder_list(update, "Today", items, now)

    async def overdue(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        now = self.engine.now()
        start, _ = self.engine.local_day_bounds(now)
        items = self.repository.list_overdue(start)
        await self._reply_with_reminder_list(update, "Overdue", items, now)

    async def upcoming(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        now = self.engine.now()
        _, tomorrow = self.engine.local_day_bounds(now)
        items = self.repository.list_upcoming(tomorrow, tomorrow + timedelta(days=14))
        await self._reply_with_reminder_list(update, "Upcoming", items, now)

    async def health(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        scheduler_state = (
            "running" if self.scheduler and self.scheduler.running else "stopped"
        )
        await self._reply(
            update,
            build_health_report(self.settings, self.repository, scheduler_state),
        )

    async def backup(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        try:
            backup_path = create_database_backup(
                self.settings.database_path,
                self.settings.backup_dir,
                self.engine.now(),
            )
        except OperationsError as exc:
            await self._reply(update, str(exc))
            return
        await self._reply_with_document(update, backup_path, "SQLite backup created.")

    async def export(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        try:
            export_path = export_database_json(
                self.settings.database_path,
                self.settings.backup_dir,
                self.engine.now(),
            )
        except OperationsError as exc:
            await self._reply(update, str(exc))
            return
        await self._reply_with_document(update, export_path, "JSON export created.")

    async def done(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return
        reminder_id = await self._require_reminder_id(update, context)
        if reminder_id is None:
            return
        reminder = self.repository.get_reminder(reminder_id)
        if not reminder or not self.repository.complete_reminder(
            reminder_id, self.engine.now()
        ):
            await self._reply(
                update, f"I could not find an open reminder with id {reminder_id}."
            )
            return
        updated = self.repository.get_reminder(reminder_id) or reminder
        await self._reply_with_reminder(update, updated, heading="Done")

    async def snooze(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return
        reminder_id = await self._require_reminder_id(update, context)
        if reminder_id is None:
            return
        expression = " ".join(context.args[1:]) if context.args else ""
        now = self.engine.now()
        try:
            snoozed_until = self.engine.parse_snooze_text(expression, now)
        except ReminderParseError as exc:
            await self._reply(update, str(exc))
            return
        if not self.repository.snooze_reminder(reminder_id, snoozed_until, now):
            await self._reply(
                update, f"I could not find an open reminder with id {reminder_id}."
            )
            return
        reminder = self.repository.get_reminder(reminder_id)
        if reminder:
            await self._reply_with_reminder(update, reminder, heading="Snoozed")
            return
        await self._reply(update, "Snoozed.")

    async def delete(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return
        reminder_id = await self._require_reminder_id(update, context)
        if reminder_id is None:
            return
        reminder = self.repository.get_reminder(reminder_id)
        if not reminder or not self.repository.delete_reminder(reminder_id):
            await self._reply(
                update, f"I could not find a reminder with id {reminder_id}."
            )
            return
        await self._reply(update, f"Deleted: {reminder.title}")

    async def ignore(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            return
        reminder_id = await self._require_reminder_id(update, context)
        if reminder_id is None:
            return
        reminder = self.repository.get_reminder(reminder_id)
        if not reminder or not self.repository.ignore_reminder(
            reminder_id, self.engine.now()
        ):
            await self._reply(
                update, f"I could not find an open reminder with id {reminder_id}."
            )
            return
        updated = self.repository.get_reminder(reminder_id) or reminder
        await self._reply_with_reminder(update, updated, heading="Ignored")

    async def sync(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        _ = _context
        if not self._is_allowed(update):
            return
        try:
            result = self.google_sync_service.sync(now=self.engine.now())
        except GoogleSyncConfigurationError as exc:
            await self._reply(update, str(exc))
            return
        except GoogleSyncError as exc:
            await self._reply(update, str(exc))
            return

        await self._reply(update, result.summary_text())
        if result.created_reminders:
            await self._reply_with_reminder_list(
                update,
                "New Google reminders",
                list(result.created_reminders),
                self.engine.now(),
            )

    async def handle_inline_action(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        _ = _context
        query = update.callback_query
        if query is None or not query.data:
            return
        if not self._is_allowed(update):
            await query.answer(
                "You are not allowed to control this bot.", show_alert=True
            )
            return

        parsed = self._parse_callback_data(query.data)
        if parsed is None:
            await query.answer("Unknown reminder action.", show_alert=True)
            return

        action, reminder_id, option = parsed
        now = self.engine.now()
        reminder = self.repository.get_reminder(reminder_id)
        if reminder is None:
            await query.answer("Reminder not found.", show_alert=True)
            await query.edit_message_reply_markup(reply_markup=None)
            return

        if action == "done":
            success = self.repository.complete_reminder(reminder_id, now)
            heading = "Done"
            answer_text = "Marked done"
        elif action == "ignore":
            success = self.repository.ignore_reminder(reminder_id, now)
            heading = "Ignored"
            answer_text = "Ignored"
        elif action == "snooze" and option is not None:
            expression = self._snooze_expression(option)
            try:
                snoozed_until = self.engine.parse_snooze_text(expression, now)
            except ReminderParseError:
                await query.answer("Could not parse that snooze time.", show_alert=True)
                return
            success = self.repository.snooze_reminder(reminder_id, snoozed_until, now)
            heading = "Snoozed"
            answer_text = f"Snoozed {option} day{'s' if option != 1 else ''}"
        else:
            await query.answer("Unknown reminder action.", show_alert=True)
            return

        if not success:
            await query.answer("Reminder is no longer open.", show_alert=True)
            refreshed = self.repository.get_reminder(reminder_id) or reminder
            await self._edit_reminder_message(
                query, refreshed, heading="Current status"
            )
            return

        updated = self.repository.get_reminder(reminder_id) or reminder
        await query.answer(answer_text)
        await self._edit_reminder_message(query, updated, heading=heading)

    async def handle_error(
        self,
        update: object,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        LOGGER.exception("Unhandled Telegram bot error", exc_info=context.error)
        if not isinstance(update, Update) or not self._is_allowed(update):
            return

        message = update.effective_message
        callback_query = update.callback_query
        try:
            if callback_query is not None:
                await callback_query.answer(
                    "Something went wrong. Please try again.",
                    show_alert=True,
                )
                return
            if message is not None:
                await message.reply_text("Something went wrong. Please try again.")
        except TelegramError:
            LOGGER.exception("Failed to send Telegram error reply")

    async def _send_daily_digest(self, application: Application) -> None:
        now = self.engine.now()
        start, end = self.engine.local_day_bounds(now)
        overdue = self.repository.list_overdue(start)
        today = self.repository.list_today(start, end)
        reminders = [*overdue, *today]
        if not reminders:
            return
        summary = self._summary_text(
            "Daily digest",
            len(reminders),
            extra=f"{len(today)} due today, {len(overdue)} overdue.",
        )
        await application.bot.send_message(
            chat_id=self.settings.allowed_telegram_user_id,
            text=summary,
        )
        await self._send_reminder_cards_to_chat(
            application,
            self.settings.allowed_telegram_user_id,
            reminders,
            now,
        )

    async def _send_nag(self, application: Application) -> None:
        now = self.engine.now()
        due_items = self.repository.list_due_for_nag(now)
        if not due_items:
            return
        await application.bot.send_message(
            chat_id=self.settings.allowed_telegram_user_id,
            text=self._summary_text("Still open", len(due_items)),
        )
        await self._send_reminder_cards_to_chat(
            application,
            self.settings.allowed_telegram_user_id,
            due_items,
            now,
        )
        self.repository.record_reminded([item.id for item in due_items], now)

    async def _run_google_sync_job(self, application: Application) -> None:
        now = self.engine.now()
        try:
            result = self.google_sync_service.sync(now=now)
        except GoogleSyncConfigurationError as exc:
            LOGGER.warning("Skipping scheduled Google sync: %s", exc)
            await self._send_error_alert(
                application,
                "Google sync skipped",
                str(exc),
            )
            return
        except GoogleSyncError as exc:
            LOGGER.warning("Scheduled Google sync failed: %s", exc)
            await self._send_error_alert(
                application,
                "Google sync failed",
                str(exc),
            )
            return

        if not self._sync_result_needs_attention(result):
            return
        await application.bot.send_message(
            chat_id=self.settings.allowed_telegram_user_id,
            text=result.summary_text(),
        )
        await self._send_reminder_cards_to_chat(
            application,
            self.settings.allowed_telegram_user_id,
            list(result.created_reminders),
            now,
        )

    def _is_allowed(self, update: Update) -> bool:
        user = update.effective_user
        if user and user.id == self.settings.allowed_telegram_user_id:
            return True
        if user:
            LOGGER.warning(
                "Ignoring Telegram update from unauthorized user id %s", user.id
            )
        return False

    async def _require_reminder_id(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int | None:
        if not context.args:
            await self._reply(update, "Please include a reminder id, like /done 4.")
            return None
        try:
            return int(context.args[0])
        except ValueError:
            await self._reply(update, "Reminder id must be a number.")
            return None

    def _command_text(self, update: Update) -> str:
        message = update.effective_message
        if not message or not message.text:
            return ""
        parts = message.text.split(maxsplit=1)
        return parts[1] if len(parts) > 1 else ""

    async def _reply(
        self,
        update: Update,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        message = update.effective_message
        if message:
            await message.reply_text(text, reply_markup=reply_markup)

    async def _reply_with_document(
        self,
        update: Update,
        path,
        caption: str,
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        try:
            with path.open("rb") as document:
                await message.reply_document(
                    document=document,
                    filename=path.name,
                    caption=f"{caption}\nSaved at: {path}",
                )
        except (OSError, TelegramError):
            LOGGER.exception("Failed to send operations file through Telegram")
            await self._reply(update, f"{caption}\nSaved at: {path}")

    async def _reply_with_reminder(
        self, update: Update, reminder, heading: str | None = None
    ) -> None:
        await self._reply(
            update,
            self.engine.build_card_text(reminder, heading=heading),
            reply_markup=self._reminder_reply_markup(reminder),
        )

    async def _reply_with_reminder_list(
        self,
        update: Update,
        title: str,
        items,
        now,
    ) -> None:
        if not items:
            await self._reply(update, f"{title}\nNo reminders found.")
            return
        await self._reply(update, self._summary_text(title, len(items)))
        message = update.effective_message
        if message is None:
            return
        for item in items:
            await message.reply_text(
                self.engine.build_card_text(item, now),
                reply_markup=self._reminder_reply_markup(item),
            )

    async def _send_reminder_cards_to_chat(
        self,
        application: Application,
        chat_id: int,
        items,
        now,
    ) -> None:
        for item in items:
            message = await application.bot.send_message(
                chat_id=chat_id,
                text=self.engine.build_card_text(item, now),
                reply_markup=self._reminder_reply_markup(item),
            )
            self.repository.log_telegram_message(item.id, str(message.message_id), now)

    async def _send_error_alert(
        self,
        application: Application,
        title: str,
        detail: str,
    ) -> None:
        try:
            await application.bot.send_message(
                chat_id=self.settings.allowed_telegram_user_id,
                text=f"{title}\n{detail}",
            )
        except TelegramError:
            LOGGER.exception("Failed to send Telegram error alert")

    async def _edit_reminder_message(
        self, query, reminder, heading: str | None
    ) -> None:
        await query.edit_message_text(
            text=self.engine.build_card_text(reminder, heading=heading),
            reply_markup=self._reminder_reply_markup(reminder),
        )

    def _reminder_reply_markup(self, reminder) -> InlineKeyboardMarkup | None:
        if reminder.status not in {"open", "snoozed"}:
            return None
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Done",
                        callback_data=self._callback_data("done", reminder.id),
                    ),
                    InlineKeyboardButton(
                        INLINE_SNOOZE_OPTIONS[0][1],
                        callback_data=self._callback_data(
                            "snooze", reminder.id, INLINE_SNOOZE_OPTIONS[0][0]
                        ),
                    ),
                ],
                [
                    InlineKeyboardButton(
                        INLINE_SNOOZE_OPTIONS[1][1],
                        callback_data=self._callback_data(
                            "snooze", reminder.id, INLINE_SNOOZE_OPTIONS[1][0]
                        ),
                    ),
                    InlineKeyboardButton(
                        "Ignore",
                        callback_data=self._callback_data("ignore", reminder.id),
                    ),
                ],
            ]
        )

    def _callback_data(
        self,
        action: str,
        reminder_id: int,
        option: int | None = None,
    ) -> str:
        if option is None:
            return f"{CALLBACK_PREFIX}:{action}:{reminder_id}"
        return f"{CALLBACK_PREFIX}:{action}:{option}:{reminder_id}"

    def _parse_callback_data(self, data: str) -> tuple[str, int, int | None] | None:
        parts = data.split(":")
        if len(parts) < 3 or parts[0] != CALLBACK_PREFIX:
            return None
        action = parts[1]
        try:
            if action == "snooze" and len(parts) == 4:
                return action, int(parts[3]), int(parts[2])
            if action in {"done", "ignore"} and len(parts) == 3:
                return action, int(parts[2]), None
        except ValueError:
            return None
        return None

    def _summary_text(self, title: str, count: int, extra: str | None = None) -> str:
        reminder_word = "reminder" if count == 1 else "reminders"
        lines = [title, f"{count} {reminder_word}.", "Tap a button below any reminder."]
        if extra:
            lines.insert(1, extra)
        return "\n".join(lines)

    def _snooze_expression(self, days: int) -> str:
        if days == 1:
            return "tomorrow"
        return f"in {days} days"

    def _sync_result_needs_attention(self, result) -> bool:
        return bool(
            result.created_reminders
            or result.reminders_updated
            or result.source_events_removed
        )
