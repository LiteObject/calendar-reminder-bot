from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from google.auth.exceptions import GoogleAuthError as GoogleLibraryAuthError
from google.oauth2.credentials import Credentials

from .calendar_sync.google_calendar import GOOGLE_CALENDAR_SCOPES
from .config import Settings


class GoogleAuthError(RuntimeError):
    pass


@dataclass(frozen=True)
class GoogleAuthStatus:
    credentials_path: Path
    token_path: Path
    credentials_exists: bool
    token_exists: bool
    token_ready: bool
    message: str


def enable_local_oauth_transport(redirect_uri: str) -> None:
    parsed = urlparse(redirect_uri)
    if parsed.scheme != "http":
        return
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")


def google_auth_status(settings: Settings) -> GoogleAuthStatus:
    credentials_exists = settings.google_credentials_path.is_file()
    token_exists = settings.google_token_path.is_file()
    token_ready = False
    if not credentials_exists:
        message = "Missing Google credentials file."
    elif not token_exists:
        message = "Authorization token has not been created."
    else:
        try:
            credentials = Credentials.from_authorized_user_file(
                str(settings.google_token_path), GOOGLE_CALENDAR_SCOPES
            )
        except (ValueError, GoogleLibraryAuthError, OSError) as exc:
            message = f"Authorization token could not be read: {exc}"
        else:
            token_ready = credentials.valid or bool(
                credentials.expired and credentials.refresh_token
            )
            if credentials.valid:
                message = "Authorization token is ready."
            elif credentials.expired and credentials.refresh_token:
                message = "Authorization token is ready and will refresh when used."
            else:
                message = "Authorization token exists but is not usable."
    return GoogleAuthStatus(
        credentials_path=settings.google_credentials_path,
        token_path=settings.google_token_path,
        credentials_exists=credentials_exists,
        token_exists=token_exists,
        token_ready=token_ready,
        message=message,
    )


def build_google_authorization_url(
    settings: Settings,
    redirect_uri: str,
) -> tuple[str, str, str]:
    flow = _build_flow(settings, redirect_uri)
    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    code_verifier = flow.code_verifier
    if code_verifier is None:
        raise GoogleAuthError(
            "Google authorization flow did not generate a PKCE code verifier."
        )
    return authorization_url, state, code_verifier


def complete_google_authorization(
    settings: Settings,
    redirect_uri: str,
    authorization_response: str,
    code_verifier: str,
) -> None:
    flow = _build_flow(settings, redirect_uri)
    try:
        flow.fetch_token(
            authorization_response=authorization_response,
            code_verifier=code_verifier,
        )
    except Exception as exc:
        raise GoogleAuthError(f"Google authorization failed: {exc}") from exc
    settings.google_token_path.parent.mkdir(parents=True, exist_ok=True)
    settings.google_token_path.write_text(flow.credentials.to_json(), encoding="utf-8")


def _build_flow(settings: Settings, redirect_uri: str):
    if not settings.google_credentials_path.is_file():
        raise GoogleAuthError(
            f"Google credentials file not found: {settings.google_credentials_path}"
        )
    try:
        enable_local_oauth_transport(redirect_uri)
        from google_auth_oauthlib.flow import Flow

        return Flow.from_client_secrets_file(
            str(settings.google_credentials_path),
            scopes=GOOGLE_CALENDAR_SCOPES,
            redirect_uri=redirect_uri,
        )
    except Exception as exc:
        raise GoogleAuthError(f"Could not prepare Google authorization: {exc}") from exc
