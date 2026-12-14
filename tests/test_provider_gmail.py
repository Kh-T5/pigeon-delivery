"""Tests of the Gmail provider against a hand-written fake Gmail service."""

from __future__ import annotations

import base64
import email
import types
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from pigeon.accounts.model import Account
from pigeon.providers.base import MailProvider
from pigeon.providers.gmail import GmailProvider
from pigeon.store import Store
from pigeon.swarm.schema import MailItem
from tests.test_store import make_mail


class _Request:
    """A fake googleapiclient request that returns a prepared result."""

    def __init__(self, result: dict[str, Any]) -> None:
        """Keep the result to return.

        Args:
            result: Value returned by execute.
        """
        self.result = result

    def execute(self, num_retries: int = 0) -> dict[str, Any]:
        """Return the prepared result.

        Args:
            num_retries: Ignored retry budget.

        Returns:
            The prepared result.
        """
        return self.result


class FakeGmail:
    """Fake Gmail service that records every call as a name and keyword arguments."""

    def __init__(self) -> None:
        """Start with no recorded calls."""
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def users(self) -> FakeGmail:
        """Return the service itself.

        Returns:
            This fake.
        """
        return self

    def _resource(self, namespace: str) -> types.SimpleNamespace:
        """Build a resource whose methods record their calls.

        Args:
            namespace: Resource name such as labels or drafts.

        Returns:
            An object with list, create, modify, send and trash methods.
        """
        methods: tuple[str, str, str, str, str] = ("list", "create", "modify", "send", "trash")
        return types.SimpleNamespace(
            **{name: self._recorder(f"{namespace}.{name}") for name in methods}
        )

    def _recorder(self, name: str) -> Callable[..., _Request]:
        """Build a method that records a call and returns a request.

        Args:
            name: Dotted call name.

        Returns:
            The recording method.
        """

        def record(**keyword_arguments: Any) -> _Request:
            """Record one call.

            Args:
                **keyword_arguments: Arguments of the Gmail call.

            Returns:
                A request with a canned result.
            """
            self.calls.append((name, keyword_arguments))
            results: dict[str, dict[str, Any]] = {
                "labels.list": {"labels": []},
                "drafts.create": {"id": "draft1"},
                "messages.list": {"messages": []},
            }
            if name == "labels.create":
                return _Request({"id": "id-" + keyword_arguments["body"]["name"]})
            return _Request(results.get(name, {}))

        return record

    def labels(self) -> types.SimpleNamespace:
        """Return the labels resource.

        Returns:
            The labels resource.
        """
        return self._resource("labels")

    def messages(self) -> types.SimpleNamespace:
        """Return the messages resource.

        Returns:
            The messages resource.
        """
        return self._resource("messages")

    def drafts(self) -> types.SimpleNamespace:
        """Return the drafts resource.

        Returns:
            The drafts resource.
        """
        return self._resource("drafts")

    def named(self, name: str) -> list[dict[str, Any]]:
        """Return the arguments of every call with a name.

        Args:
            name: Dotted call name.

        Returns:
            The recorded keyword arguments.
        """
        return [arguments for call_name, arguments in self.calls if call_name == name]


@pytest.fixture
def service() -> FakeGmail:
    """Build a fresh fake Gmail service.

    Returns:
        The fake service.
    """
    return FakeGmail()


@pytest.fixture
def provider(tmp_path: Any, service: FakeGmail) -> GmailProvider:
    """Build a provider for the work account on the fake service.

    Args:
        tmp_path: Pytest temporary directory.
        service: The fake Gmail service.

    Returns:
        The provider.
    """
    account: Account = Account(id="work", provider="gmail", address="Me@Work.com")
    http: httpx.Client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200))
    )
    return GmailProvider(account, service, Store(tmp_path / "p.db"), http, 2000)


def _draft_message(service: FakeGmail) -> email.message.Message:
    """Decode the message of the first recorded draft creation.

    Args:
        service: The fake Gmail service.

    Returns:
        The parsed draft message.
    """
    raw: str = service.named("drafts.create")[0]["body"]["message"]["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw))


def test_gmail_provider_satisfies_protocol(provider: GmailProvider) -> None:
    """The provider satisfies the MailProvider protocol.

    Args:
        provider: The provider fixture.

    Returns:
        None.
    """
    assert isinstance(provider, MailProvider)


def test_close_is_idempotent_and_never_raises(provider: GmailProvider) -> None:
    """Closing a Gmail provider any number of times does nothing and does not raise.

    Args:
        provider: The provider fixture.

    Returns:
        None.
    """
    provider.close()
    provider.close()


def test_fetch_recent_leaves_sent_signal_false(
    provider: GmailProvider, service: FakeGmail
) -> None:
    """Fetching issues no in:sent query.

    Args:
        provider: The provider fixture.
        service: The fake Gmail service.

    Returns:
        None.
    """
    assert provider.fetch_recent(24, 5) == []
    queries: list[Any] = [arguments.get("q", "") for arguments in service.named("messages.list")]
    assert queries and not any("in:sent" in query for query in queries)


def test_create_draft_same_account_uses_thread_id(
    provider: GmailProvider, service: FakeGmail
) -> None:
    """A draft for the own account carries the thread id and the account address.

    Args:
        provider: The provider fixture.
        service: The fake Gmail service.

    Returns:
        None.
    """
    mail: MailItem = make_mail("work:m1")
    assert provider.create_draft(mail, "Sure") == "draft1"
    assert service.named("drafts.create")[0]["body"]["message"]["threadId"] == mail.thread_id
    assert _draft_message(service)["From"] == "me@work.com"


def test_create_draft_other_account_omits_thread_id(
    provider: GmailProvider, service: FakeGmail
) -> None:
    """A draft for a mail of another account has no thread id but keeps threading headers.

    Args:
        provider: The provider fixture.
        service: The fake Gmail service.

    Returns:
        None.
    """
    mail: MailItem = make_mail("home:m1")
    assert provider.create_draft(mail, "Sure") == "draft1"
    assert "threadId" not in service.named("drafts.create")[0]["body"]["message"]
    assert _draft_message(service)["In-Reply-To"] == mail.message_id_header


def test_prepare_creates_pigeon_labels(provider: GmailProvider, service: FakeGmail) -> None:
    """Preparing creates the Pigeon labels.

    Args:
        provider: The provider fixture.
        service: The fake Gmail service.

    Returns:
        None.
    """
    provider.prepare()
    created: list[Any] = [arguments["body"]["name"] for arguments in service.named("labels.create")]
    assert "Pigeon/Important" in created and "Pigeon/Unsubscribed" in created
