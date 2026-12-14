"""Gmail OAuth: installed-app flow with a cached, refreshable token per account."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from pigeon.accounts.errors import AuthRequired

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
]

__all__ = ["SCOPES", "AuthRequired", "fetch_profile_address", "get_service", "write_token"]


def write_token(path: Path, text: str) -> None:
    """Write the token readable by the owner only (0600), even if the file already existed.

    The parent directory is created with mode 0700 when missing.

    Args:
        path: Token file to write.
        text: Token JSON.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor: int = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
    os.chmod(path, 0o600)


def get_service(
    credentials_path: Path, token_path: Path, account_id: str, interactive: bool = False
) -> Any:
    """Build an authorized Gmail service from the token of one account.

    Only the account commands pass `interactive=True` and may open the browser sign-in.

    Args:
        credentials_path: Google OAuth client secrets file shared by all Gmail accounts.
        token_path: Token file of this account.
        account_id: Account identifier, named in the error message.
        interactive: Whether the browser sign-in may start.

    Returns:
        The Gmail API service object.

    Raises:
        AuthRequired: When the token is missing or unusable and `interactive` is False.
    """
    credentials: Any = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if not credentials or not credentials.valid:
        refreshed: bool = False
        if credentials and credentials.expired and credentials.refresh_token:
            try:
                credentials.refresh(Request())
                refreshed = True
            except RefreshError as error:
                if not interactive:
                    raise AuthRequired(account_id) from error
        if not refreshed:
            if not interactive:
                raise AuthRequired(account_id)
            flow: Any = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            credentials = flow.run_local_server(port=0)
        write_token(token_path, credentials.to_json())
    return build("gmail", "v1", credentials=credentials)


def fetch_profile_address(service: Any) -> str:
    """Read the mailbox address of an authorized Gmail service.

    Args:
        service: Authorized Gmail API service object.

    Returns:
        The lowercased `emailAddress` of the profile.
    """
    profile: dict[str, Any] = service.users().getProfile(userId="me").execute()
    return str(profile["emailAddress"]).lower()
