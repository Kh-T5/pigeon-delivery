"""Gmail implementation of the mail provider contract.

Wraps one `GmailFetcher` and one `GmailActions` that share a single lock, because
googleapiclient and httplib2 are not thread-safe.
"""

from __future__ import annotations

import threading
from typing import Any

import httpx

from pigeon.accounts.model import Account
from pigeon.gmail.actions import GmailActions
from pigeon.gmail.fetch import GmailFetcher
from pigeon.store import Store
from pigeon.swarm.schema import Category, MailItem


class GmailProvider:
    """One Gmail account served through the provider contract.

    Attributes:
        account: The registered account this provider serves.
    """

    def __init__(
        self, account: Account, service: Any, store: Store, http: httpx.Client, body_limit: int
    ) -> None:
        """Build the fetcher and the actions client on one shared lock.

        Args:
            account: The Gmail account to serve.
            service: Authorized Gmail API service object for that account.
            store: Store that holds the sent cache and the action log.
            http: HTTP client used for https unsubscribe requests.
            body_limit: Maximum number of body characters kept per mail.
        """
        self.account = account
        lock: threading.RLock = threading.RLock()
        self._fetcher = GmailFetcher(
            service, store, account.id, account.address, body_limit, lock=lock
        )
        self._actions = GmailActions(service, store, http, lock=lock)

    def fetch_recent(self, lookback_hours: int, max_results: int) -> list[MailItem]:
        """Fetch recent inbox mail, leaving the sent signal False.

        Args:
            lookback_hours: How far back to fetch.
            max_results: Maximum number of mails.

        Returns:
            The parsed mails.
        """
        return self._fetcher.fetch_recent(lookback_hours, max_results)

    def has_sent_to(self, address: str) -> bool:
        """Tell whether this account ever sent mail to an address.

        Args:
            address: Lowercase address to look up.

        Returns:
            True when this account sent to the address.
        """
        return self._fetcher.has_sent_to(address)

    def prepare(self) -> None:
        """Create the Pigeon labels that do not exist yet.

        Returns:
            None.
        """
        self._actions.ensure_labels()

    def label_category(self, mail: MailItem, category: Category) -> bool:
        """Add the label of a category to a mail.

        Args:
            mail: Mail to label.
            category: Category to apply.

        Returns:
            True on success, False on failure.
        """
        return self._actions.label_category(mail, category)

    def flag_important(self, mail: MailItem) -> bool:
        """Star a mail and add the important label.

        Args:
            mail: Mail to flag.

        Returns:
            True on success, False on failure.
        """
        return self._actions.flag_important(mail)

    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool:
        """Unsubscribe from the sender of a mail and archive it.

        Args:
            mail: Mail whose sender to unsubscribe from.
            allow_get: Whether a plain https GET is permitted.

        Returns:
            True on success, False when skipped or failed.
        """
        return self._actions.unsubscribe(mail, allow_get)

    def trash(self, mail: MailItem) -> bool:
        """Move a mail to the Gmail trash.

        Args:
            mail: Mail to trash.

        Returns:
            True on success, False on failure.
        """
        return self._actions.trash(mail)

    def create_draft(self, reply_to: MailItem, body: str) -> str | None:
        """Save a reply draft in this account without sending it.

        The Gmail thread id is passed only when the mail belongs to this account.

        Args:
            reply_to: Mail being answered.
            body: Plain-text reply body.

        Returns:
            The Gmail draft id, or None on failure.
        """
        thread_id: str | None = (
            reply_to.thread_id if reply_to.account_id == self.account.id else None
        )
        return self._actions.create_draft(reply_to, body, self.account.address, thread_id)

    def close(self) -> None:
        """Release resources; the Gmail service holds no session that needs closing.

        Returns:
            None.
        """
