"""Tests for the provider-neutral unsubscribe runner."""

from email.message import EmailMessage
from urllib.parse import parse_qs

import httpx

from pigeon.providers.unsubscribe import UnsubscribeOutcome, run_unsubscribe
from pigeon.swarm.schema import UnsubscribeInfo


def make_client(requests: list[httpx.Request]) -> httpx.Client:
    """Build an HTTP client that records requests and answers 200.

    Args:
        requests: List that receives every request made.

    Returns:
        A client backed by a mock transport.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        """Record a request and answer 200.

        Args:
            request: The incoming request.

        Returns:
            An empty 200 response.
        """
        requests.append(request)
        return httpx.Response(200)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_run_unsubscribe_one_click_posts_form() -> None:
    """A one-click target is POSTed with the one-click form field.

    Returns:
        None.
    """
    requests: list[httpx.Request] = []
    sent: list[EmailMessage] = []
    unsubscribe_info: UnsubscribeInfo = UnsubscribeInfo(https_url="https://x/u", one_click=True)
    outcome: UnsubscribeOutcome = run_unsubscribe(
        unsubscribe_info, make_client(requests), sent.append, allow_get=False
    )
    assert outcome.method == "one-click"
    assert requests[0].method == "POST"
    assert parse_qs(requests[0].content.decode()) == {"List-Unsubscribe": ["One-Click"]}
    assert sent == []


def test_run_unsubscribe_mailto_calls_send_message_once() -> None:
    """A mailto target sends exactly one message.

    Returns:
        None.
    """
    requests: list[httpx.Request] = []
    sent: list[EmailMessage] = []
    unsubscribe_info: UnsubscribeInfo = UnsubscribeInfo(mailto="mailto:u@x.com")
    outcome: UnsubscribeOutcome = run_unsubscribe(
        unsubscribe_info,
        make_client(requests),
        sent.append,
        allow_get=False,
        from_address="me@example.com",
    )
    assert outcome.method == "mailto"
    assert len(sent) == 1 and sent[0]["To"] == "u@x.com" and sent[0]["From"] == "me@example.com"
    assert requests == []


def test_run_unsubscribe_plain_https_needs_allow_get() -> None:
    """A plain https link is skipped unless GET is allowed.

    Returns:
        None.
    """
    requests: list[httpx.Request] = []
    unsubscribe_info: UnsubscribeInfo = UnsubscribeInfo(https_url="https://x/u", one_click=False)
    outcome: UnsubscribeOutcome = run_unsubscribe(
        unsubscribe_info, make_client(requests), lambda message: None, allow_get=False
    )
    assert outcome.method is None
    assert outcome.skip_reason == "only a plain https link, which requires approval (allow_get)"
    assert requests == []


def test_run_unsubscribe_without_header_skips() -> None:
    """A mail without List-Unsubscribe is skipped.

    Returns:
        None.
    """
    outcome: UnsubscribeOutcome = run_unsubscribe(
        None, make_client([]), lambda message: None, allow_get=True
    )
    assert outcome.method is None
    assert outcome.skip_reason == "no List-Unsubscribe header"


def test_run_unsubscribe_get_when_allowed() -> None:
    """A plain https link is fetched with GET when allowed.

    Returns:
        None.
    """
    requests: list[httpx.Request] = []
    unsubscribe_info: UnsubscribeInfo = UnsubscribeInfo(https_url="https://x/u", one_click=False)
    outcome: UnsubscribeOutcome = run_unsubscribe(
        unsubscribe_info, make_client(requests), lambda message: None, allow_get=True
    )
    assert outcome.method == "get"
    assert requests[0].method == "GET"
