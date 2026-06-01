from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from calendar_reminder_bot.calendar_sync.google_calendar import GOOGLE_CALENDAR_SCOPES
from calendar_reminder_bot.google_auth import enable_local_oauth_transport
from calendar_reminder_bot.config import SettingsError, load_settings


def main() -> int:
    try:
        settings = load_settings(require_bot=False)
    except SettingsError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    credentials_path = settings.google_credentials_path
    token_path = settings.google_token_path
    if not credentials_path.is_file():
        print(
            f"Google credentials file not found: {credentials_path}",
            file=sys.stderr,
        )
        return 2

    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    auth_port = _auth_port()
    enable_local_oauth_transport(f"http://127.0.0.1:{auth_port}/")
    flow = InstalledAppFlow.from_client_secrets_file(
        str(credentials_path),
        GOOGLE_CALENDAR_SCOPES,
    )
    print(f"Starting temporary OAuth callback server at http://127.0.0.1:{auth_port}/")
    credentials = flow.run_local_server(
        host="127.0.0.1",
        bind_addr="127.0.0.1",
        port=auth_port,
        authorization_prompt_message="Please visit this URL to authorize this application: {url}",
        success_message="Google Calendar authorization complete. You may close this window.",
        open_browser=True,
    )
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(credentials.to_json(), encoding="utf-8")

    service: Any = build(
        "calendar", "v3", credentials=credentials, cache_discovery=False
    )
    print(f"Saved Google token to {token_path}")
    print("Available calendars:")
    calendar_list = getattr(service, "calendarList")
    page_token: str | None = None
    while True:
        response = calendar_list().list(pageToken=page_token).execute()
        for item in response.get("items", []):
            summary = item.get("summary") or "(unnamed)"
            print(f"- {summary}: {item.get('id')}")
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return 0


def _auth_port() -> int:
    value = os.getenv("GOOGLE_AUTH_PORT", "8080").strip()
    try:
        port = int(value)
    except ValueError as exc:
        print("GOOGLE_AUTH_PORT must be an integer.", file=sys.stderr)
        raise SystemExit(2) from exc
    if port < 0 or port > 65535:
        print("GOOGLE_AUTH_PORT must be between 0 and 65535.", file=sys.stderr)
        raise SystemExit(2)
    return port


if __name__ == "__main__":
    raise SystemExit(main())
