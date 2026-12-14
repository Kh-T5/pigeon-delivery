"""Domain models shared across the pipeline."""

import re
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator, model_validator

ACCOUNT_ID_PATTERN: str = r"^[a-z0-9][a-z0-9-]{0,31}$"

INTERIM_ACCOUNT_ID: str = "gmail"
"""Account id used by the single-account code paths until multi-account wiring lands.

This constant is removed by T9.
"""


def make_mail_id(account_id: str, native_id: str) -> str:
    """Build the account-scoped mail id.

    Args:
        account_id: Id of the account that owns the mail.
        native_id: Provider-specific id of the mail inside that account.

    Returns:
        The id in the form `account_id:native_id`.
    """
    return f"{account_id}:{native_id}"


def split_mail_id(mail_id: str) -> tuple[str, str]:
    """Split an account-scoped mail id on its first colon.

    Args:
        mail_id: Id in the form `account_id:native_id`.

    Returns:
        The account id and the native id.

    Raises:
        ValueError: When the id has no colon.
    """
    account_id, separator, native_id = mail_id.partition(":")
    if not separator:
        raise ValueError(f"mail id {mail_id!r} has no account prefix")
    return account_id, native_id


class Category(StrEnum):
    personal = "personal"
    work = "work"
    transactional = "transactional"
    notification = "notification"
    newsletter = "newsletter"
    ad = "ad"
    other = "other"


class UnsubscribeInfo(BaseModel):
    https_url: str | None = None
    mailto: str | None = None
    one_click: bool = False


class Signals(BaseModel):
    user_has_sent_to_sender: bool = False
    user_in_to: bool
    thread_started_by_user: bool
    has_list_unsubscribe: bool
    one_click: bool


class MailItem(BaseModel):
    """One mail, scoped to the account that owns it.

    Attributes:
        id: Account-scoped id, always `make_mail_id(account_id, native_id)`.
        account_id: Id of the owning account.
        native_id: Provider-specific id inside the account.
    """

    id: str
    account_id: str
    native_id: str
    thread_id: str
    from_name: str
    from_addr: str  # lowercased
    to: list[str]
    cc: list[str]
    subject: str
    date: datetime
    snippet: str
    body: str
    labels: list[str]
    message_id_header: str | None = None
    list_unsubscribe: UnsubscribeInfo | None = None
    signals: Signals

    @field_validator("account_id")
    @classmethod
    def validate_account_id(cls, value: str) -> str:
        """Check the account id against `ACCOUNT_ID_PATTERN`.

        Args:
            value: Candidate account id.

        Returns:
            The unchanged account id.

        Raises:
            ValueError: When the id does not match the pattern.
        """
        if not re.match(ACCOUNT_ID_PATTERN, value):
            raise ValueError(f"invalid account id {value!r}")
        return value

    @model_validator(mode="after")
    def validate_id_matches_parts(self) -> "MailItem":
        """Check that `id` equals the id built from the account and native ids.

        Returns:
            The validated mail item.

        Raises:
            ValueError: When `id` does not match.
        """
        if self.id != make_mail_id(self.account_id, self.native_id):
            raise ValueError("id must equal account_id:native_id")
        return self


class Decision(BaseModel):
    mail_id: str
    category: Category
    priority: int = Field(ge=0, le=100)
    flag_today: bool
    needs_reply: bool
    priority_reason: str
    summary: str
    triage_ad_confidence: float = Field(ge=0, le=1)
    verifier_ad_confidence: float | None = Field(default=None, ge=0, le=1)
    delete_candidate: bool
    delete_reason: str | None = None
