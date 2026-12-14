"""Tests for the provider-neutral message helpers."""

import pytest

from pigeon.providers.message import (
    build_unsubscribe_message,
    html_to_text,
    normalize_address,
    parse_list_unsubscribe,
)


def test_normalize_address_lowercases_and_keeps_name() -> None:
    """The display name is kept and the address is lowercased.

    Returns:
        None.
    """
    assert normalize_address('"Bob" <Bob@X.com>') == ("Bob", "bob@x.com")


def test_parse_list_unsubscribe_one_click() -> None:
    """An https target with the one-click post header is one-click.

    Returns:
        None.
    """
    info = parse_list_unsubscribe("<https://u.com/x>", "List-Unsubscribe=One-Click")
    assert info is not None
    assert info.one_click is True and info.https_url == "https://u.com/x"


def test_parse_list_unsubscribe_get_only() -> None:
    """An https target without the post header is not one-click.

    Returns:
        None.
    """
    info = parse_list_unsubscribe("<https://u.com/x>", None)
    assert info is not None
    assert info.one_click is False and info.https_url == "https://u.com/x"


def test_parse_list_unsubscribe_mailto() -> None:
    """A mailto target is never one-click.

    Returns:
        None.
    """
    info = parse_list_unsubscribe("<mailto:u@x.com>", "List-Unsubscribe=One-Click")
    assert info is not None
    assert info.mailto == "mailto:u@x.com" and info.https_url is None and not info.one_click


def test_parse_list_unsubscribe_malformed() -> None:
    """Garbage and a missing header give None.

    Returns:
        None.
    """
    assert parse_list_unsubscribe("garbage, <>", None) is None
    assert parse_list_unsubscribe(None, None) is None


def test_html_to_text_drops_script_style() -> None:
    """Script and style content is dropped and tags are removed.

    Returns:
        None.
    """
    text = html_to_text("<style>a{}</style><script>x()</script><p>Hi <b>there</b></p>")
    assert "x()" not in text and "a{}" not in text and "Hi" in text and "<" not in text


@pytest.mark.parametrize(
    "mailto",
    [
        "mailto:a@b.com%0d%0aBcc:x@y.com",
        "mailto:",
        "mailto:not-an-address",
    ],
)
def test_build_unsubscribe_message_rejects_header_injection(mailto: str) -> None:
    """A malformed or injected mailto address raises ValueError.

    Args:
        mailto: The hostile or invalid mailto value.

    Returns:
        None.
    """
    with pytest.raises(ValueError):
        build_unsubscribe_message(mailto, None)


def test_build_unsubscribe_message_is_fixed() -> None:
    """The subject is fixed, the body is empty and the sender query is ignored.

    Returns:
        None.
    """
    message = build_unsubscribe_message("mailto:u@x.com?subject=Remove%20me&body=hi", None)
    assert message["To"] == "u@x.com"
    assert message["Subject"] == "unsubscribe"
    assert message["From"] is None
    assert message.get_content().strip() == ""


def test_build_unsubscribe_message_sets_from_when_given() -> None:
    """The From header is set only when an address is given.

    Returns:
        None.
    """
    message = build_unsubscribe_message("mailto:u@x.com", "me@example.com")
    assert message["From"] == "me@example.com"
