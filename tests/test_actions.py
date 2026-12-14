"""Tests for the Gmail actions: labels, flags, trash, unsubscribe and drafts."""

import base64
import email
import types
from collections.abc import Callable
from email.message import Message
from threading import RLock
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from pigeon.gmail.actions import GmailActions
from pigeon.gmail.fetch import GMAIL_REQUEST_RETRIES, GmailFetcher
from pigeon.store import ActionRecord, Store
from pigeon.swarm.schema import Category, MailItem, UnsubscribeInfo
from tests.test_store import make_mail


class _Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries: int = 0):
        return self.fn()


class FakeGmail:
    """Records (name, kwargs) calls; `fail` maps a call name to an HttpError status."""

    def __init__(self, labels=None, fail=None):
        self.calls = []
        self.existing_labels = list(labels or [])
        self.fail = fail or {}

    def users(self):
        return self

    def _resource(self, ns):
        methods = ("list", "create", "modify", "send", "trash")
        return types.SimpleNamespace(
            **{m: (lambda m=m, **kw: self._dispatch(f"{ns}.{m}", kw)) for m in methods}
        )

    def labels(self):
        return self._resource("labels")

    def messages(self):
        return self._resource("messages")

    def drafts(self):
        return self._resource("drafts")

    def _call(self, name, kw, result=None):
        def run():
            self.calls.append((name, kw))
            if isinstance(self.fail.get(name), Exception):
                raise self.fail[name]
            if name in self.fail:
                raise HttpError(
                    resp=types.SimpleNamespace(status=self.fail[name], reason="Err"), content=b""
                )
            return result

        return _Req(run)

    def _dispatch(self, name, kw):
        result = None
        if name == "labels.list":
            result = {"labels": self.existing_labels}
        elif name == "labels.create":
            result = {"id": "id-" + kw["body"]["name"], "name": kw["body"]["name"]}
        elif name == "drafts.create":
            result = {"id": "draft1"}
        return self._call(name, kw, result)

    def named(self, name):
        return [kw for n, kw in self.calls if n == name]


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "p.db")


def make_actions(store, svc, handler=None):
    http = httpx.Client(transport=httpx.MockTransport(handler or (lambda r: httpx.Response(200))))
    return GmailActions(svc, store, http)


def last_action(store):
    return store.list_actions(1)[0]


def test_ensure_labels_creates_only_missing_and_caches(store):
    svc = FakeGmail(labels=[{"id": "L1", "name": "Pigeon/Ad"}])
    a = make_actions(store, svc)
    labels = a.ensure_labels()
    created = [kw["body"]["name"] for kw in svc.named("labels.create")]
    assert "Pigeon/Ad" not in created
    assert {"Pigeon/Important", "Pigeon/Unsubscribed", "Pigeon/Newsletter"} <= set(created)
    assert labels["Pigeon/Ad"] == "L1"
    a.ensure_labels()
    assert len(svc.named("labels.list")) == 1


def test_flag_important_adds_label_and_star(store: Store) -> None:
    """Flag important adds label and star.

    Args:
        store: The store fixture.
    """
    service: FakeGmail = FakeGmail()
    gmail_actions: GmailActions = make_actions(store, service)
    assert gmail_actions.flag_important(make_mail()) is True
    keyword_arguments: dict[str, Any] = service.named("messages.modify")[0]
    assert keyword_arguments["id"] == "m1"
    assert keyword_arguments["body"]["addLabelIds"] == ["id-Pigeon/Important", "STARRED"]
    assert last_action(store).action == "flag_important"
    assert last_action(store).status == "ok"


def test_label_category(store: Store) -> None:
    """Label category.

    Args:
        store: The store fixture.
    """
    service: FakeGmail = FakeGmail()
    gmail_actions: GmailActions = make_actions(store, service)
    assert gmail_actions.label_category(make_mail(), Category.ad) is True
    assert service.named("messages.modify")[0]["body"]["addLabelIds"] == ["id-Pigeon/Ad"]


def test_unsubscribe_one_click_posts_and_archives(store: Store) -> None:
    """A one-click unsubscribe POSTs, archives the mail and records the sender.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record the request and answer 204.

        Args:
            request: The outgoing request.

        Returns:
            An empty 204 response.
        """
        seen.append(request)
        return httpx.Response(204)

    gmail: FakeGmail = FakeGmail()
    actions: GmailActions = make_actions(store, gmail, handler)
    mail: MailItem = make_mail()
    assert actions.unsubscribe(mail) is True
    assert seen[0].method == "POST" and str(seen[0].url) == "https://x/u"
    assert parse_qs(seen[0].content.decode()) == {"List-Unsubscribe": ["One-Click"]}
    body: dict[str, Any] = gmail.named("messages.modify")[0]["body"]
    assert body["removeLabelIds"] == ["INBOX"]
    assert body["addLabelIds"] == ["id-Pigeon/Unsubscribed"]
    assert store.was_unsubscribed("work", "ann@example.com")
    records: list[ActionRecord] = store.list_actions()
    assert [(record.action, record.status) for record in reversed(records)] == [
        ("unsubscribe", "ok"),
        ("archive", "ok"),
    ]
    assert records[1].detail == "one-click"


def test_unsubscribe_mailto_sends_message(store):
    svc = FakeGmail()
    a = make_actions(store, svc)
    mail = make_mail(list_unsubscribe=UnsubscribeInfo(mailto="mailto:u@x.com?subject=Remove%20me"))
    assert a.unsubscribe(mail) is True
    sent = svc.named("messages.send")[0]["body"]
    msg = email.message_from_bytes(base64.urlsafe_b64decode(sent["raw"]))
    assert msg["To"] == "u@x.com" and msg["Subject"] == "unsubscribe"
    assert last_action(store).action == "archive"
    assert store.list_actions()[1].detail == "mailto"


def test_unsubscribe_mail_uses_fixed_subject(store):
    svc = FakeGmail()
    a = make_actions(store, svc)
    mailto = "mailto:u@x.com?subject=Buy%20now&body=hello%0D%0ABcc:evil@x.com"
    assert a.unsubscribe(make_mail(list_unsubscribe=UnsubscribeInfo(mailto=mailto))) is True
    sent = svc.named("messages.send")[0]["body"]
    msg = email.message_from_bytes(base64.urlsafe_b64decode(sent["raw"]))
    assert msg["To"] == "u@x.com" and msg["Subject"] == "unsubscribe"
    assert msg["Bcc"] is None
    assert msg.get_payload().strip() == ""


def test_unsubscribe_failure_does_not_archive(store: Store) -> None:
    """A failed unsubscribe neither archives the mail nor records the sender.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    gmail: FakeGmail = FakeGmail()
    actions: GmailActions = make_actions(store, gmail, lambda request: httpx.Response(500))
    assert actions.unsubscribe(make_mail()) is False
    assert gmail.named("messages.modify") == []
    assert not store.was_unsubscribed("work", "ann@example.com")
    record: ActionRecord = last_action(store)
    assert (record.action, record.status) == ("unsubscribe", "failed")
    assert "500" in record.detail


def test_unsubscribe_network_error_logged(store):
    def handler(req):
        raise httpx.ConnectError("boom")

    svc = FakeGmail()
    a = make_actions(store, svc, handler)
    assert a.unsubscribe(make_mail()) is False
    assert last_action(store).status == "failed"
    assert svc.named("messages.modify") == []


def test_unsubscribe_ok_but_archive_fails(store: Store) -> None:
    """The sender stays recorded as unsubscribed when only the archive step fails.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    gmail: FakeGmail = FakeGmail(fail={"messages.modify": 500})
    actions: GmailActions = make_actions(store, gmail)
    assert actions.unsubscribe(make_mail()) is True
    assert store.was_unsubscribed("work", "ann@example.com")
    record: ActionRecord = last_action(store)
    assert (record.action, record.status) == ("archive", "failed")


def test_unsubscribe_get_only_requires_allow_get(store):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200)

    svc = FakeGmail()
    a = make_actions(store, svc, handler)
    mail = make_mail(list_unsubscribe=UnsubscribeInfo(https_url="https://x/u", one_click=False))
    assert a.unsubscribe(mail) is False
    assert seen == []
    rec = last_action(store)
    assert (rec.action, rec.status) == ("unsubscribe", "skipped") and rec.detail
    assert a.unsubscribe(mail, allow_get=True) is True
    assert seen[0].method == "GET"


def test_unsubscribe_without_header_skipped(store):
    a = make_actions(store, FakeGmail())
    assert a.unsubscribe(make_mail(list_unsubscribe=None)) is False
    assert last_action(store).status == "skipped"


def test_trash_http_error_logged_failed(store: Store) -> None:
    """Trash http error logged failed.

    Args:
        store: The store fixture.
    """
    service: FakeGmail = FakeGmail(fail={"messages.trash": 404})
    gmail_actions: GmailActions = make_actions(store, service)
    assert gmail_actions.trash(make_mail()) is False
    record: ActionRecord = last_action(store)
    assert (record.action, record.status) == ("trash", "failed")
    assert "404" in record.detail


def test_trash_ok(store: Store) -> None:
    """Trash ok.

    Args:
        store: The store fixture.
    """
    service: FakeGmail = FakeGmail()
    assert make_actions(store, service).trash(make_mail()) is True
    assert service.named("messages.trash")[0]["id"] == "m1"


def test_trash_calls_gmail_with_native_id(store: Store) -> None:
    """Trashing a scoped mail calls Gmail with the native id and logs the scoped id.

    Args:
        store: Store that receives the action log.

    Returns:
        None.
    """
    service: FakeGmail = FakeGmail()
    assert make_actions(store, service).trash(make_mail("work:m1")) is True
    assert service.named("messages.trash")[0]["id"] == "m1"
    assert last_action(store).mail_id == "work:m1"


def test_create_draft_threads_reply(store: Store) -> None:
    """Create draft threads reply.

    Args:
        store: The store fixture.
    """
    service: FakeGmail = FakeGmail()
    gmail_actions: GmailActions = make_actions(store, service)
    mail: MailItem = make_mail(subject="Lunch?")
    assert gmail_actions.create_draft(mail, "Sure!", "me@x.com", mail.thread_id) == "draft1"
    body: dict[str, Any] = service.named("drafts.create")[0]["body"]
    assert body["message"]["threadId"] == mail.thread_id
    message: Message = email.message_from_bytes(base64.urlsafe_b64decode(body["message"]["raw"]))
    assert message["In-Reply-To"] == "<a@b>" and message["References"] == "<a@b>"
    assert message["To"] == "ann@example.com" and message["Subject"] == "Re: Lunch?"
    assert message.get_payload(decode=True).decode().strip() == "Sure!"


def test_create_draft_no_double_re_and_failure(store: Store) -> None:
    """Create draft no double re and failure.

    Args:
        store: The store fixture.
    """
    service: FakeGmail = FakeGmail()
    gmail_actions: GmailActions = make_actions(store, service)
    gmail_actions.create_draft(make_mail(subject="RE: x"), "b", "me@x.com", None)
    raw: str = service.named("drafts.create")[0]["body"]["message"]["raw"]
    assert email.message_from_bytes(base64.urlsafe_b64decode(raw))["Subject"] == "RE: x"
    bad: GmailActions = make_actions(store, FakeGmail(fail={"drafts.create": 403}))
    assert bad.create_draft(make_mail(), "b", "me@x.com", None) is None
    assert last_action(store).status == "failed"


_NON_HTTP_FAILURES: list[Exception] = [
    OSError("connection reset"),
    TimeoutError("timed out"),
    RefreshError("token revoked"),
]


@pytest.mark.parametrize("error", _NON_HTTP_FAILURES)
def test_label_category_logs_non_http_failure(store: Store, error: Exception) -> None:
    """A connection error or a revoked token is logged as failed, not raised.

    Args:
        store: The store fixture.
        error: Exception raised by the fake Gmail service.
    """
    service: FakeGmail = FakeGmail(fail={"messages.modify": error})
    assert make_actions(store, service).label_category(make_mail(), Category.ad) is False
    record: ActionRecord = last_action(store)
    assert (record.action, record.status) == ("label_category", "failed")
    assert type(error).__name__ in record.detail


@pytest.mark.parametrize("error", _NON_HTTP_FAILURES)
def test_trash_logs_non_http_failure(store: Store, error: Exception) -> None:
    """A connection error or a revoked token on trash is logged as failed.

    Args:
        store: The store fixture.
        error: Exception raised by the fake Gmail service.
    """
    service: FakeGmail = FakeGmail(fail={"messages.trash": error})
    assert make_actions(store, service).trash(make_mail()) is False
    record: ActionRecord = last_action(store)
    assert (record.action, record.status) == ("trash", "failed")
    assert type(error).__name__ in record.detail


@pytest.mark.parametrize("error", _NON_HTTP_FAILURES)
def test_create_draft_logs_non_http_failure(store: Store, error: Exception) -> None:
    """A connection error or a revoked token on draft creation is logged as failed.

    Args:
        store: The store fixture.
        error: Exception raised by the fake Gmail service.
    """
    service: FakeGmail = FakeGmail(fail={"drafts.create": error})
    assert make_actions(store, service).create_draft(make_mail(), "b", "me@x.com", None) is None
    record: ActionRecord = last_action(store)
    assert (record.action, record.status) == ("create_draft", "failed")
    assert type(error).__name__ in record.detail


@pytest.mark.parametrize("error", _NON_HTTP_FAILURES)
def test_flag_important_logs_non_http_failure(store: Store, error: Exception) -> None:
    """A connection error or a revoked token on flagging is logged as failed.

    Args:
        store: The store fixture.
        error: Exception raised by the fake Gmail service.
    """
    service: FakeGmail = FakeGmail(fail={"labels.list": error})
    assert make_actions(store, service).flag_important(make_mail()) is False
    assert last_action(store).status == "failed"


@pytest.mark.parametrize(
    "mailto",
    [
        "mailto:a@x.com%0ABcc:evil@x.com",
        "mailto:",
        "mailto:not-an-address",
    ],
)
def test_unsubscribe_mailto_header_injection_rejected(store: Store, mailto: str) -> None:
    """A malformed or injected mailto address is rejected and nothing is sent.

    Args:
        store: The store fixture.
        mailto: The hostile or invalid mailto value.

    Returns:
        None.
    """
    gmail: FakeGmail = FakeGmail()
    actions: GmailActions = make_actions(store, gmail)
    mail: MailItem = make_mail(list_unsubscribe=UnsubscribeInfo(mailto=mailto))
    assert actions.unsubscribe(mail) is False
    assert gmail.named("messages.send") == []
    assert gmail.named("messages.modify") == []
    assert not store.was_unsubscribed("work", "ann@example.com")
    record: ActionRecord = last_action(store)
    assert (record.action, record.status) == ("unsubscribe", "failed") and record.detail


class _OverlapReq:
    def __init__(self, svc, result):
        self.svc, self.result = svc, result

    def execute(self, num_retries: int = 0):
        import time

        with self.svc.guard:
            self.svc.active += 1
            self.svc.max_active = max(self.svc.max_active, self.svc.active)
        time.sleep(0.005)
        with self.svc.guard:
            self.svc.active -= 1
        return self.result


class OverlapGmail(FakeGmail):
    """execute() records how many calls run at the same time."""

    def __init__(self):
        import threading

        super().__init__()
        self.guard = threading.Lock()
        self.active = 0
        self.max_active = 0

    def _call(self, name, kw, result=None):
        return _OverlapReq(self, result if result is not None else {})

    def threads(self):
        return types.SimpleNamespace(get=lambda **kw: _OverlapReq(self, {"messages": []}))


def test_gmail_calls_serialized(store: Store) -> None:
    """Gmail calls serialized.

    Args:
        store: The store fixture.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    service: OverlapGmail = OverlapGmail()
    lock: RLock = threading.RLock()
    http: httpx.Client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    )
    gmail_actions: GmailActions = GmailActions(service, store, http, lock=lock)
    future: GmailFetcher = GmailFetcher(service, store, "work", "me@x.com", 2000, lock=lock)
    gmail_actions.ensure_labels()
    jobs: list[Callable[[], bool]] = [
        lambda index=index: gmail_actions.trash(make_mail(f"work:m{index}")) for index in range(8)
    ]
    jobs += [
        lambda index=index: gmail_actions.label_category(make_mail(f"work:m{index}"), Category.ad)
        for index in range(8)
    ]
    jobs += [lambda index=index: future.has_sent_to(f"x{index}@y.com") for index in range(8)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda job: job(), jobs))
    assert service.max_active == 1


def test_gmail_default_lock_is_private(store):
    a = GmailActions(FakeGmail(), store, httpx.Client())
    b = GmailActions(FakeGmail(), store, httpx.Client())
    assert a._lock is not b._lock


def test_execute_passes_retry_budget(tmp_path):
    """_execute asks googleapiclient to retry rate-limited requests with the shared budget."""
    seen: list[int] = []

    class RecordingRequest:
        """Request fake that records the num_retries it was executed with."""

        def execute(self, num_retries: int = 0) -> dict:
            """Record the retry budget and return an empty response.

            Args:
                num_retries: Retry budget passed by the actions client.

            Returns:
                An empty dict.
            """
            seen.append(num_retries)
            return {}

    actions = make_actions(Store(tmp_path / "t.db"), FakeGmail())
    actions._execute(RecordingRequest())
    assert seen == [GMAIL_REQUEST_RETRIES]
