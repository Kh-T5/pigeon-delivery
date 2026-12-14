"""Every mutation Pigeon performs in the user's Gmail."""

import base64
import logging
import threading
from email.errors import HeaderParseError
from email.message import EmailMessage
from typing import Any

import httpx
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

from pigeon.gmail.fetch import GMAIL_REQUEST_RETRIES
from pigeon.providers.message import build_reply_message
from pigeon.providers.unsubscribe import UnsubscribeOutcome, run_unsubscribe
from pigeon.store import Store
from pigeon.swarm.schema import Category, MailItem

log = logging.getLogger(__name__)

LABEL_IMPORTANT = "Pigeon/Important"
LABEL_UNSUBSCRIBED = "Pigeon/Unsubscribed"


def category_label(category: Category) -> str:
    return f"Pigeon/{category.title()}"


def _raw(msg: EmailMessage) -> str:
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def _describe(e: Exception) -> str:
    if isinstance(e, HttpError):
        return f"HTTP {e.status_code}: {e}"
    return f"{type(e).__name__}: {e}"


class GmailActions:
    """Gmail side effects: labels, stars, trash, unsubscribe and drafts, all logged in the store."""

    def __init__(self, service, store: Store, http: httpx.Client, lock=None):
        self.service = service
        self.store = store
        self.http = http
        # googleapiclient/httplib2 is not thread-safe: every execute() runs under this lock,
        # shared with any GmailFetcher that uses the same service.
        self._lock = lock if lock is not None else threading.RLock()
        self._labels: dict[str, str] | None = None

    # -- helpers
    def _execute(self, request: HttpRequest) -> dict[str, Any]:
        """Run one Gmail request while holding the shared lock.

        Rate-limited (429, 403 rateLimitExceeded) and 5xx responses are retried by
        googleapiclient with exponential backoff, up to `GMAIL_REQUEST_RETRIES` times.

        Args:
            request: Unexecuted googleapiclient request.

        Returns:
            The decoded JSON response.
        """
        with self._lock:
            return request.execute(num_retries=GMAIL_REQUEST_RETRIES)

    def _fail(self, mail_id: str, action: str, e: Exception) -> None:
        detail = _describe(e)
        log.error("%s failed for %s: %s", action, mail_id, detail)
        self.store.log_action(mail_id, action, "failed", detail)

    def _modify(self, mail_id: str, add: list[str], remove: list[str] | None = None) -> None:
        body: dict = {"addLabelIds": add}
        if remove:
            body["removeLabelIds"] = remove
        self._execute(self.service.users().messages().modify(userId="me", id=mail_id, body=body))

    # -- labels
    def ensure_labels(self) -> dict[str, str]:
        if self._labels is not None:
            return self._labels
        users = self.service.users()
        existing = self._execute(users.labels().list(userId="me")).get("labels", [])
        labels = {lb["name"]: lb["id"] for lb in existing}
        wanted = [LABEL_IMPORTANT, LABEL_UNSUBSCRIBED, *(category_label(c) for c in Category)]
        for name in wanted:
            if name not in labels:
                created = self._execute(users.labels().create(userId="me", body={"name": name}))
                labels[name] = created["id"]
        self._labels = labels
        return labels

    def flag_important(self, mail: MailItem) -> bool:
        """Star a mail and add the important label.

        Args:
            mail: Mail to flag.

        Returns:
            True on success, False when Gmail refused the request.
        """
        try:
            ids: dict[str, str] = self.ensure_labels()
            self._modify(mail.native_id, [ids[LABEL_IMPORTANT], "STARRED"])
        except HttpError as error:
            self._fail(mail.id, "flag_important", error)
            return False
        self.store.log_action(mail.id, "flag_important", "ok")
        return True

    def label_category(self, mail: MailItem, category: Category) -> bool:
        """Add the label of a category to a mail.

        Args:
            mail: Mail to label.
            category: Category whose label is added.

        Returns:
            True on success, False when Gmail refused the request.
        """
        try:
            ids: dict[str, str] = self.ensure_labels()
            self._modify(mail.native_id, [ids[category_label(category)]])
        except HttpError as error:
            self._fail(mail.id, "label_category", error)
            return False
        self.store.log_action(mail.id, "label_category", "ok", str(category))
        return True

    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool:
        """Unsubscribe from a mail's sender, then record it and archive the mail.

        The archive happens only after a successful unsubscribe, and an archive
        failure does not undo the unsubscribe.

        Args:
            mail: Mail whose sender to unsubscribe from.
            allow_get: Whether a plain https GET is permitted.

        Returns:
            True when an unsubscribe method succeeded, False when it was skipped
            or failed.
        """
        try:
            outcome: UnsubscribeOutcome = run_unsubscribe(
                mail.list_unsubscribe,
                self.http,
                self._send_message,
                allow_get,
                from_address=None,
            )
        except (HttpError, httpx.HTTPError, ValueError, HeaderParseError) as error:
            self._fail(mail.id, "unsubscribe", error)
            return False
        if outcome.method is None:
            log.warning("unsubscribe skipped for %s: %s", mail.id, outcome.skip_reason)
            self.store.log_action(mail.id, "unsubscribe", "skipped", outcome.skip_reason)
            return False

        self.store.mark_unsubscribed(mail.account_id, mail.from_addr)
        self.store.log_action(mail.id, "unsubscribe", "ok", outcome.method)
        try:
            ids: dict[str, str] = self.ensure_labels()
            self._modify(mail.native_id, [ids[LABEL_UNSUBSCRIBED]], ["INBOX"])
        except HttpError as error:
            self._fail(mail.id, "archive", error)
        else:
            self.store.log_action(mail.id, "archive", "ok")
        return True

    def _send_message(self, message: EmailMessage) -> None:
        """Send a message through the Gmail API.

        Args:
            message: Message to send.

        Returns:
            None.
        """
        self._execute(
            self.service.users().messages().send(userId="me", body={"raw": _raw(message)})
        )

    # -- trash / drafts
    def trash(self, mail: MailItem) -> bool:
        """Move a mail to the Gmail trash.

        Args:
            mail: Mail to trash.

        Returns:
            True on success, False when Gmail refused the request.
        """
        try:
            self._execute(self.service.users().messages().trash(userId="me", id=mail.native_id))
        except HttpError as error:
            self._fail(mail.id, "trash", error)
            return False
        self.store.log_action(mail.id, "trash", "ok")
        return True

    def create_draft(
        self, reply_to: MailItem, body: str, from_address: str, thread_id: str | None
    ) -> str | None:
        """Save a reply draft in this Gmail account without sending it.

        Args:
            reply_to: Mail being answered.
            body: Plain-text reply body.
            from_address: Address of this account, used as the From header.
            thread_id: Gmail thread to attach the draft to, or None to start none.

        Returns:
            The Gmail draft id, or None when Gmail refused the request.
        """
        message: EmailMessage = build_reply_message(reply_to, body, from_address)
        draft_message: dict[str, str] = {"raw": _raw(message)}
        if thread_id is not None:
            draft_message["threadId"] = thread_id
        try:
            draft: dict[str, Any] = self._execute(
                self.service.users().drafts().create(userId="me", body={"message": draft_message})
            )
        except HttpError as error:
            self._fail(reply_to.id, "create_draft", error)
            return None
        self.store.log_action(reply_to.id, "create_draft", "ok", draft["id"])
        return draft["id"]
