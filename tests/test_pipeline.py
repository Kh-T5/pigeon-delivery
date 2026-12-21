"""Tests for the fetch, decide, apply and approvals pipeline."""

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pigeon.config import Settings
from pigeon.pipeline import (
    FetchResult,
    RunInProgress,
    RunSummary,
    fetch_for_run,
    fetch_window,
    fill_sent_signals,
    resolve_approval,
    run_pipeline,
    start_of_local_day,
)
from pigeon.providers.base import MailProvider
from pigeon.store import Approval, RunRecord, Store
from pigeon.swarm.run import ParsedBatch, SwarmAccountError
from pigeon.swarm.schema import Category, Decision, MailItem

FIXTURE = Path(__file__).parent / "fixtures" / "inbox.json"
NOW = datetime(2026, 12, 8, 18, tzinfo=UTC)


def load_mails() -> list[MailItem]:
    """Load the fixture mails.

    Returns:
        The mails.
    """
    return [MailItem.model_validate(raw_mail) for raw_mail in json.loads(FIXTURE.read_text())]


def make_decision(
    mail_id: str,
    category: Category,
    priority: int = 10,
    flag: bool = False,
    ad_confidence: float = 0.0,
    verifier_confidence: float | None = None,
    delete: str | None = None,
) -> Decision:
    """Build a decision with the given category and flags.

    Args:
        mail_id: Account-scoped mail id.
        category: Decision category.
        priority: Decision priority.
        flag: Whether the decision flags the mail.
        ad_confidence: Triage ad confidence.
        verifier_confidence: Verifier ad confidence.
        delete: Delete reason, or None.

    Returns:
        The decision.
    """
    return Decision(
        mail_id=mail_id,
        category=category,
        priority=priority,
        flag_today=flag,
        needs_reply=flag,
        priority_reason="r",
        summary="s",
        triage_ad_confidence=ad_confidence,
        verifier_ad_confidence=verifier_confidence,
        delete_candidate=delete is not None,
        delete_reason=delete,
    )


CANNED = {
    "work:m01": make_decision("work:m01", Category.work, 90, True),
    "work:m02": make_decision("work:m02", Category.work, 85, True),
    "work:m03": make_decision("work:m03", Category.personal, 60),
    "work:m04": make_decision("work:m04", Category.transactional),
    "work:m05": make_decision("work:m05", Category.transactional),
    "work:m06": make_decision("work:m06", Category.notification, delete="stale build notification"),
    "home:m07": make_decision("home:m07", Category.notification),
    "home:m08": make_decision("home:m08", Category.newsletter, ad_confidence=0.1),
    "home:m09": make_decision(
        "home:m09", Category.ad, ad_confidence=0.97, verifier_confidence=0.95
    ),
    "home:m10": make_decision(
        "home:m10", Category.ad, ad_confidence=0.97, verifier_confidence=0.95
    ),
    "home:m11": make_decision(
        "home:m11", Category.ad, ad_confidence=0.97, verifier_confidence=0.95
    ),
    "home:m12": make_decision(
        "home:m12", Category.ad, ad_confidence=0.97, verifier_confidence=0.95
    ),
}


class FakeSwarm:
    """Swarm fake returning canned decisions, with configurable failures."""

    def __init__(
        self,
        skip: Iterable[str] = (),
        fail_on_call: int | None = None,
        account_error_on_call: int | None = None,
        cost_cents_per_call: int = 0,
    ) -> None:
        """Create the fake swarm with its canned failures and cost.

        Args:
            skip: Mail ids the swarm leaves undecided.
            fail_on_call: Number of the call that raises a generic error.
            account_error_on_call: Number of the call that raises an account error.
            cost_cents_per_call: List cost reported for each call, in cents.

        Returns:
            None.
        """
        self.skip: set[str] = set(skip)
        self.calls: list[list[str]] = []
        self.fail_on_call: int | None = fail_on_call
        self.account_error_on_call: int | None = account_error_on_call
        self.cost_cents_per_call: int = cost_cents_per_call

    def last_list_cost_cents(self) -> int:
        """Return the configured cost of the last call, also after a call that raised.

        Returns:
            The cost in cents.
        """
        return self.cost_cents_per_call

    def run_batch(self, mails: list[MailItem]) -> ParsedBatch:
        """Return the canned decisions of a batch, or raise as configured.

        Args:
            mails: Mails involved.

        Returns:
            The parsed batch.

        Raises:
            RuntimeError: On the call configured through `fail_on_call`.
            SwarmAccountError: On the call configured through `account_error_on_call`.
        """
        self.calls.append([mail.id for mail in mails])
        if self.fail_on_call == len(self.calls):
            raise RuntimeError("boom")
        if self.account_error_on_call == len(self.calls):
            raise SwarmAccountError("Your credit balance is too low")
        decisions: list[Decision] = [CANNED[mail.id] for mail in mails if mail.id not in self.skip]
        return ParsedBatch(
            decisions=decisions,
            digest=f"digest{len(self.calls)}",
            undecided={mail.id for mail in mails} & self.skip,
        )


class FakeProvider:
    """Hand-written provider fake that records every call.

    Attributes:
        account_id: Account served by this provider.
        calls: Calls received by this provider, as tuples.
        shared_calls: Calls received by every provider of the fleet, in order.
        fetch_calls: Pairs of look-back hours and maximum results of each fetch.
        mails: Mails returned by `fetch_recent`.
        fetch_error: Exception raised by `fetch_recent` when set.
        sent_to: Addresses this account has sent to.
        sent_error: Exception raised by `has_sent_to` when set.
        sent_lookups: Addresses passed to `has_sent_to`, in order.
        prepare_error: Exception raised by `prepare` when set.
        trash_ok: Outcome returned by `trash`.
        trash_hook: Called with the mail before `trash` records its call.
        label_hook: Called with the mail before `label_category` records its call.
    """

    def __init__(self, account_id: str, store: Store, shared_calls: list[tuple]) -> None:
        """Build a provider with no failures configured.

        Args:
            account_id: Account served by this provider.
            store: Store updated when a sender is unsubscribed.
            shared_calls: List shared by the fleet that records calls in order.
        """
        self.account_id: str = account_id
        self.store: Store = store
        self.calls: list[tuple] = []
        self.shared_calls: list[tuple] = shared_calls
        self.fetch_calls: list[tuple[int, int]] = []
        self.mails: list[MailItem] = []
        self.fetch_error: Exception | None = None
        self.sent_to: set[str] = set()
        self.sent_error: Exception | None = None
        self.sent_lookups: list[str] = []
        self.prepare_error: Exception | None = None
        self.trash_ok: bool = True
        self.trash_hook: Callable[[MailItem], None] | None = None
        self.label_hook: Callable[[MailItem], None] | None = None

    def record(self, call: tuple) -> None:
        """Record a call on this provider and on the fleet.

        Args:
            call: The call as a tuple.

        Returns:
            None.
        """
        self.calls.append(call)
        self.shared_calls.append(call)

    def fetch_recent(self, lookback_hours: int, max_results: int) -> list[MailItem]:
        """Record the fetch window and return the configured mails.

        Args:
            lookback_hours: Requested look-back.
            max_results: Requested maximum.

        Returns:
            The configured mails.

        Raises:
            Exception: The configured fetch error.
        """
        self.fetch_calls.append((lookback_hours, max_results))
        if self.fetch_error is not None:
            raise self.fetch_error
        return list(self.mails)

    def has_sent_to(self, address: str) -> bool:
        """Tell whether the account sent to an address.

        Args:
            address: Address to look up.

        Returns:
            True when the address is configured as sent to.

        Raises:
            Exception: The configured sent error.
        """
        self.sent_lookups.append(address)
        if self.sent_error is not None:
            raise self.sent_error
        return address in self.sent_to

    def prepare(self) -> None:
        """Record a prepare call.

        Returns:
            None.

        Raises:
            Exception: The configured prepare error.
        """
        if self.prepare_error is not None:
            raise self.prepare_error
        self.record(("prepare", self.account_id))

    def label_category(self, mail: MailItem, category: Category) -> bool:
        """Record a label call.

        Args:
            mail: Mail being labelled.
            category: Category label requested.

        Returns:
            Always True.
        """
        if self.label_hook is not None:
            self.label_hook(mail)
        self.record(("label", mail.id))
        return True

    def flag_important(self, mail: MailItem) -> bool:
        """Record a flag call.

        Args:
            mail: Mail being flagged.

        Returns:
            Always True.
        """
        self.record(("flag", mail.id))
        return True

    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool:
        """Record an unsubscribe call and mark the sender unsubscribed.

        Args:
            mail: The mail the call is about.
            allow_get: Whether a GET fallback is allowed.

        Returns:
            Always True.
        """
        self.record(("unsub", mail.id, allow_get))
        self.store.mark_unsubscribed(mail.account_id, mail.from_addr)
        return True

    def trash(self, mail: MailItem) -> bool:
        """Record a trash call.

        Args:
            mail: Mail being trashed.

        Returns:
            The configured trash outcome.
        """
        if self.trash_hook is not None:
            self.trash_hook(mail)
        self.record(("trash", mail.id))
        return self.trash_ok

    def create_draft(self, reply_to: MailItem, body: str) -> str | None:
        """Return a fixed draft id.

        Args:
            reply_to: Mail being answered.
            body: Reply body.

        Returns:
            A fixed id.
        """
        return "draft"


class Fleet(dict):
    """The two fake providers `work` and `home`, sharing one call list.

    Attributes:
        calls: Every call received by any provider, in order.
    """

    def __init__(self, store: Store, trash_ok: bool = True) -> None:
        """Build the `work` and `home` providers.

        Args:
            store: Store updated when a sender is unsubscribed.
            trash_ok: Outcome returned by every `trash`.
        """
        super().__init__()
        self.calls: list[tuple] = []
        for account_id in ("work", "home"):
            provider: FakeProvider = FakeProvider(account_id, store, self.calls)
            provider.trash_ok = trash_ok
            self[account_id] = provider

    def lookup(self, account_id: str) -> MailProvider:
        """Return the provider of an account, like `Deps.provider_for`.

        Args:
            account_id: Account identifier.

        Returns:
            The provider.
        """
        return self[account_id]


def load_fetch(synced: tuple[str, ...] = ("work", "home")) -> FetchResult:
    """Build the fetch result of the fixture mails.

    Args:
        synced: Accounts reported as fetched successfully.

    Returns:
        The fetch result without errors.
    """
    return FetchResult(
        mails=load_mails(), synced={account_id: NOW for account_id in synced}, errors={}
    )


def empty_fetch() -> FetchResult:
    """Build a fetch result without mails, accounts or errors.

    Returns:
        The empty fetch result.
    """
    return FetchResult(mails=[], synced={}, errors={})


@pytest.fixture(autouse=True)
def run_from_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each test from its temporary directory, so a default `dry_runs/` never lands in the repo.

    Args:
        tmp_path: Pytest temporary directory for the test.
        monkeypatch: Pytest fixture used to change the working directory.

    Returns:
        None.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    """Build a store on a temporary file.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        The store.
    """
    return Store(tmp_path / "p.db")


def kinds(store: Store) -> list[tuple[str, str]]:
    """List the pending approvals as sorted (mail id, kind) pairs.

    Args:
        store: The store fixture.

    Returns:
        The pairs.
    """
    return sorted((approval.mail_id, approval.kind) for approval in store.list_approvals())


def test_dry_run_leaves_real_store_untouched(store: Store, tmp_path: Path) -> None:
    """A dry run writes everything to its own snapshot and nothing to the real store.

    Args:
        store: The real store, empty before the run.
        tmp_path: Pytest temporary directory holding the dry-run directory.

    Returns:
        None.
    """
    actions: Fleet = Fleet(store)
    summary: RunSummary = run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=actions,
        dry_run=True,
    )
    assert actions.calls == []
    assert summary.processed == 12 and summary.flagged == 2 and summary.auto_unsubscribed == 0
    assert summary.digest == "digest1"
    assert not store.has_any_mail()
    assert store.latest_run() is None
    assert store.list_approvals() == []
    assert store.list_actions() == []
    assert not store.is_decided("work:m01")
    dry_path: Path = Path(summary.dry_run_store)
    assert dry_path.is_file() and dry_path.parent == tmp_path / "dry_runs"
    dry_summary: Store = Store(dry_path)
    assert kinds(dry_summary) == [
        ("home:m11", "unsubscribe"),
        ("home:m12", "unsubscribe"),
        ("work:m06", "delete"),
    ]
    planned: list[Any] = [
        approval
        for approval in dry_summary.list_actions()
        if approval.detail == "dry-run: unsubscribe"
    ]
    assert {approval.mail_id for approval in planned} == {"home:m09", "home:m10"}
    assert dry_summary.latest_run().status == "ok"


def test_live_run_reports_no_dry_run_store(store: Store, tmp_path: Path) -> None:
    """A live run reports an empty dry-run store path and creates no dry-run directory.

    Args:
        store: The real store the live run writes to.
        tmp_path: Pytest temporary directory that must stay free of a dry-run directory.

    Returns:
        None.
    """
    summary: RunSummary = run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=Fleet(store),
        dry_run=False,
    )
    assert summary.dry_run_store == ""
    assert not (tmp_path / "dry_runs").exists()


def test_live_run_flags_and_auto_unsubscribes_only_gated(store: Store) -> None:
    """Live run flags and auto unsubscribes only gated.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    actions: Fleet = Fleet(store)
    summary: RunSummary = run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=actions,
        dry_run=False,
    )
    assert actions.calls[0] == ("prepare", "work")
    assert sorted(call[1] for call in actions.calls if call[0] == "unsub") == [
        "home:m09",
        "home:m10",
    ]
    assert sorted(call[1] for call in actions.calls if call[0] == "flag") == [
        "work:m01",
        "work:m02",
    ]
    assert sum(call[0] == "label" for call in actions.calls) == 12
    assert summary.auto_unsubscribed == 2 and summary.approvals_added == 3
    assert kinds(store) == [
        ("home:m11", "unsubscribe"),
        ("home:m12", "unsubscribe"),
        ("work:m06", "delete"),
    ]
    reasons: dict[Any, Any] = {
        approval.mail_id: approval.reasons for approval in store.list_approvals()
    }
    assert "user has written to this sender" in reasons["home:m12"]
    assert reasons["work:m06"] == ["stale build notification"]


def test_rerun_is_idempotent(store: Store) -> None:
    """Rerun is idempotent.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    actions: Fleet = Fleet(store)
    keyword_arguments: dict[str, object] = {
        "settings": Settings(),
        "fetch": load_fetch(),
        "swarm": FakeSwarm(),
        "store": store,
        "providers": actions,
        "dry_run": False,
    }
    run_pipeline(**keyword_arguments)
    before: int = len(actions.calls)
    summary: RunSummary = run_pipeline(**keyword_arguments)
    assert summary.processed == 0
    assert [call for call in actions.calls[before:] if call[0] != "prepare"] == []


def test_auto_with_already_unsubscribed_sender_is_skipped(store: Store) -> None:
    """A sender already unsubscribed in the mail's account is not unsubscribed again.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.mark_unsubscribed("home", "promo@dealzone.example.com")
    actions: Fleet = Fleet(store)
    run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=actions,
        dry_run=False,
    )
    assert [call[1] for call in actions.calls if call[0] == "unsub"] == ["home:m10"]
    assert any(
        action.mail_id == "home:m09" and action.status == "skipped"
        for action in store.list_actions()
    )


def test_undecided_mails_get_no_actions(store: Store) -> None:
    """Undecided mails get no actions.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    actions: Fleet = Fleet(store)
    summary: RunSummary = run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(skip={"work:m01", "home:m09"}),
        store=store,
        providers=actions,
        dry_run=False,
    )
    assert summary.undecided == 2 and summary.processed == 10
    assert not [
        call for call in actions.calls if len(call) > 1 and call[1] in {"work:m01", "home:m09"}
    ]
    assert not store.is_decided("work:m01")


def test_failed_batch_is_marked_undecided_and_run_is_partial(store: Store, tmp_path: Path) -> None:
    """Failed batch is marked undecided and run is partial.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    swarm: FakeSwarm = FakeSwarm(fail_on_call=1)
    summary: RunSummary = run_pipeline(
        settings=Settings(batch_size=6, dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=swarm,
        store=store,
        providers=None,
        dry_run=True,
    )
    assert len(swarm.calls) == 2
    assert summary.undecided == 6 and summary.processed == 6
    dry_summary: Store = Store(Path(summary.dry_run_store))
    assert dry_summary.latest_run().status == "partial"
    assert dry_summary.get_mail("work:m01") is not None and not dry_summary.is_decided("work:m01")


def _break_spend_ledger(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every spend ledger write of the store raise a database error.

    Args:
        store: The store whose `record_spend` is replaced.
        monkeypatch: Pytest fixture used to patch the store.

    Returns:
        None.
    """

    def failing_record_spend(run_id: str, dry_run: bool, list_cost_cents: int) -> None:
        """Raise a database error instead of writing the spend.

        Args:
            run_id: The run that spent the money.
            dry_run: Whether the run was a dry run.
            list_cost_cents: List cost of the batch, in cents.

        Returns:
            None.

        Raises:
            sqlite3.OperationalError: Always.
        """
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "record_spend", failing_record_spend)


def test_failing_spend_ledger_does_not_fail_a_successful_batch(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ledger write error leaves a successful run complete and still counts the cost.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to patch the store.

    Returns:
        None.
    """
    _break_spend_ledger(store, monkeypatch)
    swarm: FakeSwarm = FakeSwarm(cost_cents_per_call=7)
    summary: RunSummary = run_pipeline(
        settings=Settings(batch_size=6, dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=swarm,
        store=store,
        providers=None,
        dry_run=True,
    )
    dry_summary: Store = Store(Path(summary.dry_run_store))
    assert summary.processed == 12 and summary.undecided == 0
    assert summary.list_cost_cents == 7 * len(swarm.calls)
    assert dry_summary.latest_run().status == "ok"
    assert dry_summary.is_decided("work:m01")


def test_failing_spend_ledger_does_not_hide_the_batch_failure(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ledger write error does not replace the exception of a failed batch.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to patch the store.

    Returns:
        None.
    """
    _break_spend_ledger(store, monkeypatch)
    swarm: FakeSwarm = FakeSwarm(fail_on_call=1, cost_cents_per_call=7)
    summary: RunSummary = run_pipeline(
        settings=Settings(batch_size=6, dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=swarm,
        store=store,
        providers=None,
        dry_run=True,
    )
    dry_summary: Store = Store(Path(summary.dry_run_store))
    assert summary.undecided == 6 and summary.processed == 6
    assert summary.list_cost_cents == 7 * len(swarm.calls)
    assert dry_summary.latest_run().status == "partial"
    assert not dry_summary.is_decided("work:m01")


class CostReadFailingSwarm(FakeSwarm):
    """Swarm fake whose list cost read always raises."""

    def last_list_cost_cents(self) -> int:
        """Raise instead of reporting the list cost of the last call.

        Returns:
            Never returns normally.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("cost unavailable")


def test_failing_cost_read_counts_as_zero_and_run_completes(
    store: Store, tmp_path: Path
) -> None:
    """A cost read error leaves a successful run complete and counts the batch as free.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    swarm: CostReadFailingSwarm = CostReadFailingSwarm(cost_cents_per_call=7)
    summary: RunSummary = run_pipeline(
        settings=Settings(batch_size=6, dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=swarm,
        store=store,
        providers=None,
        dry_run=True,
    )
    dry_summary: Store = Store(Path(summary.dry_run_store))
    assert summary.processed == 12 and summary.undecided == 0
    assert summary.list_cost_cents == 0
    assert dry_summary.latest_run().status == "ok"


def _pending(store: Store, mail_id: str, kind: str) -> int:
    """Add a pending approval.

    Args:
        store: The store fixture.
        mail_id: Account-scoped mail id.
        kind: Approval kind.

    Returns:
        The approval id.
    """
    return store.add_approval(mail_id, kind, ["why"])


def test_approve_delete_trashes_and_marks_done(store: Store) -> None:
    """Approve delete trashes and marks done.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for mail in load_mails():
        store.upsert_mail(mail)
    actions: Fleet = Fleet(store)
    approval_id: int = _pending(store, "work:m06", "delete")
    approval: Approval = resolve_approval(store, actions.lookup, approval_id, True)
    assert approval.status == "done" and ("trash", "work:m06") in actions.calls
    with pytest.raises(ValueError):
        resolve_approval(store, actions.lookup, approval_id, True)


def test_approve_unsubscribe_allows_get(store: Store) -> None:
    """Approve unsubscribe allows get.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for mail in load_mails():
        store.upsert_mail(mail)
    actions: Fleet = Fleet(store)
    approval: Approval = resolve_approval(
        store, actions.lookup, _pending(store, "home:m11", "unsubscribe"), True
    )
    assert approval.status == "done" and ("unsub", "home:m11", True) in actions.calls


def test_approval_on_missing_mail_marks_failed(store: Store) -> None:
    """An approval fails when its action fails or its mail is missing from the store.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    actions: Fleet = Fleet(store, trash_ok=False)
    for mail in load_mails():
        store.upsert_mail(mail)
    known_approval_id: int = _pending(store, "work:m06", "delete")
    assert resolve_approval(store, actions.lookup, known_approval_id, True).status == "failed"
    missing_approval_id: int = _pending(store, "work:ghost", "delete")
    assert resolve_approval(store, actions.lookup, missing_approval_id, True).status == "failed"


def test_reject_marks_rejected(store: Store) -> None:
    """Reject marks rejected.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    actions: Fleet = Fleet(store)
    approval_id: int = _pending(store, "work:m06", "delete")
    assert resolve_approval(store, actions.lookup, approval_id, False).status == "rejected"
    assert actions.calls == []


def test_new_account_backfills_while_known_account_is_incremental(store: Store) -> None:
    """An account without a watermark backfills while a known account stays incremental.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.set_account_synced_at("home", NOW - timedelta(hours=3))
    fleet: Fleet = Fleet(store)
    fetch_for_run(fleet, store, Settings(lookback_hours=24, backfill_max=77), now=NOW)
    assert fleet["home"].fetch_calls == [(24, 500)]
    assert fleet["work"].fetch_calls == [(720, 77)]


def test_failed_account_does_not_block_others(store: Store) -> None:
    """One provider raising is reported while the other account is fetched.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    fleet["work"].mails = [load_mails()[0]]
    fleet["home"].fetch_error = RuntimeError("down")
    result: FetchResult = fetch_for_run(fleet, store, Settings(), now=NOW)
    assert [mail.id for mail in result.mails] == ["work:m01"]
    assert result.errors == {"home": "RuntimeError: down"}
    assert result.synced == {"work": NOW}


def test_unavailable_accounts_reported_as_errors(store: Store) -> None:
    """Accounts the caller could not build are merged into the errors.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    del fleet["home"]
    result: FetchResult = fetch_for_run(
        fleet, store, Settings(), now=NOW, unavailable={"home": "AuthRequired: run auth"}
    )
    assert result.errors == {"home": "AuthRequired: run auth"}
    assert set(result.synced) == {"work"}


def test_sent_signal_true_if_any_account_sent(store: Store) -> None:
    """The sent signal is true when only another account sent to the sender.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    fleet["home"].sent_to = {"dana@acme-corp.example.com"}
    mails: list[MailItem] = load_mails()[:2]
    fill_sent_signals(mails, fleet)
    assert [mail.signals.user_has_sent_to_sender for mail in mails] == [True, False]


def test_sent_lookup_error_marks_account_unchecked(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    """A provider that raises is logged and listed as unchecked, never as a sent-to hit.

    Args:
        store: The store fixture.
        caplog: Pytest log capture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    fleet["work"].sent_error = RuntimeError("imap down")
    mails: list[MailItem] = load_mails()[:1]
    fill_sent_signals(mails, fleet)
    assert mails[0].signals.user_has_sent_to_sender is False
    assert mails[0].signals.sent_unchecked_accounts == ["work"]
    assert "sent lookup failed for account work" in caplog.text


def test_failed_fetch_account_is_never_asked_for_sent_signal(store: Store) -> None:
    """An account whose fetch failed is not queried and is listed as unchecked.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    fleet["home"].fetch_error = RuntimeError("imap down")
    fleet["work"].mails = load_mails()[:2]
    result: FetchResult = fetch_for_run(fleet, store, Settings(), now=NOW)
    assert "home" in result.errors
    assert fleet["home"].sent_lookups == []
    assert len(fleet["work"].sent_lookups) == 2
    assert [mail.signals.user_has_sent_to_sender for mail in result.mails] == [False, False]
    assert [mail.signals.sent_unchecked_accounts for mail in result.mails] == [["home"], ["home"]]


def test_positive_hit_in_healthy_account_wins_over_unchecked(store: Store) -> None:
    """A checked account that reports a sent mail clears the unchecked list.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    fleet["home"].fetch_error = RuntimeError("imap down")
    fleet["work"].mails = load_mails()[:2]
    fleet["work"].sent_to = {"dana@acme-corp.example.com"}
    result: FetchResult = fetch_for_run(fleet, store, Settings(), now=NOW)
    by_sender: dict[str, MailItem] = {mail.from_addr: mail for mail in result.mails}
    hit: MailItem = by_sender["dana@acme-corp.example.com"]
    assert hit.signals.user_has_sent_to_sender is True
    assert hit.signals.sent_unchecked_accounts == []
    others: list[MailItem] = [mail for mail in result.mails if mail is not hit]
    assert all(mail.signals.user_has_sent_to_sender is False for mail in others)
    assert all(mail.signals.sent_unchecked_accounts == ["home"] for mail in others)


def test_unavailable_account_is_listed_as_unchecked(store: Store) -> None:
    """An account that could not be built is listed as unchecked.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    del fleet["home"]
    fleet["work"].mails = load_mails()[:1]
    result: FetchResult = fetch_for_run(
        fleet, store, Settings(), now=NOW, unavailable={"home": "AuthRequired: run auth"}
    )
    assert result.mails[0].signals.user_has_sent_to_sender is False
    assert result.mails[0].signals.sent_unchecked_accounts == ["home"]


def test_raising_provider_is_asked_once_across_many_senders(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    """A provider that raises is called once; every later sender lists it as unchecked.

    Args:
        store: The store fixture.
        caplog: Pytest log capture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    fleet["work"].sent_error = RuntimeError("imap down")
    template: MailItem = load_mails()[0]
    mails: list[MailItem] = [
        template.model_copy(
            deep=True, update={"id": f"m{index}", "from_addr": f"s{index}@x.example"}
        )
        for index in range(50)
    ]
    fill_sent_signals(mails, fleet)
    assert len(fleet["work"].sent_lookups) == 1
    assert all(mail.signals.sent_unchecked_accounts == ["work"] for mail in mails)
    assert not any(mail.signals.user_has_sent_to_sender for mail in mails)
    assert caplog.text.count("sent lookup failed for account work") == 1


def test_fetch_window_covers_gap_since_last_sync() -> None:
    """The look-back widens to the gap since the watermark, capped at a month.

    Returns:
        None.
    """
    watermark: datetime = datetime(2026, 12, 1, 7, tzinfo=UTC)
    settings: Settings = Settings(lookback_hours=24)
    assert fetch_window(watermark, settings, watermark + timedelta(hours=50)) == (
        "incremental",
        50,
        500,
    )
    assert fetch_window(watermark, settings, watermark + timedelta(hours=3))[1] == 24
    assert fetch_window(watermark, settings, watermark + timedelta(days=90))[1] == 720
    assert fetch_window(None, Settings(backfill_max=50), NOW) == ("backfill", 720, 50)


def _dry_then_live(store: Store, tmp_path: Path) -> tuple[FakeSwarm, Fleet, RunSummary]:
    """Run a dry run then a live run over the same mails.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        The swarm, the providers and the live run summary.
    """
    swarm, actions = FakeSwarm(), Fleet(store)
    settings: Settings = Settings(dry_run_dir=tmp_path / "dry_runs")
    keyword_arguments: dict[str, object] = {
        "settings": settings,
        "fetch": load_fetch(),
        "swarm": swarm,
        "store": store,
    }
    run_pipeline(**keyword_arguments, providers=actions, dry_run=True)
    live: RunSummary = run_pipeline(**keyword_arguments, providers=actions, dry_run=False)
    return swarm, actions, live


def test_dry_run_then_live_applies_actions(store: Store, tmp_path: Path) -> None:
    """Dry run then live applies actions.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    swarm, actions, live = _dry_then_live(store, tmp_path)
    assert len(swarm.calls) == 2
    assert sorted(call[1] for call in actions.calls if call[0] == "flag") == [
        "work:m01",
        "work:m02",
    ]
    assert sorted(call[1] for call in actions.calls if call[0] == "unsub") == [
        "home:m09",
        "home:m10",
    ]
    assert live.auto_unsubscribed == 2
    assert kinds(store) == [
        ("home:m11", "unsubscribe"),
        ("home:m12", "unsubscribe"),
        ("work:m06", "delete"),
    ]
    assert store.list_unapplied_decisions() == []


def test_live_run_does_not_reapply(store: Store, tmp_path: Path) -> None:
    """Live run does not reapply.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    _, actions, _ = _dry_then_live(store, tmp_path)
    before: int = len(actions.calls)
    run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=actions,
        dry_run=False,
    )
    assert [call for call in actions.calls[before:] if call[0] != "prepare"] == []


def test_resolved_approval_not_recreated_by_live_run(store: Store) -> None:
    """A rejected approval is not recreated when unapplied decisions are applied again.

    Unapplied decisions only remain after a live run that crashed mid-apply, so the test
    simulates that by clearing the applied flag after a live run.

    Args:
        store: The real store.

    Returns:
        None.
    """
    actions: Fleet = Fleet(store)
    keyword_arguments: dict[str, object] = {
        "settings": Settings(),
        "fetch": load_fetch(),
        "swarm": FakeSwarm(),
        "store": store,
    }
    run_pipeline(**keyword_arguments, providers=actions, dry_run=False)
    for approval in store.list_approvals():
        resolve_approval(store, actions.lookup, approval.id, False)
    store.db.execute("UPDATE decisions SET applied = 0")
    store.db.commit()
    live: RunSummary = run_pipeline(**keyword_arguments, providers=actions, dry_run=False)
    assert store.list_approvals() == []
    assert live.approvals_added == 0


def test_digest_not_blank_after_rerun(store: Store) -> None:
    """Digest not blank after rerun.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    keyword_arguments: dict[str, object] = {
        "settings": Settings(),
        "fetch": load_fetch(),
        "swarm": FakeSwarm(),
        "store": store,
    }
    run_pipeline(**keyword_arguments, providers=Fleet(store), dry_run=False)
    summary: RunSummary = run_pipeline(**keyword_arguments, providers=Fleet(store), dry_run=False)
    assert summary.digest == "No new mail since the last run."
    assert store.latest_run().digest == "No new mail since the last run."


def test_all_undecided_batch_marks_partial(store: Store) -> None:
    """All undecided batch marks partial.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    ids: set[str] = {mail.id for mail in load_mails()}
    summary: RunSummary = run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(skip=ids),
        store=store,
        providers=Fleet(store),
        dry_run=False,
    )
    assert summary.undecided == 12
    assert store.latest_run().status == "partial"


def test_partial_live_run_still_advances_watermarks(store: Store) -> None:
    """Partial live run still advances watermarks.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(skip={"work:m01"}),
        store=store,
        providers=Fleet(store),
        dry_run=False,
    )
    assert store.latest_run().status == "partial"
    assert store.get_account_synced_at("work") == NOW


def test_undecided_mails_retried_next_run(store: Store) -> None:
    """Undecided mails retried next run.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    keyword_arguments: dict[str, object] = {
        "settings": Settings(),
        "store": store,
        "providers": Fleet(store),
        "dry_run": False,
    }
    run_pipeline(
        **keyword_arguments, fetch=load_fetch(), swarm=FakeSwarm(skip={"work:m01", "work:m03"})
    )
    swarm: FakeSwarm = FakeSwarm()
    summary: RunSummary = run_pipeline(**keyword_arguments, fetch=empty_fetch(), swarm=swarm)
    assert swarm.calls == [["work:m03", "work:m01"]]
    assert summary.processed == 2 and store.is_decided("work:m01")


def test_double_approve_runs_action_once(store: Store) -> None:
    """Double approve runs action once.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for stored_mail in load_mails():
        store.upsert_mail(stored_mail)

    actions: Fleet = Fleet(store)
    actions["work"].trash_hook = lambda mail: time.sleep(0.05)
    approval_id: int = _pending(store, "work:m06", "delete")
    results: list[Any] = []

    def approve() -> None:
        """Approve the delete approval and record the outcome.

        Returns:
            None.
        """
        try:
            results.append(resolve_approval(store, actions.lookup, approval_id, True).status)
        except ValueError:
            results.append("not pending")

    threads: list[threading.Thread] = [threading.Thread(target=approve) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [call for call in actions.calls if call[0] == "trash"] == [("trash", "work:m06")]
    assert sorted(results) == ["done", "not pending"]


def test_approve_action_exception_marks_failed(store: Store) -> None:
    """Approve action exception marks failed.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for stored_mail in load_mails():
        store.upsert_mail(stored_mail)

    def broken(mail: MailItem) -> None:
        """Raise on every trash call.

        Args:
            mail: The mail being trashed.

        Returns:
            None.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("no gmail")

    fleet: Fleet = Fleet(store)
    fleet["work"].trash_hook = broken
    approval_id: int = _pending(store, "work:m06", "delete")
    with pytest.raises(RuntimeError):
        resolve_approval(store, fleet.lookup, approval_id, True)
    assert store.get_approval(approval_id).status == "failed"


def test_refuses_when_run_in_progress(store: Store, tmp_path: Path) -> None:
    """Refuses when run in progress.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    store.start_run(dry_run=False)
    swarm: FakeSwarm = FakeSwarm()
    with pytest.raises(RunInProgress):
        run_pipeline(
            settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
            fetch=load_fetch(),
            swarm=swarm,
            store=store,
            providers=None,
            dry_run=True,
        )
    assert swarm.calls == []
    assert store.has_running_run()


def test_stale_running_run_is_ignored(store: Store) -> None:
    """Stale running run is ignored.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    from datetime import UTC, datetime, timedelta

    run: str = store.start_run(dry_run=False)
    old: str = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    store.db.execute("UPDATE runs SET started_at=? WHERE id=?", (old, run))
    assert not store.has_running_run()


def test_cli_run_refuses_when_run_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cli run refuses when run in progress.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to patch the environment.

    Returns:
        None.
    """
    from pigeon.cli import main

    database_path: Path = tmp_path / "cli.db"
    Store(database_path).start_run(dry_run=False)
    monkeypatch.setenv("PIGEON_DB_PATH", str(database_path))
    monkeypatch.setattr(
        "pigeon.cli.build_providers", lambda *arguments: pytest.fail("must not touch Gmail")
    )
    with pytest.raises(SystemExit) as exit_info:
        main(["run"])
    assert "run already in progress" in str(exit_info.value.code)


def test_dry_run_keeps_only_newest_stores(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three dry runs with `dry_run_keep=2` leave only the two newest snapshot files.

    Args:
        store: The real store, which dry runs must not change.
        tmp_path: Pytest temporary directory holding the dry-run directory.
        monkeypatch: Pytest fixture used to give each dry run a known timestamp.

    Returns:
        None.
    """
    stamps: Iterator[str] = iter(["20261201T000000Z", "20261202T000000Z", "20261203T000000Z"])
    monkeypatch.setattr("pigeon.pipeline.dry_run_stamp", lambda: next(stamps))
    dry_run_directory: Path = tmp_path / "dry_runs"
    settings: Settings = Settings(dry_run_dir=dry_run_directory, dry_run_keep=2)
    written: list[Path] = []
    for _ in range(3):
        summary: RunSummary = run_pipeline(
            settings=settings,
            fetch=load_fetch(),
            swarm=FakeSwarm(),
            store=store,
            providers=None,
            dry_run=True,
        )
        written.append(Path(summary.dry_run_store))
    remaining: list[str] = sorted(
        path.name.split("-")[0] for path in dry_run_directory.glob("*.db")
    )
    assert remaining == ["20261202T000000Z", "20261203T000000Z"]
    assert not written[0].exists()
    assert written[2].is_file()


def test_dry_run_on_populated_store_skips_decided_mails(store: Store, tmp_path: Path) -> None:
    """A dry run starts from the real store, so mails already decided there are skipped.

    Args:
        store: The real store, populated by a live run first.
        tmp_path: Pytest temporary directory holding the dry-run directory.

    Returns:
        None.
    """
    run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=Fleet(store),
        dry_run=False,
    )
    swarm: FakeSwarm = FakeSwarm()
    summary: RunSummary = run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=swarm,
        store=store,
        providers=Fleet(store),
        dry_run=True,
    )
    assert swarm.calls == []
    assert summary.processed == 0
    assert summary.digest == "No new mail since the last run."
    assert Path(summary.dry_run_store).is_file()


def test_account_error_stops_run_and_marks_rest_undecided(store: Store, tmp_path: Path) -> None:
    """Account error stops run and marks rest undecided.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    swarm: FakeSwarm = FakeSwarm(account_error_on_call=2)
    summary: RunSummary = run_pipeline(
        settings=Settings(batch_size=5, dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=swarm,
        store=store,
        providers=Fleet(store),
        dry_run=False,
    )
    assert len(swarm.calls) == 2
    assert summary.processed == 5 and summary.undecided == 7
    assert [mail.id for mail in load_mails() if not store.is_decided(mail.id)] == [
        mail.id for mail in load_mails()[5:]
    ]
    assert summary.digest.startswith("Run stopped: ")
    assert "credit balance is too low" in summary.digest
    run: RunRecord | None = store.latest_run()
    assert run.status == "failed" and run.digest == summary.digest
    assert summary.status == "failed"


def test_account_error_on_first_batch_sends_no_further_batch(store: Store, tmp_path: Path) -> None:
    """Account error on first batch sends no further batch.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    swarm: FakeSwarm = FakeSwarm(account_error_on_call=1)
    summary: RunSummary = run_pipeline(
        settings=Settings(batch_size=5, dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=swarm,
        store=store,
        providers=None,
        dry_run=True,
    )
    assert len(swarm.calls) == 1
    assert summary.processed == 0 and summary.undecided == 12
    assert Store(Path(summary.dry_run_store)).latest_run().status == "failed"


def test_fetch_for_run_logs_window_and_count(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    """Fetch for run logs window and count.

    Args:
        store: The store fixture.
        caplog: Pytest log capture.

    Returns:
        None.
    """
    caplog.set_level(logging.INFO, logger="pigeon")
    fetch_for_run(Fleet(store), store, Settings(backfill_max=77), now=NOW)
    assert "fetching mails: backfill, last 720 hours, at most 77 (account work)" in caplog.text
    assert "fetched 0 mails in" in caplog.text


def test_run_logs_batch_progress(
    store: Store, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Run logs batch progress.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.
        caplog: Pytest log capture.

    Returns:
        None.
    """
    caplog.set_level(logging.INFO, logger="pigeon")
    run_pipeline(
        settings=Settings(batch_size=5, dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=None,
        dry_run=True,
    )
    assert "batch 1/3 started (5 mails)" in caplog.text
    assert "batch 1/3 finished in" in caplog.text and ": 5 decided, 0 undecided" in caplog.text
    assert "batch 3/3 started (2 mails)" in caplog.text
    assert "batch 3/3 finished in" in caplog.text


AUTH_ERROR = "AuthRequired: run `pigeon accounts auth home` first"


def work_only_fetch() -> FetchResult:
    """Build a fetch result with the work mails and a failed home account.

    Returns:
        The fetch result.
    """
    return FetchResult(
        mails=[mail for mail in load_mails() if mail.account_id == "work"],
        synced={"work": NOW},
        errors={"home": AUTH_ERROR},
    )


def test_run_with_account_error_is_partial(store: Store) -> None:
    """A failed account makes the run partial and is named in the summary and the digest.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    summary: RunSummary = run_pipeline(
        settings=Settings(),
        fetch=work_only_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=Fleet(store),
        dry_run=False,
    )
    assert summary.accounts == {"work": "ok", "home": AUTH_ERROR}
    assert summary.status == "partial"
    assert store.latest_run().status == "partial"
    assert summary.digest.endswith(f"Accounts with problems: home ({AUTH_ERROR})")


def test_live_run_sets_watermark_only_for_fetched_accounts(store: Store) -> None:
    """Only the accounts fetched successfully get a new watermark.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    run_pipeline(
        settings=Settings(),
        fetch=work_only_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=Fleet(store),
        dry_run=False,
    )
    assert store.get_account_synced_at("work") == NOW
    assert store.get_account_synced_at("home") is None


def test_dry_run_never_sets_watermark(store: Store, tmp_path: Path) -> None:
    """A dry run leaves the watermarks of the real store alone.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory holding the dry-run directory.

    Returns:
        None.
    """
    summary: RunSummary = run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=Fleet(store),
        dry_run=True,
    )
    assert store.get_account_synced_at("work") is None
    assert Store(Path(summary.dry_run_store)).get_account_synced_at("work") is None


def test_actions_go_to_owning_provider(store: Store) -> None:
    """Each decision is applied through the provider of the mail's account.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=fleet,
        dry_run=False,
    )
    assert ("label", "work:m01") in fleet["work"].calls
    assert ("label", "work:m01") not in fleet["home"].calls
    assert ("unsub", "home:m09", False) in fleet["home"].calls
    assert not [call for call in fleet["work"].calls if call[0] == "unsub"]


def test_missing_provider_leaves_decision_unapplied_then_replays(store: Store) -> None:
    """A decision whose account is unavailable stays unapplied and is applied later.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    partial_fleet: Fleet = Fleet(store)
    del partial_fleet["home"]
    run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=partial_fleet,
        dry_run=False,
    )
    unapplied: set[str] = {mail.id for mail, _ in store.list_unapplied_decisions()}
    assert unapplied == {mail.id for mail in load_mails() if mail.account_id == "home"}
    assert any(
        action.mail_id == "home:m09" and action.detail == "account home not available"
        for action in store.list_actions()
    )
    full_fleet: Fleet = Fleet(store)
    run_pipeline(
        settings=Settings(),
        fetch=empty_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=full_fleet,
        dry_run=False,
    )
    assert store.list_unapplied_decisions() == []
    assert ("unsub", "home:m09", False) in full_fleet["home"].calls


def test_unavailable_account_is_logged_once_across_runs(store: Store) -> None:
    """Repeated live runs log the not-available skip once and keep the decision unapplied.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    partial_fleet: Fleet = Fleet(store)
    del partial_fleet["home"]
    for fetch in (load_fetch(), empty_fetch(), empty_fetch()):
        run_pipeline(
            settings=Settings(),
            fetch=fetch,
            swarm=FakeSwarm(),
            store=store,
            providers=partial_fleet,
            dry_run=False,
        )
    skipped_rows: list[str] = [
        action.detail
        for action in store.list_actions(limit=1000)
        if action.mail_id == "home:m09" and action.detail == "account home not available"
    ]
    assert len(skipped_rows) == 1
    unapplied: set[str] = {mail.id for mail, _ in store.list_unapplied_decisions()}
    assert "home:m09" in unapplied
    full_fleet: Fleet = Fleet(store)
    run_pipeline(
        settings=Settings(),
        fetch=empty_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=full_fleet,
        dry_run=False,
    )
    assert store.list_unapplied_decisions() == []
    assert ("unsub", "home:m09", False) in full_fleet["home"].calls


def test_prepare_failure_skips_only_that_account(store: Store) -> None:
    """A provider whose prepare raises is skipped while the others still apply.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fleet: Fleet = Fleet(store)
    fleet["home"].prepare_error = RuntimeError("no imap")
    summary: RunSummary = run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=fleet,
        dry_run=False,
    )
    assert summary.accounts == {"work": "ok", "home": "prepare failed: RuntimeError: no imap"}
    assert summary.status == "partial"
    assert fleet["home"].calls == []
    assert ("label", "work:m01") in fleet["work"].calls
    assert all(mail.account_id == "home" for mail, _ in store.list_unapplied_decisions())


def test_resolve_approval_routes_to_owner(store: Store) -> None:
    """An approval is executed by the provider of its mail's account.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for mail in load_mails():
        store.upsert_mail(mail)
    fleet: Fleet = Fleet(store)
    resolve_approval(store, fleet.lookup, _pending(store, "work:m06", "delete"), True)
    resolve_approval(store, fleet.lookup, _pending(store, "home:m11", "unsubscribe"), True)
    assert fleet["work"].calls == [("trash", "work:m06")]
    assert fleet["home"].calls == [("unsub", "home:m11", True)]


def test_resolve_approval_unknown_account_stays_pending(store: Store) -> None:
    """A provider lookup error propagates and leaves the approval pending.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for mail in load_mails():
        store.upsert_mail(mail)
    approval_id: int = _pending(store, "work:m06", "delete")

    def unknown_account(account_id: str) -> MailProvider:
        """Fail like a lookup of a removed account.

        Args:
            account_id: Account identifier.

        Returns:
            Never returns.

        Raises:
            LookupError: Always.
        """
        raise LookupError(f"account {account_id} not found")

    with pytest.raises(LookupError):
        resolve_approval(store, unknown_account, approval_id, True)
    assert store.get_approval(approval_id).status == "pending"


def test_reject_never_looks_up_provider(store: Store) -> None:
    """A rejection works without any provider lookup.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for mail in load_mails():
        store.upsert_mail(mail)
    approval_id: int = _pending(store, "work:m06", "delete")

    def forbidden(account_id: str) -> MailProvider:
        """Fail the test when called.

        Args:
            account_id: Account identifier.

        Returns:
            Never returns.
        """
        pytest.fail("provider lookup on rejection")

    assert resolve_approval(store, forbidden, approval_id, False).status == "rejected"


def test_provider_exception_does_not_block_other_accounts(store: Store) -> None:
    """A provider that raises leaves its decision unapplied, flags the account, and goes on.

    Args:
        store: The store fixture.

    Returns:
        None.
    """

    def explode(mail: MailItem) -> None:
        """Raise like a provider that breaks its contract.

        Args:
            mail: The mail being labelled.

        Raises:
            OSError: Always.
        """
        raise OSError("connection reset")

    fleet: Fleet = Fleet(store)
    fleet["home"].label_hook = explode
    summary: RunSummary = run_pipeline(
        settings=Settings(),
        fetch=load_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=fleet,
        dry_run=False,
    )
    assert summary.status == "partial"
    assert summary.accounts["work"] == "ok"
    assert "OSError: connection reset" in summary.accounts["home"]
    assert "Accounts with problems: home" in summary.digest
    assert ("label", "work:m01") in fleet["work"].calls
    unapplied: set[str] = {mail.id for mail, _ in store.list_unapplied_decisions()}
    assert unapplied == {mail.id for mail in load_mails() if mail.account_id == "home"}
    assert any(
        action.mail_id.startswith("home:")
        and action.action == "apply"
        and action.status == "failed"
        and action.detail.startswith("OSError: connection reset")
        for action in store.list_actions()
    )
    healthy_fleet: Fleet = Fleet(store)
    run_pipeline(
        settings=Settings(),
        fetch=empty_fetch(),
        swarm=FakeSwarm(),
        store=store,
        providers=healthy_fleet,
        dry_run=False,
    )
    assert store.list_unapplied_decisions() == []
    assert ("label", "home:m09") in healthy_fleet["home"].calls


def run_unfetched(
    store: Store,
    swarm: FakeSwarm,
    fetch: FetchResult | None = None,
    settings: Settings | None = None,
    dry_run: bool = False,
) -> RunSummary:
    """Run the pipeline without providers, on the fixture mails unless told otherwise.

    Args:
        store: The real store.
        swarm: The swarm fake.
        fetch: The fetch result, defaulting to the fixture mails.
        settings: Runtime settings, defaulting to `Settings()`.
        dry_run: Whether this is a dry run.

    Returns:
        The run summary.
    """
    return run_pipeline(
        settings=settings or Settings(),
        fetch=fetch or load_fetch(),
        swarm=swarm,
        store=store,
        providers=None,
        dry_run=dry_run,
    )


def spent_today(store: Store) -> int:
    """Sum the spend recorded in the store since local midnight.

    Args:
        store: The real store.

    Returns:
        The spend in cents.
    """
    return store.spend_since(start_of_local_day(datetime.now().astimezone()))


def test_mail_parked_after_three_undecided_runs(store: Store) -> None:
    """A mail left undecided three times is parked and no longer sent.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    summaries: list[RunSummary] = [
        run_unfetched(store, FakeSwarm(skip={"work:m01"})) for _ in range(3)
    ]
    assert [summary.parked for summary in summaries] == [0, 0, 1]
    assert store.is_parked("work:m01")
    swarm: FakeSwarm = FakeSwarm(skip={"work:m01"})
    run_unfetched(store, swarm)
    assert all("work:m01" not in batch for batch in swarm.calls)


def test_parked_mail_in_fetch_is_not_sent(store: Store) -> None:
    """A parked mail that is fetched again is left out of the work list.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fetch: FetchResult = load_fetch()
    for mail in fetch.mails:
        store.upsert_mail(mail)
    for _ in range(3):
        store.record_failed_attempt("work:m01", 3, timedelta(days=7), "undecided")
    swarm: FakeSwarm = FakeSwarm()
    run_unfetched(store, swarm, fetch=fetch)
    assert all("work:m01" not in batch for batch in swarm.calls)
    assert not store.is_decided("work:m01")


def test_failing_batch_counts_an_attempt(store: Store) -> None:
    """Each mail of a batch that raised gets an attempt, and parks after three.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    run_unfetched(store, FakeSwarm(fail_on_call=1))
    assert not store.is_parked("work:m01")
    run_unfetched(store, FakeSwarm(fail_on_call=1), fetch=empty_fetch())
    summary: RunSummary = run_unfetched(store, FakeSwarm(fail_on_call=1), fetch=empty_fetch())
    assert summary.parked == 12
    assert store.is_parked("work:m01")


def test_account_error_counts_no_attempt(store: Store) -> None:
    """A swarm account error marks mails undecided without counting an attempt.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for _ in range(5):
        run_unfetched(store, FakeSwarm(account_error_on_call=1))
    assert store.list_parked_mail_ids() == set()


def test_decision_clears_attempts(store: Store) -> None:
    """A decision resets the attempts of the mail.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    for _ in range(2):
        run_unfetched(store, FakeSwarm(skip={"work:m01"}))
    run_unfetched(store, FakeSwarm())
    assert store.is_decided("work:m01")
    store.db.execute("DELETE FROM decisions WHERE mail_id = ?", ("work:m01",))
    store.db.commit()
    for _ in range(2):
        run_unfetched(store, FakeSwarm(skip={"work:m01"}))
    assert not store.is_parked("work:m01")


def test_dry_run_never_parks_in_real_store(store: Store, tmp_path: Path) -> None:
    """Dry runs record attempts in their snapshot only.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    settings: Settings = Settings(dry_run_dir=tmp_path / "dry_runs")
    for _ in range(3):
        run_unfetched(store, FakeSwarm(skip={"work:m01"}), settings=settings, dry_run=True)
    assert not store.is_parked("work:m01")


def test_run_records_cost_per_batch(store: Store) -> None:
    """The cost of every batch is added to the summary and the ledger.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    summary: RunSummary = run_unfetched(
        store, FakeSwarm(cost_cents_per_call=150), settings=Settings(batch_size=6)
    )
    assert summary.list_cost_cents == 300
    assert store.run_list_cost_cents(summary.run_id) == 300


def test_cost_recorded_when_batch_raises(store: Store) -> None:
    """A batch that raises after spending still records its cost.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    summary: RunSummary = run_unfetched(
        store, FakeSwarm(fail_on_call=1, cost_cents_per_call=80), settings=Settings(batch_size=6)
    )
    assert spent_today(store) == 160
    assert summary.list_cost_cents == 160


def test_cap_reached_before_first_batch_sends_nothing(store: Store) -> None:
    """A spent cap stops the run before any batch, without counting attempts.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.record_spend("earlier", False, 500)
    swarm: FakeSwarm = FakeSwarm()
    summary: RunSummary = run_unfetched(store, swarm)
    assert swarm.calls == []
    assert summary.status == "partial" and summary.spend_cap_reached
    assert summary.digest.startswith("Daily spend cap reached: $5.00 spent today, cap $5.00.")
    for _ in range(2):
        run_unfetched(store, FakeSwarm())
    assert store.list_parked_mail_ids() == set()


def test_cap_stops_between_batches(store: Store) -> None:
    """The cap is checked before each batch.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    fetch: FetchResult = load_fetch()
    fetch.mails = fetch.mails[:6]
    swarm: FakeSwarm = FakeSwarm(cost_cents_per_call=300)
    summary: RunSummary = run_unfetched(store, swarm, fetch=fetch, settings=Settings(batch_size=2))
    assert len(swarm.calls) == 2
    assert summary.undecided == 2 and summary.spend_cap_reached
    assert summary.list_cost_cents == 600


def test_cap_disabled_at_zero(store: Store) -> None:
    """A cap of zero never stops a run.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.record_spend("earlier", False, 10_000)
    swarm: FakeSwarm = FakeSwarm()
    summary: RunSummary = run_unfetched(store, swarm, settings=Settings(daily_spend_cap_usd=0))
    assert swarm.calls and not summary.spend_cap_reached


def test_dry_run_spend_is_recorded_in_real_store(store: Store, tmp_path: Path) -> None:
    """A dry run spends real money, so its cost lands in the real ledger.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    run_unfetched(
        store,
        FakeSwarm(cost_cents_per_call=120),
        settings=Settings(dry_run_dir=tmp_path / "dry_runs", batch_size=40),
        dry_run=True,
    )
    assert spent_today(store) == 120


def test_start_of_local_day() -> None:
    """The start of the local day is local midnight of the same date.

    Returns:
        None.
    """
    moment: datetime = datetime(2026, 12, 21, 15, 30).astimezone()
    start: datetime = start_of_local_day(moment)
    assert start.tzinfo is not None
    assert start.replace(tzinfo=None) == datetime(2026, 12, 21)
    assert start <= moment
