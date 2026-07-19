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


@dataclass(frozen=True)
class GoogleAuthorizationSession:
    redirect_uri: str
    code_verifier: str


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

SENSITIVE_KEYS = {
    "TELEGRAM_BOT_TOKEN",
    "GOOGLE_TOKEN_PATH",
    "GOOGLE_CREDENTIALS_PATH",
    "WEB_UI_TOKEN",
}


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
        google_auth_states: ClassVar[dict[str, GoogleAuthorizationSession]]

        def do_GET(self) -> None:
            route = urlparse(self.path).path
            if route == "/google/callback":
                self._google_callback()
                return
            if not self._authorize():
                return
            if route == "/":
                self._dashboard()
            elif route == "/web-ui.css":
                self._send_css()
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
            elif route == "/reminders/restore":
                self._restore_reminder(form)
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
                        <section class="layout dashboard-layout">
                            <div class="panel dashboard-work-panel">
                                <div class="panel-header"><div><p class="eyebrow">Action queue</p><h2>Current Work</h2></div><a class="link" href="/reminders">View all</a></div>
                {self._reminder_table(active[:8], compact=True)}
              </div>
                            <aside class="dashboard-sidebar">
                                <section class="panel">
                                    <div class="panel-header"><div><p class="eyebrow">Maintenance</p><h2>Quick Actions</h2></div><a class="link" href="/admin">Admin</a></div>
                                    {self._operation_buttons(include_backup_exports=False)}
                                </section>
                                <section class="panel">
                                    <div class="panel-header"><div><p class="eyebrow">System</p><h2>Status</h2></div></div>
                                    {_health_summary(self.settings)}
                                    <p class="muted panel-footnote">Full diagnostics, backups, and exports are available in Admin.</p>
                                </section>
                            </aside>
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
                title = "Next 14 Days"
                items = self.repository.list_upcoming(end, end + timedelta(days=14))
            elif view == "30d":
                title = "Next 30 Days"
                items = self.repository.list_upcoming(end, end + timedelta(days=30))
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
            sensitive_rows = "".join(
                f"<tr><th>{_escape(key)}</th><td>{'configured' if values.get(key) else 'not shown'}</td></tr>"
                for key in sorted(SENSITIVE_KEYS)
            )
            config_available = config_path is not None and config_path.exists()
            if config_available:
                form_controls = []
                for setting in EDITABLE_SETTINGS:
                    value = values.get(
                        setting.key, _setting_value(self.settings, setting.key)
                    )
                    form_controls.append(_setting_control(setting, value))
                settings_content = f"""
                <p class="muted">Changes are written to {_escape(str(config_path))}. Restart the container for runtime settings to reload.</p>
                <form method="post" action="/settings" class="settings-form">
                  {''.join(form_controls)}
                  <button class="primary" type="submit">Save Settings</button>
                </form>
                """
                settings_title = "Editable Settings"
            else:
                if config_path is None:
                    unavailable_reason = "WEB_UI_CONFIG_PATH is not configured."
                else:
                    unavailable_reason = f"Settings file not found: {config_path}."
                runtime_controls = "".join(
                    _setting_snapshot(
                        setting,
                        values.get(
                            setting.key, _setting_value(self.settings, setting.key)
                        ),
                    )
                    for setting in EDITABLE_SETTINGS
                )
                settings_content = f"""
                <div class="setting-unavailable" role="note">
                  <strong>Settings editing is unavailable</strong>
                  <p>{_escape(unavailable_reason)} Configure a valid settings file and restart the app to enable editing.</p>
                </div>
                <div class="setting-summary">
                  <h3>Current Runtime Values</h3>
                  {runtime_controls}
                </div>
                """
                settings_title = "Runtime Settings"
            content = f"""
                        <section class="panel admin-actions">
                            <div class="panel-header"><div><p class="eyebrow">Maintenance</p><h2>Operations</h2></div></div>
                            {self._operation_buttons()}
                            {download_link}
                        </section>
                        <section class="layout two admin-grid">
              <div class="panel">
                                <div class="panel-header"><div><p class="eyebrow">Configuration</p><h2>{settings_title}</h2></div></div>
                                {settings_content}
              </div>
                            <aside class="admin-sidebar">
                                <section class="panel">
                                    <div class="panel-header"><div><p class="eyebrow">System</p><h2>Health</h2></div></div>
                                    <pre class="health">{_escape(build_health_report(self.settings, self.repository, "web UI"))}</pre>
                                </section>
                                <section class="panel">
                                    <div class="panel-header"><div><p class="eyebrow">Environment</p><h2>Runtime</h2></div></div>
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
                success = self.repository.delete_reminder(reminder_id, now)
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
                if action == "delete":
                    self._redirect(
                        _reminders_path(form),
                        notice=f"Deleted reminder {reminder_id}.",
                        undo_id=str(reminder_id),
                        undo_path=_reminders_path(form),
                    )
                    return
                self._redirect(
                    _reminders_path(form), notice=f"{label} reminder {reminder_id}."
                )
                return
            self._redirect(
                _reminders_path(form),
                error=f"Reminder {reminder_id} is not open or was not found.",
            )

        def _restore_reminder(self, form: dict[str, str]) -> None:
            try:
                reminder_id = int(form.get("id", ""))
            except ValueError:
                self._redirect(
                    _restore_return_path(form.get("return_to", "")),
                    error="Reminder id must be a number.",
                )
                return
            path = _restore_return_path(form.get("return_to", ""))
            if self.repository.restore_reminder(reminder_id, self.engine.now()):
                self._redirect(path, notice=f"Restored reminder {reminder_id}.")
                return
            self._redirect(
                path,
                error=f"Reminder {reminder_id} could not be restored.",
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
            if not self.repository.delete_reminder(reminder_id, self.engine.now()):
                self._redirect(
                    "/duplicates", error=f"Reminder {reminder_id} could not be deleted."
                )
                return
            self._redirect(
                "/duplicates",
                notice=f"Deleted duplicate reminder {reminder_id}.",
                undo_id=str(reminder_id),
                undo_path="/duplicates",
            )

        def _start_google_auth(self) -> None:
            redirect_uri = self._google_redirect_uri()
            try:
                authorization_url, state, code_verifier = (
                    build_google_authorization_url(self.settings, redirect_uri)
                )
            except GoogleAuthError as exc:
                self._redirect("/google", error=str(exc))
                return
            self.google_auth_states[state] = GoogleAuthorizationSession(
                redirect_uri=redirect_uri,
                code_verifier=code_verifier,
            )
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
            session = self.google_auth_states.pop(state, None)
            if session is None:
                self._redirect(
                    "/google",
                    error="Google authorization session was not found or expired.",
                )
                return
            try:
                complete_google_authorization(
                    self.settings,
                    session.redirect_uri,
                    self._absolute_url(),
                    session.code_verifier,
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
            existing = _read_config_values(config_path)
            if not updates["WEB_UI_TOKEN"] and existing.get("WEB_UI_TOKEN"):
                updates["WEB_UI_TOKEN"] = existing["WEB_UI_TOKEN"]
            try:
                _write_config_values(config_path, updates)
            except OSError as exc:
                self._redirect("/admin", error=f"Could not save settings: {exc}")
                return
            self._redirect(
                "/admin",
                notice="Settings saved. Restart the container to apply runtime changes.",
            )

        def _operation_buttons(self, include_backup_exports: bool = True) -> str:
            buttons = [
                '<form method="post" action="/sync" data-busy-message="Running Google sync. This can take a moment." data-loading-text="Running Sync..."><button class="primary" type="submit">Run Sync</button></form>'
            ]
            if include_backup_exports:
                buttons.extend(
                    [
                        '<form method="post" action="/backup" data-busy-message="Creating a SQLite backup." data-loading-text="Creating Backup..."><button class="secondary" type="submit">Create Backup</button></form>',
                        '<form method="post" action="/export" data-busy-message="Exporting reminder data." data-loading-text="Exporting JSON..."><button class="secondary" type="submit">Export JSON</button></form>',
                    ]
                )
            return f'<div class="button-grid">{"".join(buttons)}</div>'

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
                    else f"""
                    <td data-label="Actions" class="actions-cell">
                      {_action_forms(item, view, self.settings.timezone)}
                    </td>
                    """
                )
                row_class = ' class="is-duplicate"' if is_duplicate else ""
                rows.append(
                    f'<tr{row_class}><td data-label="ID" class="id">{item.id}</td><td data-label="Title" class="title-cell">{_title_cell(item, is_duplicate)}</td><td data-label="Due" class="due-cell">{_escape(due)}</td><td data-label="Status">{_status_badge(item.status)}</td>{actions}</tr>'
                )
            action_heading = (
                ""
                if compact
                else '<th scope="col" class="actions-heading">Actions</th>'
            )
            return f"""
            <div class="table-wrap"><table class="reminder-table {'compact-table' if compact else ''}">
              <thead><tr><th scope="col">ID</th><th scope="col">Title</th><th scope="col">Due</th><th scope="col">Status</th>{action_heading}</tr></thead>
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
                    delete_fields = f'<input type="hidden" name="id" value="{item.id}">'
                    delete_dialog = _delete_confirmation_dialog(
                        item, "/duplicates/delete", delete_fields
                    )
                    action = f"""
                    <button class="danger" type="button" onclick="showDialog('delete-reminder-{item.id}', this)">Delete</button>
                    {delete_dialog}
                    """
                rows.append(
                    f'<tr><td data-label="ID" class="id">{item.id}</td><td data-label="Title" class="title-cell">{_escape(item.title)}</td><td data-label="Due">{_escape(due)}</td><td data-label="Status">{_status_badge(item.status)}</td><td data-label="Action" class="actions-cell">{action}</td></tr>'
                )
            return f"""
            <div class="duplicate-group">
              <div class="duplicate-heading"><h3>Group {group_number}</h3><span>{len(items)} reminders</span></div>
              <div class="table-wrap"><table class="reminder-table duplicate-table">
                <thead><tr><th scope="col">ID</th><th scope="col">Title</th><th scope="col">Due</th><th scope="col">Status</th><th scope="col">Action</th></tr></thead>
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
            undo_id = query.get("undo", [""])[0]
            undo_path = _restore_return_path(query.get("undo_path", [""])[0])
            alert = ""
            if notice:
                undo = ""
                if undo_id.isdigit():
                    undo = f"""
                    <form method="post" action="/reminders/restore" class="inline-action">
                      <input type="hidden" name="id" value="{_escape(undo_id)}">
                      <input type="hidden" name="return_to" value="{_escape(undo_path)}">
                      <button class="link-button" type="submit">Undo</button>
                    </form>
                    """
                alert += f'<div class="notice" role="status" tabindex="-1" data-feedback="true">{_escape(notice)}{undo}</div>'
            if error:
                alert += f'<div class="error" role="alert" tabindex="-1" data-feedback="true">{_escape(error)}</div>'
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
            undo_id: str | None = None,
            undo_path: str | None = None,
        ) -> None:
            params = {}
            if notice:
                params["notice"] = notice
            if error:
                params["error"] = error
            if download:
                params["download"] = download
            if undo_id:
                params["undo"] = undo_id
            if undo_path:
                params["undo_path"] = undo_path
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

        def _send_css(self) -> None:
            css_path = Path(__file__).with_name("static") / "web_ui.css"
            try:
                data = css_path.read_bytes()
            except OSError:
                self._not_found()
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/css; charset=utf-8")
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


def _health_summary(settings: Settings) -> str:
    database_state = "Ready" if settings.database_path.is_file() else "Missing"
    database_tone = "good" if database_state == "Ready" else "danger"
    if not settings.google_sync_enabled:
        sync_state = "Disabled"
        sync_tone = "muted"
    elif settings.google_sync_ready:
        sync_state = "Ready"
        sync_tone = "good"
    else:
        sync_state = "Needs setup"
        sync_tone = "warning"
    auth_state = "Basic Auth" if settings.web_ui_token else "Local only"
    return f"""
    <dl class="health-summary">
      <div><dt>Database</dt><dd class="status-text {database_tone}">{database_state}</dd></div>
      <div><dt>Google sync</dt><dd class="status-text {sync_tone}">{sync_state}</dd></div>
      <div><dt>Access</dt><dd class="status-text muted">{auth_state}</dd></div>
    </dl>
    """


def _view_tabs(active: str) -> str:
    tabs = [
        ("open", "Open"),
        ("today", "Today"),
        ("overdue", "Overdue"),
        ("upcoming", "Next 14 Days"),
        ("30d", "Next 30 Days"),
    ]
    links = "".join(
        f'<a class="{"active" if key == active else ""}" href="/reminders?view={key}"{_aria_current(key, active)}>{label}</a>'
        for key, label in tabs
    )
    options = "".join(
        f'<option value="/reminders?view={key}"{" selected" if key == active else ""}>{label}</option>'
        for key, label in tabs
    )
    return f"""
    <nav class="tabs" aria-label="Reminder range">{links}</nav>
    <label class="mobile-view-select">View
      <select aria-label="Reminder range" onchange="window.location.href = this.value">{options}</select>
    </label>
    """


def _duplicate_item_ids(groups) -> set[int]:
    return {item.id for group in groups for item in group}


def _aria_current(key: str, active: str) -> str:
    return ' aria-current="page"' if key == active else ""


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


def _delete_confirmation_dialog(item, form_action: str, hidden_fields: str) -> str:
    dialog_id = f"delete-reminder-{item.id}"
    heading_id = f"delete-heading-{item.id}"
    return f"""
        <dialog id="{dialog_id}" class="confirm-dialog" aria-labelledby="{heading_id}">
            <form method="post" action="{_escape(form_action)}" class="dialog-form">
                {hidden_fields}
                <header>
                    <h2 id="{heading_id}">Delete reminder?</h2>
                    <button class="secondary icon-button" type="button" aria-label="Close" onclick="closeDialog('{dialog_id}')">x</button>
                </header>
                <p>Delete <strong>{_escape(item.title)}</strong>? You can undo this from the next confirmation message.</p>
                <div class="dialog-actions">
                    <button class="secondary" type="button" autofocus onclick="closeDialog('{dialog_id}')">Cancel</button>
                    <button class="danger" type="submit">Delete permanently</button>
                </div>
            </form>
        </dialog>
        """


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
                    <button class="secondary icon-button" type="button" aria-label="Close" onclick="closeDialog('{dialog_id}')">x</button>
                </header>
                <p class="muted dialog-context">{_escape(item.title)}</p>
                <div class="quick-snooze">{quick_forms}</div>
                <form method="post" action="/reminders/action" class="custom-snooze-form">
                    {fields}
                    <label for="{custom_id}">Custom time<input id="{custom_id}" name="snooze" placeholder="May 21 5pm" aria-label="Custom snooze time" required></label>
                    <button class="secondary" type="submit">Apply</button>
                </form>
                <div class="dialog-actions">
                    <button class="secondary" type="button" onclick="closeDialog('{dialog_id}')">Cancel</button>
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
                    <button class="secondary icon-button" type="button" aria-label="Close" onclick="closeDialog('{dialog_id}')">x</button>
                </header>
                <p class="muted dialog-context">{_escape(item.title)}</p>
                <div class="more-dialog-actions">
                    <form method="post" action="/reminders/action">{ignore_fields}<button class="secondary" type="submit">Ignore</button></form>
                    <button class="danger" type="button" onclick="showDeleteDialog('delete-reminder-{reminder_id}', 'more-reminder-{reminder_id}', 'more-trigger-{reminder_id}')">Delete</button>
                </div>
                <div class="dialog-actions">
                    <button class="secondary" type="button" onclick="closeDialog('{dialog_id}')">Cancel</button>
                </div>
            </div>
        </dialog>
        {_delete_confirmation_dialog(item, "/reminders/action", delete_fields)}
        """


def _action_forms(item, view: str, display_timezone) -> str:
    reminder_id = item.id
    view_input = f'<input type="hidden" name="view" value="{_escape(view)}">'
    return f"""
    <div class="actions">
            <div class="action-main">
                <button id="edit-trigger-{reminder_id}" class="secondary" type="button" onclick="showDialog('edit-reminder-{reminder_id}', this)">Edit</button>
                <form method="post" action="/reminders/action"><input type="hidden" name="id" value="{reminder_id}"><input type="hidden" name="action" value="done">{view_input}<button class="primary" type="submit">Done</button></form>
            </div>
            <button id="snooze-trigger-{reminder_id}" class="secondary" type="button" onclick="showDialog('snooze-reminder-{reminder_id}', this)">Snooze</button>
            <button id="more-trigger-{reminder_id}" class="secondary" type="button" onclick="showDialog('more-reminder-{reminder_id}', this)">More</button>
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
                    <button class="secondary icon-button" type="button" aria-label="Close" onclick="closeDialog('{dialog_id}')">x</button>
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
                    <button class="secondary" type="button" onclick="closeDialog('{dialog_id}')">Cancel</button>
                    <button class="primary" type="submit">Save</button>
                </div>
            </form>
        </dialog>
        """


def _datetime_local_value(value: datetime, display_timezone) -> str:
    return value.astimezone(display_timezone).strftime("%Y-%m-%dT%H:%M")


def _reminders_path(form: dict[str, str]) -> str:
    view = form.get("view", "open")
    if view not in {"open", "today", "overdue", "upcoming", "30d"}:
        view = "open"
    return f"/reminders?view={quote(view)}"


def _restore_return_path(value: str) -> str:
    parsed = urlparse(value or "")
    if parsed.path == "/duplicates":
        return "/duplicates"
    if parsed.path == "/reminders":
        query = parse_qs(parsed.query)
        return _reminders_path({"view": query.get("view", ["open"])[0]})
    return "/reminders?view=open"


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
        if setting.kind == "password":
            control = f'<input type="password" name="{setting.key}" id="{setting.key}" value="" placeholder="Leave blank to keep current token" autocomplete="new-password">'
        else:
            control = f'<input type="{input_type}" name="{setting.key}" id="{setting.key}" value="{safe_value}">'
    return f"""
    <label class="setting-row" for="{setting.key}">
      <span><strong>{_escape(setting.label)}</strong><small>{_escape(setting.description)}</small></span>
      {control}
    </label>
    """


def _setting_snapshot(setting: EditableSetting, value: str) -> str:
    if setting.kind == "password":
        display_value = "Configured" if value else "Not configured"
    elif setting.kind == "bool":
        display_value = (
            "Enabled" if value.lower() in {"1", "true", "yes", "on"} else "Disabled"
        )
    else:
        display_value = value or "Not configured"
    return f"""
    <div class="setting-row setting-readonly">
      <span><strong>{_escape(setting.label)}</strong><small>{_escape(setting.description)}</small></span>
      <output>{_escape(display_value)}</output>
    </div>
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
        f'<a class="{"active" if key == active else ""}" href="{href}"{_aria_current(key, active)}>{label}</a>'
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
            <link rel="stylesheet" href="/web-ui.css">
    </head>
    <body>
      <header class="topbar">
                <div class="topbar-inner">
                    <div class="brand">
                        <h1>Calendar Reminder Bot</h1>
                        <span>{auth_text}</span>
                    </div>
                                        <nav class="desktop-nav" aria-label="Primary">{nav_links}</nav>
                                        <details class="mobile-nav">
                                            <summary>Menu</summary>
                                            <nav aria-label="Primary">{nav_links}</nav>
                                        </details>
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
                function showDialog(id, trigger) {{
                    const dialog = document.getElementById(id);
                    if (!dialog) {{
                        return;
                    }}
                    if (trigger && trigger.id) {{
                        dialog.dataset.returnFocus = trigger.id;
                    }}
                    dialog.showModal();
                }}

                function showDeleteDialog(id, parentId, returnFocusId) {{
                    const dialog = document.getElementById(id);
                    const parent = document.getElementById(parentId);
                    if (!dialog) {{
                        return;
                    }}
                    dialog.dataset.returnFocus = returnFocusId || "";
                    if (parent && parent.open) {{
                        parent.close();
                    }}
                    dialog.showModal();
                }}

                function closeDialog(id) {{
                    const dialog = document.getElementById(id);
                    if (dialog) {{
                        dialog.close();
                    }}
                }}

                document.querySelectorAll("dialog").forEach(function (dialog) {{
                    dialog.addEventListener("close", function () {{
                        const triggerId = dialog.dataset.returnFocus;
                        const trigger = triggerId ? document.getElementById(triggerId) : null;
                        if (trigger) {{
                            trigger.focus();
                        }}
                    }});
                }});

                const feedback = document.querySelector("[data-feedback='true']");
                if (feedback) {{
                    feedback.focus();
                }}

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
