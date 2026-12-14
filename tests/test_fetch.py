import copy
import json
from pathlib import Path
from typing import Any

import pytest

from pigeon.gmail.fetch import (
    GMAIL_REQUEST_RETRIES,
    GmailFetcher,
    html_to_text,
    normalize_addr,
    parse_list_unsubscribe,
    parse_message,
)
from pigeon.store import Store

FIX = Path(__file__).parent / "fixtures" / "gmail_messages"


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


def test_normalize_addr():
    assert normalize_addr('"Bob" <Bob@X.com>') == ("Bob", "bob@x.com")


def test_parse_list_unsubscribe_one_click():
    info = parse_list_unsubscribe("<https://u.com/x>", "List-Unsubscribe=One-Click")
    assert info.one_click is True and info.https_url == "https://u.com/x"


def test_parse_list_unsubscribe_get_only():
    info = parse_list_unsubscribe("<https://u.com/x>", None)
    assert info.one_click is False and info.https_url == "https://u.com/x"


def test_parse_list_unsubscribe_mailto():
    info = parse_list_unsubscribe("<mailto:u@x.com>", "List-Unsubscribe=One-Click")
    assert info.mailto == "mailto:u@x.com" and info.https_url is None and not info.one_click


def test_parse_list_unsubscribe_malformed():
    assert parse_list_unsubscribe("garbage, <>", None) is None
    assert parse_list_unsubscribe(None, None) is None


def test_html_to_text_drops_script_style():
    t = html_to_text("<style>a{}</style><script>x()</script><p>Hi <b>there</b></p>")
    assert "x()" not in t and "a{}" not in t and "Hi" in t and "<" not in t


def test_parse_message_scopes_id_to_account() -> None:
    """The mail id is the account id plus the raw Gmail id.

    Returns:
        None.
    """
    raw_message = load("plain")
    item = parse_message(raw_message, "work", "me@x.com", 2000)
    assert item.id == f"work:{raw_message['id']}"
    assert item.native_id == raw_message["id"]
    assert item.account_id == "work"


def test_parse_message_plain():
    m = parse_message(load("plain"), "work", "Me@X.com", 2000)
    assert m.id == "work:m1" and m.native_id == "m1" and m.thread_id == "t_m1"
    assert m.from_name == "Alice A" and m.from_addr == "alice@example.com"
    assert m.to == ["me@x.com", "o@y.com"] and m.cc == ["c@z.com"]
    assert m.body == "Hi there, plain body."
    assert m.date.tzinfo is not None
    assert m.message_id_header == "<m1@example.com>"
    assert m.labels == ["INBOX", "UNREAD"]
    assert m.signals.user_in_to is True
    assert m.signals.thread_started_by_user is False
    assert m.signals.has_list_unsubscribe is False and m.signals.one_click is False


def test_parse_message_multipart_prefers_plain():
    assert parse_message(load("multipart_alternative"), "work", "me@x.com", 2000).body == "PLAINVERSION"


def test_parse_message_html_only_and_truncation():
    m = parse_message(load("html_only"), "work", "me@x.com", 2000)
    assert "<" not in m.body and "x()" not in m.body and "word" in m.body
    assert len(m.body) <= 2000


def test_parse_message_signals_unsub():
    m = parse_message(load("oneclick"), "work", "me@x.com", 2000)
    assert m.signals.has_list_unsubscribe and m.signals.one_click
    g = parse_message(load("get_only"), "work", "me@x.com", 2000)
    assert g.signals.has_list_unsubscribe and not g.signals.one_click
    bad = parse_message(load("malformed"), "work", "me@x.com", 2000)
    assert not bad.signals.has_list_unsubscribe and bad.list_unsubscribe is None


def test_parse_message_date_fallback():
    raw = load("plain")
    raw["payload"]["headers"] = [h for h in raw["payload"]["headers"] if h["name"] != "Date"]
    m = parse_message(raw, "work", "me@x.com", 2000)
    assert m.date.tzinfo is not None and m.date.year == 2026


def test_parse_message_latin1_does_not_raise():
    m = parse_message(load("latin1"), "work", "me@x.com", 2000)
    assert m.body == "café crème"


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


def test_has_sent_to_uses_cache(tmp_path):
    svc = FakeGmail({"messages": [{"id": "s1"}]})
    f = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    assert f.has_sent_to("A@x.com") is True
    assert svc.calls == 1
    assert f.has_sent_to("a@x.com") is True
    assert svc.calls == 1


def test_has_sent_to_does_not_cache_false(tmp_path):
    svc = FakeGmail()
    store = Store(tmp_path / "t.db")
    f = GmailFetcher(svc, store, "work", "me@x.com", 2000)
    assert f.has_sent_to("a@x.com") is False
    assert f.has_sent_to("a@x.com") is False
    assert svc.calls == 1
    assert store.get_sent_cache("a@x.com") is None


def test_has_sent_to_caches_true(tmp_path):
    svc = FakeGmail({"messages": [{"id": "s1"}]})
    f = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    assert f.has_sent_to("a@x.com") is True
    assert f.has_sent_to("a@x.com") is True
    assert svc.calls == 1


@pytest.mark.parametrize("addr", ["a@b.com OR x", "", "x y@z.com"])
def test_has_sent_to_rejects_unsafe_addr(tmp_path, addr):
    svc = FakeGmail()
    store = Store(tmp_path / "t.db")
    f = GmailFetcher(svc, store, "work", "me@x.com", 2000)
    assert f.has_sent_to(addr) is True
    assert svc.calls == 0
    assert store.get_sent_cache(addr.lower()) is None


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


def test_fetch_recent_pages_and_signals(tmp_path):
    svc = FullFake()
    f = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    items = f.fetch_recent(24, 3, now=1_765_000_000.5)
    assert [i.id for i in items] == ["work:m1", "work:m4", "work:m5"]
    assert svc.queries[0] == f"in:inbox after:{1_765_000_000 - 24 * 3600}"
    assert [i.signals.thread_started_by_user for i in items] == [False, True, False]
    assert all(i.signals.user_has_sent_to_sender is False for i in items)
    assert len(f.fetch_recent(24, 2)) == 2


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


def test_fetch_skips_deleted_message(tmp_path):
    store = Store(tmp_path / "t.db")
    f = GmailFetcher(GoneFake(gone_message="m4"), store, "work", "me@x.com", 2000)
    assert [i.id for i in f.fetch_recent(24, 3)] == ["work:m1", "work:m5"]
    f = GmailFetcher(GoneFake(gone_thread="t_m4"), store, "work", "me@x.com", 2000)
    assert [i.id for i in f.fetch_recent(24, 3)] == ["work:m1", "work:m5"]


def test_fetch_other_http_errors_propagate(tmp_path):
    from googleapiclient.errors import HttpError

    svc = GoneFake(gone_message="m4", status=500)
    f = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    with pytest.raises(HttpError):
        f.fetch_recent(24, 3)


def test_execute_passes_retry_budget(tmp_path):
    """_execute asks googleapiclient to retry rate-limited requests with the shared budget."""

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

    request = RecordingRequest()
    fetcher = GmailFetcher(FullFake(), Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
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


def test_first_message_in_thread_skips_threads_get(tmp_path):
    """A message whose id equals its thread id is the thread starter, so no threads.get."""
    raws = {"t1": _raw_message("t1", "t1")}
    svc = CountingFake({None: {"messages": [{"id": "t1"}]}}, raws)
    fetcher = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    items = fetcher.fetch_recent(24, 5)
    assert svc.thread_requests == []
    assert [item.signals.thread_started_by_user for item in items] == [False]


def test_first_message_from_user_is_thread_starter_without_api_call(tmp_path):
    """A first message sent by the user is marked as started by the user, with no threads.get."""
    raw = _raw_message("t2", "t2")
    raw["payload"]["headers"] = [
        {"name": "From", "value": "Me <ME@x.com>"} if h["name"] == "From" else h
        for h in raw["payload"]["headers"]
    ]
    svc = CountingFake({None: {"messages": [{"id": "t2"}]}}, {"t2": raw})
    fetcher = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    items = fetcher.fetch_recent(24, 5)
    assert svc.thread_requests == []
    assert [item.signals.thread_started_by_user for item in items] == [True]


def test_non_first_messages_share_one_threads_get(tmp_path):
    """Two non-first messages in one thread trigger a single threads.get, memoized per thread."""
    raws = {"a2": _raw_message("a2", "t_shared"), "a3": _raw_message("a3", "t_shared")}
    svc = CountingFake({None: {"messages": [{"id": "a2"}, {"id": "a3"}]}}, raws)
    fetcher = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    items = fetcher.fetch_recent(24, 5)
    assert svc.thread_requests == ["t_shared"]
    assert [item.signals.thread_started_by_user for item in items] == [False, False]


def test_has_sent_to_queried_once_per_sender(tmp_path):
    """Two mails from the same sender trigger one Sent search."""
    raws = {"a2": _raw_message("a2", "t_a2"), "a3": _raw_message("a3", "t_a3")}
    svc = CountingFake({None: {"messages": [{"id": "a2"}, {"id": "a3"}]}}, raws)
    fetcher = GmailFetcher(svc, Store(tmp_path / "t.db"), "work", "me@x.com", 2000)
    items = fetcher.fetch_recent(24, 5)
    assert len(svc.sent_queries()) == 1
    assert [item.signals.user_has_sent_to_sender for item in items] == [False, False]
