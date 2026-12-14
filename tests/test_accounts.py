"""Tests for the account models, registry and keyring secrets."""

from __future__ import annotations

from pathlib import Path

import pytest

from pigeon.accounts import secrets
from pigeon.accounts.errors import AuthRequired
from pigeon.accounts.model import Account, ImapSettings
from pigeon.accounts.registry import AccountRegistry, AccountRegistryError


def make_gmail(account_id: str = "work", address: str = "me@example.com") -> Account:
    """Build a Gmail account.

    Args:
        account_id: Account identifier.
        address: Mailbox address.

    Returns:
        The account.
    """
    return Account(id=account_id, provider="gmail", address=address)


def make_imap_settings() -> ImapSettings:
    """Build IMAP settings.

    Returns:
        The settings.
    """
    return ImapSettings(
        imap_host="imap.example.com",
        smtp_host="smtp.example.com",
        username="me",
    )


def test_registry_missing_file_is_empty(tmp_path: Path) -> None:
    """A missing registry file loads as an empty list.

    Args:
        tmp_path: Pytest temporary directory.
    """
    assert AccountRegistry(tmp_path / "accounts.json").load() == []


def test_registry_add_then_load_round_trip(tmp_path: Path) -> None:
    """Added accounts load back identically and the file is mode 0600.

    Args:
        tmp_path: Pytest temporary directory.
    """
    path: Path = tmp_path / "accounts.json"
    registry: AccountRegistry = AccountRegistry(path)
    gmail: Account = make_gmail()
    home: Account = Account(
        id="home", provider="imap", address="a@icloud.com", imap=make_imap_settings()
    )
    registry.add(gmail)
    registry.add(home)
    assert registry.load() == [gmail, home]
    assert registry.get("home") == home
    assert registry.get("nope") is None
    assert path.stat().st_mode & 0o777 == 0o600


def test_registry_rejects_duplicate_id(tmp_path: Path) -> None:
    """Two accounts cannot share an id.

    Args:
        tmp_path: Pytest temporary directory.
    """
    registry: AccountRegistry = AccountRegistry(tmp_path / "accounts.json")
    registry.add(make_gmail())
    with pytest.raises(AccountRegistryError):
        registry.add(make_gmail(address="other@example.com"))


def test_registry_rejects_duplicate_provider_address(tmp_path: Path) -> None:
    """Two accounts cannot share a provider and address.

    Args:
        tmp_path: Pytest temporary directory.
    """
    registry: AccountRegistry = AccountRegistry(tmp_path / "accounts.json")
    registry.add(make_gmail())
    with pytest.raises(AccountRegistryError):
        registry.add(make_gmail(account_id="second", address="ME@example.com"))


def test_registry_remove_unknown_raises_key_error(tmp_path: Path) -> None:
    """Removing an unknown id raises KeyError and removing a known id returns it.

    Args:
        tmp_path: Pytest temporary directory.
    """
    registry: AccountRegistry = AccountRegistry(tmp_path / "accounts.json")
    with pytest.raises(KeyError):
        registry.remove("nope")
    gmail: Account = make_gmail()
    registry.add(gmail)
    assert registry.remove("work") == gmail
    assert registry.load() == []


def test_registry_invalid_json_raises_registry_error(tmp_path: Path) -> None:
    """A corrupt registry file raises AccountRegistryError.

    Args:
        tmp_path: Pytest temporary directory.
    """
    path: Path = tmp_path / "accounts.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(AccountRegistryError):
        AccountRegistry(path).load()


def test_imap_account_requires_imap_settings() -> None:
    """An imap account without settings is invalid."""
    with pytest.raises(ValueError):
        Account(id="home", provider="imap", address="a@b.com")


def test_gmail_account_forbids_imap_settings() -> None:
    """A gmail account with IMAP settings is invalid."""
    with pytest.raises(ValueError):
        Account(id="work", provider="gmail", address="a@b.com", imap=make_imap_settings())


def test_account_address_is_lowercased() -> None:
    """Addresses are stored lowercased."""
    assert make_gmail(address="Me@Example.COM").address == "me@example.com"


def test_account_id_pattern_rejected() -> None:
    """Ids outside the allowed pattern are invalid."""
    with pytest.raises(ValueError):
        make_gmail(account_id="Bad_Id")


def test_get_imap_password_missing_raises_auth_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing keyring entry raises AuthRequired naming the auth command.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(secrets.keyring, "get_password", lambda service, username: None)
    with pytest.raises(AuthRequired) as raised:
        secrets.get_imap_password("home")
    assert "pigeon accounts auth home" in str(raised.value)


def test_set_imap_password_uses_pigeon_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """Passwords are stored under service pigeon with the account id as username.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """
    stored: dict[tuple[str, str], str] = {}

    def fake_set(service: str, username: str, password: str) -> None:
        """Record a stored password.

        Args:
            service: Keyring service.
            username: Keyring username.
            password: Password value.
        """
        stored[(service, username)] = password

    monkeypatch.setattr(secrets.keyring, "set_password", fake_set)
    monkeypatch.setattr(
        secrets.keyring, "get_password", lambda service, username: stored.get((service, username))
    )
    secrets.set_imap_password("home", "secret")
    assert stored == {("pigeon", "home"): "secret"}
    assert secrets.get_imap_password("home") == "secret"


def test_delete_imap_password_ignores_missing_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting a missing entry does not raise.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """

    def fake_delete(service: str, username: str) -> None:
        """Simulate a missing keyring entry.

        Args:
            service: Keyring service.
            username: Keyring username.

        Raises:
            PasswordDeleteError: Always.
        """
        raise secrets.PasswordDeleteError("missing")

    monkeypatch.setattr(secrets.keyring, "delete_password", fake_delete)
    secrets.delete_imap_password("home")
