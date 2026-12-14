"""The provider protocol every mail account implementation satisfies."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pigeon.accounts.model import Account
from pigeon.swarm.schema import Category, MailItem


@runtime_checkable
class MailProvider(Protocol):
    """Everything the pipeline needs from one mail account.

    Contract implemented by every provider:

    - ``fetch_recent`` leaves ``signals.user_has_sent_to_sender`` False. The
      pipeline fills it across accounts.
    - Mutating methods never raise for provider or network errors. They log
      ``failed`` through ``store.log_action(mail.id, ...)`` and return False.
    - A successful ``unsubscribe`` calls
      ``store.mark_unsubscribed(mail.account_id, mail.from_addr)`` and then
      archives the mail.
    - ``create_draft`` saves the draft in ``self.account`` with
      ``From = account.address``. It passes a thread id only when
      ``reply_to.account_id == account.id``. It never sends.
    - ``close`` releases the connection, is idempotent, never raises and is safe when the
      provider never connected. Callers invoke it after each run or approval.
    - ``prepare`` may raise. It is called once per live run before any mutation.

    Attributes:
        account: The registered account this provider serves.
    """

    account: Account

    def fetch_recent(self, lookback_hours: int, max_results: int) -> list[MailItem]:
        """Fetch recent inbox mail.

        Args:
            lookback_hours: How far back to fetch.
            max_results: Maximum number of mails.

        Returns:
            The mails, newest first.
        """
        ...

    def has_sent_to(self, address: str) -> bool:
        """Tell whether this account ever sent mail to an address.

        Args:
            address: Lowercase address to look up.

        Returns:
            True when this account sent to the address.
        """
        ...

    def prepare(self) -> None:
        """Prepare the account for mutations, for example by creating labels.

        Returns:
            None.
        """
        ...

    def label_category(self, mail: MailItem, category: Category) -> bool:
        """Mark a mail with its category.

        Args:
            mail: Mail to label.
            category: Category to apply.

        Returns:
            True on success, False on failure.
        """
        ...

    def flag_important(self, mail: MailItem) -> bool:
        """Flag a mail as important.

        Args:
            mail: Mail to flag.

        Returns:
            True on success, False on failure.
        """
        ...

    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool:
        """Unsubscribe from the sender of a mail and archive it.

        Args:
            mail: Mail whose sender to unsubscribe from.
            allow_get: Whether a plain https GET is permitted.

        Returns:
            True on success, False when skipped or failed.
        """
        ...

    def trash(self, mail: MailItem) -> bool:
        """Move a mail to the trash.

        Args:
            mail: Mail to trash.

        Returns:
            True on success, False on failure.
        """
        ...

    def create_draft(self, reply_to: MailItem, body: str) -> str | None:
        """Save a reply draft in this account without sending it.

        Args:
            reply_to: Mail being answered.
            body: Plain-text reply body.

        Returns:
            The provider draft id, or None on failure.
        """
        ...

    def close(self) -> None:
        """Release the mailbox connection of this provider.

        Idempotent, never raises, and safe when the provider never connected.

        Returns:
            None.
        """
        ...


type ProviderSet = dict[str, MailProvider]
