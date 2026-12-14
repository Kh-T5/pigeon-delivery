"""Pydantic models describing a registered mail account."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from pigeon.swarm.schema import ACCOUNT_ID_PATTERN

type ProviderKind = Literal["gmail", "imap"]


class ImapSettings(BaseModel):
    """Connection settings for a generic IMAP/SMTP account (no secrets).

    Attributes:
        imap_host: IMAP server host name.
        imap_port: IMAP server port.
        smtp_host: SMTP server host name.
        smtp_port: SMTP server port.
        username: Login name for both servers.
        sent_folder: Sent folder name, or None to detect through SPECIAL-USE.
        trash_folder: Trash folder name, or None to detect through SPECIAL-USE.
        drafts_folder: Drafts folder name, or None to detect through SPECIAL-USE.
        archive_folder: Archive folder name, or None to detect through SPECIAL-USE.
    """

    imap_host: str
    imap_port: int = 993
    smtp_host: str
    smtp_port: int = 587
    username: str
    sent_folder: str | None = None
    trash_folder: str | None = None
    drafts_folder: str | None = None
    archive_folder: str | None = None


class Account(BaseModel):
    """A registered mail account.

    Attributes:
        id: Short lowercase identifier, unique in the registry.
        provider: Mail provider kind.
        address: Mailbox address, stored lowercased.
        display_name: Optional human-readable name.
        imap: IMAP settings; required for the imap provider, forbidden for gmail.
    """

    id: str = Field(pattern=ACCOUNT_ID_PATTERN)
    provider: ProviderKind
    address: str
    display_name: str = ""
    imap: ImapSettings | None = None

    @field_validator("address")
    @classmethod
    def lowercase_address(cls, value: str) -> str:
        """Lowercase the mailbox address.

        Args:
            value: Address as given.

        Returns:
            The lowercased address.
        """
        return value.lower()

    @model_validator(mode="after")
    def check_imap_settings(self) -> Self:
        """Require IMAP settings for imap accounts and forbid them for gmail.

        Returns:
            The validated account.

        Raises:
            ValueError: When the IMAP settings do not match the provider.
        """
        if self.provider == "imap" and self.imap is None:
            raise ValueError("imap accounts require imap settings")
        if self.provider == "gmail" and self.imap is not None:
            raise ValueError("gmail accounts must not have imap settings")
        return self
