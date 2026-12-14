"""Tests for the swarm schema models and mail id helpers."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from pigeon.swarm.schema import (
    Category,
    Decision,
    MailItem,
    Signals,
    make_mail_id,
    split_mail_id,
)


def _decision(**kw):
    base = dict(  # noqa: C408
        mail_id="m1",
        category=Category.work,
        priority=50,
        flag_today=False,
        needs_reply=False,
        priority_reason="r",
        summary="s",
        triage_ad_confidence=0.1,
        verifier_ad_confidence=None,
        delete_candidate=False,
        delete_reason=None,
    )
    base.update(kw)
    return Decision(**base)


def test_decision_ok():
    assert _decision().priority == 50


def test_decision_rejects_priority_out_of_range():
    with pytest.raises(ValidationError):
        _decision(priority=101)
    with pytest.raises(ValidationError):
        _decision(priority=-1)


def test_decision_rejects_confidence_above_one():
    with pytest.raises(ValidationError):
        _decision(triage_ad_confidence=1.1)
    with pytest.raises(ValidationError):
        _decision(verifier_ad_confidence=1.5)


def _mail_fields(**overrides: object) -> dict[str, object]:
    """Build the fields of a valid mail, with overrides applied.

    Args:
        **overrides: Fields that replace the defaults.

    Returns:
        Keyword arguments for `MailItem`.
    """
    fields: dict[str, object] = {
        "id": "work:x",
        "account_id": "work",
        "native_id": "x",
        "thread_id": "t",
        "from_name": "Ann",
        "from_addr": "ann@example.com",
        "to": [],
        "cc": [],
        "subject": "s",
        "date": datetime(2026, 12, 8, tzinfo=UTC),
        "snippet": "",
        "body": "",
        "labels": [],
        "signals": Signals(
            user_in_to=True,
            thread_started_by_user=False,
            has_list_unsubscribe=False,
            one_click=False,
        ),
    }
    fields.update(overrides)
    return fields


def test_make_and_split_mail_id_round_trip() -> None:
    """A mail id is account:native and splits on the first colon.

    Returns:
        None.
    """
    assert make_mail_id("work", "abc") == "work:abc"
    assert split_mail_id("work:a:b") == ("work", "a:b")


def test_split_mail_id_rejects_missing_separator() -> None:
    """An id without a colon cannot be split.

    Returns:
        None.
    """
    with pytest.raises(ValueError):
        split_mail_id("abc")


def test_mail_item_accepts_matching_id() -> None:
    """A mail whose id matches its parts is valid.

    Returns:
        None.
    """
    assert MailItem(**_mail_fields()).native_id == "x"


def test_mail_item_rejects_id_mismatch() -> None:
    """A mail whose id differs from account_id:native_id is rejected.

    Returns:
        None.
    """
    with pytest.raises(ValidationError):
        MailItem(**_mail_fields(id="work:x", native_id="y"))


def test_mail_item_rejects_bad_account_id() -> None:
    """An account id outside the allowed pattern is rejected.

    Returns:
        None.
    """
    with pytest.raises(ValidationError):
        MailItem(**_mail_fields(id="Work!:x", account_id="Work!"))


def test_signals_without_unchecked_accounts_field_loads_empty() -> None:
    """Stored signals that predate `sent_unchecked_accounts` load with an empty list.

    Returns:
        None.
    """
    stored: str = (
        '{"user_in_to": true, "thread_started_by_user": false, '
        '"has_list_unsubscribe": false, "one_click": false}'
    )
    signals: Signals = Signals.model_validate_json(stored)
    assert signals.sent_unchecked_accounts == []
    assert signals.user_has_sent_to_sender is False
