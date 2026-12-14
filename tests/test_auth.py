"""Tests for the per-account Gmail OAuth helpers."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.auth.exceptions import RefreshError

from pigeon.accounts.errors import AuthRequired
from pigeon.gmail import auth


class FakeCredentials:
    """Stand-in for Google credentials."""

    def __init__(
        self,
        valid: bool = False,
        expired: bool = True,
        refresh_token: str | None = "r",
        error: Exception | None = None,
    ) -> None:
        """Create the credentials.

        Args:
            valid: Whether the credentials are already valid.
            expired: Whether the credentials are expired.
            refresh_token: Refresh token, or None.
            error: Exception raised by `refresh`, or None.
        """
        self.valid: bool = valid
        self.expired: bool = expired
        self.refresh_token: str | None = refresh_token
        self.error: Exception | None = error

    def refresh(self, request: Any) -> None:
        """Refresh the credentials.

        Args:
            request: Transport request object.

        Raises:
            Exception: The configured error, when one is set.
        """
        if self.error:
            raise self.error
        self.valid = True

    def to_json(self) -> str:
        """Serialize the credentials.

        Returns:
            A fixed JSON text.
        """
        return '{"token": "t"}'


@pytest.fixture
def no_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the interactive flow starts, and fake the service builder.

    Args:
        monkeypatch: Pytest fixture used to replace the OAuth functions.
    """
    monkeypatch.setattr(auth, "build", lambda *arguments, **keyword_arguments: "service")
    monkeypatch.setattr(
        auth.InstalledAppFlow,
        "from_client_secrets_file",
        lambda *arguments, **keyword_arguments: pytest.fail("interactive flow must not start"),
    )


def use_credentials(monkeypatch: pytest.MonkeyPatch, credentials: FakeCredentials) -> None:
    """Make the token loader return the given credentials.

    Args:
        monkeypatch: Pytest fixture used to replace the loader.
        credentials: Credentials to return.
    """
    monkeypatch.setattr(
        auth.Credentials,
        "from_authorized_user_file",
        lambda *arguments, **keyword_arguments: credentials,
    )


def make_token(tmp_path: Path, exists: bool = True) -> Path:
    """Return the token path of the test account, creating the file when asked.

    Args:
        tmp_path: Pytest temporary directory.
        exists: Whether to create the file.

    Returns:
        The token path.
    """
    path: Path = tmp_path / "tokens" / "work.json"
    if exists:
        path.parent.mkdir()
        path.write_text("{}")
    return path


def test_get_service_missing_token_names_account(tmp_path: Path, no_flow: None) -> None:
    """A missing token raises AuthRequired naming the account.

    Args:
        tmp_path: Pytest temporary directory.
        no_flow: Fixture that forbids the interactive flow.
    """
    with pytest.raises(AuthRequired, match="pigeon accounts auth work"):
        auth.get_service(tmp_path / "credentials.json", make_token(tmp_path, False), "work")


def test_noninteractive_refresh_error_raises_auth_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_flow: None
) -> None:
    """A rejected refresh raises AuthRequired without starting the flow.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to replace the token loader.
        no_flow: Fixture that forbids the interactive flow.
    """
    use_credentials(monkeypatch, FakeCredentials(error=RefreshError("invalid_grant")))
    with pytest.raises(AuthRequired, match="work"):
        auth.get_service(tmp_path / "credentials.json", make_token(tmp_path), "work")


def test_noninteractive_unrefreshable_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_flow: None
) -> None:
    """A token without a refresh token raises AuthRequired.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to replace the token loader.
        no_flow: Fixture that forbids the interactive flow.
    """
    use_credentials(monkeypatch, FakeCredentials(refresh_token=None))
    with pytest.raises(AuthRequired):
        auth.get_service(tmp_path / "credentials.json", make_token(tmp_path), "work")


def test_noninteractive_refresh_ok_saves_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_flow: None
) -> None:
    """A successful refresh saves the token and returns the service.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to replace the token loader.
        no_flow: Fixture that forbids the interactive flow.
    """
    use_credentials(monkeypatch, FakeCredentials())
    token_path: Path = make_token(tmp_path)
    assert auth.get_service(tmp_path / "credentials.json", token_path, "work") == "service"
    assert token_path.read_text() == '{"token": "t"}'


def test_interactive_runs_flow_and_creates_private_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interactive flow writes the token into a 0700 directory it creates.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to replace the OAuth functions.
    """
    monkeypatch.setattr(auth, "build", lambda *arguments, **keyword_arguments: "service")
    flow: SimpleNamespace = SimpleNamespace(
        run_local_server=lambda port: FakeCredentials(valid=True)
    )
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_secrets_file", lambda *arguments: flow)
    token_path: Path = make_token(tmp_path, False)
    result: Any = auth.get_service(
        tmp_path / "credentials.json", token_path, "work", interactive=True
    )
    assert result == "service"
    assert token_path.read_text() == '{"token": "t"}'
    assert stat.S_IMODE(token_path.parent.stat().st_mode) == 0o700


def test_token_written_0600(tmp_path: Path) -> None:
    """Tokens are owner-only, even when the file already existed.

    Args:
        tmp_path: Pytest temporary directory.
    """
    path: Path = tmp_path / "token.json"
    path.write_text("old")
    os.chmod(path, 0o644)
    auth.write_token(path, "secret")
    assert path.read_text() == "secret"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_fetch_profile_address_is_lowercased() -> None:
    """The profile address is returned in lowercase."""
    profile: dict[str, str] = {"emailAddress": "Me@Example.com"}
    execute: SimpleNamespace = SimpleNamespace(execute=lambda: profile)
    users: SimpleNamespace = SimpleNamespace(getProfile=lambda userId: execute)
    service: SimpleNamespace = SimpleNamespace(users=lambda: users)
    assert auth.fetch_profile_address(service) == "me@example.com"
