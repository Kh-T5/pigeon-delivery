"""IMAP password storage in the system keyring (macOS Keychain)."""

from __future__ import annotations

import keyring
from keyring.errors import PasswordDeleteError

from pigeon.accounts.errors import AuthRequired

KEYRING_SERVICE: str = "pigeon"


def get_imap_password(account_id: str) -> str:
    """Read the IMAP password of an account.

    Args:
        account_id: Account identifier, used as the keyring username.

    Returns:
        The stored password.

    Raises:
        AuthRequired: When no password is stored for the account.
    """
    password: str | None = keyring.get_password(KEYRING_SERVICE, account_id)
    if password is None:
        raise AuthRequired(account_id)
    return password


def set_imap_password(account_id: str, password: str) -> None:
    """Store the IMAP password of an account.

    Args:
        account_id: Account identifier, used as the keyring username.
        password: Password to store.
    """
    keyring.set_password(KEYRING_SERVICE, account_id, password)


def delete_imap_password(account_id: str) -> None:
    """Delete the IMAP password of an account; a missing entry is ignored.

    Args:
        account_id: Account identifier, used as the keyring username.
    """
    try:
        keyring.delete_password(KEYRING_SERVICE, account_id)
    except PasswordDeleteError:
        return
