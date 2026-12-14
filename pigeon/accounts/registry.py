"""File-backed registry of mail accounts (accounts.json, no secrets)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from pigeon.accounts.model import Account

REGISTRY_VERSION: int = 1


class AccountRegistryError(ValueError):
    """Raised for an invalid registry file, a duplicate id or a duplicate address."""


class AccountRegistry:
    """Reads and atomically writes the account registry file."""

    def __init__(self, path: Path) -> None:
        """Create a registry bound to a file.

        Args:
            path: Location of the registry JSON file.
        """
        self.path: Path = path

    def load(self) -> list[Account]:
        """Read every registered account.

        Returns:
            The accounts, or an empty list when the file does not exist.

        Raises:
            AccountRegistryError: When the file is not valid registry JSON.
        """
        if not self.path.exists():
            return []
        try:
            document: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
            return [Account.model_validate(entry) for entry in document["accounts"]]
        except (json.JSONDecodeError, KeyError, TypeError, ValidationError) as error:
            raise AccountRegistryError(f"invalid registry file {self.path}: {error}") from error

    def get(self, account_id: str) -> Account | None:
        """Find an account by identifier.

        Args:
            account_id: Identifier to look up.

        Returns:
            The account, or None when unknown.
        """
        for account in self.load():
            if account.id == account_id:
                return account
        return None

    def add(self, account: Account) -> None:
        """Register a new account.

        Args:
            account: Account to add.

        Raises:
            AccountRegistryError: On a duplicate id or a duplicate (provider, address).
        """
        accounts: list[Account] = self.load()
        for existing in accounts:
            if existing.id == account.id:
                raise AccountRegistryError(f"duplicate account id: {account.id}")
            if (existing.provider, existing.address) == (account.provider, account.address):
                raise AccountRegistryError(
                    f"duplicate account: {account.provider} {account.address}"
                )
        self._write([*accounts, account])

    def remove(self, account_id: str) -> Account:
        """Unregister an account.

        Args:
            account_id: Identifier of the account to remove.

        Returns:
            The removed account.

        Raises:
            KeyError: When the identifier is unknown.
        """
        accounts: list[Account] = self.load()
        for account in accounts:
            if account.id == account_id:
                self._write([other for other in accounts if other.id != account_id])
                return account
        raise KeyError(account_id)

    def _write(self, accounts: list[Account]) -> None:
        """Write the registry atomically with mode 0600.

        Args:
            accounts: Full list of accounts to persist.
        """
        document: dict[str, object] = {
            "version": REGISTRY_VERSION,
            "accounts": [account.model_dump(mode="json") for account in accounts],
        }
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=self.path.name, suffix=".tmp"
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2)
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, self.path)
