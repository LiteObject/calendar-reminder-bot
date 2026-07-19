import unittest
from datetime import datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from calendar_reminder_bot.config import Settings
from calendar_reminder_bot.db import ReminderRepository
from calendar_reminder_bot.web_ui import (
    EDITABLE_SETTINGS,
    _build_handler,
    _delete_confirmation_dialog,
    _more_dialog,
    _restore_return_path,
    _setting_control,
    _view_tabs,
)


class WebUIContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temp_dir.name)
        self.database_path = root / "reminders.sqlite3"
        self.repository = ReminderRepository(self.database_path)
        self.repository.initialize()
        self.item = self.repository.add_manual_reminder(
            "Review mobile UI",
            datetime(2030, 5, 20, 17, tzinfo=ZoneInfo("UTC")),
        )
        self.settings = Settings(
            telegram_bot_token="",
            allowed_telegram_user_id=0,
            database_path=self.database_path,
            timezone_name="UTC",
            daily_digest_time=time(6),
            nag_times=(time(8),),
            backup_dir=root / "backups",
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_delete_restore_preserves_reminder(self) -> None:
        self.assertTrue(self.repository.delete_reminder(self.item.id))
        deleted = self.repository.get_reminder(self.item.id)
        self.assertIsNotNone(deleted)
        self.assertEqual(deleted.status, "deleted")

        self.assertTrue(self.repository.restore_reminder(self.item.id))
        restored = self.repository.get_reminder(self.item.id)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.status, "open")

    def test_deleted_reminder_is_excluded_from_sync_duplicate_matching(self) -> None:
        self.assertTrue(self.repository.delete_reminder(self.item.id))
        duplicate = self.repository.get_duplicate_synced_reminder(
            provider="google",
            source_event_id=99,
            ical_uid=None,
            title=self.item.title,
            start_at=self.item.due_at,
            occurrence_id=None,
        )
        self.assertIsNone(duplicate)

    def test_reminder_table_and_delete_markup_are_accessible(self) -> None:
        handler = _build_handler(self.settings, self.repository)
        instance = handler.__new__(handler)
        table = instance._reminder_table([self.item])
        self.assertIn('data-label="Title"', table)
        self.assertIn('scope="col"', table)

        delete_dialog = _delete_confirmation_dialog(
            self.item,
            "/reminders/action",
            '<input type="hidden" name="action" value="delete">',
        )
        self.assertIn('class="confirm-dialog"', delete_dialog)
        self.assertIn("Delete permanently", delete_dialog)
        self.assertIn('type="submit"', delete_dialog)

        more_dialog = _more_dialog(
            self.item, '<input type="hidden" name="view" value="open">'
        )
        self.assertIn(
            "showDeleteDialog('delete-reminder-1', 'more-reminder-1', 'more-trigger-1')",
            more_dialog,
        )

    def test_navigation_and_redirect_paths_are_scoped(self) -> None:
        tabs = _view_tabs("today")
        self.assertIn('aria-current="page"', tabs)
        self.assertIn('class="mobile-view-select"', tabs)
        self.assertEqual(_restore_return_path("/duplicates"), "/duplicates")
        self.assertEqual(
            _restore_return_path("/reminders?view=overdue"),
            "/reminders?view=overdue",
        )
        self.assertEqual(
            _restore_return_path("https://example.invalid"), "/reminders?view=open"
        )

    def test_token_control_does_not_render_existing_secret(self) -> None:
        setting = next(
            setting for setting in EDITABLE_SETTINGS if setting.key == "WEB_UI_TOKEN"
        )
        control = _setting_control(setting, "existing-secret")
        self.assertNotIn("existing-secret", control)
        self.assertIn("Leave blank to keep current token", control)


if __name__ == "__main__":
    unittest.main()
