from __future__ import annotations

import base64
import html
import logging
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from .calendar_sync.google_calendar import (
    GoogleCalendarSyncService,
    GoogleSyncConfigurationError,
    GoogleSyncError,
)
from .config import Settings
from .db import ReminderRepository
from .google_auth import (
    GoogleAuthError,
    build_google_authorization_url,
    complete_google_authorization,
    google_auth_status,
)
from .operations import (
    OperationsError,
    build_health_report,
    create_database_backup,
    export_database_json,
)
from .reminder_engine import ReminderEngine, ReminderParseError

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class EditableSetting:
    key: str
    label: str
    description: str
    kind: str = "text"


EDITABLE_SETTINGS: tuple[EditableSetting, ...] = (
    EditableSetting(
        "LOCAL_TIMEZONE", "Timezone", "IANA timezone name, such as America/Chicago."
    ),
    EditableSetting("DAILY_DIGEST_TIME", "Daily digest", "HH:MM local time."),
    EditableSetting("NAG_TIMES", "Nag times", "Comma-separated HH:MM local times."),
    EditableSetting(
        "LOG_LEVEL", "Log level", "DEBUG, INFO, WARNING, ERROR, or CRITICAL."
    ),
    EditableSetting(
        "GOOGLE_SYNC_ENABLED",
        "Google sync",
        "Enable scheduled/manual Google sync.",
        "bool",
    ),
    EditableSetting("GOOGLE_SYNC_TIME", "Google sync time", "HH:MM local time."),
    EditableSetting(
        "GOOGLE_LOOKAHEAD_DAYS", "Google lookahead days", "Positive number of days."
    ),
    EditableSetting(
        "GOOGLE_CALENDAR_IDS",
        "Google calendars",
        "Comma-separated calendar IDs, or all.",
    ),
    EditableSetting(
        "BACKUP_DIR", "Backup directory", "Where backups and exports are written."
    ),
    EditableSetting("LOG_FILE_PATH", "Log file", "Optional rotating log file path."),
    EditableSetting("LOG_MAX_BYTES", "Log max bytes", "Positive log rotation size."),
    EditableSetting(
        "LOG_BACKUP_COUNT", "Log backup count", "Number of rotated log files to keep."
    ),
    EditableSetting(
        "WEB_UI_ENABLED", "Web UI", "Enable the local management UI.", "bool"
    ),
    EditableSetting(
        "WEB_UI_PORT",
        "Web UI port",
        "Container port. Docker maps localhost:8765 by default.",
    ),
    EditableSetting(
        "WEB_UI_TOKEN",
        "Web UI token",
        "Optional Basic Auth password for username admin.",
        "password",
    ),
)

SENSITIVE_KEYS = {"TELEGRAM_BOT_TOKEN", "GOOGLE_TOKEN_PATH", "GOOGLE_CREDENTIALS_PATH"}


class WebUIHandle:
    def __init__(self, server: ThreadingHTTPServer, thread: threading.Thread) -> None:
        self.server = server
        self.thread = thread

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def start_web_ui(settings: Settings, repository: ReminderRepository) -> WebUIHandle:
    handler = _build_handler(settings, repository)
    server = ThreadingHTTPServer((settings.web_ui_host, settings.web_ui_port), handler)
    thread = threading.Thread(target=server.serve_forever, name="web-ui", daemon=True)
    thread.start()
    LOGGER.info(
        "Web UI started on %s:%s",
        settings.web_ui_host,
        server.server_address[1],
    )
    return WebUIHandle(server, thread)


def _build_handler(settings: Settings, repository: ReminderRepository):
    class WebUIRequestHandler(BaseHTTPRequestHandler):
        server_version = "CalendarReminderBotUI/0.1"
        settings: ClassVar[Settings]
        repository: ClassVar[ReminderRepository]
        engine: ClassVar[ReminderEngine]
        sync_service: ClassVar[GoogleCalendarSyncService]
        sync_lock: ClassVar[threading.Lock]
        google_auth_states: ClassVar[dict[str, str]]

        def do_GET(self) -> None:
            route = urlparse(self.path).path
            if route == "/google/callback":
                self._google_callback()
                return
            if not self._authorize():
                return
            if route == "/":
                self._dashboard()
            elif route == "/reminders":
                self._reminders_page()
            elif route == "/duplicates":
                self._duplicates_page()
            elif route == "/google":
                self._google_page()
            elif route in {"/admin", "/operations", "/settings"}:
                self._admin_page()
            elif route.startswith("/download/"):
                self._download(route.removeprefix("/download/"))
            elif route == "/healthz":
                self._send_text("ok")
            else:
                self._not_found()

        def do_POST(self) -> None:
            if not self._authorize():
                return
            route = urlparse(self.path).path
            form = self._read_form()
            if route == "/reminders/add":
                self._add_reminder(form)
            elif route == "/reminders/update":
                self._update_reminder(form)
            elif route == "/reminders/action":
                self._reminder_action(form)
            elif route == "/duplicates/delete":
                self._delete_duplicate(form)
            elif route == "/google/start":
                self._start_google_auth()
            elif route == "/sync":
                self._run_sync()
            elif route == "/backup":
                self._run_backup()
            elif route == "/export":
                self._run_export()
            elif route == "/settings":
                self._save_settings(form)
            else:
                self._not_found()

        def _authorize(self) -> bool:
            token = self.settings.web_ui_token
            if not token:
                return True
            header = self.headers.get("Authorization", "")
            expected = "Basic " + base64.b64encode(
                f"admin:{token}".encode("utf-8")
            ).decode("ascii")
            if secrets.compare_digest(header, expected):
                return True
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="Calendar Reminder Bot"')
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Authentication required")
            return False

        def _dashboard(self) -> None:
            now = self.engine.now()
            start, end = self.engine.local_day_bounds(now)
            active = self.repository.list_active(now)
            today = self.repository.list_today(start, end)
            overdue = self.repository.list_overdue(start)
            upcoming = self.repository.list_upcoming(end, end + timedelta(days=14))
            content = f"""
            <section class="band">
              <div class="metrics">
                {_metric("Open", len(active))}
                {_metric("Due Today", len(today))}
                {_metric("Overdue", len(overdue), "danger" if overdue else "")}
                {_metric("Upcoming", len(upcoming))}
              </div>
            </section>
            <section class="layout two">
              <div class="panel">
                <div class="panel-header"><h2>Current Work</h2><a class="link" href="/reminders">View all</a></div>
                {self._reminder_table(active[:8], compact=True)}
              </div>
              <div class="panel">
                <div class="panel-header"><h2>Operations</h2><a class="link" href="/admin">Details</a></div>
                {self._operation_buttons()}
                <pre class="health">{_escape(build_health_report(self.settings, self.repository, "web UI"))}</pre>
              </div>
            </section>
            """
            self._send_page("Dashboard", "dashboard", content)

        def _reminders_page(self) -> None:
            query = parse_qs(urlparse(self.path).query)
            view = query.get("view", ["open"])[0]
            now = self.engine.now()
            start, end = self.engine.local_day_bounds(now)
            if view == "today":
                title = "Due Today"
                items = self.repository.list_today(start, end)
            elif view == "overdue":
                title = "Overdue"
                items = self.repository.list_overdue(start)
            elif view == "upcoming":
                title = "Upcoming"
                items = self.repository.list_upcoming(end, end + timedelta(days=14))
            else:
                title = "Open Reminders"
                items = self.repository.list_active(now)
                view = "open"

            duplicate_groups = (
                self.repository.list_active_duplicate_groups(
                    now, self.settings.timezone
                )
                if view == "open"
                else []
            )
            duplicate_count = sum(len(group) - 1 for group in duplicate_groups)
            duplicate_link = ""
            if duplicate_count:
                duplicate_link = f'<a class="pill attention" href="/duplicates">{duplicate_count} duplicate rows</a>'

            content = f"""
            <section class="band controls-band">
              <form method="post" action="/reminders/add" class="add-form">
                <label for="reminder-text">Add reminder</label>
                <input id="reminder-text" name="text" placeholder="Pay electric bill | May 20 5pm" required>
                                <input type="hidden" name="view" value="{_escape(view)}">
                <button type="submit">Add</button>
              </form>
            </section>
            <section class="panel">
                            <div class="panel-header"><h2>{_escape(title)}</h2><div class="header-tools">{duplicate_link}{_view_tabs(view)}</div></div>
                            {self._reminder_table(items, view=view, duplicate_groups=duplicate_groups)}
            </section>
            """
            self._send_page("Reminders", "reminders", content)

        def _duplicates_page(self) -> None:
            groups = self.repository.list_active_duplicate_groups(
                self.engine.now(), self.settings.timezone
            )
            duplicate_count = sum(len(group) - 1 for group in groups)
            if groups:
                body = "".join(
                    self._duplicate_group(index + 1, group)
                    for index, group in enumerate(groups)
                )
            else:
                body = '<p class="empty">No duplicate reminders found.</p>'
            content = f"""
            <section class="panel">
              <div class="panel-header"><h2>Duplicate Reminders</h2><span class="pill">{duplicate_count} extra</span></div>
              {body}
            </section>
            """
            self._send_page("Duplicates", "duplicates", content)

        def _google_page(self) -> None:
            status = google_auth_status(self.settings)
            query = parse_qs(urlparse(self.path).query)
            credential_state = "Found" if status.credentials_exists else "Missing"
            token_state = "Ready" if status.token_ready else "Needs auth"
            start_disabled = "" if status.credentials_exists else "disabled"
            calendar_disabled = "" if status.token_exists else "disabled"
            start_label = (
                "Reauthorize Google" if status.token_exists else "Authorize Google"
            )
            missing_note = ""
            if not status.credentials_exists:
                missing_note = f'<p class="warning">Missing credentials file: {_escape(status.credentials_path)}</p>'
            calendars = ""
            if query.get("calendars", [""])[0] == "1":
                calendars = self._google_calendars()
            content = f"""
            <section class="layout two">
              <div class="panel">
                <div class="panel-header"><h2>Google Authorization</h2><span class="pill">{_escape(token_state)}</span></div>
                {missing_note}
                <table class="kv"><tbody>
                  <tr><th>Credentials</th><td>{_escape(credential_state)}</td></tr>
                  <tr><th>Token</th><td>{_escape(status.message)}</td></tr>
                  <tr><th>Credentials path</th><td>{_escape(str(status.credentials_path))}</td></tr>
                  <tr><th>Token path</th><td>{_escape(str(status.token_path))}</td></tr>
                  <tr><th>Sync</th><td>{'Enabled' if self.settings.google_sync_enabled else 'Disabled'}</td></tr>
                </tbody></table>
                <div class="button-row">
                  <form method="post" action="/google/start"><button class="primary" type="submit" {start_disabled}>{_escape(start_label)}</button></form>
                  <form method="get" action="/google"><input type="hidden" name="calendars" value="1"><button class="secondary" type="submit" {calendar_disabled}>Check Calendars</button></form>
                </div>
              </div>
              <div class="panel">
                <div class="panel-header"><h2>Calendars</h2></div>
                {calendars or '<p class="empty">No calendar check has run.</p>'}
              </div>
            </section>
            """
            self._send_page("Google", "google", content)

        def _admin_page(self) -> None:
            query = parse_qs(urlparse(self.path).query)
            download = query.get("download", [""])[0]
            download_link = ""
            if download:
                safe_name = quote(Path(download).name)
                download_link = f'<p class="notice inline">Download ready: <a href="/download/{safe_name}">{_escape(Path(download).name)}</a></p>'
            values = _read_config_values(self.settings.web_ui_config_path)
            config_path = self.settings.web_ui_config_path
            form_controls = []
            for setting in EDITABLE_SETTINGS:
                value = values.get(
                    setting.key, _setting_value(self.settings, setting.key)
                )
                form_controls.append(_setting_control(setting, value))
            sensitive_rows = "".join(
                f"<tr><th>{_escape(key)}</th><td>{'configured' if values.get(key) else 'not shown'}</td></tr>"
                for key in sorted(SENSITIVE_KEYS)
            )
            disabled_note = ""
            if config_path is None:
                disabled_note = '<p class="warning">Settings editing is unavailable because WEB_UI_CONFIG_PATH is not configured.</p>'
            elif not config_path.exists():
                disabled_note = f'<p class="warning">Settings file not found: {_escape(str(config_path))}</p>'
            content = f"""
                        <section class="panel admin-actions">
                            <div class="panel-header"><h2>Operations</h2></div>
                            {self._operation_buttons()}
                            {download_link}
                        </section>
                        <section class="layout two admin-grid">
              <div class="panel">
                <div class="panel-header"><h2>Editable Settings</h2></div>
                <p class="muted">Changes are written to {_escape(str(config_path or 'no config file'))}. Restart the container for runtime settings to reload.</p>
                {disabled_note}
                <form method="post" action="/settings" class="settings-form">
                  {''.join(form_controls)}
                  <button type="submit" {'disabled' if disabled_note else ''}>Save Settings</button>
                </form>
              </div>
                            <aside class="admin-sidebar">
                                <section class="panel">
                                    <div class="panel-header"><h2>Health</h2></div>
                                    <pre class="health">{_escape(build_health_report(self.settings, self.repository, "web UI"))}</pre>
                                </section>
                                <section class="panel">
                                    <div class="panel-header"><h2>Runtime</h2></div>
                                    <table class="kv"><tbody>
                                        <tr><th>Database</th><td>{_escape(str(self.settings.database_path))}</td></tr>
                                        <tr><th>Backup dir</th><td>{_escape(str(self.settings.backup_dir))}</td></tr>
                                        <tr><th>Web UI binding</th><td>{_escape(self.settings.web_ui_host)}:{self.settings.web_ui_port}</td></tr>
                                        <tr><th>Auth</th><td>{'Basic Auth enabled' if self.settings.web_ui_token else 'Localhost only, no UI token'}</td></tr>
                                    </tbody></table>
                                    <h3>Hidden Settings</h3>
                                    <table class="kv"><tbody>{sensitive_rows}</tbody></table>
                                </section>
                            </aside>
            </section>
            """
            self._send_page("Admin", "admin", content)

        def _add_reminder(self, form: dict[str, str]) -> None:
            text = form.get("text", "")
            try:
                reminder = self.engine.create_reminder_from_text(text)
            except ReminderParseError as exc:
                self._redirect(_reminders_path(form), error=str(exc))
                return
            self._redirect(
                _reminders_path(form), notice=f"Added reminder {reminder.id}."
            )

        def _update_reminder(self, form: dict[str, str]) -> None:
            try:
                reminder_id = int(form.get("id", ""))
            except ValueError:
                self._redirect(
                    _reminders_path(form), error="Reminder id must be a number."
                )
                return
            title = form.get("title", "").strip()
            if not title:
                self._redirect(_reminders_path(form), error="Title is required.")
                return
            now = self.engine.now()
            try:
                due_at = self._parse_due_form_value(form.get("due_at", ""), now)
            except ReminderParseError as exc:
                self._redirect(_reminders_path(form), error=str(exc))
                return
            reminder = self.repository.get_reminder(reminder_id)
            if reminder is None:
                self._redirect(
                    _reminders_path(form),
                    error=f"Reminder {reminder_id} was not found.",
                )
                return
            notes = form.get("notes", "").strip() or None
            success = self.repository.update_reminder(
                reminder_id,
                title=title,
                due_at=due_at,
                notes=notes,
                now=now,
            )
            if not success:
                self._redirect(
                    _reminders_path(form),
                    error=f"Reminder {reminder_id} is not open or was not found.",
                )
                return
            notice = f"Updated reminder {reminder_id}."
            if reminder.source_event_id is not None:
                notice += " Google sync may update it again."
            self._redirect(_reminders_path(form), notice=notice)

        def _parse_due_form_value(self, value: str, now: datetime) -> datetime:
            text = value.strip()
            if not text:
                raise ReminderParseError("Due date is required.")
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return self.engine.parse_due_text(text, now)
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=self.settings.timezone)
            return parsed.astimezone(self.settings.timezone)

        def _reminder_action(self, form: dict[str, str]) -> None:
            try:
                reminder_id = int(form.get("id", ""))
            except ValueError:
                self._redirect(
                    _reminders_path(form), error="Reminder id must be a number."
                )
                return
            action = form.get("action", "")
            now = self.engine.now()
            if action == "done":
                success = self.repository.complete_reminder(reminder_id, now)
                label = "Marked done"
            elif action == "ignore":
                success = self.repository.ignore_reminder(reminder_id, now)
                label = "Ignored"
            elif action == "delete":
                success = self.repository.delete_reminder(reminder_id)
                label = "Deleted"
            elif action == "snooze":
                try:
                    snoozed_until = self.engine.parse_snooze_text(
                        form.get("snooze", "tomorrow"), now
                    )
                except ReminderParseError as exc:
                    self._redirect(_reminders_path(form), error=str(exc))
                    return
                success = self.repository.snooze_reminder(
                    reminder_id, snoozed_until, now
                )
                label = "Snoozed"
            else:
                self._redirect(_reminders_path(form), error="Unknown reminder action.")
                return
            if success:
                self._redirect(
                    _reminders_path(form), notice=f"{label} reminder {reminder_id}."
                )
                return
            self._redirect(
                _reminders_path(form),
                error=f"Reminder {reminder_id} is not open or was not found.",
            )

        def _delete_duplicate(self, form: dict[str, str]) -> None:
            try:
                reminder_id = int(form.get("id", ""))
            except ValueError:
                self._redirect("/duplicates", error="Reminder id must be a number.")
                return
            reminder = self.repository.get_reminder(reminder_id)
            if reminder is None:
                self._redirect(
                    "/duplicates", error=f"Reminder {reminder_id} was not found."
                )
                return
            if not self.repository.delete_reminder(reminder_id):
                self._redirect(
                    "/duplicates", error=f"Reminder {reminder_id} could not be deleted."
                )
                return
            self._redirect(
                "/duplicates", notice=f"Deleted duplicate reminder {reminder_id}."
            )

        def _start_google_auth(self) -> None:
            redirect_uri = self._google_redirect_uri()
            try:
                authorization_url, state = build_google_authorization_url(
                    self.settings, redirect_uri
                )
            except GoogleAuthError as exc:
                self._redirect("/google", error=str(exc))
                return
            self.google_auth_states[state] = redirect_uri
            self._redirect_external(authorization_url)

        def _google_callback(self) -> None:
            query = parse_qs(urlparse(self.path).query)
            if query.get("error"):
                self._redirect("/google", error=query["error"][-1])
                return
            state = query.get("state", [""])[-1]
            if not state:
                self._redirect(
                    "/google", error="Google authorization response is missing state."
                )
                return
            redirect_uri = self.google_auth_states.pop(state, "")
            if not redirect_uri:
                self._redirect(
                    "/google",
                    error="Google authorization session was not found or expired.",
                )
                return
            try:
                complete_google_authorization(
                    self.settings,
                    redirect_uri,
                    self._absolute_url(),
                )
            except GoogleAuthError as exc:
                self._redirect("/google", error=str(exc))
                return
            self._redirect(
                "/google", notice="Google authorization complete. Token saved."
            )

        def _run_sync(self) -> None:
            if not self.sync_lock.acquire(blocking=False):
                self._redirect("/admin", error="A Google sync is already running.")
                return
            try:
                result = self.sync_service.sync(now=self.engine.now())
            except GoogleSyncConfigurationError as exc:
                self._redirect("/admin", error=str(exc))
            except GoogleSyncError as exc:
                self._redirect("/admin", error=str(exc))
            finally:
                self.sync_lock.release()
            if "result" in locals():
                self._redirect(
                    "/admin", notice=result.summary_text().replace("\n", " | ")
                )

        def _google_calendars(self) -> str:
            from google.auth.exceptions import GoogleAuthError as GoogleLibraryAuthError
            from googleapiclient.errors import HttpError

            try:
                calendars = self.sync_service.list_available_calendars()
            except (
                GoogleSyncConfigurationError,
                GoogleSyncError,
                GoogleLibraryAuthError,
                HttpError,
                OSError,
                ValueError,
            ) as exc:
                LOGGER.warning("Google calendar check failed: %s", exc)
                return (
                    f'<p class="warning">Could not load calendars: {_escape(exc)}</p>'
                )
            if not calendars:
                return '<p class="empty">No calendars found.</p>'
            rows = "".join(
                f"<tr><td>{_escape(name)}</td><td>{_escape(calendar_id)}</td></tr>"
                for calendar_id, name in calendars
            )
            return f"""
            <div class="table-wrap"><table>
              <thead><tr><th>Name</th><th>Calendar ID</th></tr></thead>
              <tbody>{rows}</tbody>
            </table></div>
            """

        def _run_backup(self) -> None:
            try:
                backup_path = create_database_backup(
                    self.settings.database_path,
                    self.settings.backup_dir,
                    self.engine.now(),
                )
            except OperationsError as exc:
                self._redirect("/admin", error=str(exc))
                return
            self._redirect(
                "/admin",
                notice=f"SQLite backup created: {backup_path.name}",
                download=backup_path.name,
            )

        def _run_export(self) -> None:
            try:
                export_path = export_database_json(
                    self.settings.database_path,
                    self.settings.backup_dir,
                    self.engine.now(),
                )
            except OperationsError as exc:
                self._redirect("/admin", error=str(exc))
                return
            self._redirect(
                "/admin",
                notice=f"JSON export created: {export_path.name}",
                download=export_path.name,
            )

        def _save_settings(self, form: dict[str, str]) -> None:
            config_path = self.settings.web_ui_config_path
            if config_path is None or not config_path.exists():
                self._redirect("/admin", error="Settings file is not available.")
                return
            updates = {
                setting.key: form.get(setting.key, "").strip()
                for setting in EDITABLE_SETTINGS
            }
            try:
                _write_config_values(config_path, updates)
            except OSError as exc:
                self._redirect("/admin", error=f"Could not save settings: {exc}")
                return
            self._redirect(
                "/admin",
                notice="Settings saved. Restart the container to apply runtime changes.",
            )

        def _operation_buttons(self) -> str:
            return """
            <div class="button-grid">
                            <form method="post" action="/sync" data-busy-message="Running Google sync. This can take a moment." data-loading-text="Running Sync..."><button class="primary" type="submit">Run Sync</button></form>
                            <form method="post" action="/backup"><button class="secondary" type="submit">Create Backup</button></form>
                            <form method="post" action="/export"><button class="secondary" type="submit">Export JSON</button></form>
            </div>
            """

        def _reminder_table(
            self,
            items,
            compact: bool = False,
            view: str = "open",
            duplicate_groups=None,
        ) -> str:
            if not items:
                return '<p class="empty">No reminders found.</p>'
            now = self.engine.now()
            duplicate_ids = _duplicate_item_ids(duplicate_groups or [])
            rows = []
            for item in items:
                due = self.engine.format_item(item, now).split(" - ", maxsplit=1)[-1]
                is_duplicate = not compact and item.id in duplicate_ids
                actions = (
                    ""
                    if compact
                    else f"<td>{_action_forms(item, view, self.settings.timezone)}</td>"
                )
                row_class = ' class="is-duplicate"' if is_duplicate else ""
                rows.append(
                    f'<tr{row_class}><td class="id">{item.id}</td><td>{_title_cell(item, is_duplicate)}</td><td class="due-cell">{_escape(due)}</td><td>{_status_badge(item.status)}</td>{actions}</tr>'
                )
            action_heading = (
                "" if compact else '<th class="actions-heading">Actions</th>'
            )
            return f"""
            <div class="table-wrap"><table>
              <thead><tr><th>ID</th><th>Title</th><th>Due</th><th>Status</th>{action_heading}</tr></thead>
              <tbody>{''.join(rows)}</tbody>
            </table></div>
            """

        def _duplicate_group(self, group_number: int, items) -> str:
            now = self.engine.now()
            rows = []
            for index, item in enumerate(items):
                due = self.engine.format_item(item, now).split(" - ", maxsplit=1)[-1]
                action = '<span class="pill">Keep</span>'
                if index > 0:
                    action = f"""
                    <form method="post" action="/duplicates/delete">
                      <input type="hidden" name="id" value="{item.id}">
                      <button class="danger" type="submit">Delete</button>
                    </form>
                    """
                rows.append(
                    f'<tr><td class="id">{item.id}</td><td>{_escape(item.title)}</td><td>{_escape(due)}</td><td>{_escape(item.status)}</td><td>{action}</td></tr>'
                )
            return f"""
            <div class="duplicate-group">
              <div class="duplicate-heading"><h3>Group {group_number}</h3><span>{len(items)} reminders</span></div>
              <div class="table-wrap"><table>
                <thead><tr><th>ID</th><th>Title</th><th>Due</th><th>Status</th><th>Action</th></tr></thead>
                <tbody>{''.join(rows)}</tbody>
              </table></div>
            </div>
            """

        def _download(self, name: str) -> None:
            filename = Path(unquote(name)).name
            path = (self.settings.backup_dir / filename).resolve()
            root = self.settings.backup_dir.resolve()
            if root != path.parent or not path.is_file():
                self._not_found()
                return
            content_type = (
                "application/json"
                if path.suffix == ".json"
                else "application/octet-stream"
            )
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header(
                "Content-Disposition", f'attachment; filename="{path.name}"'
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_form(self) -> dict[str, str]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            if length > 65_536:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            parsed = parse_qs(raw, keep_blank_values=True)
            return {key: values[-1] if values else "" for key, values in parsed.items()}

        def _send_page(self, title: str, active: str, content: str) -> None:
            query = parse_qs(urlparse(self.path).query)
            notice = query.get("notice", [""])[0]
            error = query.get("error", [""])[0]
            alert = ""
            if notice:
                alert += f'<p class="notice">{_escape(notice)}</p>'
            if error:
                alert += f'<p class="error">{_escape(error)}</p>'
            body = _page_shell(
                title, active, alert + content, self.settings.web_ui_token is not None
            )
            self._send_html(body)

        def _redirect(
            self,
            path: str,
            notice: str | None = None,
            error: str | None = None,
            download: str | None = None,
        ) -> None:
            params = {}
            if notice:
                params["notice"] = notice
            if error:
                params["error"] = error
            if download:
                params["download"] = download
            location = path
            if params:
                separator = "&" if "?" in location else "?"
                location += separator + urlencode(params)
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            self.end_headers()

        def _redirect_external(self, location: str) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            self.end_headers()

        def _google_redirect_uri(self) -> str:
            return f"{self._origin()}/google/callback"

        def _absolute_url(self) -> str:
            return f"{self._origin()}{self.path}"

        def _origin(self) -> str:
            host = self.headers.get("Host") or f"127.0.0.1:{self.settings.web_ui_port}"
            return f"http://{host}"

        def _send_html(self, body: str) -> None:
            data = body.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_text(self, body: str) -> None:
            data = body.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _not_found(self) -> None:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not found")

    WebUIRequestHandler.settings = settings
    WebUIRequestHandler.repository = repository
    WebUIRequestHandler.engine = ReminderEngine(repository, settings.timezone)
    WebUIRequestHandler.sync_service = GoogleCalendarSyncService(settings, repository)
    WebUIRequestHandler.sync_lock = threading.Lock()
    WebUIRequestHandler.google_auth_states = {}
    return WebUIRequestHandler


def _metric(label: str, value: int, tone: str = "") -> str:
    return f'<div class="metric {tone}"><span>{_escape(label)}</span><strong>{value}</strong></div>'


def _view_tabs(active: str) -> str:
    tabs = [
        ("open", "Open"),
        ("today", "Today"),
        ("overdue", "Overdue"),
        ("upcoming", "Upcoming"),
    ]
    return (
        '<nav class="tabs">'
        + "".join(
            f'<a class="{"active" if key == active else ""}" href="/reminders?view={key}">{label}</a>'
            for key, label in tabs
        )
        + "</nav>"
    )


def _duplicate_item_ids(groups) -> set[int]:
    return {item.id for group in groups for item in group}


def _title_cell(item, is_duplicate: bool) -> str:
    tags = []
    if item.source_provider:
        tags.append(f'<span class="tag">{_escape(item.source_provider)}</span>')
    if is_duplicate:
        tags.append('<span class="tag warning-tag">Possible duplicate</span>')
    tag_row = f'<span class="tag-row">{"".join(tags)}</span>' if tags else ""
    return f'<span class="title-stack"><strong>{_escape(item.title)}</strong>{tag_row}</span>'


def _status_badge(status: str) -> str:
    tone = "status-open" if status == "open" else "status-muted"
    if status == "snoozed":
        tone = "status-snoozed"
    return f'<span class="status-badge {tone}">{_escape(status)}</span>'


def _hidden_action_fields(reminder_id: int, action: str, view_input: str) -> str:
    return f'<input type="hidden" name="id" value="{reminder_id}"><input type="hidden" name="action" value="{action}">{view_input}'


def _snooze_dialog(item, view_input: str) -> str:
    reminder_id = item.id
    dialog_id = f"snooze-reminder-{reminder_id}"
    custom_id = f"snooze-custom-{reminder_id}"
    fields = _hidden_action_fields(reminder_id, "snooze", view_input)
    quick_choices = (
        ("tomorrow", "Tomorrow"),
        ("3 days", "3 days"),
        ("1 week", "1 week"),
    )
    quick_forms = "".join(
        f'<form method="post" action="/reminders/action"><input type="hidden" name="snooze" value="{_escape(value)}">{fields}<button class="secondary" type="submit">{_escape(label)}</button></form>'
        for value, label in quick_choices
    )
    return f"""
        <dialog id="{dialog_id}" class="snooze-dialog">
            <div class="dialog-form snooze-dialog-body">
                <header>
                    <h2>Snooze Reminder</h2>
                    <button class="secondary icon-button" type="button" aria-label="Close" onclick="document.getElementById('{dialog_id}').close()">x</button>
                </header>
                <p class="muted dialog-context">{_escape(item.title)}</p>
                <div class="quick-snooze">{quick_forms}</div>
                <form method="post" action="/reminders/action" class="custom-snooze-form">
                    {fields}
                    <label for="{custom_id}">Custom time<input id="{custom_id}" name="snooze" placeholder="May 21 5pm" aria-label="Custom snooze time" required></label>
                    <button class="secondary" type="submit">Apply</button>
                </form>
                <div class="dialog-actions">
                    <button class="secondary" type="button" onclick="document.getElementById('{dialog_id}').close()">Cancel</button>
                </div>
            </div>
        </dialog>
        """


def _more_dialog(item, view_input: str) -> str:
    reminder_id = item.id
    dialog_id = f"more-reminder-{reminder_id}"
    ignore_fields = _hidden_action_fields(reminder_id, "ignore", view_input)
    delete_fields = _hidden_action_fields(reminder_id, "delete", view_input)
    return f"""
        <dialog id="{dialog_id}" class="more-dialog">
            <div class="dialog-form more-dialog-body">
                <header>
                    <h2>More Actions</h2>
                    <button class="secondary icon-button" type="button" aria-label="Close" onclick="document.getElementById('{dialog_id}').close()">x</button>
                </header>
                <p class="muted dialog-context">{_escape(item.title)}</p>
                <div class="more-dialog-actions">
                    <form method="post" action="/reminders/action">{ignore_fields}<button class="secondary" type="submit">Ignore</button></form>
                    <form method="post" action="/reminders/action">{delete_fields}<button class="danger" type="submit">Delete</button></form>
                </div>
                <div class="dialog-actions">
                    <button class="secondary" type="button" onclick="document.getElementById('{dialog_id}').close()">Cancel</button>
                </div>
            </div>
        </dialog>
        """


def _action_forms(item, view: str, display_timezone) -> str:
    reminder_id = item.id
    view_input = f'<input type="hidden" name="view" value="{_escape(view)}">'
    return f"""
    <div class="actions">
            <div class="action-main">
                <button class="secondary" type="button" onclick="document.getElementById('edit-reminder-{reminder_id}').showModal()">Edit</button>
                <form method="post" action="/reminders/action"><input type="hidden" name="id" value="{reminder_id}"><input type="hidden" name="action" value="done">{view_input}<button class="primary" type="submit">Done</button></form>
            </div>
            <button class="secondary" type="button" onclick="document.getElementById('snooze-reminder-{reminder_id}').showModal()">Snooze</button>
            <button class="secondary" type="button" onclick="document.getElementById('more-reminder-{reminder_id}').showModal()">More</button>
      {_more_dialog(item, view_input)}
      {_snooze_dialog(item, view_input)}
      {_edit_dialog(item, view, display_timezone)}
    </div>
    """


def _edit_dialog(item, view: str, display_timezone) -> str:
    dialog_id = f"edit-reminder-{item.id}"
    title_id = f"edit-title-{item.id}"
    due_id = f"edit-due-{item.id}"
    notes_id = f"edit-notes-{item.id}"
    due_value = _datetime_local_value(item.due_at, display_timezone)
    source_warning = ""
    if item.source_event_id is not None:
        source = item.source_provider or "calendar"
        source_warning = f'<p class="warning compact">Synced from {_escape(source)}. Future syncs may update title or due date.</p>'
    return f"""
        <dialog id="{dialog_id}" class="edit-dialog">
            <form method="post" action="/reminders/update" class="dialog-form">
                <input type="hidden" name="id" value="{item.id}">
                <input type="hidden" name="view" value="{_escape(view)}">
                <header>
                    <h2>Edit Reminder</h2>
                    <button class="secondary icon-button" type="button" aria-label="Close" onclick="document.getElementById('{dialog_id}').close()">x</button>
                </header>
                <label for="{title_id}">
                    Title
                    <input id="{title_id}" name="title" value="{_escape(item.title)}" required>
                </label>
                <label for="{due_id}">
                    Due
                    <input id="{due_id}" name="due_at" type="datetime-local" value="{due_value}" required>
                </label>
                <label for="{notes_id}">
                    Notes
                    <textarea id="{notes_id}" name="notes" rows="4">{_escape(item.notes or '')}</textarea>
                </label>
                {source_warning}
                <div class="dialog-actions">
                    <button class="secondary" type="button" onclick="document.getElementById('{dialog_id}').close()">Cancel</button>
                    <button class="primary" type="submit">Save</button>
                </div>
            </form>
        </dialog>
        """


def _datetime_local_value(value: datetime, display_timezone) -> str:
    return value.astimezone(display_timezone).strftime("%Y-%m-%dT%H:%M")


def _reminders_path(form: dict[str, str]) -> str:
    view = form.get("view", "open")
    if view not in {"open", "today", "overdue", "upcoming"}:
        view = "open"
    return f"/reminders?view={quote(view)}"


def _setting_control(setting: EditableSetting, value: str) -> str:
    safe_value = _escape(value)
    if setting.kind == "bool":
        control = f"""
        <select name="{setting.key}" id="{setting.key}">
          <option value="1" {'selected' if value.lower() in {'1', 'true', 'yes', 'on'} else ''}>Enabled</option>
          <option value="0" {'selected' if value.lower() not in {'1', 'true', 'yes', 'on'} else ''}>Disabled</option>
        </select>
        """
    else:
        input_type = "password" if setting.kind == "password" else "text"
        control = f'<input type="{input_type}" name="{setting.key}" id="{setting.key}" value="{safe_value}">'
    return f"""
    <label class="setting-row" for="{setting.key}">
      <span><strong>{_escape(setting.label)}</strong><small>{_escape(setting.description)}</small></span>
      {control}
    </label>
    """


def _page_shell(title: str, active: str, content: str, auth_enabled: bool) -> str:
    nav = [
        ("dashboard", "/", "Dashboard"),
        ("reminders", "/reminders", "Reminders"),
        ("duplicates", "/duplicates", "Duplicates"),
        ("google", "/google", "Google"),
        ("admin", "/admin", "Admin"),
    ]
    nav_links = "".join(
        f'<a class="{"active" if key == active else ""}" href="{href}">{label}</a>'
        for key, href, label in nav
    )
    auth_text = "Basic Auth" if auth_enabled else "Localhost only"
    return f"""
    <!doctype html>
    <html lang="en">
    <head>
      <meta charset="utf-8">
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>{_escape(title)} - Calendar Reminder Bot</title>
      <style>{_css()}</style>
    </head>
    <body>
      <header class="topbar">
                <div class="topbar-inner">
                    <div class="brand">
                        <h1>Calendar Reminder Bot</h1>
                        <span>{auth_text}</span>
                    </div>
                    <nav>{nav_links}</nav>
        </div>
      </header>
            <main>{content}</main>
            <div id="page-loader" class="page-loader" aria-hidden="true">
                <div class="page-loader-card" role="status" aria-live="polite">
                    <span class="spinner" aria-hidden="true"></span>
                    <div class="page-loader-copy">
                        <strong>Working...</strong>
                        <p id="page-loader-message">Please wait.</p>
                    </div>
                </div>
            </div>
            <script>
                document.addEventListener("submit", function (event) {{
                    const form = event.target;
                    if (!(form instanceof HTMLFormElement)) {{
                        return;
                    }}
                    const message = form.dataset.busyMessage;
                    if (!message) {{
                        return;
                    }}
                    if (form.dataset.submitting === "1") {{
                        event.preventDefault();
                        return;
                    }}
                    form.dataset.submitting = "1";
                    const button = form.querySelector('button[type="submit"]');
                    if (button instanceof HTMLButtonElement) {{
                        if (!button.dataset.originalLabel) {{
                            button.dataset.originalLabel = button.textContent || "";
                        }}
                        if (form.dataset.loadingText) {{
                            button.textContent = form.dataset.loadingText;
                        }}
                        button.disabled = true;
                    }}
                    const loader = document.getElementById("page-loader");
                    const loaderMessage = document.getElementById("page-loader-message");
                    if (loaderMessage) {{
                        loaderMessage.textContent = message;
                    }}
                    if (loader) {{
                        loader.setAttribute("aria-hidden", "false");
                    }}
                    document.body.classList.add("page-busy");
                    event.preventDefault();
                    const resumeSubmit = function () {{
                        HTMLFormElement.prototype.submit.call(form);
                    }};
                    if (window.requestAnimationFrame) {{
                        window.requestAnimationFrame(resumeSubmit);
                    }} else {{
                        window.setTimeout(resumeSubmit, 0);
                    }}
                }});
            </script>
    </body>
    </html>
    """


def _css() -> str:
    return """
    :root { color-scheme: light; --bg: #f7fbfb; --surface: #ffffff; --soft: #e8f7f8; --soft-strong: #d0eef0; --ink: #163235; --muted: #5b7276; --line: #d6e9ea; --line-strong: #badbdd; --accent: #1ac0c6; --accent-strong: #12959b; --accent-soft: #def8f9; --accent-line: #96e4e6; --accent-tint: rgba(26, 192, 198, .12); --secondary: #ff7a59; --secondary-soft: #fff0ea; --secondary-line: #ffc4b5; --secondary-ink: #9b472f; --info: #f3c95f; --info-soft: #fff4d8; --info-line: #efd07d; --info-ink: #8d6800; --warm-soft: #fffbd1; --warm-strong: #fff5a4; --warm-line: #f1e66a; --warm-ink: #7a7000; --danger: #ef4444; --danger-soft: #fff1f1; --danger-line: #f6b1b1; --font-sans: "Aptos", "Segoe UI Variable Text", "Segoe UI", sans-serif; --font-display: "Aptos Display", "Segoe UI Variable Display", "Aptos", "Segoe UI", sans-serif; --font-mono: "Cascadia Code", "Consolas", monospace; --shadow: 0 1px 2px rgba(22, 50, 53, .05), 0 14px 34px rgba(22, 50, 53, .08); }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: var(--font-sans); font-size: 15px; line-height: 1.55; background: radial-gradient(circle at bottom right, rgba(243, 201, 95, .08), transparent 22%), radial-gradient(circle at top right, rgba(26, 192, 198, .10), transparent 34%), radial-gradient(circle at top left, rgba(255, 122, 89, .09), transparent 24%), linear-gradient(180deg, #fdfffe 0%, var(--bg) 100%); color: var(--ink); letter-spacing: 0; text-rendering: optimizeLegibility; -webkit-font-smoothing: antialiased; }
    body.page-busy { cursor: progress; }
    .topbar { background: rgba(250, 255, 254, .9); border-bottom: 1px solid var(--line); position: sticky; top: 0; z-index: 1; backdrop-filter: blur(10px); }
    .topbar-inner { max-width: 1220px; margin: 0 auto; padding: 16px 24px; display: flex; align-items: center; justify-content: space-between; gap: 24px; }
    .brand { display: flex; align-items: center; gap: 12px; min-width: 220px; }
    .brand span { display: inline-flex; align-items: center; min-height: 26px; padding: 0 9px; border-radius: 999px; background: var(--accent-soft); border: 1px solid var(--soft-strong); color: var(--accent-strong); font-size: 11px; font-weight: 650; letter-spacing: .05em; text-transform: uppercase; }
    h1, h2, h3 { font-family: var(--font-display); color: var(--ink); }
    h1 { margin: 0; font-size: 21px; line-height: 1.1; font-weight: 720; letter-spacing: -.025em; }
    h2 { margin: 0; font-size: 18px; line-height: 1.2; font-weight: 690; letter-spacing: -.02em; }
    h3 { margin: 22px 0 8px; font-size: 15px; line-height: 1.25; font-weight: 660; letter-spacing: -.015em; }
    p { line-height: 1.6; }
    .topbar nav, .tabs { display: flex; flex-wrap: wrap; gap: 6px; }
    a { color: var(--accent); text-decoration: none; }
    a:hover { color: var(--accent-strong); }
    .topbar a, .tabs a { min-height: 34px; display: inline-flex; align-items: center; padding: 0 11px; border-radius: 999px; color: var(--muted); font-size: 13px; font-weight: 650; letter-spacing: .01em; }
    .topbar a:hover, .tabs a:hover { background: var(--accent-tint); color: var(--accent-strong); }
    .topbar a.active, .tabs a.active { color: var(--accent-strong); background: var(--accent-soft); }
    main { max-width: 1220px; margin: 0 auto; padding: 26px 24px 36px; }
    .band, .panel { background: rgba(255, 255, 255, .94); border: 1px solid var(--line); border-radius: 8px; box-shadow: var(--shadow); }
    .band { padding: 18px; margin-bottom: 18px; }
    .layout { display: grid; gap: 18px; }
    .layout.two { grid-template-columns: minmax(0, 1.25fr) minmax(320px, .75fr); }
    .admin-grid, .settings-layout { align-items: start; }
    .admin-actions { margin-bottom: 18px; }
    .admin-actions .panel-header { margin-bottom: 14px; }
    .admin-actions .button-grid { grid-template-columns: repeat(3, minmax(150px, 220px)); justify-content: start; margin-bottom: 0; }
    .admin-sidebar { display: grid; gap: 18px; align-content: start; min-width: 0; }
    .panel { padding: 18px; min-width: 0; }
    .panel-header { display: flex; align-items: center; justify-content: space-between; gap: 14px; margin-bottom: 16px; }
    .header-tools { display: flex; align-items: center; justify-content: flex-end; flex-wrap: wrap; gap: 10px; }
    .metrics { display: grid; grid-template-columns: repeat(4, minmax(120px, 1fr)); gap: 12px; }
    .metric { padding: 14px; background: linear-gradient(180deg, #f5fdfe 0%, var(--soft) 100%); border: 1px solid var(--accent-tint); border-radius: 8px; min-height: 82px; }
    .metric.danger { background: linear-gradient(180deg, #fff8f7 0%, var(--danger-soft) 100%); border-color: var(--danger-line); }
    .metric span { display: block; color: var(--muted); font-size: 11px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; }
    .metric strong { display: block; margin-top: 4px; font-family: var(--font-display); font-size: 33px; line-height: 1.05; font-weight: 720; letter-spacing: -.03em; font-variant-numeric: tabular-nums lining-nums; color: var(--accent-strong); }
    .metric.danger strong { color: var(--danger); }
    .controls-band .add-form { margin: 0; }
    form { margin: 0; }
    .add-form { display: grid; grid-template-columns: 160px minmax(220px, 1fr) 110px; gap: 10px; align-items: center; }
    label { font-size: 13px; font-weight: 650; letter-spacing: .01em; }
    input, select, textarea { width: 100%; min-height: 38px; border: 1px solid var(--line-strong); border-radius: 6px; padding: 8px 10px; font: inherit; background: #fff; color: var(--ink); }
    textarea { resize: vertical; }
    input:focus, select:focus, textarea:focus { border-color: var(--accent); outline: 3px solid var(--accent-soft); }
    button { min-height: 36px; border: 1px solid var(--line-strong); border-radius: 6px; padding: 0 12px; background: #fff; color: var(--ink); font: inherit; font-size: 14px; font-weight: 650; letter-spacing: .01em; cursor: pointer; white-space: nowrap; }
    button:hover { border-color: var(--accent); color: var(--accent-strong); background: var(--accent-soft); }
    button.primary { border-color: var(--accent); background: var(--accent); color: #fff; }
    button.primary:hover { background: var(--accent-strong); border-color: var(--accent-strong); color: #fff; }
    button.secondary { background: #fffefd; color: var(--ink); }
    button.secondary:hover { border-color: var(--secondary-line); color: var(--secondary-ink); background: var(--secondary-soft); }
    button.danger { border-color: var(--danger-line); background: #fff; color: var(--danger); }
    button.danger:hover { border-color: var(--danger); background: var(--danger-soft); }
    button:disabled { background: #eef0ec; border-color: var(--line); color: var(--muted); cursor: not-allowed; }
    .button-row { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 14px; }
    .button-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(118px, 1fr)); gap: 10px; margin-bottom: 14px; }
    .button-grid button { width: 100%; }
    .table-wrap { width: 100%; overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; }
    table { width: 100%; border-collapse: collapse; background: #fff; }
    th, td { text-align: left; padding: 12px 10px; border-bottom: 1px solid var(--line); vertical-align: middle; }
    th { color: var(--muted); background: #f7fcfc; font-size: 11px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; }
    tbody tr:last-child td { border-bottom: 0; }
    tbody tr:hover { background: #f8fcfb; }
    tr.is-duplicate td { background: var(--warm-soft); }
    tr.is-duplicate:hover td { background: var(--warm-strong); }
    td.id { width: 56px; color: var(--muted); font-variant-numeric: tabular-nums; }
    .due-cell { min-width: 220px; }
    .actions-heading { width: 420px; }
    .title-stack { display: grid; gap: 5px; }
    .title-stack strong { font-size: 15px; font-weight: 650; letter-spacing: -.01em; }
    .tag-row { display: flex; flex-wrap: wrap; gap: 5px; }
    .tag { display: inline-flex; align-items: center; min-height: 22px; padding: 0 7px; border-radius: 999px; background: var(--soft); color: var(--muted); font-size: 11px; font-weight: 700; letter-spacing: .03em; text-transform: capitalize; }
    .warning-tag, .pill.attention { background: var(--warm-soft); border: 1px solid var(--warm-line); color: var(--warm-ink); }
    .status-badge { display: inline-flex; align-items: center; min-height: 26px; padding: 0 9px; border-radius: 999px; font-size: 11px; font-weight: 750; letter-spacing: .04em; text-transform: capitalize; white-space: nowrap; }
    .status-open { background: var(--accent-soft); color: var(--accent-strong); }
    .status-snoozed { background: var(--secondary-soft); color: var(--secondary-ink); }
    .status-muted { background: var(--soft); color: var(--muted); }
    .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 300px; }
    .action-main { display: inline-flex; gap: 6px; }
    .actions button { min-height: 32px; padding: 0 10px; font-size: 13px; }
    .quick-snooze { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; }
    .quick-snooze button { width: 100%; padding: 0 8px; }
    .custom-snooze-form { display: grid; grid-template-columns: minmax(120px, 1fr) auto; gap: 6px; align-items: end; padding-top: 8px; border-top: 1px solid var(--line); }
    .custom-snooze-form label { display: grid; gap: 4px; color: var(--muted); font-size: 11px; font-weight: 700; letter-spacing: .05em; text-transform: uppercase; }
    .custom-snooze-form input { min-height: 32px; font-size: 13px; }
    .edit-dialog, .snooze-dialog, .more-dialog { width: min(520px, calc(100vw - 32px)); padding: 0; border: 1px solid var(--line); border-radius: 8px; box-shadow: 0 20px 60px rgba(32, 36, 32, .18); }
    .edit-dialog::backdrop, .snooze-dialog::backdrop, .more-dialog::backdrop { background: rgba(32, 36, 32, .28); }
    .snooze-dialog, .more-dialog { width: min(420px, calc(100vw - 32px)); }
    .more-dialog-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .more-dialog-actions button { width: 100%; }
    .dialog-context { margin: -4px 0 0; overflow-wrap: anywhere; }
    .dialog-form { display: grid; gap: 12px; padding: 18px; }
    .dialog-form header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 2px; }
    .dialog-form label { display: grid; gap: 6px; font-size: 13px; font-weight: 650; }
    .dialog-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 2px; }
    .icon-button { width: 32px; min-height: 32px; padding: 0; }
    .health { margin: 0; padding: 13px; background: #f7fcfb; border: 1px solid var(--line); border-radius: 8px; white-space: pre-wrap; overflow-wrap: anywhere; font-family: var(--font-mono); font-size: 12.5px; line-height: 1.6; font-variant-numeric: tabular-nums; }
    .duplicate-group + .duplicate-group { margin-top: 18px; padding-top: 18px; border-top: 1px solid var(--line); }
    .duplicate-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
    .duplicate-heading h3 { margin: 0; }
    .pill { display: inline-flex; align-items: center; min-height: 26px; padding: 0 9px; border-radius: 999px; background: var(--soft); color: var(--muted); font-size: 11px; font-weight: 700; letter-spacing: .03em; white-space: nowrap; }
    .notice, .error, .warning { padding: 10px 12px; border-radius: 6px; margin: 0 0 16px; border: 1px solid var(--line); }
    .notice { background: var(--accent-soft); border-color: var(--accent-line); color: var(--accent-strong); }
    .error { background: var(--danger-soft); border-color: var(--danger-line); color: #8f1f1f; }
    .warning { background: var(--info-soft); border-color: var(--info-line); color: var(--info-ink); }
    .warning.compact { margin: 0; }
    .notice.inline { margin-top: 12px; }
    .muted, small { color: var(--muted); }
    .empty { color: var(--muted); margin: 0; }
    .page-loader { position: fixed; inset: 0; display: none; align-items: center; justify-content: center; padding: 24px; background: rgba(244, 248, 247, .78); backdrop-filter: blur(4px); z-index: 20; }
    body.page-busy .page-loader { display: flex; }
    .page-loader-card { display: flex; align-items: center; gap: 14px; min-width: min(100%, 320px); padding: 18px 20px; background: rgba(255, 255, 255, .96); border: 1px solid var(--accent-line); border-radius: 12px; box-shadow: 0 20px 60px rgba(17, 40, 38, .14); }
    .page-loader-copy { display: grid; gap: 4px; }
    .page-loader-copy strong { color: var(--accent-strong); }
    .page-loader-copy p { margin: 0; color: var(--muted); }
    .spinner { width: 20px; height: 20px; flex: 0 0 auto; border: 3px solid var(--accent-line); border-top-color: var(--accent); border-radius: 999px; animation: spin .8s linear infinite; }
    .settings-form { display: grid; gap: 12px; }
    .setting-row { display: grid; grid-template-columns: minmax(220px, .9fr) minmax(220px, 1.1fr); gap: 12px; align-items: center; border-bottom: 1px solid var(--line); padding-bottom: 12px; }
    .setting-row small { display: block; font-weight: 400; margin-top: 4px; line-height: 1.35; }
    .kv th { width: 160px; }
    @keyframes spin { to { transform: rotate(360deg); } }
    @media (max-width: 860px) { .topbar-inner, .add-form, .setting-row { display: block; } .layout.two { grid-template-columns: 1fr; } .brand { justify-content: space-between; min-width: 0; } .topbar nav { margin-top: 12px; } .metrics { grid-template-columns: repeat(2, minmax(120px, 1fr)); } .add-form > * { margin-bottom: 10px; } .button-grid, .admin-actions .button-grid { grid-template-columns: 1fr; } main { padding: 16px; } .panel-header { align-items: flex-start; flex-direction: column; } }
    @media (max-width: 560px) { .metrics { grid-template-columns: 1fr; } .topbar-inner { padding: 14px 16px; } h1 { font-size: 19px; } .topbar a, .tabs a { padding: 0 9px; } .actions { min-width: 280px; } }
    """


def _read_config_values(path: Path | None) -> dict[str, str]:
    if path is None or not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", maxsplit=1)
        values[key.strip()] = value.strip()
    return values


def _write_config_values(path: Path, updates: dict[str, str]) -> None:
    editable_keys = {setting.key for setting in EDITABLE_SETTINGS}
    existing = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    lines: list[str] = []
    for line in existing:
        if "=" not in line or line.strip().startswith("#"):
            lines.append(line)
            continue
        key, _value = line.split("=", maxsplit=1)
        key = key.strip()
        if key in editable_keys:
            lines.append(f"{key}={updates.get(key, '')}")
            seen.add(key)
            continue
        lines.append(line)
    for setting in EDITABLE_SETTINGS:
        if setting.key not in seen:
            lines.append(f"{setting.key}={updates.get(setting.key, '')}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _setting_value(settings: Settings, key: str) -> str:
    values = {
        "LOCAL_TIMEZONE": settings.timezone_name,
        "DAILY_DIGEST_TIME": settings.daily_digest_time.strftime("%H:%M"),
        "NAG_TIMES": ",".join(value.strftime("%H:%M") for value in settings.nag_times),
        "LOG_LEVEL": settings.log_level,
        "GOOGLE_SYNC_ENABLED": "1" if settings.google_sync_enabled else "0",
        "GOOGLE_SYNC_TIME": settings.google_sync_time.strftime("%H:%M"),
        "GOOGLE_LOOKAHEAD_DAYS": str(settings.google_lookahead_days),
        "GOOGLE_CALENDAR_IDS": ",".join(settings.google_calendar_ids),
        "BACKUP_DIR": str(settings.backup_dir),
        "LOG_FILE_PATH": str(settings.log_file_path or ""),
        "LOG_MAX_BYTES": str(settings.log_max_bytes),
        "LOG_BACKUP_COUNT": str(settings.log_backup_count),
        "WEB_UI_ENABLED": "1" if settings.web_ui_enabled else "0",
        "WEB_UI_PORT": str(settings.web_ui_port),
        "WEB_UI_TOKEN": settings.web_ui_token or "",
    }
    return values.get(key, "")


def _escape(value: object) -> str:
    return html.escape(str(value), quote=True)
