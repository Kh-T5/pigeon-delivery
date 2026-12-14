"""Errors raised by the accounts package."""

from __future__ import annotations


class AuthRequired(RuntimeError):
    """Raised when an account has no usable credentials and must be authorized."""

    def __init__(self, account_id: str = "", message: str = "") -> None:
        """Build the error.

        Args:
            account_id: Identifier of the account that needs authorization.
            message: Custom message; a default naming the auth command is used when empty.
        """
        self.account_id: str = account_id
        super().__init__(message or f"run `pigeon accounts auth {account_id}` first")
