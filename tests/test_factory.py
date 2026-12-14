"""Tests for the provider factory."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from pigeon.accounts import secrets
from pigeon.accounts.model import Account, ImapSettings
from pigeon.config import Settings
from pigeon.providers import factory
from pigeon.providers.base import MailProvider
from pigeon.providers.gmail import GmailProvider
from pigeon.providers.imap import ImapProvider
from pigeon.store import Store


@pytest.fixture
def keyring_entries(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Replace the keyring with a dictionary keyed by username.

    Args:
        monkeypatch: Pytest fixture used to replace the keyring functions.

    Returns:
        The dictionary that holds the stored passwords.
    """
    entries: dict[str, str] = {}

    def fake_get(service: str, username: str) -> str | None:
        """Read a password.

        Args:
            service: Keyring service name.
            username: Keyring username.

        Returns:
            The password, or None.
        """
        return entries.get(username)

    monkeypatch.setattr(secrets.keyring, "get_password", fake_get)
    return entries


def make_gmail() -> Account:
    """Build a Gmail account.

    Returns:
        The account.
    """
    return Account(id="work", provider="gmail", address="me@example.com")


def make_imap() -> Account:
    """Build an IMAP account.

    Returns:
        The account.
    """
    return Account(
        id="home",
        provider="imap",
        address="me@icloud.com",
        imap=ImapSettings(
            imap_host="imap.example.com", smtp_host="smtp.example.com", username="me"
        ),
    )


def test_gmail_token_path_is_per_account(tmp_path: Path) -> None:
    """The token file is named after the account id inside the tokens directory.

    Args:
        tmp_path: Pytest temporary directory.
    """
    settings: Settings = Settings(tokens_dir=tmp_path / "tokens")
    assert factory.gmail_token_path(settings, "work") == tmp_path / "tokens" / "work.json"


def test_build_providers_collects_auth_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyring_entries: dict[str, str]
) -> None:
    """A Gmail account builds while an IMAP account without a password is reported.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to replace `get_service`.
        keyring_entries: Empty fake keyring.
    """
    seen_tokens: list[Path] = []

    def fake_service(credentials_path: Path, token_path: Path, account_id: str) -> object:
        """Return a placeholder service and record the token path.

        Args:
            credentials_path: Google OAuth client secrets file.
            token_path: Token file of the account.
            account_id: Account identifier.

        Returns:
            A placeholder service object.
        """
        seen_tokens.append(token_path)
        return object()

    monkeypatch.setattr(factory, "get_service", fake_service)
    settings: Settings = Settings(tokens_dir=tmp_path / "tokens")
    store: Store = Store(tmp_path / "pigeon.db")
    providers, errors = factory.build_providers(
        [make_gmail(), make_imap()], settings, store, httpx.Client()
    )
    assert isinstance(providers["work"], GmailProvider)
    assert seen_tokens == [tmp_path / "tokens" / "work.json"]
    assert set(errors) == {"home"}
    assert errors["home"].startswith("AuthRequired")


def test_build_provider_imap_uses_stored_password(
    tmp_path: Path, keyring_entries: dict[str, str]
) -> None:
    """An IMAP account with a stored password builds an IMAP provider.

    Args:
        tmp_path: Pytest temporary directory.
        keyring_entries: Fake keyring holding the password.
    """
    keyring_entries["home"] = "secret"
    provider: MailProvider = factory.build_provider(
        make_imap(), Settings(), Store(tmp_path / "pigeon.db"), httpx.Client()
    )
    assert isinstance(provider, ImapProvider)


class FailingCloseProvider:
    """Provider fake whose close raises, to check that the others are still closed.

    Attributes:
        account: Account served.
        closed: Number of close calls.
    """

    def __init__(self, account: Account, fails: bool) -> None:
        """Configure the failure.

        Args:
            account: Account served.
            fails: Whether `close` raises.
        """
        self.account: Account = account
        self.fails: bool = fails
        self.closed: int = 0

    def close(self) -> None:
        """Count the call and raise when configured.

        Returns:
            None.

        Raises:
            RuntimeError: When configured to fail.
        """
        self.closed += 1
        if self.fails:
            raise RuntimeError("boom")


def test_close_providers_closes_all_despite_failure() -> None:
    """One provider failing to close never prevents the others from closing.

    Returns:
        None.
    """
    failing: FailingCloseProvider = FailingCloseProvider(make_gmail(), True)
    healthy: FailingCloseProvider = FailingCloseProvider(make_imap(), False)
    factory.close_providers([failing, healthy])  # type: ignore[list-item]
    assert (failing.closed, healthy.closed) == (1, 1)
