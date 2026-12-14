"""Generic IMAP provider: connection handling, folder discovery and the read side.

Every read uses ``BODY.PEEK[]`` and read-only selects so fetching never changes
the ``\\Seen`` state. Every mutation first passes ``_uid_for_write``, which
refuses to touch a mailbox whose UIDVALIDITY changed since the fetch. Drafts are
appended and never sent; the only mail sent over SMTP is the mailto unsubscribe.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import re
import smtplib
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from email.errors import HeaderParseError
from email.message import EmailMessage, Message, MIMEPart
from email.utils import getaddresses, make_msgid, parsedate_to_datetime
from typing import Literal

import httpx

from pigeon.accounts.model import Account, ImapSettings
from pigeon.providers.message import (
    build_reply_message,
    html_to_text,
    normalize_address,
    parse_list_unsubscribe,
)
from pigeon.providers.unsubscribe import UnsubscribeOutcome, run_unsubscribe
from pigeon.store import Store
from pigeon.swarm.schema import Category, MailItem, Signals, UnsubscribeInfo, make_mail_id

type FolderRole = Literal["sent", "trash", "drafts", "archive"]

_SAFE_ADDRESS_PATTERN: re.Pattern[str] = re.compile(r'^[^\s<>"()]+@[^\s<>"()]+$')
_FLAGS_PATTERN: re.Pattern[bytes] = re.compile(rb"FLAGS \(([^)]*)\)")
_LIST_PATTERN: re.Pattern[str] = re.compile(r'^\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(.+)$')
_SPECIAL_USE_ATTRIBUTES: dict[str, str] = {
    "sent": "\\sent",
    "trash": "\\trash",
    "drafts": "\\drafts",
    "archive": "\\archive",
}
_MONTH_ABBREVIATIONS: tuple[str, ...] = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_SNIPPET_LENGTH: int = 200
CONNECT_TIMEOUT_SECONDS: float = 30.0


def _utc_now() -> datetime:
    """Return the current time in UTC.

    Returns:
        The timezone-aware current moment.
    """
    return datetime.now(UTC)


def open_imap(account: Account, password: str) -> imaplib.IMAP4:
    """Open an authenticated TLS IMAP connection for an account.

    The connection uses ``CONNECT_TIMEOUT_SECONDS`` so an unreachable host
    cannot stall a run. Many servers advertise MOVE only after authentication
    and imaplib keeps the capabilities read at connect time, so they are
    requested again after the login.

    Args:
        account: Account with IMAP settings.
        password: The account password or app-specific password.

    Returns:
        The logged-in connection.

    Raises:
        ValueError: If the account has no IMAP settings.
        imaplib.IMAP4.error: If the login is rejected.
    """
    settings: ImapSettings = _require_settings(account)
    connection: imaplib.IMAP4_SSL = imaplib.IMAP4_SSL(
        settings.imap_host, settings.imap_port, timeout=CONNECT_TIMEOUT_SECONDS
    )
    connection.login(settings.username, password)
    _, capability_lines = connection.capability()
    connection.capabilities = tuple(capability_lines[-1].upper().decode().split())
    return connection


def open_smtp(account: Account, password: str) -> smtplib.SMTP:
    """Open an authenticated STARTTLS SMTP connection for an account.

    The connection uses ``CONNECT_TIMEOUT_SECONDS`` so an unreachable host
    cannot stall a run.

    Args:
        account: Account with IMAP settings (they carry the SMTP host too).
        password: The account password or app-specific password.

    Returns:
        The logged-in connection.

    Raises:
        ValueError: If the account has no IMAP settings.
        smtplib.SMTPException: If the login is rejected.
    """
    settings: ImapSettings = _require_settings(account)
    connection: smtplib.SMTP = smtplib.SMTP(
        settings.smtp_host, settings.smtp_port, timeout=CONNECT_TIMEOUT_SECONDS
    )
    connection.starttls()
    connection.login(settings.username, password)
    return connection


def _require_settings(account: Account) -> ImapSettings:
    """Return the IMAP settings of an account.

    Args:
        account: The account to inspect.

    Returns:
        Its IMAP settings.

    Raises:
        ValueError: If the account has no IMAP settings.
    """
    if account.imap is None:
        raise ValueError(f"account {account.id} has no imap settings")
    return account.imap


def imap_date(day: date) -> str:
    """Format a date for an IMAP SINCE search, independent of the locale.

    Args:
        day: The date to format.

    Returns:
        The date as ``DD-Mon-YYYY`` with an English month name.
    """
    return f"{day.day:02d}-{_MONTH_ABBREVIATIONS[day.month - 1]}-{day.year}"


def _unquote_folder(name: str) -> str:
    """Remove the surrounding quotes of a LIST folder name.

    Args:
        name: Folder name as listed, possibly quoted.

    Returns:
        The bare folder name.
    """
    name = name.strip()
    if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
        return name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return name


def _quote_folder(name: str) -> str:
    """Quote a folder name for use as an IMAP command argument.

    Args:
        name: Bare folder name.

    Returns:
        The name wrapped in double quotes with quotes and backslashes escaped.
    """
    escaped: str = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class ImapProvider:
    """Mail provider for a generic IMAP account.

    Attributes:
        account: The registered account this provider serves.
        store: Local state store used for the sent-address cache.
        http: HTTP client reserved for https unsubscribe requests.
        body_limit: Maximum number of body characters kept per mail.
    """

    def __init__(
        self,
        account: Account,
        connect: Callable[[], imaplib.IMAP4],
        smtp_connect: Callable[[], smtplib.SMTP],
        store: Store,
        http: httpx.Client,
        body_limit: int,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        """Create the provider without opening any connection.

        Args:
            account: The account to serve; it must carry IMAP settings.
            connect: Factory returning a logged-in IMAP connection.
            smtp_connect: Factory returning a logged-in SMTP connection.
            store: Local state store.
            http: HTTP client for https unsubscribe requests.
            body_limit: Maximum number of body characters kept per mail.
            now: Clock returning the current timezone-aware time.

        Returns:
            None.

        Raises:
            ValueError: If the account has no IMAP settings.
        """
        self.account = account
        self.settings = _require_settings(account)
        self.store = store
        self.http = http
        self.body_limit = body_limit
        self._connect = connect
        self._smtp_connect = smtp_connect
        self._now = now
        self._connection: imaplib.IMAP4 | None = None
        self._lock = threading.RLock()
        self._folders: dict[str, str | None] = {}
        self._custom_keywords: bool = False

    def _run[ResultType](self, operation: Callable[[imaplib.IMAP4], ResultType]) -> ResultType:
        """Run an operation on the shared connection, reconnecting once on failure.

        Args:
            operation: Callable that receives the live connection.

        Returns:
            Whatever the operation returns.

        Raises:
            imaplib.IMAP4.abort: If the retry on a fresh connection also aborts.
            OSError: If the retry on a fresh connection also fails.
        """
        with self._lock:
            for attempt in range(2):
                try:
                    if self._connection is None:
                        self._connection = self._connect()
                    return operation(self._connection)
                except (imaplib.IMAP4.abort, OSError):
                    self._connection = None
                    if attempt == 1:
                        raise
            raise RuntimeError("unreachable")

    def close(self) -> None:
        """Log out and drop the IMAP connection, if any.

        Idempotent, never raises, and safe when the provider never connected.

        Returns:
            None.
        """
        with self._lock:
            connection: imaplib.IMAP4 | None = self._connection
            self._connection = None
        if connection is None:
            return
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            return

    def resolve_folder(self, role: FolderRole) -> str | None:
        """Find the folder that plays a role, preferring the configured override.

        Args:
            role: One of sent, trash, drafts or archive.

        Returns:
            The folder name, or None when none is configured or advertised.
        """
        with self._lock:
            if role not in self._folders:
                override: str | None = getattr(self.settings, f"{role}_folder")
                self._folders[role] = override or self._discover_folder(role)
            return self._folders[role]

    def _discover_folder(self, role: FolderRole) -> str | None:
        """Find a folder through the SPECIAL-USE attribute of a LIST response.

        Args:
            role: One of sent, trash, drafts or archive.

        Returns:
            The advertised folder name, or None.
        """
        _, lines = self._run(lambda connection: connection.list('""', "*"))
        wanted: str = _SPECIAL_USE_ATTRIBUTES[role]
        for line in lines:
            if not isinstance(line, bytes):
                continue
            match: re.Match[str] | None = _LIST_PATTERN.match(
                line.decode("utf-8", errors="replace")
            )
            if match is None:
                continue
            attributes: set[str] = {attribute.lower() for attribute in match.group(1).split()}
            if wanted in attributes:
                return _unquote_folder(match.group(2))
        return None

    def fetch_recent(self, lookback_hours: int, max_results: int) -> list[MailItem]:
        """Fetch recent inbox mail without touching the read state.

        Args:
            lookback_hours: How far back to fetch.
            max_results: Maximum number of mails.

        Returns:
            The mails, newest first.
        """
        cutoff: datetime = self._now() - timedelta(hours=lookback_hours)
        with self._lock:
            return self._run(lambda connection: self._fetch_inbox(connection, cutoff, max_results))

    def _fetch_inbox(
        self, connection: imaplib.IMAP4, cutoff: datetime, max_results: int
    ) -> list[MailItem]:
        """Read recent INBOX messages on a connection.

        Args:
            connection: Live IMAP connection.
            cutoff: Exact moment before which mail is dropped.
            max_results: Maximum number of mails.

        Returns:
            The mails, newest first.
        """
        connection.select("INBOX", readonly=True)
        _, validity_values = connection.response("UIDVALIDITY")
        uidvalidity: str = (
            validity_values[0].decode() if validity_values and validity_values[0] else "0"
        )
        _, search_data = connection.uid("SEARCH", None, "SINCE", imap_date(cutoff.date()))
        uids: list[int] = sorted(int(token) for token in (search_data[0] or b"").split())
        mails: list[MailItem] = []
        for uid in uids[-max_results:] if max_results > 0 else []:
            _, fetch_data = connection.uid("FETCH", str(uid), "(FLAGS BODY.PEEK[])")
            mail: MailItem | None = self._parse_fetch(fetch_data, f"{uidvalidity}.{uid}")
            if mail is not None and mail.date >= cutoff:
                mails.append(mail)
        mails.sort(key=lambda item: item.date, reverse=True)
        return mails

    def _parse_fetch(self, fetch_data: list, native_id: str) -> MailItem | None:
        """Turn the response of one FETCH into a mail.

        Args:
            fetch_data: The data list of the FETCH response.
            native_id: Provider id in the form ``uidvalidity.uid``.

        Returns:
            The mail, or None when the response holds no message.
        """
        for part in fetch_data:
            if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
                flag_match: re.Match[bytes] | None = _FLAGS_PATTERN.search(part[0])
                flags: list[str] = flag_match.group(1).decode().split() if flag_match else []
                return self._build_mail(part[1], native_id, flags)
        return None

    def _build_mail(self, raw: bytes, native_id: str, flags: list[str]) -> MailItem:
        """Build a mail from raw message bytes.

        Args:
            raw: The RFC 822 message.
            native_id: Provider id in the form ``uidvalidity.uid``.
            flags: IMAP flags of the message.

        Returns:
            The normalized mail.
        """
        message: EmailMessage = email.message_from_bytes(raw, policy=email.policy.default)
        from_name, from_address = normalize_address(str(message.get("From", "")))
        to_addresses: list[str] = _address_list(message, "To")
        body: str = self._extract_body(message)
        unsubscribe: UnsubscribeInfo | None = parse_list_unsubscribe(
            _header_text(message, "List-Unsubscribe"),
            _header_text(message, "List-Unsubscribe-Post"),
        )
        message_id: str | None = _header_text(message, "Message-ID")
        return MailItem(
            id=make_mail_id(self.account.id, native_id),
            account_id=self.account.id,
            native_id=native_id,
            thread_id=_thread_id(message, message_id, native_id),
            from_name=from_name,
            from_addr=from_address,
            to=to_addresses,
            cc=_address_list(message, "Cc"),
            subject=_header_text(message, "Subject") or "",
            date=self._message_date(message),
            snippet=body[:_SNIPPET_LENGTH],
            body=body,
            labels=["INBOX", *flags],
            message_id_header=message_id,
            list_unsubscribe=unsubscribe,
            signals=Signals(
                user_in_to=self.account.address in to_addresses,
                thread_started_by_user=False,
                has_list_unsubscribe=unsubscribe is not None,
                one_click=bool(unsubscribe and unsubscribe.one_click),
            ),
        )

    def _message_date(self, message: Message) -> datetime:
        """Read the Date header as a timezone-aware time.

        Args:
            message: Parsed message.

        Returns:
            The sent time, or the current time when the header is missing or invalid.
        """
        try:
            moment: datetime = parsedate_to_datetime(str(message.get("Date", "")))
        except (TypeError, ValueError):
            return self._now()
        return moment if moment.tzinfo else moment.replace(tzinfo=UTC)

    def _extract_body(self, message: EmailMessage) -> str:
        """Extract the plain text body, converting HTML when needed.

        Args:
            message: Parsed message.

        Returns:
            The body text truncated to the body limit.
        """
        part: MIMEPart | None = message.get_body(preferencelist=("plain", "html"))
        if part is None:
            return ""
        try:
            content: str = part.get_content()
        except (LookupError, ValueError):
            return ""
        text: str = html_to_text(content) if part.get_content_subtype() == "html" else content
        return text[: self.body_limit]

    def has_sent_to(self, address: str) -> bool:
        """Tell whether this account ever sent mail to an address.

        An unsafe address and a missing sent folder both count as sent, which
        blocks auto-unsubscribe. Only positive answers are cached.

        Args:
            address: Address to look up. Compared case-insensitively.

        Returns:
            True when the Sent folder holds mail to the address, or when the
            answer cannot be determined safely.
        """
        address = address.lower()
        if not _SAFE_ADDRESS_PATTERN.match(address):
            return True
        if self.store.get_sent_cache(address):
            return True
        sent_folder: str | None = self.resolve_folder("sent")
        if sent_folder is None:
            return True
        found: bool = self._run(
            lambda connection: self._search_sent(connection, sent_folder, address)
        )
        if found:
            self.store.set_sent_cache(address, True)
        return found

    def _search_sent(self, connection: imaplib.IMAP4, folder: str, address: str) -> bool:
        """Search a folder for mail addressed to an address.

        Args:
            connection: Live IMAP connection.
            folder: Sent folder name.
            address: Query-safe lowercase address.

        Returns:
            True when at least one message matches.
        """
        connection.select(_quote_folder(folder), readonly=True)
        _, data = connection.uid("SEARCH", None, "TO", f'"{address}"')
        return bool((data[0] or b"").strip())

    def prepare(self) -> None:
        """Connect, log in and resolve every folder role before any mutation.

        Returns:
            None.

        Raises:
            imaplib.IMAP4.error: If the login is rejected or a command fails.
            OSError: If the server cannot be reached.
        """
        with self._lock:
            self._run(lambda connection: connection.noop())
            for role in _SPECIAL_USE_ATTRIBUTES:
                self.resolve_folder(role)

    def _uid_for_write(self, mail: MailItem, action: str) -> str | None:
        """Select the inbox for writing and check that the mailbox was not renumbered.

        Every mutation goes through this guard. It also records whether the
        server allows custom keywords.

        Args:
            mail: Mail about to be changed.
            action: Action name used for the action log on refusal.

        Returns:
            The UID as a string, or None when UIDVALIDITY changed or the id is
            malformed; the refusal is logged as failed.

        Raises:
            imaplib.IMAP4.abort: If the connection drops twice.
            OSError: If the server cannot be reached.
        """
        expected_validity, _, uid = mail.native_id.partition(".")
        with self._lock:
            current_validity: str = self._run(self._select_inbox_for_write)
            if not uid or current_validity != expected_validity:
                self.store.log_action(
                    mail.id,
                    action,
                    "failed",
                    f"UIDVALIDITY changed from {expected_validity} to {current_validity}",
                )
                return None
            return uid

    def _select_inbox_for_write(self, connection: imaplib.IMAP4) -> str:
        """Select the inbox read-write and read its UIDVALIDITY and keyword support.

        Args:
            connection: Live IMAP connection.

        Returns:
            The current UIDVALIDITY as text, or ``0`` when the server sent none.
        """
        connection.select("INBOX", readonly=False)
        _, validity_values = connection.response("UIDVALIDITY")
        _, permanent_values = connection.response("PERMANENTFLAGS")
        self._custom_keywords = any(
            isinstance(value, bytes) and b"\\*" in value for value in permanent_values or []
        )
        return validity_values[0].decode() if validity_values and validity_values[0] else "0"

    def _mutate(
        self,
        mail: MailItem,
        action: str,
        operation: Callable[[imaplib.IMAP4, str], tuple[Literal["ok", "failed", "skipped"], str]],
    ) -> bool:
        """Run a guarded mutation and log its outcome.

        Provider and network errors never escape; they are logged as failed.

        Args:
            mail: Mail to change.
            action: Action name for the action log.
            operation: Receives the connection and the UID and returns the
                status and detail to log.

        Returns:
            True when the operation reported ok, False otherwise.
        """
        with self._lock:
            try:
                uid: str | None = self._uid_for_write(mail, action)
                if uid is None:
                    return False
                status, detail = self._run(
                    lambda connection: self._guarded_operation(connection, uid, operation)
                )
            except (imaplib.IMAP4.error, OSError) as error:
                self.store.log_action(mail.id, action, "failed", str(error))
                return False
            self.store.log_action(mail.id, action, status, detail)
            return status == "ok"

    def _guarded_operation(
        self,
        connection: imaplib.IMAP4,
        uid: str,
        operation: Callable[[imaplib.IMAP4, str], tuple[Literal["ok", "failed", "skipped"], str]],
    ) -> tuple[Literal["ok", "failed", "skipped"], str]:
        """Run an operation only when the UID is still in the inbox.

        Servers answer OK to commands on missing UIDs, so a mail archived or
        moved elsewhere since it was fetched would be reported as changed.

        Args:
            connection: Live IMAP connection with the inbox selected.
            uid: UID of the message.
            operation: Operation to run when the message is present.

        Returns:
            The operation result, or a failed status when the UID is gone.
        """
        _, search_data = connection.uid("SEARCH", None, "UID", uid)
        present_uids: list[bytes] = search_data[0].split() if search_data and search_data[0] else []
        if uid.encode() not in present_uids:
            return ("failed", f"UID {uid} is no longer in INBOX")
        return operation(connection, uid)

    def label_category(self, mail: MailItem, category: Category) -> bool:
        """Mark a mail with a ``$Pigeon_<Category>`` keyword when the server allows it.

        Args:
            mail: Mail to label.
            category: Category to apply.

        Returns:
            True on success, False when skipped or failed.
        """

        def apply(
            connection: imaplib.IMAP4, uid: str
        ) -> tuple[Literal["ok", "failed", "skipped"], str]:
            """Add the keyword to the message.

            Args:
                connection: Live IMAP connection.
                uid: UID of the message.

            Returns:
                The status and detail to log.
            """
            if not self._custom_keywords:
                return ("skipped", "server does not allow custom keywords")
            _require_ok(
                connection.uid("STORE", uid, "+FLAGS", f"($Pigeon_{category.title()})"), "STORE"
            )
            return ("ok", str(category))

        return self._mutate(mail, "label_category", apply)

    def flag_important(self, mail: MailItem) -> bool:
        """Set the ``\\Flagged`` flag on a mail.

        Args:
            mail: Mail to flag.

        Returns:
            True on success, False on failure.
        """

        def apply(
            connection: imaplib.IMAP4, uid: str
        ) -> tuple[Literal["ok", "failed", "skipped"], str]:
            """Add the flag to the message.

            Args:
                connection: Live IMAP connection.
                uid: UID of the message.

            Returns:
                The status and detail to log.
            """
            _require_ok(connection.uid("STORE", uid, "+FLAGS", "(\\Flagged)"), "STORE")
            return ("ok", "")

        return self._mutate(mail, "flag_important", apply)

    def _move_operation(
        self, connection: imaplib.IMAP4, uid: str, folder: str | None, role: FolderRole
    ) -> tuple[Literal["ok", "failed", "skipped"], str]:
        """Move a message to a folder with the MOVE extension.

        Args:
            connection: Live IMAP connection.
            uid: UID of the message in the selected inbox.
            folder: Destination folder, or None when none is known.
            role: Role of the destination, used in failure details.

        Returns:
            The status and detail to log.
        """
        if "MOVE" not in {str(capability).upper() for capability in connection.capabilities}:
            return ("failed", "server does not support MOVE")
        if folder is None:
            return ("failed", f"no {role} folder")
        _require_ok(connection.uid("MOVE", uid, _quote_folder(folder)), "MOVE")
        return ("ok", "")

    def trash(self, mail: MailItem) -> bool:
        """Move a mail to the trash folder.

        Args:
            mail: Mail to trash.

        Returns:
            True on success, False on failure.
        """
        try:
            folder: str | None = self.resolve_folder("trash")
        except (imaplib.IMAP4.error, OSError) as error:
            self.store.log_action(mail.id, "trash", "failed", str(error))
            return False
        return self._mutate(
            mail,
            "trash",
            lambda connection, uid: self._move_operation(connection, uid, folder, "trash"),
        )

    def _archive(self, mail: MailItem) -> bool:
        """Move a mail to the archive folder, logging a skip when none exists.

        Args:
            mail: Mail to archive.

        Returns:
            True on success, False when skipped or failed.
        """
        try:
            folder: str | None = self.resolve_folder("archive")
        except (imaplib.IMAP4.error, OSError) as error:
            self.store.log_action(mail.id, "archive", "failed", str(error))
            return False
        if folder is None:
            self.store.log_action(mail.id, "archive", "skipped", "no archive folder")
            return False
        return self._mutate(
            mail,
            "archive",
            lambda connection, uid: self._move_operation(connection, uid, folder, "archive"),
        )

    def _send_smtp(self, message: EmailMessage) -> None:
        """Send a message through the account's SMTP server.

        Args:
            message: The message to send.

        Returns:
            None.

        Raises:
            smtplib.SMTPException: If the server refuses the message.
            OSError: If the server cannot be reached.
        """
        with self._smtp_connect() as connection:
            connection.send_message(message)

    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool:
        """Unsubscribe from the sender of a mail, record it and archive the mail.

        An archive failure does not undo the unsubscribe.

        Args:
            mail: Mail whose sender to unsubscribe from.
            allow_get: Whether a plain https GET is permitted.

        Returns:
            True when an unsubscribe method succeeded, False when skipped or failed.
        """
        try:
            outcome: UnsubscribeOutcome = run_unsubscribe(
                mail.list_unsubscribe,
                self.http,
                self._send_smtp,
                allow_get,
                from_address=self.account.address,
            )
        except (
            httpx.HTTPError,
            ValueError,
            HeaderParseError,
            smtplib.SMTPException,
            OSError,
        ) as error:
            self.store.log_action(mail.id, "unsubscribe", "failed", str(error))
            return False
        if outcome.method is None:
            self.store.log_action(mail.id, "unsubscribe", "skipped", outcome.skip_reason)
            return False
        self.store.mark_unsubscribed(mail.account_id, mail.from_addr)
        self.store.log_action(mail.id, "unsubscribe", "ok", outcome.method)
        self._archive(mail)
        return True

    def create_draft(self, reply_to: MailItem, body: str) -> str | None:
        """Append a reply draft to the drafts folder without sending it.

        Args:
            reply_to: Mail being answered.
            body: Plain-text reply body.

        Returns:
            The Message-ID of the draft, or None on failure.
        """
        try:
            folder: str | None = self.resolve_folder("drafts")
        except (imaplib.IMAP4.error, OSError) as error:
            self.store.log_action(reply_to.id, "create_draft", "failed", str(error))
            return None
        if folder is None:
            self.store.log_action(reply_to.id, "create_draft", "failed", "no drafts folder")
            return None
        message: EmailMessage = build_reply_message(reply_to, body, self.account.address)
        message_id: str = make_msgid()
        message["Message-ID"] = message_id
        try:
            _require_ok(
                self._run(
                    lambda connection: connection.append(
                        _quote_folder(folder),
                        "(\\Draft \\Seen)",
                        imaplib.Time2Internaldate(self._now()),
                        message.as_bytes(),
                    )
                ),
                "APPEND",
            )
        except (imaplib.IMAP4.error, OSError) as error:
            self.store.log_action(reply_to.id, "create_draft", "failed", str(error))
            return None
        self.store.log_action(reply_to.id, "create_draft", "ok", message_id)
        return message_id


def _require_ok(response: tuple, command: str) -> None:
    """Raise when an IMAP response is not OK.

    Args:
        response: The ``(status, data)`` pair returned by imaplib.
        command: Command name used in the error message.

    Returns:
        None.

    Raises:
        imaplib.IMAP4.error: If the status is not OK.
    """
    if response[0] != "OK":
        raise imaplib.IMAP4.error(f"{command} refused: {response[1]}")


def _header_text(message: Message, name: str) -> str | None:
    """Read a header as text.

    Args:
        message: Parsed message.
        name: Header name.

    Returns:
        The stripped header value, or None when absent or empty.
    """
    value: str | None = message.get(name)
    if value is None:
        return None
    text: str = str(value).strip()
    return text or None


def _address_list(message: Message, name: str) -> list[str]:
    """Read an address header as lowercase addresses.

    Args:
        message: Parsed message.
        name: Header name such as ``To`` or ``Cc``.

    Returns:
        The non-empty lowercase addresses.
    """
    values: list[str] = [str(value) for value in message.get_all(name, [])]
    return [address.lower() for _, address in getaddresses(values) if address]


def _thread_id(message: Message, message_id: str | None, native_id: str) -> str:
    """Pick the thread id of a message.

    Args:
        message: Parsed message.
        message_id: Its own Message-ID header, if any.
        native_id: Provider id used as the last fallback.

    Returns:
        The first References id, else In-Reply-To, else the own Message-ID,
        else the native id.
    """
    references: str | None = _header_text(message, "References")
    if references and references.split():
        return references.split()[0]
    in_reply_to: str | None = _header_text(message, "In-Reply-To")
    if in_reply_to:
        return in_reply_to
    return message_id or native_id
