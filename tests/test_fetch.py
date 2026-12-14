"""Tests for Gmail message parsing and the Gmail fetcher."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from pigeon.gmail.fetch import (
    GMAIL_REQUEST_RETRIES,
    GmailFetcher,
    parse_message,
)
from pigeon.store import Store
from pigeon.swarm.schema import MailItem

FIX = Path(__file__).parent / "fixtures" / "gmail_messages"


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


def test_parse_message_scopes_id_to_account() -> None:
    """The mail id is the account id plus the raw Gmail id.

    Returns:
        None.
    """
    raw_message: dict[str, Any] = load("plain")
    item: MailItem = parse_message(raw_message, "work", "me@x.com", 2000)
    assert item.id == f"work:{raw_message['id']}"
    assert item.native_id == raw_message["id"]
    assert item.account_id == "work"


def test_parse_message_plain() -> None:
    """Parse message plain."""
    mail: MailItem = parse_message(load("plain"), "work", "Me@X.com", 2000)
    assert mail.id == "work:m1" and mail.native_id == "m1" and mail.thread_id == "t_m1"
    assert mail.from_name == "Alice A" and mail.from_addr == "alice@example.com"
    assert mail.to == ["me@x.com", "o@y.com"] and mail.cc == ["c@z.com"]
    assert mail.body == "Hi there, plain body."
    assert mail.date.tzinfo is not None
    assert mail.message_id_header == "<m1@example.com>"
    assert mail.labels == ["INBOX", "UNREAD"]
    assert mail.signals.user_in_to is True
    assert mail.signals.thread_started_by_user is False
    assert mail.signals.has_list_unsubscribe is False and mail.signals.one_click is False


def test_parse_message_multipart_prefers_plain() -> None:
    """Parse message multipart prefers plain."""
    assert (
        parse_message(load("multipart_alternative"), "work", "me@x.com", 2000).body
        == "PLAINVERSION"
    )


def test_parse_message_html_only_and_truncation() -> None:
    """Parse message html only and truncation."""
    mail: MailItem = parse_message(load("html_only"), "work", "me@x.com", 2000)
    assert "<" not in mail.body and "x()" not in mail.body and "word" in mail.body
    assert len(mail.body) <= 2000


def test_parse_message_signals_unsub() -> None:
    """Parse message signals unsub."""
    mail: MailItem = parse_message(load("oneclick"), "work", "me@x.com", 2000)
    assert mail.signals.has_list_unsubscribe and mail.signals.one_click
    parsed_mail: MailItem = parse_message(load("get_only"), "work", "me@x.com", 2000)
    assert parsed_mail.signals.has_list_unsubscribe and not parsed_mail.signals.one_click
    bad: MailItem = parse_message(load("malformed"), "work", "me@x.com", 2000)
    assert not bad.signals.has_list_unsubscribe and bad.list_unsubscribe is None


def test_parse_message_date_fallback() -> None:
    """Parse message date fallback."""
    raw: dict[str, Any] = load("plain")
    raw["payload"]["headers"] = [
        header for header in raw["payload"]["headers"] if header["name"] != "Date"
    ]
    mail: MailItem = parse_message(raw, "work", "me@x.com", 2000)
    assert mail.date.tzinfo is not None and mail.date.year == 2026


def test_parse_message_latin1_does_not_raise() -> None:
    """Parse message latin1 does not raise."""
    mail: MailItem = parse_message(load("latin1"), "work", "me@x.com", 2000)
    assert mail.body == "café crème"


class _Call:
    def __init__(self, fake, result):
        self.fake, self.result = fake, result

    def execute(self, num_retries: int = 0):
        self.fake.calls += 1
        return self.result


class FakeGmail:
    def __init__(self, sent=None):
        self.calls = 0
        self.sent = sent or {"messages": []}

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, **kw):
        return _Call(self, self.sent)


def test_has_sent_to_uses_cache(tmp_path: Path) -> None:
    """Has sent to uses cache.

    Args:
        tmp_path: Pytest temporary directory.
    """
    service: FakeGmail = FakeGmail({"messages": [{"id": "s1"}]})
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    assert fetcher.has_sent_to("A@x.com") is True
    assert service.calls == 1
    assert fetcher.has_sent_to("a@x.com") is True
    assert service.calls == 1


def test_has_sent_to_does_not_cache_false(tmp_path: Path) -> None:
    """Has sent to does not cache false.

    Args:
        tmp_path: Pytest temporary directory.
    """
    service: FakeGmail = FakeGmail()
    store: Store = Store(tmp_path / "t.db")
    fetcher: GmailFetcher = GmailFetcher(service, store, "work", "me@x.com", 2000)
    assert fetcher.has_sent_to("a@x.com") is False
    assert fetcher.has_sent_to("a@x.com") is False
    assert service.calls == 1
    assert store.get_sent_cache("a@x.com") is None


def test_has_sent_to_caches_true(tmp_path: Path) -> None:
    """Has sent to caches true.

    Args:
        tmp_path: Pytest temporary directory.
    """
    service: FakeGmail = FakeGmail({"messages": [{"id": "s1"}]})
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    assert fetcher.has_sent_to("a@x.com") is True
    assert fetcher.has_sent_to("a@x.com") is True
    assert service.calls == 1


@pytest.mark.parametrize("address", ["a@b.com OR x", "", "x y@z.com"])
def test_has_sent_to_rejects_unsafe_addr(tmp_path: Path, address: str) -> None:
    """Has sent to rejects unsafe addr.

    Args:
        tmp_path: Pytest temporary directory.
        address: The sender address under test.
    """
    service: FakeGmail = FakeGmail()
    store: Store = Store(tmp_path / "t.db")
    fetcher: GmailFetcher = GmailFetcher(service, store, "work", "me@x.com", 2000)
    assert fetcher.has_sent_to(address) is True
    assert service.calls == 0
    assert store.get_sent_cache(address.lower()) is None


class FullFake:
    """Paged list + get + threads.get."""

    def __init__(self):
        self.pages = {
            None: {"messages": [{"id": "m1"}, {"id": "m4"}], "nextPageToken": "p2"},
            "p2": {"messages": [{"id": "m5"}]},
        }
        self.queries = []
        self._raw = {"m1": load("plain"), "m4": load("oneclick"), "m5": load("get_only")}

    def users(self):
        return self

    def messages(self):
        self._kind = "messages"
        return self

    def threads(self):
        self._kind = "threads"
        return self

    def list(self, **kw):
        self.queries.append(kw["q"])
        return _Call2(
            self.pages[kw.get("pageToken")] if "in:inbox" in kw["q"] else {"messages": []}
        )

    def get(self, **kw):
        if self._kind == "threads":
            frm = "me@x.com" if kw["id"] == "t_m4" else "Bob <b@y.com>"
            return _Call2(
                {"messages": [{"payload": {"headers": [{"name": "From", "value": frm}]}}]}
            )
        return _Call2(self._raw[kw["id"]])


class _Call2:
    def __init__(self, r):
        self.r = r

    def execute(self, num_retries: int = 0):
        return self.r


def test_fetch_recent_pages_and_signals(tmp_path: Path) -> None:
    """Fetch recent pages and signals.

    Args:
        tmp_path: Pytest temporary directory.
    """
    service: FullFake = FullFake()
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    items: list[MailItem] = fetcher.fetch_recent(24, 3, now=1_765_000_000.5)
    assert [item.id for item in items] == ["work:m1", "work:m4", "work:m5"]
    assert service.queries[0] == f"in:inbox after:{1_765_000_000 - 24 * 3600}"
    assert [item.signals.thread_started_by_user for item in items] == [False, True, False]
    assert all(item.signals.user_has_sent_to_sender is False for item in items)
    assert len(fetcher.fetch_recent(24, 2)) == 2


def _http_error(status):
    import types

    from googleapiclient.errors import HttpError

    return HttpError(resp=types.SimpleNamespace(status=status, reason="Err"), content=b"")


class _Raise:
    def __init__(self, status):
        self.status = status

    def execute(self, num_retries: int = 0):
        raise _http_error(self.status)


class GoneFake(FullFake):
    def __init__(self, gone_message=None, gone_thread=None, status=404):
        super().__init__()
        self.gone_message, self.gone_thread, self.status = gone_message, gone_thread, status

    def get(self, **kw):
        if self._kind == "messages" and kw["id"] == self.gone_message:
            return _Raise(self.status)
        if self._kind == "threads" and kw["id"] == self.gone_thread:
            return _Raise(self.status)
        return super().get(**kw)


def test_fetch_skips_deleted_message(tmp_path: Path) -> None:
    """Fetch skips deleted message.

    Args:
        tmp_path: Pytest temporary directory.
    """
    store: Store = Store(tmp_path / "t.db")
    fetcher: GmailFetcher = GmailFetcher(
        GoneFake(gone_message="m4"), store, "work", "me@x.com", 2000
    )
    assert [item.id for item in fetcher.fetch_recent(24, 3)] == ["work:m1", "work:m5"]
    fetcher = GmailFetcher(GoneFake(gone_thread="t_m4"), store, "work", "me@x.com", 2000)
    assert [item.id for item in fetcher.fetch_recent(24, 3)] == ["work:m1", "work:m5"]


def test_fetch_other_http_errors_propagate(tmp_path: Path) -> None:
    """Fetch other http errors propagate.

    Args:
        tmp_path: Pytest temporary directory.
    """
    from googleapiclient.errors import HttpError

    service: GoneFake = GoneFake(gone_message="m4", status=500)
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    with pytest.raises(HttpError):
        fetcher.fetch_recent(24, 3)


def test_execute_passes_retry_budget(tmp_path: Path) -> None:
    """_execute asks googleapiclient to retry rate-limited requests with the shared budget.

    Args:
        tmp_path: Pytest temporary directory.
    """

    class RecordingRequest:
        """Request fake that records the num_retries it was executed with."""

        def __init__(self) -> None:
            """Start with no recorded retry budget."""
            self.num_retries_seen: list[int] = []

        def execute(self, num_retries: int = 0) -> dict[str, Any]:
            """Record the retry budget and return an empty response.

            Args:
                num_retries: Retry budget passed by the fetcher.

            Returns:
                An empty dict.
            """
            self.num_retries_seen.append(num_retries)
            return {}

    request: RecordingRequest = RecordingRequest()
    fetcher: GmailFetcher = GmailFetcher(
        FullFake(), Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    fetcher._execute(request)
    assert request.num_retries_seen == [GMAIL_REQUEST_RETRIES] == [6]


class CountingFake(FullFake):
    """FullFake that records every threads.get id and every Sent search query."""

    def __init__(self, pages: dict[str | None, dict[str, Any]], raws: dict[str, dict]) -> None:
        """Serve the given inbox pages and raw messages.

        Args:
            pages: Inbox list pages keyed by page token.
            raws: Raw Gmail message payloads keyed by message id.
        """
        super().__init__()
        self.pages = pages
        self._raw = raws
        self.thread_requests: list[str] = []

    def get(self, **kwargs: Any) -> _Call2:
        """Record threads.get ids and delegate to the parent fake.

        Args:
            **kwargs: Arguments of the Gmail get call.

        Returns:
            A request object whose execute returns the response.
        """
        if self._kind == "threads":
            self.thread_requests.append(kwargs["id"])
        return super().get(**kwargs)

    def sent_queries(self) -> list[str]:
        """Return the Sent search queries seen so far.

        Returns:
            Queries that start with `in:sent`.
        """
        return [query for query in self.queries if query.startswith("in:sent")]


def _raw_message(mail_id: str, thread_id: str) -> dict:
    """Build a plain Gmail payload with the given message and thread ids.

    Args:
        mail_id: Message id to set.
        thread_id: Thread id to set.

    Returns:
        A deep copy of the plain fixture with the ids replaced.
    """
    raw = copy.deepcopy(load("plain"))
    raw["id"] = mail_id
    raw["threadId"] = thread_id
    return raw


def test_first_message_in_thread_skips_threads_get(tmp_path: Path) -> None:
    """A message whose id equals its thread id is the thread starter, so no threads.get.

    Args:
        tmp_path: Pytest temporary directory.
    """
    raws: dict[str, dict[Any, Any]] = {"t1": _raw_message("t1", "t1")}
    service: CountingFake = CountingFake({None: {"messages": [{"id": "t1"}]}}, raws)
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    items: list[MailItem] = fetcher.fetch_recent(24, 5)
    assert service.thread_requests == []
    assert [item.signals.thread_started_by_user for item in items] == [False]


def test_first_message_from_user_is_thread_starter_without_api_call(tmp_path: Path) -> None:
    """A first message sent by the user is marked as started by the user, with no threads.get.

    Args:
        tmp_path: Pytest temporary directory.
    """
    raw: dict[Any, Any] = _raw_message("t2", "t2")
    raw["payload"]["headers"] = [
        {"name": "From", "value": "Me <ME@x.com>"} if header["name"] == "From" else header
        for header in raw["payload"]["headers"]
    ]
    service: CountingFake = CountingFake({None: {"messages": [{"id": "t2"}]}}, {"t2": raw})
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    items: list[MailItem] = fetcher.fetch_recent(24, 5)
    assert service.thread_requests == []
    assert [item.signals.thread_started_by_user for item in items] == [True]


def test_non_first_messages_share_one_threads_get(tmp_path: Path) -> None:
    """Two non-first messages in one thread trigger a single threads.get, memoized per thread.

    Args:
        tmp_path: Pytest temporary directory.
    """
    raws: dict[str, dict[Any, Any]] = {
        "a2": _raw_message("a2", "t_shared"),
        "a3": _raw_message("a3", "t_shared"),
    }
    service: CountingFake = CountingFake({None: {"messages": [{"id": "a2"}, {"id": "a3"}]}}, raws)
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    items: list[MailItem] = fetcher.fetch_recent(24, 5)
    assert service.thread_requests == ["t_shared"]
    assert [item.signals.thread_started_by_user for item in items] == [False, False]


def test_fetch_recent_issues_no_sent_search(tmp_path: Path) -> None:
    """Fetching leaves the sent signal False and issues no Sent search.

    Args:
        tmp_path: Pytest temporary directory.
    """
    raws: dict[str, dict[Any, Any]] = {
        "a2": _raw_message("a2", "t_a2"),
        "a3": _raw_message("a3", "t_a3"),
    }
    service: CountingFake = CountingFake({None: {"messages": [{"id": "a2"}, {"id": "a3"}]}}, raws)
    fetcher: GmailFetcher = GmailFetcher(
        service, Store(tmp_path / "t.db"), "work", "me@x.com", 2000
    )
    items: list[MailItem] = fetcher.fetch_recent(24, 5)
    assert service.sent_queries() == []
    assert [item.signals.user_has_sent_to_sender for item in items] == [False, False]
