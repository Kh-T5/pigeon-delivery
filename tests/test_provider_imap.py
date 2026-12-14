"""Tests for the IMAP provider read side, driven by a hand-written FakeImap."""

import imaplib
import smtplib
from datetime import UTC, date, datetime
from email import message_from_bytes
from email.message import EmailMessage, Message
from pathlib import Path
from typing import Any, Self

import httpx
import pytest

from pigeon.accounts.model import Account, ImapSettings
from pigeon.providers.imap import (
    CONNECT_TIMEOUT_SECONDS,
    ImapProvider,
    imap_date,
    open_imap,
    open_smtp,
)
from pigeon.store import ActionRecord, Store
from pigeon.swarm.schema import Category, MailItem, UnsubscribeInfo

NOW: datetime = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def build_message(
    subject: str = "Hello",
    date_header: str = "Wed, 09 Dec 2026 10:00:00 +0000",
    extra_headers: str = "",
    body: str = "plain body",
    content_type: str = "text/plain",
) -> bytes:
    """Build raw message bytes.

    Args:
        subject: Subject header value.
        date_header: Date header value.
        extra_headers: Additional header lines, each ending in a newline.
        body: Message body.
        content_type: Content type of the body.

    Returns:
        The raw RFC 822 message.
    """
    text: str = (
        "From: Bob <Bob@Example.com>\n"
        "To: Me <me@home.com>\n"
        f"Subject: {subject}\n"
        f"Date: {date_header}\n"
        "Message-ID: <own@example.com>\n"
        f"Content-Type: {content_type}; charset=utf-8\n"
        f"{extra_headers}\n"
        f"{body}\n"
    )
    return text.encode()


class FakeImap:
    """Minimal imaplib stand-in that records every command.

    Attributes:
        messages: Raw messages by UID.
        flags: Flag string by UID.
        selects: Recorded select calls as (mailbox, readonly).
        fetch_specs: Recorded FETCH item specifications.
        searches: Recorded SEARCH criteria.
        list_lines: Lines returned for LIST.
        search_results: SEARCH result by searched address.
        selected: Currently selected mailbox.
        failures: Number of upcoming uid calls that raise an abort.
        capabilities: Capability names advertised by the server.
        capabilities_after_login: Capability names advertised once logged in,
            or None to keep the connect-time ones.
        logged_in: Whether login was called.
        permanent_flags: Raw PERMANENTFLAGS response value.
        uidvalidity: UIDVALIDITY currently reported by the server.
        stores: Recorded STORE calls as (uid, mode, flags).
        moves: Recorded MOVE calls as (uid, folder).
        appends: Recorded APPEND calls as (mailbox, flags, raw message).
        list_error: Exception raised by LIST when set.
    """

    def __init__(self) -> None:
        """Create an empty fake server.

        Returns:
            None.
        """
        self.messages: dict[int, bytes] = {}
        self.flags: dict[int, str] = {}
        self.selects: list[tuple[str, bool]] = []
        self.fetch_specs: list[str] = []
        self.searches: list[tuple[str, ...]] = []
        self.list_lines: list[bytes] = []
        self.search_results: dict[str, bytes] = {}
        self.selected: str = ""
        self.failures: int = 0
        self.capabilities: tuple[str, ...] = ("IMAP4REV1", "MOVE")
        self.capabilities_after_login: tuple[str, ...] | None = None
        self.logged_in: bool = False
        self.permanent_flags: bytes = b"(\\Seen \\Flagged \\*)"
        self.uidvalidity: bytes = b"777"
        self.stores: list[tuple[str, str, str]] = []
        self.moves: list[tuple[str, str]] = []
        self.appends: list[tuple[str, str, bytes]] = []
        self.list_error: Exception | None = None

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        """Record a select call.

        Args:
            mailbox: Mailbox name.
            readonly: Whether the select is read-only.

        Returns:
            The OK response.
        """
        self.selected = mailbox.strip('"')
        self.selects.append((self.selected, readonly))
        return ("OK", [b"1"])

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        """Record a login without refreshing the connect-time capabilities.

        Args:
            user: User name.
            password: Password.

        Returns:
            The OK response.
        """
        self.logged_in = True
        return ("OK", [b"logged in"])

    def capability(self) -> tuple[str, list[bytes]]:
        """Answer a CAPABILITY command with the current server capabilities.

        Returns:
            The OK response with one space-separated line.
        """
        names: tuple[str, ...] = self.capabilities
        if self.logged_in and self.capabilities_after_login is not None:
            names = self.capabilities_after_login
        return ("OK", [" ".join(names).lower().encode()])

    def noop(self) -> tuple[str, list[bytes]]:
        """Answer a NOOP.

        Returns:
            The OK response.
        """
        return ("OK", [b"done"])

    def response(self, code: str) -> tuple[str, list[bytes]]:
        """Return the UIDVALIDITY or PERMANENTFLAGS response.

        Args:
            code: Response code name.

        Returns:
            The code and its values.
        """
        if code == "PERMANENTFLAGS":
            return (code, [self.permanent_flags])
        return (code, [self.uidvalidity])

    def append(
        self, mailbox: str, flags: str, date_time: str, message: bytes
    ) -> tuple[str, list[bytes]]:
        """Record an APPEND call.

        Args:
            mailbox: Destination mailbox, quoted.
            flags: Flag list.
            date_time: Internal date string.
            message: Raw message bytes.

        Returns:
            The OK response.
        """
        self.appends.append((mailbox.strip('"'), flags, message))
        return ("OK", [b"done"])

    def list(self, directory: str, pattern: str) -> tuple[str, list[bytes]]:
        """Return the configured LIST lines.

        Args:
            directory: Reference name.
            pattern: Mailbox pattern.

        Returns:
            The OK response with the lines.

        Raises:
            Exception: The configured list_error, when set.
        """
        if self.list_error is not None:
            raise self.list_error
        return ("OK", self.list_lines)

    def uid(self, command: str, *arguments: str | None) -> tuple[str, list]:
        """Answer SEARCH, FETCH, STORE and MOVE commands.

        Args:
            command: The UID subcommand.
            arguments: Command arguments.

        Returns:
            The OK response with SEARCH tokens or FETCH tuples.

        Raises:
            imaplib.IMAP4.abort: While failures remain.
        """
        if self.failures:
            self.failures -= 1
            raise imaplib.IMAP4.abort("connection dropped")
        if command == "STORE":
            self.stores.append((str(arguments[0]), str(arguments[1]), str(arguments[2])))
            return ("OK", [b"done"])
        if command == "MOVE":
            self.moves.append((str(arguments[0]), str(arguments[1]).strip('"')))
            return ("OK", [b"done"])
        if command == "SEARCH":
            criteria: tuple[str, ...] = tuple(str(item) for item in arguments if item is not None)
            self.searches.append(criteria)
            if self.selected == "INBOX":
                tokens: bytes = " ".join(str(uid) for uid in sorted(self.messages)).encode()
                return ("OK", [tokens])
            return ("OK", [self.search_results.get(criteria[-1].strip('"'), b"")])
        uid: int = int(str(arguments[0]))
        self.fetch_specs.append(str(arguments[1]))
        raw: bytes = self.messages[uid]
        header: str = f"1 (UID {uid} FLAGS ({self.flags.get(uid, '')}) BODY[] {{{len(raw)}}}"
        return ("OK", [(header.encode(), raw), b")"])


class LogoutImap:
    """Connection stand-in that counts logouts and can fail them.

    Attributes:
        logouts: Number of logout calls received.
        error: Exception raised by logout when set.
    """

    def __init__(self, error: Exception | None = None) -> None:
        """Configure the logout failure.

        Args:
            error: Exception raised by `logout`, or None.
        """
        self.logouts: int = 0
        self.error: Exception | None = error

    def logout(self) -> tuple[str, list[bytes]]:
        """Count the logout and raise the configured error.

        Returns:
            A fixed BYE response.

        Raises:
            Exception: The configured error.
        """
        self.logouts += 1
        if self.error is not None:
            raise self.error
        return "BYE", [b"bye"]


class FakeSmtp:
    """Minimal smtplib stand-in that records sent messages.

    Attributes:
        sent: Messages passed to send_message.
        error: Exception raised by send_message, if any.
    """

    def __init__(self) -> None:
        """Create a fake that accepts every message.

        Returns:
            None.
        """
        self.sent: list[EmailMessage] = []
        self.error: Exception | None = None

    def __enter__(self) -> Self:
        """Enter the connection context.

        Returns:
            This fake.
        """
        return self

    def __exit__(self, *exception_details: object) -> None:
        """Leave the connection context.

        Args:
            exception_details: Exception type, value and traceback.

        Returns:
            None.
        """

    def send_message(self, message: EmailMessage) -> None:
        """Record a message or raise the configured error.

        Args:
            message: Message to send.

        Returns:
            None.

        Raises:
            Exception: The configured error, when set.
        """
        if self.error is not None:
            raise self.error
        self.sent.append(message)


def make_account(**overrides: str | None) -> Account:
    """Build an IMAP account.

    Args:
        overrides: Folder overrides for the IMAP settings.

    Returns:
        The account with id ``home``.
    """
    settings: ImapSettings = ImapSettings(
        imap_host="imap.home.com", smtp_host="smtp.home.com", username="me", **overrides
    )
    return Account(id="home", provider="imap", address="Me@Home.com", imap=settings)


def make_provider(
    tmp_path: Path,
    fake: FakeImap,
    account: Account | None = None,
    smtp: FakeSmtp | None = None,
) -> tuple[ImapProvider, Store, list[int]]:
    """Build a provider over a fake server.

    Args:
        tmp_path: Temporary directory for the store.
        fake: The fake IMAP server.
        account: Account to serve, defaults to ``make_account()``.
        smtp: Fake SMTP server, defaults to one that fails the test when used.

    Returns:
        The provider, its store and a list counting connection openings.
    """
    store: Store = Store(tmp_path / "pigeon.db")
    openings: list[int] = []

    def connect() -> imaplib.IMAP4:
        """Return the fake connection and count the opening.

        Returns:
            The shared fake, typed as a connection.
        """
        openings.append(1)
        return fake

    def refuse_smtp() -> smtplib.SMTP:
        """Fail because SMTP is not used by the read side.

        Returns:
            Never returns.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError("smtp must not be used")

    def connect_smtp() -> smtplib.SMTP:
        """Return the fake SMTP connection or refuse when none was given.

        Returns:
            The fake, typed as a connection.
        """
        if smtp is None:
            return refuse_smtp()
        return smtp

    provider: ImapProvider = ImapProvider(
        account=account or make_account(),
        connect=connect,
        smtp_connect=connect_smtp,
        store=store,
        http=httpx.Client(),
        body_limit=1000,
        now=lambda: NOW,
    )
    return provider, store, openings


def test_fetch_recent_builds_scoped_ids(tmp_path: Path) -> None:
    """Ids combine the account id with uidvalidity and uid.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.messages[42] = build_message()
    fake.flags[42] = "\\Seen"
    provider, _, _ = make_provider(tmp_path, fake)
    mails: list[MailItem] = provider.fetch_recent(48, 10)
    assert len(mails) == 1
    mail: MailItem = mails[0]
    assert mail.id == "home:777.42"
    assert mail.native_id == "777.42"
    assert mail.account_id == "home"
    assert mail.from_addr == "bob@example.com"
    assert mail.labels == ["INBOX", "\\Seen"]
    assert mail.signals.user_in_to is True
    assert mail.signals.thread_started_by_user is False
    assert mail.body.strip() == "plain body"
    assert mail.thread_id == "<own@example.com>"


def test_fetch_recent_drops_mail_before_exact_cutoff(tmp_path: Path) -> None:
    """Mail older than the exact cutoff is dropped even on the same day.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.messages[1] = build_message(date_header="Thu, 10 Dec 2026 05:00:00 +0000")
    fake.messages[2] = build_message(date_header="Thu, 10 Dec 2026 09:00:00 +0000")
    provider, _, _ = make_provider(tmp_path, fake)
    mails: list[MailItem] = provider.fetch_recent(6, 10)
    assert [mail.native_id for mail in mails] == ["777.2"]


def test_fetch_recent_keeps_newest_uids_up_to_max(tmp_path: Path) -> None:
    """Only the highest UIDs are fetched when more match than allowed.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    for uid in (1, 2, 3, 4):
        fake.messages[uid] = build_message(subject=f"mail {uid}")
    provider, _, _ = make_provider(tmp_path, fake)
    mails: list[MailItem] = provider.fetch_recent(48, 2)
    assert sorted(mail.native_id for mail in mails) == ["777.3", "777.4"]
    assert len(fake.fetch_specs) == 2


def test_fetch_recent_never_marks_read(tmp_path: Path) -> None:
    """Every select is read-only and every FETCH peeks.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.messages[1] = build_message()
    provider, _, _ = make_provider(tmp_path, fake)
    provider.fetch_recent(48, 10)
    assert fake.selects == [("INBOX", True)]
    assert fake.fetch_specs == ["(FLAGS BODY.PEEK[])"]
    assert fake.searches[0][:2] == ("SINCE", "08-Dec-2026")


def test_fetch_recent_html_only_body_and_one_click_unsubscribe(tmp_path: Path) -> None:
    """An HTML-only mail becomes text and exposes its one-click unsubscribe.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.messages[1] = build_message(
        body="<html><body><p>Big <b>sale</b></p></body></html>",
        content_type="text/html",
        extra_headers=(
            "List-Unsubscribe: <https://u.example.com/x>\n"
            "List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
        ),
    )
    provider, _, _ = make_provider(tmp_path, fake)
    mail: MailItem = provider.fetch_recent(48, 10)[0]
    assert mail.body == "Big sale"
    assert mail.snippet == "Big sale"
    assert mail.signals.one_click is True
    assert mail.signals.has_list_unsubscribe is True
    assert mail.list_unsubscribe is not None
    assert mail.list_unsubscribe.https_url == "https://u.example.com/x"


def test_thread_id_from_references(tmp_path: Path) -> None:
    """The first References id wins over In-Reply-To and the own id.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.messages[1] = build_message(
        extra_headers="References: <root@x.com> <mid@x.com>\nIn-Reply-To: <mid@x.com>\n"
    )
    fake.messages[2] = build_message(extra_headers="In-Reply-To: <mid@x.com>\n")
    provider, _, _ = make_provider(tmp_path, fake)
    mails: dict[str, MailItem] = {mail.native_id: mail for mail in provider.fetch_recent(48, 10)}
    assert mails["777.1"].thread_id == "<root@x.com>"
    assert mails["777.2"].thread_id == "<mid@x.com>"


def test_imap_date_is_locale_independent() -> None:
    """The month is always an English abbreviation.

    Returns:
        None.
    """
    assert imap_date(date(2026, 12, 1)) == "01-Dec-2026"


def test_resolve_folder_prefers_override_then_special_use(tmp_path: Path) -> None:
    """The settings override wins, otherwise SPECIAL-USE is read once and cached.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.list_lines = [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Sent) "/" "Sent Items"',
        b'(\\HasNoChildren \\Trash) "/" Trash',
    ]
    provider, _, openings = make_provider(tmp_path, fake, make_account(drafts_folder="My Drafts"))
    assert provider.resolve_folder("drafts") == "My Drafts"
    assert provider.resolve_folder("sent") == "Sent Items"
    assert provider.resolve_folder("trash") == "Trash"
    assert provider.resolve_folder("archive") is None
    fake.list_lines = []
    assert provider.resolve_folder("sent") == "Sent Items"
    assert len(openings) == 1


def test_has_sent_to_searches_sent_folder_and_caches_positive(tmp_path: Path) -> None:
    """A positive answer is cached and not searched twice, a negative one is not cached.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.list_lines = [b'(\\Sent) "/" "Sent"']
    fake.search_results["bob@example.com"] = b"5"
    provider, store, _ = make_provider(tmp_path, fake)
    assert provider.has_sent_to("Bob@Example.com") is True
    assert store.get_sent_cache("bob@example.com") is True
    assert fake.selects == [("Sent", True)]
    assert fake.searches == [("TO", '"bob@example.com"')]
    assert provider.has_sent_to("bob@example.com") is True
    assert len(fake.searches) == 1
    assert provider.has_sent_to("carol@example.com") is False
    assert store.get_sent_cache("carol@example.com") is None


def test_has_sent_to_without_sent_folder_is_true(tmp_path: Path) -> None:
    """A missing sent folder fails safe.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    provider, _, _ = make_provider(tmp_path, fake)
    assert provider.has_sent_to("bob@example.com") is True
    assert fake.searches == []


def test_has_sent_to_unsafe_address_is_true(tmp_path: Path) -> None:
    """An address that cannot be put safely in a query fails safe without a connection.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    provider, _, openings = make_provider(tmp_path, fake)
    assert provider.has_sent_to('bob"@example.com') is True
    assert openings == []


def test_reconnects_once_after_abort(tmp_path: Path) -> None:
    """One abort triggers a reconnect and a retry, a second abort propagates.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = FakeImap()
    fake.messages[1] = build_message()
    provider, _, openings = make_provider(tmp_path, fake)
    fake.failures = 1
    assert len(provider.fetch_recent(48, 10)) == 1
    assert len(openings) == 2
    fake.failures = 2
    with pytest.raises(imaplib.IMAP4.abort):
        provider.fetch_recent(48, 10)


def build_inbox_mail(
    provider: ImapProvider, unsubscribe: UnsubscribeInfo | None = None
) -> MailItem:
    """Fetch the single inbox mail of a fake server, optionally with unsubscribe info.

    Args:
        provider: Provider over a fake holding one message with UID 42.
        unsubscribe: Unsubscribe targets to attach to the mail.

    Returns:
        The fetched mail.
    """
    mail: MailItem = provider.fetch_recent(48, 10)[0]
    return mail.model_copy(update={"list_unsubscribe": unsubscribe})


def single_mail_fake() -> FakeImap:
    """Build a fake server holding one message with UID 42.

    Returns:
        The fake, with Sent, Trash, Drafts and Archive special-use folders.
    """
    fake: FakeImap = FakeImap()
    fake.messages[42] = build_message()
    fake.list_lines = [
        b'(\\Trash) "/" "Trash"',
        b'(\\Drafts) "/" "Drafts"',
        b'(\\Archive) "/" "Archive"',
    ]
    return fake


def test_flag_important_sets_flagged(tmp_path: Path) -> None:
    """The mail gets the Flagged flag and the action is logged ok.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.flag_important(mail) is True
    assert fake.stores == [("42", "+FLAGS", "(\\Flagged)")]
    assert ("INBOX", False) in fake.selects
    assert store.list_actions()[0].action == "flag_important"
    assert store.list_actions()[0].status == "ok"


def test_label_category_uses_keyword_when_permitted(tmp_path: Path) -> None:
    """A server accepting custom keywords receives the Pigeon keyword.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, _, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.label_category(mail, Category.newsletter) is True
    assert fake.stores == [("42", "+FLAGS", "($Pigeon_Newsletter)")]


def test_label_category_skipped_without_custom_keywords(tmp_path: Path) -> None:
    """A server without custom keywords gets nothing and the skip is logged.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    fake.permanent_flags = b"(\\Seen \\Flagged)"
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.label_category(mail, Category.work) is False
    assert fake.stores == []
    action: ActionRecord = store.list_actions()[0]
    assert action.status == "skipped"
    assert "custom keywords" in action.detail


def test_trash_moves_to_trash_folder(tmp_path: Path) -> None:
    """Trash uses MOVE towards the discovered trash folder.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.trash(mail) is True
    assert fake.moves == [("42", "Trash")]
    assert store.list_actions()[0].status == "ok"


def test_trash_succeeds_when_move_is_advertised_only_after_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Capabilities are refreshed after login so a post-login MOVE is seen.

    Args:
        tmp_path: Temporary directory.
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    fake.capabilities = ("IMAP4REV1",)
    fake.capabilities_after_login = ("IMAP4REV1", "MOVE")
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda host, port, timeout=None: fake)
    open_imap(make_account(), "secret")
    assert fake.capabilities == ("IMAP4REV1", "MOVE")
    provider, _, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.trash(mail) is True
    assert fake.moves == [("42", "Trash")]


def test_open_connections_pass_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both IMAP and SMTP connections are opened with the connect timeout.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        None.
    """
    seen: dict[str, float | None] = {}
    fake_imap: FakeImap = FakeImap()

    def fake_imap_constructor(host: str, port: int, timeout: float | None = None) -> FakeImap:
        """Record the IMAP timeout and return the fake.

        Args:
            host: Server host.
            port: Server port.
            timeout: Socket timeout in seconds.

        Returns:
            The fake IMAP connection.
        """
        seen["imap"] = timeout
        return fake_imap

    class RecordingSmtp:
        """SMTP stand-in that records its timeout."""

        def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
            """Record the SMTP timeout.

            Args:
                host: Server host.
                port: Server port.
                timeout: Socket timeout in seconds.

            Returns:
                None.
            """
            seen["smtp"] = timeout

        def starttls(self) -> None:
            """Accept STARTTLS.

            Returns:
                None.
            """

        def login(self, user: str, password: str) -> None:
            """Accept the login.

            Args:
                user: User name.
                password: Password.

            Returns:
                None.
            """

    monkeypatch.setattr(imaplib, "IMAP4_SSL", fake_imap_constructor)
    monkeypatch.setattr(smtplib, "SMTP", RecordingSmtp)
    open_imap(make_account(), "secret")
    open_smtp(make_account(), "secret")
    assert seen == {"imap": CONNECT_TIMEOUT_SECONDS, "smtp": CONNECT_TIMEOUT_SECONDS}


def test_trash_of_uid_missing_from_inbox_fails_without_moving(tmp_path: Path) -> None:
    """A vanished UID is logged failed and never sent to MOVE.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    del fake.messages[42]
    assert provider.trash(mail) is False
    assert fake.moves == []
    action: ActionRecord = store.list_actions()[0]
    assert action.status == "failed"
    assert "no longer in INBOX" in action.detail


def test_flag_of_uid_missing_from_inbox_fails_without_storing(tmp_path: Path) -> None:
    """A vanished UID is not flagged and the failure is logged.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    del fake.messages[42]
    assert provider.flag_important(mail) is False
    assert fake.stores == []
    assert "no longer in INBOX" in store.list_actions()[0].detail


def test_mutation_refused_after_uidvalidity_change(tmp_path: Path) -> None:
    """No message is touched when the server renumbered the mailbox.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    fake.uidvalidity = b"778"
    assert provider.trash(mail) is False
    assert provider.flag_important(mail) is False
    assert provider.label_category(mail, Category.work) is False
    assert fake.moves == []
    assert fake.stores == []
    actions: list[ActionRecord] = store.list_actions()
    assert len(actions) == 3
    assert all(action.status == "failed" and "UIDVALIDITY" in action.detail for action in actions)


def test_trash_without_move_capability_fails(tmp_path: Path) -> None:
    """Without the MOVE capability nothing is moved and the failure is logged.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    fake.capabilities = ("IMAP4REV1",)
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.trash(mail) is False
    assert fake.moves == []
    assert store.list_actions()[0].status == "failed"


def test_trash_without_trash_folder_fails(tmp_path: Path) -> None:
    """A missing trash folder is a logged failure.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    fake.list_lines = []
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.trash(mail) is False
    assert "trash folder" in store.list_actions()[0].detail


def test_network_error_during_mutation_is_logged_not_raised(tmp_path: Path) -> None:
    """Two aborts in a row become a failed action and a False result.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    fake.failures = 2
    assert provider.flag_important(mail) is False
    assert store.list_actions()[0].status == "failed"


def test_prepare_connects_and_raises_on_failure(tmp_path: Path) -> None:
    """Prepare opens the connection and propagates a rejected login.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, _, openings = make_provider(tmp_path, fake)
    provider.prepare()
    assert len(openings) == 1

    def reject_login() -> imaplib.IMAP4:
        """Fail like a rejected login.

        Returns:
            Never returns.

        Raises:
            imaplib.IMAP4.error: Always.
        """
        raise imaplib.IMAP4.error("login rejected")

    provider._connect = reject_login
    provider._connection = None
    with pytest.raises(imaplib.IMAP4.error):
        provider.prepare()


def test_create_draft_appends_with_draft_flag_from_account(tmp_path: Path) -> None:
    """The draft lands in the drafts folder, from the account, and is never sent.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    message_id: str | None = provider.create_draft(mail, "Thanks!")
    assert message_id is not None
    mailbox, flags, raw = fake.appends[0]
    assert mailbox == "Drafts"
    assert flags == "(\\Draft \\Seen)"
    draft: Message = message_from_bytes(raw)
    assert draft["From"] == "me@home.com"
    assert draft["In-Reply-To"] == "<own@example.com>"
    assert draft["Message-ID"] == message_id
    assert store.list_actions()[0].action == "create_draft"


def test_create_draft_without_drafts_folder_fails(tmp_path: Path) -> None:
    """A missing drafts folder logs a failure and returns None.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    fake.list_lines = []
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    assert provider.create_draft(mail, "Thanks!") is None
    assert fake.appends == []
    assert store.list_actions()[0].status == "failed"


def test_unsubscribe_mailto_sends_via_smtp_from_account(tmp_path: Path) -> None:
    """A mailto unsubscribe is sent over SMTP from the account address.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    smtp: FakeSmtp = FakeSmtp()
    provider, _, _ = make_provider(tmp_path, fake, smtp=smtp)
    mail: MailItem = build_inbox_mail(provider, UnsubscribeInfo(mailto="unsub@example.com"))
    assert provider.unsubscribe(mail) is True
    assert len(smtp.sent) == 1
    assert smtp.sent[0]["From"] == "me@home.com"
    assert smtp.sent[0]["To"] == "unsub@example.com"


def test_unsubscribe_marks_sender_for_this_account_and_archives(tmp_path: Path) -> None:
    """Success records the sender for the account and moves the mail to the archive.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake, smtp=FakeSmtp())
    mail: MailItem = build_inbox_mail(provider, UnsubscribeInfo(mailto="unsub@example.com"))
    assert provider.unsubscribe(mail) is True
    assert fake.moves == [("42", "Archive")]
    assert store.was_unsubscribed("home", "bob@example.com") is True
    assert {action.action for action in store.list_actions()} == {"unsubscribe", "archive"}


def test_unsubscribe_without_archive_folder_logs_skipped_archive(tmp_path: Path) -> None:
    """A missing archive folder skips the archive but keeps the unsubscribe.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    fake.list_lines = []
    provider, store, _ = make_provider(tmp_path, fake, smtp=FakeSmtp())
    mail: MailItem = build_inbox_mail(provider, UnsubscribeInfo(mailto="unsub@example.com"))
    assert provider.unsubscribe(mail) is True
    archive: list[Any] = [action for action in store.list_actions() if action.action == "archive"]
    assert archive[0].status == "skipped"


def test_smtp_failure_logs_failed_and_returns_false(tmp_path: Path) -> None:
    """An SMTP error is logged and nothing is recorded or archived.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    smtp: FakeSmtp = FakeSmtp()
    smtp.error = smtplib.SMTPException("relay denied")
    provider, store, _ = make_provider(tmp_path, fake, smtp=smtp)
    mail: MailItem = build_inbox_mail(provider, UnsubscribeInfo(mailto="unsub@example.com"))
    assert provider.unsubscribe(mail) is False
    assert fake.moves == []
    assert store.was_unsubscribed("home", "bob@example.com") is False
    assert store.list_actions()[0].status == "failed"


def test_trash_folder_resolution_error_is_logged_not_raised(tmp_path: Path) -> None:
    """A LIST failure during trash, with prepare never called, is a logged failure.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    fake.list_error = imaplib.IMAP4.error("list refused")
    assert provider.trash(mail) is False
    assert fake.moves == []
    assert [(action.action, action.status) for action in store.list_actions()] == [
        ("trash", "failed")
    ]


def test_create_draft_folder_resolution_error_is_logged_not_raised(tmp_path: Path) -> None:
    """A LIST network failure during create_draft logs a failure and returns None.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake)
    mail: MailItem = build_inbox_mail(provider)
    fake.list_error = OSError("connection reset")
    assert provider.create_draft(mail, "Thanks!") is None
    assert fake.appends == []
    assert [(action.action, action.status) for action in store.list_actions()] == [
        ("create_draft", "failed")
    ]


def test_unsubscribe_archive_folder_resolution_error_keeps_unsubscribe(tmp_path: Path) -> None:
    """A LIST failure in the archive step logs it failed and still returns True.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake: FakeImap = single_mail_fake()
    provider, store, _ = make_provider(tmp_path, fake, smtp=FakeSmtp())
    mail: MailItem = build_inbox_mail(provider, UnsubscribeInfo(mailto="unsub@example.com"))
    fake.list_error = imaplib.IMAP4.abort("connection dropped")
    assert provider.unsubscribe(mail) is True
    assert store.was_unsubscribed("home", "bob@example.com") is True
    statuses: dict[str, str] = {action.action: action.status for action in store.list_actions()}
    assert statuses == {"unsubscribe": "ok", "archive": "failed"}


def build_closable_provider(tmp_path: Path, connection: LogoutImap) -> ImapProvider:
    """Build a provider whose connection factory returns a logout-counting stand-in.

    Args:
        tmp_path: Temporary directory for the store.
        connection: The connection the provider receives.

    Returns:
        The provider.
    """

    def connect() -> imaplib.IMAP4:
        """Return the stand-in typed as a connection.

        Returns:
            The stand-in.
        """
        return connection  # type: ignore[return-value]

    def refuse_smtp() -> smtplib.SMTP:
        """Fail because SMTP is not used.

        Returns:
            Never returns.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError("smtp must not be used")

    return ImapProvider(
        account=make_account(),
        connect=connect,
        smtp_connect=refuse_smtp,
        store=Store(tmp_path / "pigeon.db"),
        http=httpx.Client(),
        body_limit=1000,
        now=lambda: NOW,
    )


def test_close_logs_out_once_and_is_idempotent(tmp_path: Path) -> None:
    """Closing logs out the live connection once; a second close does nothing.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    connection: LogoutImap = LogoutImap()
    provider: ImapProvider = build_closable_provider(tmp_path, connection)
    provider._run(lambda live: None)
    provider.close()
    provider.close()
    assert connection.logouts == 1


def test_close_without_connection_is_safe(tmp_path: Path) -> None:
    """Closing a provider that never connected does nothing and does not raise.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    connection: LogoutImap = LogoutImap()
    build_closable_provider(tmp_path, connection).close()
    assert connection.logouts == 0


@pytest.mark.parametrize("error", [imaplib.IMAP4.abort("gone"), OSError("reset")])
def test_close_swallows_logout_failure(tmp_path: Path, error: Exception) -> None:
    """A failing logout is swallowed and the connection is dropped.

    Args:
        tmp_path: Temporary directory.
        error: Exception raised by the logout.

    Returns:
        None.
    """
    connection: LogoutImap = LogoutImap(error)
    provider: ImapProvider = build_closable_provider(tmp_path, connection)
    provider._run(lambda live: None)
    provider.close()
    provider.close()
    assert connection.logouts == 1
