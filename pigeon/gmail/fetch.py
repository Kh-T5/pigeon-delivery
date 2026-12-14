"""Turn raw Gmail API messages into MailItems and fill history signals."""

from __future__ import annotations

import base64
import re
import threading
import time
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, ClassVar

from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

from pigeon.store import Store
from pigeon.swarm.schema import MailItem, Signals, UnsubscribeInfo, make_mail_id

_SAFE_ADDR = re.compile(r'^[^\s<>"()]+@[^\s<>"()]+$')
GMAIL_REQUEST_RETRIES: int = 6


def normalize_addr(value: str) -> tuple[str, str]:
    name, addr = parseaddr(value or "")
    return name, addr.lower()


def parse_list_unsubscribe(header: str | None, post_header: str | None) -> UnsubscribeInfo | None:
    if not header:
        return None
    https_url = mailto = None
    for entry in re.findall(r"<([^<>]*)>", header):
        entry = entry.strip()
        low = entry.lower()
        if low.startswith("https://") and https_url is None:
            https_url = entry
        elif low.startswith("mailto:") and mailto is None:
            mailto = entry
    if not https_url and not mailto:
        return None
    one_click = bool(https_url) and "list-unsubscribe=one-click" in (post_header or "").lower()
    return UnsubscribeInfo(https_url=https_url, mailto=mailto, one_click=one_click)


class _TextExtractor(HTMLParser):
    _SKIP: ClassVar[set[str]] = {"script", "style"}
    _BREAK: ClassVar[set[str]] = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BREAK:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtractor()
    p.feed(html)
    p.close()
    return re.sub(r"\s+", " ", "".join(p.parts)).strip()


def _headers(part: dict) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in part.get("headers", [])}


def _decode_part(part: dict) -> str:
    data = part.get("body", {}).get("data")
    if not data:
        return ""
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    m = re.search(
        r'charset\s*=\s*"?([\w.\-]+)', _headers(part).get("content-type", ""), re.IGNORECASE
    )
    charset = m.group(1) if m else "utf-8"
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _find_part(part: dict, mime: str) -> str | None:
    if part.get("mimeType") == mime and part.get("body", {}).get("data"):
        return _decode_part(part)
    for sub in part.get("parts", []):
        found = _find_part(sub, mime)
        if found is not None:
            return found
    return None


def _extract_body(payload: dict) -> str:
    text = _find_part(payload, "text/plain")
    if text is not None:
        return text
    html = _find_part(payload, "text/html")
    return html_to_text(html) if html is not None else ""


def _addr_list(value: str | None) -> list[str]:
    return [a.lower() for _, a in getaddresses([value or ""]) if a]


def _parse_date(h: dict[str, str], raw: dict) -> datetime:
    try:
        dt = parsedate_to_datetime(h["date"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (KeyError, TypeError, ValueError, IndexError):
        return datetime.fromtimestamp(int(raw.get("internalDate", 0)) / 1000, tz=UTC)


def parse_message(raw: dict, account_id: str, user_email: str, body_limit: int) -> MailItem:
    """Convert a raw Gmail message into an account-scoped mail item.

    Args:
        raw: Gmail API message resource in `full` format.
        account_id: Id of the account that owns the message.
        user_email: Address of the mailbox owner, compared case-insensitively.
        body_limit: Maximum number of body characters kept.

    Returns:
        The parsed mail item.
    """
    payload = raw.get("payload", {})
    h = _headers(payload)
    name, addr = normalize_addr(h.get("from", ""))
    to = _addr_list(h.get("to"))
    unsub = parse_list_unsubscribe(h.get("list-unsubscribe"), h.get("list-unsubscribe-post"))
    return MailItem(
        id=make_mail_id(account_id, raw["id"]),
        account_id=account_id,
        native_id=raw["id"],
        thread_id=raw.get("threadId", raw["id"]),
        from_name=name,
        from_addr=addr,
        to=to,
        cc=_addr_list(h.get("cc")),
        subject=h.get("subject", ""),
        date=_parse_date(h, raw),
        snippet=raw.get("snippet", ""),
        body=_extract_body(payload)[:body_limit],
        labels=list(raw.get("labelIds", [])),
        message_id_header=h.get("message-id"),
        list_unsubscribe=unsub,
        signals=Signals(
            user_in_to=user_email.lower() in to,
            thread_started_by_user=False,
            has_list_unsubscribe=unsub is not None,
            one_click=bool(unsub and unsub.one_click),
        ),
    )


class GmailFetcher:
    """Fetch recent inbox mail from the Gmail API and fill its history signals.

    Every Gmail call goes through `_execute`, which holds the lock shared with
    `GmailActions` on the same service.
    """

    def __init__(
        self,
        service: Any,
        store: Store,
        account_id: str,
        user_email: str,
        body_limit: int,
        lock: Any = None,
    ) -> None:
        """Store the Gmail service and the settings used to fetch mail.

        Args:
            service: Authorized Gmail API service object.
            store: Store that holds the persistent sent cache.
            account_id: Id of the account whose mail is fetched.
            user_email: Address of the mailbox owner, compared case-insensitively.
            body_limit: Maximum number of body characters kept per mail.
            lock: Lock shared with the other Gmail client on the same service. A new
                reentrant lock is created when omitted. httplib2 is not thread-safe.
        """
        self.service = service
        self.store = store
        self.account_id = account_id
        self.user_email = user_email.lower()
        self.body_limit = body_limit
        self._lock: Any = lock if lock is not None else threading.RLock()
        self._sent_to_cache: dict[str, bool] = {}
        self._thread_started_cache: dict[str, bool] = {}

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

    def has_sent_to(self, sender_address: str) -> bool:
        """Report whether the user has ever sent mail to an address.

        Answers are memoized per fetcher instance. Only a positive answer is cached in
        the store, because the user may write to the sender later. An address that is
        unsafe to put in a search query counts as sent, which blocks auto-unsubscribe.

        Args:
            sender_address: Address to look up. Compared case-insensitively.

        Returns:
            True when Sent mail is addressed to the sender or the address is unsafe.
        """
        sender_address = sender_address.lower()
        if not _SAFE_ADDR.match(sender_address):
            return True
        if sender_address not in self._sent_to_cache:
            self._sent_to_cache[sender_address] = self._query_has_sent_to(sender_address)
        return self._sent_to_cache[sender_address]

    def _query_has_sent_to(self, sender_address: str) -> bool:
        """Ask Gmail whether Sent mail is addressed to a sender, using the store cache first.

        Args:
            sender_address: Lowercase, query-safe address.

        Returns:
            True when the store cache or a Sent search finds the sender.
        """
        if self.store.get_sent_cache(sender_address):
            return True
        response = self._execute(
            self.service.users()
            .messages()
            .list(userId="me", q=f"in:sent to:{sender_address}", maxResults=1)
        )
        has_sent = bool(response.get("messages"))
        if has_sent:
            self.store.set_sent_cache(sender_address, True)
        return has_sent

    def _thread_started_by_user(self, thread_id: str) -> bool:
        """Report whether the first message of a thread was sent by the user, memoized.

        Args:
            thread_id: Gmail thread identifier.

        Returns:
            True when the first message of the thread is From the user.
        """
        if thread_id not in self._thread_started_cache:
            self._thread_started_cache[thread_id] = self._query_thread_started_by_user(thread_id)
        return self._thread_started_cache[thread_id]

    def _query_thread_started_by_user(self, thread_id: str) -> bool:
        """Fetch the thread metadata from Gmail and compare the first sender with the user.

        Args:
            thread_id: Gmail thread identifier.

        Returns:
            True when the first message of the thread is From the user.
        """
        thread = self._execute(
            self.service.users()
            .threads()
            .get(
                userId="me",
                id=thread_id,
                format="metadata",
                metadataHeaders=["From"],
            )
        )
        messages = thread.get("messages", [])
        if not messages:
            return False
        first = _headers(messages[0].get("payload", {}))
        return normalize_addr(first.get("from", ""))[1] == self.user_email

    def fetch_recent(
        self, lookback_hours: int, max_results: int, now: float | None = None
    ) -> list[MailItem]:
        """List inbox mail from the lookback window and parse each message.

        Messages that disappear between list and get are skipped.

        Args:
            lookback_hours: Size of the window ending at `now`, in hours.
            max_results: Maximum number of messages to return.
            now: Epoch seconds marking the window end. Defaults to the current time.

        Returns:
            Parsed mails with their history signals filled in.
        """
        now = time.time() if now is None else now
        query = f"in:inbox after:{int(now) - lookback_hours * 3600}"
        message_ids: list[str] = []
        page_token = None
        while len(message_ids) < max_results:
            response = self._execute(
                self.service.users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    maxResults=min(100, max_results - len(message_ids)),
                    pageToken=page_token,
                )
            )
            message_ids.extend(message["id"] for message in response.get("messages", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        items: list[MailItem] = []
        for message_id in message_ids[:max_results]:
            try:
                raw = self._execute(
                    self.service.users().messages().get(userId="me", id=message_id, format="full")
                )
                item = parse_message(raw, self.account_id, self.user_email, self.body_limit)
                if item.native_id == item.thread_id:
                    started_by_user = item.from_addr == self.user_email
                else:
                    started_by_user = self._thread_started_by_user(item.thread_id)
                item.signals.thread_started_by_user = started_by_user
            except HttpError as error:
                if error.status_code != 404:
                    raise
                continue
            item.signals.user_has_sent_to_sender = self.has_sent_to(item.from_addr)
            items.append(item)
        return items
