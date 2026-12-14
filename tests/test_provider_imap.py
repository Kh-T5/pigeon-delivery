"""Tests for the IMAP provider read side, driven by a hand-written FakeImap."""

import imaplib
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from pigeon.accounts.model import Account, ImapSettings
from pigeon.providers.imap import ImapProvider, imap_date
from pigeon.store import Store

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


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
    text = (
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

    def response(self, code: str) -> tuple[str, list[bytes]]:
        """Return the UIDVALIDITY response.

        Args:
            code: Response code name.

        Returns:
            The code and its values.
        """
        return (code, [b"777"])

    def list(self, directory: str, pattern: str) -> tuple[str, list[bytes]]:
        """Return the configured LIST lines.

        Args:
            directory: Reference name.
            pattern: Mailbox pattern.

        Returns:
            The OK response with the lines.
        """
        return ("OK", self.list_lines)

    def uid(self, command: str, *arguments: str | None) -> tuple[str, list]:
        """Answer SEARCH and FETCH commands.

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
        if command == "SEARCH":
            criteria = tuple(str(item) for item in arguments if item is not None)
            self.searches.append(criteria)
            if self.selected == "INBOX":
                tokens = " ".join(str(uid) for uid in sorted(self.messages)).encode()
                return ("OK", [tokens])
            return ("OK", [self.search_results.get(criteria[-1].strip('"'), b"")])
        uid = int(str(arguments[0]))
        self.fetch_specs.append(str(arguments[1]))
        raw = self.messages[uid]
        header = f"1 (UID {uid} FLAGS ({self.flags.get(uid, '')}) BODY[] {{{len(raw)}}}"
        return ("OK", [(header.encode(), raw), b")"])


def make_account(**overrides: str | None) -> Account:
    """Build an IMAP account.

    Args:
        overrides: Folder overrides for the IMAP settings.

    Returns:
        The account with id ``home``.
    """
    settings = ImapSettings(
        imap_host="imap.home.com", smtp_host="smtp.home.com", username="me", **overrides
    )
    return Account(id="home", provider="imap", address="Me@Home.com", imap=settings)


def make_provider(
    tmp_path: Path, fake: FakeImap, account: Account | None = None
) -> tuple[ImapProvider, Store, list[int]]:
    """Build a provider over a fake server.

    Args:
        tmp_path: Temporary directory for the store.
        fake: The fake IMAP server.
        account: Account to serve, defaults to ``make_account()``.

    Returns:
        The provider, its store and a list counting connection openings.
    """
    store = Store(tmp_path / "pigeon.db")
    openings: list[int] = []

    def connect() -> imaplib.IMAP4:
        """Return the fake connection and count the opening.

        Returns:
            The shared fake, typed as a connection.
        """
        openings.append(1)
        return fake

    def refuse_smtp() -> None:
        """Fail because SMTP is not used by the read side.

        Returns:
            None.

        Raises:
            AssertionError: Always.
        """
        raise AssertionError("smtp must not be used")

    provider = ImapProvider(
        account=account or make_account(),
        connect=connect,
        smtp_connect=refuse_smtp,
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
    fake = FakeImap()
    fake.messages[42] = build_message()
    fake.flags[42] = "\\Seen"
    provider, _, _ = make_provider(tmp_path, fake)
    mails = provider.fetch_recent(48, 10)
    assert len(mails) == 1
    mail = mails[0]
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
    fake = FakeImap()
    fake.messages[1] = build_message(date_header="Thu, 10 Dec 2026 05:00:00 +0000")
    fake.messages[2] = build_message(date_header="Thu, 10 Dec 2026 09:00:00 +0000")
    provider, _, _ = make_provider(tmp_path, fake)
    mails = provider.fetch_recent(6, 10)
    assert [mail.native_id for mail in mails] == ["777.2"]


def test_fetch_recent_keeps_newest_uids_up_to_max(tmp_path: Path) -> None:
    """Only the highest UIDs are fetched when more match than allowed.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake = FakeImap()
    for uid in (1, 2, 3, 4):
        fake.messages[uid] = build_message(subject=f"mail {uid}")
    provider, _, _ = make_provider(tmp_path, fake)
    mails = provider.fetch_recent(48, 2)
    assert sorted(mail.native_id for mail in mails) == ["777.3", "777.4"]
    assert len(fake.fetch_specs) == 2


def test_fetch_recent_never_marks_read(tmp_path: Path) -> None:
    """Every select is read-only and every FETCH peeks.

    Args:
        tmp_path: Temporary directory.

    Returns:
        None.
    """
    fake = FakeImap()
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
    fake = FakeImap()
    fake.messages[1] = build_message(
        body="<html><body><p>Big <b>sale</b></p></body></html>",
        content_type="text/html",
        extra_headers=(
            "List-Unsubscribe: <https://u.example.com/x>\n"
            "List-Unsubscribe-Post: List-Unsubscribe=One-Click\n"
        ),
    )
    provider, _, _ = make_provider(tmp_path, fake)
    mail = provider.fetch_recent(48, 10)[0]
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
    fake = FakeImap()
    fake.messages[1] = build_message(
        extra_headers="References: <root@x.com> <mid@x.com>\nIn-Reply-To: <mid@x.com>\n"
    )
    fake.messages[2] = build_message(extra_headers="In-Reply-To: <mid@x.com>\n")
    provider, _, _ = make_provider(tmp_path, fake)
    mails = {mail.native_id: mail for mail in provider.fetch_recent(48, 10)}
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
    fake = FakeImap()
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
    fake = FakeImap()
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
    fake = FakeImap()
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
    fake = FakeImap()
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
    fake = FakeImap()
    fake.messages[1] = build_message()
    provider, _, openings = make_provider(tmp_path, fake)
    fake.failures = 1
    assert len(provider.fetch_recent(48, 10)) == 1
    assert len(openings) == 2
    fake.failures = 2
    with pytest.raises(imaplib.IMAP4.abort):
        provider.fetch_recent(48, 10)
