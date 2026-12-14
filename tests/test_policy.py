"""Tests for the unsubscribe policy."""

from datetime import UTC, datetime

import pytest

from pigeon.policy import UnsubAction, evaluate_unsubscribe
from pigeon.swarm.schema import Category, Decision, MailItem, Signals, UnsubscribeInfo

T = 0.9


def make_mail(
    unsubscribe_info: UnsubscribeInfo | None | str = "default",
    sent: bool = False,
    sent_unchecked_accounts: list[str] | None = None,
) -> MailItem:
    """Build a mail with the given unsubscribe info.

    Args:
        unsubscribe_info: Unsubscribe info, None for none, or "default" for a one-click https link.
        sent: Whether the user has written to the sender.
        sent_unchecked_accounts: Ids of accounts whose Sent mail could not be checked.

    Returns:
        The mail item.
    """
    if unsubscribe_info == "default":
        unsubscribe_info = UnsubscribeInfo(https_url="https://x.test/u", one_click=True)
    return MailItem(
        id="work:m1",
        account_id="work",
        native_id="m1",
        thread_id="t1",
        from_name="Shop",
        from_addr="shop@x.test",
        to=["me@x.test"],
        cc=[],
        subject="Sale",
        date=datetime(2026, 1, 1, tzinfo=UTC),
        snippet="",
        body="",
        labels=[],
        list_unsubscribe=unsubscribe_info,
        signals=Signals(
            user_has_sent_to_sender=sent,
            sent_unchecked_accounts=sent_unchecked_accounts or [],
            user_in_to=True,
            thread_started_by_user=False,
            has_list_unsubscribe=unsubscribe_info is not None,
            one_click=bool(unsubscribe_info and unsubscribe_info.one_click),
        ),
    )


def make_decision(
    category: Category = Category.ad, triage: float = 0.95, verifier: float = 0.93
) -> Decision:
    """Build a decision with the given category and ad confidences.

    Args:
        category: The decision category.
        triage: The triage ad confidence.
        verifier: The verifier ad confidence.

    Returns:
        The decision.
    """
    return Decision(
        mail_id="work:m1", category=category, priority=10, flag_today=False, needs_reply=False,
        priority_reason="", summary="", triage_ad_confidence=triage,
        verifier_ad_confidence=verifier, delete_candidate=False,
    )


def test_all_four_pass_is_auto():
    assert evaluate_unsubscribe(make_mail(), make_decision(), T) == (UnsubAction.AUTO, [])


@pytest.mark.parametrize(
    ("mail", "decision", "reason"),
    [
        (
            make_mail(UnsubscribeInfo(https_url="https://x.test/u")),
            make_decision(),
            "no one-click or mailto unsubscribe",
        ),
        (make_mail(sent=True), make_decision(), "user has written to this sender"),
        (make_mail(), make_decision(triage=0.85), "triage confidence 0.85 < 0.9"),
        (make_mail(), make_decision(verifier=0.8), "verifier confidence 0.80 < 0.9"),
    ],
)
def test_each_check_failing_goes_to_approval(mail, decision, reason):
    assert evaluate_unsubscribe(mail, decision, T) == (UnsubAction.APPROVAL, [reason])


def test_get_only_goes_to_approval():
    mail = make_mail(UnsubscribeInfo(https_url="https://x.test/u", one_click=False))
    action, reasons = evaluate_unsubscribe(mail, make_decision(), T)
    assert action == UnsubAction.APPROVAL
    assert len(reasons) == 1


def test_mailto_only_can_be_auto():
    mail = make_mail(UnsubscribeInfo(mailto="mailto:u@x.test"))
    assert evaluate_unsubscribe(mail, make_decision(), T) == (UnsubAction.AUTO, [])


def test_no_header_is_none():
    assert evaluate_unsubscribe(make_mail(None), make_decision(), T) == (
        UnsubAction.NONE,
        ["no List-Unsubscribe header"],
    )


def test_verifier_missing_goes_to_approval():
    assert evaluate_unsubscribe(make_mail(), make_decision(verifier=None), T) == (
        UnsubAction.APPROVAL,
        ["verifier confidence missing"],
    )


def test_threshold_boundary():
    d = make_decision(triage=0.9, verifier=0.9)
    assert evaluate_unsubscribe(make_mail(), d, T) == (UnsubAction.AUTO, [])


def test_non_ad_is_none():
    d = make_decision(category=Category.work, triage=0.1, verifier=None)
    assert evaluate_unsubscribe(make_mail(), d, T) == (UnsubAction.NONE, [])


def test_candidate_by_triage_confidence_alone():
    d = make_decision(category=Category.newsletter, triage=0.5, verifier=0.95)
    action, reasons = evaluate_unsubscribe(make_mail(), d, T)
    assert action == UnsubAction.APPROVAL
    assert reasons == ["triage confidence 0.50 < 0.9"]


def test_mailto_domain_mismatch_goes_to_approval():
    mail = make_mail(UnsubscribeInfo(mailto="mailto:victim@other.org?subject=hi"))
    mail.from_addr = "shop@brand.com"
    assert evaluate_unsubscribe(mail, make_decision(), T) == (
        UnsubAction.APPROVAL,
        ["mailto domain differs from sender"],
    )


def test_mailto_same_registrable_domain_auto():
    mail = make_mail(UnsubscribeInfo(mailto="mailto:unsub@List.Brand.com"))
    mail.from_addr = "deals@news.brand.com"
    assert evaluate_unsubscribe(mail, make_decision(), T) == (UnsubAction.AUTO, [])


def test_one_click_passes_even_with_foreign_mailto():
    info = UnsubscribeInfo(
        https_url="https://x.test/u", mailto="mailto:a@other.org", one_click=True
    )
    assert evaluate_unsubscribe(make_mail(info), make_decision(), T) == (UnsubAction.AUTO, [])


def test_unchecked_account_blocks_auto_with_reason() -> None:
    """An account whose Sent mail was not checked forces approval with a clear reason.

    Returns:
        None.
    """
    mail: MailItem = make_mail(sent_unchecked_accounts=["home"])
    assert evaluate_unsubscribe(mail, make_decision(), T) == (
        UnsubAction.APPROVAL,
        ["sent mail of account home could not be checked"],
    )


def test_each_unchecked_account_gets_a_reason() -> None:
    """Every unchecked account adds its own reason next to the other failing checks.

    Returns:
        None.
    """
    mail: MailItem = make_mail(sent_unchecked_accounts=["home", "work"])
    action: UnsubAction
    reasons: list[str]
    action, reasons = evaluate_unsubscribe(mail, make_decision(verifier=0.8), T)
    assert action == UnsubAction.APPROVAL
    assert reasons == [
        "sent mail of account home could not be checked",
        "sent mail of account work could not be checked",
        "verifier confidence 0.80 < 0.9",
    ]


def test_non_candidate_with_unchecked_account_stays_none() -> None:
    """A mail that is not an ad candidate is unaffected by unchecked accounts.

    Returns:
        None.
    """
    mail: MailItem = make_mail(sent_unchecked_accounts=["home"])
    decision: Decision = make_decision(category=Category.other, triage=0.1, verifier=0.1)
    assert evaluate_unsubscribe(mail, decision, T)[0] == UnsubAction.NONE
