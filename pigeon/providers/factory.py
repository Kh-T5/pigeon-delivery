"""Build the mail provider of each registered account."""

from __future__ import annotations

import imaplib
import logging
import smtplib
from pathlib import Path
from typing import Any

import httpx

from pigeon.accounts.model import Account
from pigeon.accounts.secrets import get_imap_password
from pigeon.config import Settings
from pigeon.gmail.auth import get_service
from pigeon.providers.base import MailProvider, ProviderSet
from pigeon.providers.gmail import GmailProvider
from pigeon.providers.imap import ImapProvider, open_imap, open_smtp
from pigeon.store import Store

log: logging.Logger = logging.getLogger(__name__)


def gmail_token_path(settings: Settings, account_id: str) -> Path:
    """Locate the Gmail OAuth token file of an account.

    Args:
        settings: Runtime settings.
        account_id: Account identifier.

    Returns:
        The path `<tokens_dir>/<account_id>.json`.
    """
    return settings.tokens_dir / f"{account_id}.json"


def build_provider(
    account: Account, settings: Settings, store: Store, http: httpx.Client
) -> MailProvider:
    """Build the provider of one account without opening a mailbox connection.

    Args:
        account: The registered account.
        settings: Runtime settings.
        store: Store used by the provider for the sent cache and the action log.
        http: HTTP client used for https unsubscribe requests.

    Returns:
        A Gmail or IMAP provider.

    Raises:
        AuthRequired: When the account has no stored token or password.
    """
    if account.provider == "gmail":
        service: Any = get_service(
            settings.credentials_path, gmail_token_path(settings, account.id), account.id
        )
        return GmailProvider(account, service, store, http, settings.body_limit)
    password: str = get_imap_password(account.id)

    def connect() -> imaplib.IMAP4:
        """Open a logged-in IMAP connection for the account.

        Returns:
            The connection.
        """
        return open_imap(account, password)

    def smtp_connect() -> smtplib.SMTP:
        """Open a logged-in SMTP connection for the account.

        Returns:
            The connection.
        """
        return open_smtp(account, password)

    return ImapProvider(account, connect, smtp_connect, store, http, settings.body_limit)


def build_providers(
    accounts: list[Account], settings: Settings, store: Store, http: httpx.Client
) -> tuple[ProviderSet, dict[str, str]]:
    """Build the providers of many accounts, keeping the failures apart.

    Args:
        accounts: The registered accounts.
        settings: Runtime settings.
        store: Store used by the providers.
        http: HTTP client used for https unsubscribe requests.

    Returns:
        The providers by account id, and the reasons by account id for the accounts that
        could not be built, formatted `<ExceptionName>: <message>`.
    """
    providers: ProviderSet = {}
    errors: dict[str, str] = {}
    for account in accounts:
        try:
            providers[account.id] = build_provider(account, settings, store, http)
        except Exception as error:  # noqa: BLE001
            errors[account.id] = f"{type(error).__name__}: {error}"
    return providers, errors


def close_providers(providers: list[MailProvider]) -> None:
    """Close every provider, never raising, so one failure cannot leak the others.

    Args:
        providers: The providers to close.

    Returns:
        None.
    """
    for provider in providers:
        try:
            provider.close()
        except Exception:
            log.exception("closing provider %s failed", provider.account.id)
