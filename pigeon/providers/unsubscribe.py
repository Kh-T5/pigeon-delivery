"""Run the unsubscribe methods of a mail in a fixed order, independent of provider."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Literal

import httpx

from pigeon.providers.message import build_unsubscribe_message
from pigeon.swarm.schema import UnsubscribeInfo

UNSUBSCRIBE_TIMEOUT_SECONDS: float = 10.0


@dataclass(frozen=True)
class UnsubscribeOutcome:
    """Result of an unsubscribe attempt.

    Attributes:
        method: The method used, or None when nothing was attempted.
        skip_reason: Why nothing was attempted, empty when a method ran.
    """

    method: Literal["one-click", "mailto", "get"] | None
    skip_reason: str = ""


def run_unsubscribe(
    unsubscribe_info: UnsubscribeInfo | None,
    http: httpx.Client,
    send_message: Callable[[EmailMessage], None],
    allow_get: bool,
    from_address: str | None = None,
) -> UnsubscribeOutcome:
    """Unsubscribe with the first usable method.

    The order is one-click POST, then a mailto message, then a plain GET, the
    last one only when allowed.

    Args:
        unsubscribe_info: Parsed List-Unsubscribe targets of the mail, if any.
        http: HTTP client for the one-click and GET methods.
        send_message: Sends the mailto message through the account's transport.
        allow_get: Whether a plain https GET is permitted.
        from_address: Address to send the mailto message from, if any.

    Returns:
        The method used, or a skip reason when no method applies.

    Raises:
        httpx.HTTPError: If the HTTP request fails.
        ValueError: If the mailto address is invalid.
        email.errors.HeaderParseError: If the message headers are invalid.
        Exception: Whatever ``send_message`` raises.
    """
    if unsubscribe_info and unsubscribe_info.one_click and unsubscribe_info.https_url:
        response: httpx.Response = http.post(
            unsubscribe_info.https_url,
            data={"List-Unsubscribe": "One-Click"},
            timeout=UNSUBSCRIBE_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return UnsubscribeOutcome(method="one-click")
    if unsubscribe_info and unsubscribe_info.mailto:
        send_message(build_unsubscribe_message(unsubscribe_info.mailto, from_address))
        return UnsubscribeOutcome(method="mailto")
    if unsubscribe_info and unsubscribe_info.https_url and allow_get:
        response = http.get(
            unsubscribe_info.https_url, timeout=UNSUBSCRIBE_TIMEOUT_SECONDS, follow_redirects=True
        )
        response.raise_for_status()
        return UnsubscribeOutcome(method="get")
    if not unsubscribe_info:
        reason: str = "no List-Unsubscribe header"
    elif unsubscribe_info.https_url:
        reason = "only a plain https link, which requires approval (allow_get)"
    else:
        reason = "no usable unsubscribe method"
    return UnsubscribeOutcome(method=None, skip_reason=reason)
