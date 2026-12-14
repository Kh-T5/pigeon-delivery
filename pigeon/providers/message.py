"""Provider-neutral parsing and building of mail messages.

Holds the address and List-Unsubscribe header parsing, the HTML to text
conversion, and the builders of the only messages Pigeon ever composes: the
mailto unsubscribe message and the reply draft.
"""

from __future__ import annotations

import re
from email.message import EmailMessage
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import ClassVar
from urllib.parse import SplitResult, unquote, urlsplit

from pigeon.swarm.schema import MailItem, UnsubscribeInfo

_MAILTO_ADDRESS_PATTERN: re.Pattern[str] = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+$")
_CONTROL_CHARACTER_PATTERN: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f]")


def normalize_address(value: str) -> tuple[str, str]:
    """Split an address header into a display name and a lowercase address.

    Args:
        value: Raw header value such as ``"Bob" <Bob@X.com>``.

    Returns:
        The display name and the lowercase address, both possibly empty.
    """
    name, address = parseaddr(value or "")
    return name, address.lower()


def parse_list_unsubscribe(header: str | None, post_header: str | None) -> UnsubscribeInfo | None:
    """Parse the List-Unsubscribe headers of a mail.

    Args:
        header: Value of the List-Unsubscribe header, if any.
        post_header: Value of the List-Unsubscribe-Post header, if any.

    Returns:
        The usable https and mailto targets, or None when there is none.
    """
    if not header:
        return None
    https_url: str | None = None
    mailto: str | None = None
    for entry in re.findall(r"<([^<>]*)>", header):
        entry = entry.strip()
        lowered: str = entry.lower()
        if lowered.startswith("https://") and https_url is None:
            https_url = entry
        elif lowered.startswith("mailto:") and mailto is None:
            mailto = entry
    if not https_url and not mailto:
        return None
    one_click: bool = (
        bool(https_url) and "list-unsubscribe=one-click" in (post_header or "").lower()
    )
    return UnsubscribeInfo(https_url=https_url, mailto=mailto, one_click=one_click)


class _TextExtractor(HTMLParser):
    """HTML parser that collects visible text and skips script and style."""

    _SKIP: ClassVar[set[str]] = {"script", "style"}
    _BREAK: ClassVar[set[str]] = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        """Create an empty extractor.

        Returns:
            None.
        """
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth: int = 0

    def handle_starttag(self, tag: str, attributes: list[tuple[str, str | None]]) -> None:
        """Track skipped elements and turn block elements into spaces.

        Args:
            tag: Name of the opened tag.
            attributes: Attributes of the tag, unused.

        Returns:
            None.
        """
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BREAK:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        """Leave a skipped element.

        Args:
            tag: Name of the closed tag.

        Returns:
            None.
        """
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        """Keep text found outside skipped elements.

        Args:
            data: Text content.

        Returns:
            None.
        """
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    """Convert an HTML body to plain text.

    Args:
        html: HTML source.

    Returns:
        The visible text with whitespace collapsed.
    """
    extractor: _TextExtractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    return re.sub(r"\s+", " ", "".join(extractor.parts)).strip()


def build_unsubscribe_message(mailto: str, from_address: str | None) -> EmailMessage:
    """Build the message sent to a mailto unsubscribe target.

    The subject is fixed and the body is empty: the sender never chooses what
    Pigeon writes.

    Args:
        mailto: The mailto URI from the List-Unsubscribe header.
        from_address: Address to send from, or None to let the transport choose.

    Returns:
        The message to send.

    Raises:
        ValueError: If the target address is empty, malformed or has control
            characters.
    """
    parts: SplitResult = urlsplit(mailto)
    address: str = unquote(parts.path)
    if _CONTROL_CHARACTER_PATTERN.search(address) or not _MAILTO_ADDRESS_PATTERN.match(address):
        raise ValueError(f"invalid mailto address: {address!r}")
    message: EmailMessage = EmailMessage()
    message["To"] = address
    if from_address:
        message["From"] = from_address
    message["Subject"] = "unsubscribe"
    message.set_content("")
    return message


def build_reply_message(reply_to: MailItem, body: str, from_address: str | None) -> EmailMessage:
    """Build a reply draft message to a mail.

    Args:
        reply_to: The mail being answered.
        body: Plain-text body of the reply.
        from_address: Address of the account saving the draft, or None to omit From.

    Returns:
        The reply message, threaded through In-Reply-To and References when the
        original has a Message-ID.
    """
    message: EmailMessage = EmailMessage()
    message["To"] = reply_to.from_addr
    if from_address:
        message["From"] = from_address
    subject: str = reply_to.subject
    message["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if reply_to.message_id_header:
        message["In-Reply-To"] = reply_to.message_id_header
        message["References"] = reply_to.message_id_header
    message.set_content(body)
    return message
