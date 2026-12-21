"""Tests for the SQLite store: mails, decisions, approvals, per-account state and reset."""

import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pigeon.store import SCHEMA_VERSION, ActionRecord, Approval, RunRecord, Store
from pigeon.swarm.schema import (
    Category,
    Decision,
    MailItem,
    Signals,
    UnsubscribeInfo,
    split_mail_id,
)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    """Build a store on a temporary file.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        A fresh store.
    """
    return Store(tmp_path / "pigeon.db")


def make_mail(mail_id: str = "work:m1", date: datetime | None = None, **overrides: Any) -> MailItem:
    """Build an account-scoped mail from a full mail id.

    Args:
        mail_id: Full id in the form `account_id:native_id`.
        date: Mail date. Defaults to 2026-12-01 12:00 UTC.
        **overrides: Fields that replace the defaults.

    Returns:
        The mail item.
    """
    account_id, native_id = split_mail_id(mail_id)
    base: dict[str, object] = dict(  # noqa: C408
        id=mail_id,
        account_id=account_id,
        native_id=native_id,
        thread_id="t-" + mail_id,
        from_name="Ann",
        from_addr="ann@example.com",
        to=["me@example.com"],
        cc=[],
        subject="Hi",
        date=date or datetime(2026, 12, 1, 12, tzinfo=UTC),
        snippet="snip",
        body="body",
        labels=["INBOX"],
        message_id_header="<a@b>",
        list_unsubscribe=UnsubscribeInfo(https_url="https://x/u", mailto=None, one_click=True),
        signals=Signals(
            user_in_to=True,
            thread_started_by_user=False,
            has_list_unsubscribe=True,
            one_click=True,
        ),
    )
    base.update(overrides)
    return MailItem(**base)


def make_decision(
    mail_id: str = "work:m1",
    priority: int = 10,
    flag: bool = False,
    category: Category = Category.work,
) -> Decision:
    """Build a decision with fixed filler fields.

    Args:
        mail_id: The mail the decision is about.
        priority: Priority score.
        flag: Whether the mail is flagged for today.
        category: Mail category.

    Returns:
        The decision.
    """
    return Decision(
        mail_id=mail_id,
        category=category,
        priority=priority,
        flag_today=flag,
        needs_reply=False,
        priority_reason="r",
        summary="s",
        triage_ad_confidence=0.2,
        verifier_ad_confidence=None,
        delete_candidate=False,
        delete_reason=None,
    )


def test_mail_roundtrip(store: Store) -> None:
    """A stored mail is read back unchanged and unknown ids give None.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    mail: MailItem = make_mail()
    assert not store.has_any_mail()
    store.upsert_mail(mail)
    assert store.has_any_mail()
    assert store.get_mail("work:m1") == mail
    assert store.get_mail("nope") is None


def test_decision_and_is_decided(store: Store) -> None:
    """A decision can be saved, read and dropped.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.upsert_mail(make_mail())
    run: str = store.start_run(dry_run=False)
    assert not store.is_decided("work:m1")
    decision: Decision = make_decision()
    store.save_decision(run, decision)
    assert store.is_decided("work:m1")
    assert store.get_decision("work:m1") == decision
    store.mark_undecided(run, "work:m1")
    assert not store.is_decided("work:m1")
    assert store.get_decision("work:m1") is None


def test_list_mails_filters_flagged_and_sorts_by_priority(store: Store) -> None:
    """Mails sort by priority and filter on flag, category and date.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    run: str = store.start_run(dry_run=False)
    old: datetime = datetime(2026, 11, 1, tzinfo=UTC)
    store.upsert_mail(make_mail("work:a", date=old))
    store.upsert_mail(make_mail("work:b"))
    store.upsert_mail(make_mail("work:c"))
    store.upsert_mail(make_mail("work:u"))
    store.save_decision(run, make_decision("work:a", 20, flag=False))
    store.save_decision(run, make_decision("work:b", 90, flag=True))
    store.save_decision(run, make_decision("work:c", 60, flag=True, category=Category.ad))
    everything: list[MailItem] = store.list_mails()
    assert [mail.id for mail, _ in everything][:3] == ["work:b", "work:c", "work:a"]
    assert everything[-1][0].id == "work:u" and everything[-1][1] is None
    assert [mail.id for mail, _ in store.list_mails(flagged=True)] == ["work:b", "work:c"]
    assert [mail.id for mail, _ in store.list_mails(flagged=False)] == ["work:a"]
    assert [mail.id for mail, _ in store.list_mails(category=Category.ad)] == ["work:c"]
    since: datetime = datetime(2026, 11, 15, tzinfo=UTC)
    assert {mail.id for mail, _ in store.list_mails(since=since)} == {"work:b", "work:c", "work:u"}


def test_add_approval_dedupes_pending(store: Store) -> None:
    """One approval exists per mail and kind, whatever its status.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    first: int = store.add_approval("work:m1", "delete", ["spam"])
    second: int = store.add_approval("work:m1", "delete", ["again"])
    assert first == second
    assert store.add_approval("work:m1", "unsubscribe", ["x"]) != first
    assert len(store.list_approvals()) == 2
    approval: Approval | None = store.get_approval(first)
    assert approval.reasons == ["spam"]
    assert approval.status == "pending"
    assert approval.resolved_at is None
    store.resolve_approval(first, "approved")
    approval = store.get_approval(first)
    assert approval.status == "approved" and approval.resolved_at is not None
    assert len(store.list_approvals()) == 1
    assert store.ensure_approval("work:m1", "delete", ["new"]) == (first, False)
    assert len(store.list_approvals()) == 1
    assert store.get_approval(999) is None


def test_actions_log(store: Store) -> None:
    """Actions are listed newest first and honour the limit.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.log_action("work:m1", "trash", "ok", "done")
    store.log_action("work:m2", "label", "failed")
    actions: list[ActionRecord] = store.list_actions()
    assert [action.mail_id for action in actions] == ["work:m2", "work:m1"]
    assert actions[1].detail == "done" and actions[1].status == "ok"
    assert len(store.list_actions(limit=1)) == 1


def test_latest_action_is_none_without_entries(store: Store) -> None:
    """A mail with no action log entry has no latest action.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    assert store.latest_action("work:m1") is None


def test_latest_action_returns_newest_entry_of_the_mail(store: Store) -> None:
    """The newest entry of the requested mail is returned, ignoring other mails.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.log_action("work:m1", "label", "ok", "first")
    store.log_action("work:m1", "apply", "skipped", "second")
    store.log_action("home:m2", "apply", "failed", "other mail")
    latest: ActionRecord | None = store.latest_action("work:m1")
    assert latest is not None
    assert (latest.action, latest.status, latest.detail) == ("apply", "skipped", "second")


def test_sent_cache_is_global_by_address(store: Store) -> None:
    """The sent cache stores and overwrites one answer per address.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    assert store.get_sent_cache("a@x.com") is None
    store.set_sent_cache("a@x.com", False)
    assert store.get_sent_cache("a@x.com") is False
    store.set_sent_cache("a@x.com", True)
    assert store.get_sent_cache("a@x.com") is True


def test_chat_session(store: Store) -> None:
    """A chat session is stored and replaced.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    assert store.get_chat_session("work:m1") is None
    store.set_chat_session("work:m1", "s1")
    store.set_chat_session("work:m1", "s2")
    assert store.get_chat_session("work:m1") == "s2"


def test_run_lifecycle_latest_run(store: Store) -> None:
    """A run goes from running to finished with timestamps.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    assert store.latest_run() is None
    first: str = store.start_run(dry_run=True)
    second: str = store.start_run(dry_run=False)
    assert first != second
    latest: RunRecord | None = store.latest_run()
    assert latest.id == second and latest.finished_at is None and latest.status == "running"
    store.finish_run(second, "done", "digest text")
    latest = store.latest_run()
    assert latest.status == "done" and latest.digest == "digest text"
    assert latest.finished_at is not None and latest.dry_run is False
    assert latest.started_at.tzinfo is not None
    assert latest.finished_at - latest.started_at < timedelta(minutes=1)


def test_applied_flag_and_has_live_run(tmp_path: Path) -> None:
    """Decisions track their applied flag and only finished live runs count.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    store: Store = Store(tmp_path / "s.db")
    store.upsert_mail(make_mail("work:m1"))
    store.save_decision("r", make_decision("work:m1"))
    assert [decision.mail_id for _, decision in store.list_unapplied_decisions()] == ["work:m1"]
    store.mark_applied("work:m1")
    assert store.list_unapplied_decisions() == []
    assert not store.has_live_run()
    store.finish_run(store.start_run(dry_run=True), "ok", "")
    assert not store.has_live_run()
    store.start_run(dry_run=False)
    assert not store.has_live_run()
    store.finish_run(store.start_run(dry_run=False), "ok", "")
    assert store.has_live_run()


def test_store_concurrent_add_approval_dedupes(store: Store) -> None:
    """Concurrent adds of the same approval yield one row.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    add: Callable[[int], int] = lambda _: store.add_approval("work:m1", "delete", ["r"])
    with ThreadPoolExecutor(max_workers=16) as pool:
        ids: list[int] = list(pool.map(add, range(64)))
    assert len(set(ids)) == 1
    assert len(store.list_approvals()) == 1


def read_user_version(path: Path) -> int:
    """Read the SQLite `user_version` of a database file.

    Args:
        path: The database file.

    Returns:
        The schema version stored in the file header.
    """
    connection: sqlite3.Connection = sqlite3.connect(str(path))
    try:
        return connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


def test_fresh_store_has_schema_version_2(tmp_path: Path) -> None:
    """A new database is stamped with the current schema version.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    path: Path = tmp_path / "pigeon.db"
    Store(path).close()
    assert SCHEMA_VERSION == 2
    assert read_user_version(path) == 2
    assert not list(tmp_path.glob("*.bak"))


def test_v1_database_is_moved_aside(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A pre-multi-account database is renamed and replaced by an empty v2 one.

    Args:
        tmp_path: Pytest temporary directory.
        caplog: Pytest log capture.

    Returns:
        None.
    """
    path: Path = tmp_path / "pigeon.db"
    legacy: sqlite3.Connection = sqlite3.connect(str(path))
    legacy.execute("CREATE TABLE mails (id TEXT PRIMARY KEY, date TEXT NOT NULL, data TEXT)")
    legacy.execute("INSERT INTO mails VALUES ('m1', '2026-01-01', '{}')")
    legacy.commit()
    legacy.close()
    with caplog.at_level(logging.WARNING):
        store: Store = Store(path)
    assert list(tmp_path.glob("pigeon.db.v1-*.bak"))
    assert not store.has_any_mail()
    assert read_user_version(path) == 2
    assert "pre-multi-account" in caplog.text
    store.close()


def test_v2_database_is_reopened_in_place(tmp_path: Path) -> None:
    """A current database keeps its data and is not renamed.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    path: Path = tmp_path / "pigeon.db"
    first: Store = Store(path)
    first.upsert_mail(make_mail("work:m1"))
    first.close()
    second: Store = Store(path)
    assert second.has_any_mail()
    assert not list(tmp_path.glob("*.bak"))
    second.close()


def test_memory_store_is_never_renamed() -> None:
    """An in-memory store opens without touching the filesystem.

    Returns:
        None.
    """
    store: Store = Store(Path(":memory:"))
    store.upsert_mail(make_mail("work:m1"))
    assert store.has_any_mail()
    store.close()


def test_list_mails_filters_by_account_ids(store: Store) -> None:
    """Mails filter on account ids, and None or empty means all accounts.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.upsert_mail(make_mail("work:a"))
    store.upsert_mail(make_mail("home:b"))
    assert [mail.id for mail, _ in store.list_mails(account_ids=["home"])] == ["home:b"]
    assert {mail.id for mail, _ in store.list_mails(account_ids=["home", "work"])} == {
        "work:a",
        "home:b",
    }
    assert len(store.list_mails(account_ids=None)) == 2
    assert len(store.list_mails(account_ids=[])) == 2


def test_unsubscribed_is_per_account(store: Store) -> None:
    """An unsubscribe recorded for one account does not apply to another.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    assert not store.was_unsubscribed("work", "a@x.com")
    store.mark_unsubscribed("work", "a@x.com")
    store.mark_unsubscribed("work", "a@x.com")
    assert store.was_unsubscribed("work", "a@x.com")
    assert not store.was_unsubscribed("home", "a@x.com")


def test_account_synced_at_round_trip(store: Store) -> None:
    """The sync watermark is per account and can be replaced.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    assert store.get_account_synced_at("work") is None
    moment: datetime = datetime(2026, 12, 1, 8, tzinfo=UTC)
    store.set_account_synced_at("work", moment)
    assert store.get_account_synced_at("work") == moment
    assert store.get_account_synced_at("home") is None
    later: datetime = moment + timedelta(hours=1)
    store.set_account_synced_at("work", later)
    assert store.get_account_synced_at("work") == later


def test_approval_and_action_expose_account_id(store: Store) -> None:
    """Approvals and actions derive their account id from the mail id.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    approval_id: int = store.add_approval("home:m1", "delete", ["spam"])
    store.log_action("home:m1", "trash", "ok")
    assert store.get_approval(approval_id).account_id == "home"
    assert store.list_approvals()[0].account_id == "home"
    assert store.list_actions()[0].account_id == "home"


def test_list_approvals_and_actions_filter_by_account(store: Store) -> None:
    """Approvals and actions filter on the account prefix of the mail id.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.add_approval("work:m1", "delete", ["r"])
    store.add_approval("home:m2", "delete", ["r"])
    store.log_action("work:m1", "trash", "ok")
    store.log_action("home:m2", "trash", "ok")
    assert [approval.mail_id for approval in store.list_approvals(account_ids=["home"])] == [
        "home:m2"
    ]
    assert len(store.list_approvals(account_ids=["home", "work"])) == 2
    assert len(store.list_approvals(account_ids=None)) == 2
    assert [action.mail_id for action in store.list_actions(account_ids=["work"])] == ["work:m1"]
    assert len(store.list_actions(limit=1, account_ids=["work", "home"])) == 1
    assert len(store.list_actions(account_ids=[])) == 2


def test_snapshot_keeps_schema_version(tmp_path: Path) -> None:
    """A snapshot is a v2 database and is not moved aside when opened.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    source: Store = Store(tmp_path / "source.db")
    source.upsert_mail(make_mail("work:m1"))
    snapshot_path: Path = tmp_path / "snap.db"
    snapshot: Store = source.snapshot_to(snapshot_path)
    snapshot.close()
    source.close()
    assert read_user_version(snapshot_path) == 2
    assert not list(tmp_path.glob("*.bak"))


def test_snapshot_copies_data_and_isolates_writes(tmp_path: Path) -> None:
    """A snapshot holds the source data, and its writes never reach the source.

    Args:
        tmp_path: Pytest temporary directory for the source and snapshot files.

    Returns:
        None.
    """
    source_path: Path = tmp_path / "source.db"
    source: Store = Store(source_path)
    source.upsert_mail(make_mail("work:m1"))
    source.save_decision(source.start_run(dry_run=False), make_decision("work:m1"))
    source_bytes_before: bytes = source_path.read_bytes()

    snapshot_path: Path = tmp_path / "nested" / "snap.db"
    snapshot: Store = source.snapshot_to(snapshot_path)
    try:
        assert snapshot_path.exists()
        assert snapshot.get_mail("work:m1") is not None
        assert snapshot.is_decided("work:m1")
        snapshot.upsert_mail(make_mail("work:m2"))
        snapshot.start_run(dry_run=True)
    finally:
        snapshot.close()

    assert source.get_mail("work:m2") is None
    assert source.latest_run().dry_run is False
    assert source_path.read_bytes() == source_bytes_before
    source.close()


def test_snapshot_of_memory_store_and_existing_path_refused(tmp_path: Path) -> None:
    """An in-memory source snapshots to a file, and an existing path is refused.

    Args:
        tmp_path: Pytest temporary directory for the snapshot file.

    Returns:
        None.
    """
    memory: Store = Store(Path(":memory:"))
    memory.upsert_mail(make_mail("work:m1"))
    target: Path = tmp_path / "copy.db"
    snapshot: Store = memory.snapshot_to(target)
    try:
        assert snapshot.get_mail("work:m1") is not None
        with pytest.raises(FileExistsError):
            memory.snapshot_to(target)
    finally:
        snapshot.close()
        memory.close()


MAX_AGE: timedelta = timedelta(days=7)


def test_third_failed_attempt_parks_the_mail(store: Store) -> None:
    """The third failed attempt parks the mail and only that call reports it.

    Args:
        store: Fresh store.

    Returns:
        None.
    """
    assert not store.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    assert not store.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    assert not store.is_parked("work:m1")
    assert store.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    assert store.is_parked("work:m1")


def test_age_counts_from_first_attempt_not_mail_date(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backfill mail dated long ago is parked by age only after 7 days of attempts.

    Args:
        store: Fresh store.
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        None.
    """
    start: datetime = datetime(2026, 12, 20, 12, tzinfo=UTC)
    store.upsert_mail(make_mail("work:old", date=start - timedelta(days=25)))
    monkeypatch.setattr("pigeon.store._now", lambda: start)
    assert not store.record_failed_attempt("work:old", 3, MAX_AGE, "boom")
    assert not store.is_parked("work:old")
    monkeypatch.setattr("pigeon.store._now", lambda: start + MAX_AGE)
    assert store.record_failed_attempt("work:old", 3, MAX_AGE, "boom")
    assert store.is_parked("work:old")


def test_clear_attempts_resets_the_count(store: Store) -> None:
    """Clearing attempts restarts the count from zero.

    Args:
        store: Fresh store.

    Returns:
        None.
    """
    store.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    store.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    store.clear_attempts("work:m1")
    assert not store.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    assert not store.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    assert not store.is_parked("work:m1")


def test_list_undecided_mails_skips_parked(store: Store) -> None:
    """Parked mails are left out of the undecided list.

    Args:
        store: Fresh store.

    Returns:
        None.
    """
    store.upsert_mail(make_mail("work:a"))
    store.upsert_mail(make_mail("work:b"))
    store.record_failed_attempt("work:a", 1, MAX_AGE, "boom")
    assert [mail.id for mail in store.list_undecided_mails(10)] == ["work:b"]


def test_unpark_one_and_all(store: Store) -> None:
    """Unparking releases the given mails, or every parked mail with None.

    Args:
        store: Fresh store.

    Returns:
        None.
    """
    store.record_failed_attempt("work:a", 1, MAX_AGE, "boom")
    store.record_failed_attempt("work:b", 1, MAX_AGE, "boom")
    assert store.unpark(["work:a"]) == 1
    assert not store.is_parked("work:a")
    assert store.list_parked_mail_ids() == {"work:b"}
    assert store.unpark(None) == 1
    assert store.list_parked_mail_ids() == set()


def test_unpark_leaves_unparked_mails_and_ignores_empty_collection(store: Store) -> None:
    """Unparking never touches unparked attempts and an empty collection is a no-op.

    Args:
        store: Fresh store.

    Returns:
        None.
    """
    store.record_failed_attempt("work:a", 1, MAX_AGE, "boom")
    store.record_failed_attempt("work:b", 5, MAX_AGE, "boom")
    assert store.unpark([]) == 0
    assert store.list_parked_mail_ids() == {"work:a"}
    assert store.unpark(["work:b"]) == 0
    assert store.unpark(["work:missing"]) == 0
    assert store.list_parked_mail_ids() == {"work:a"}


def test_existing_v2_database_gains_new_tables(tmp_path: Path) -> None:
    """A v2 database created before the new tables is kept and extended.

    Args:
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    path: Path = tmp_path / "pigeon.db"
    first: Store = Store(path)
    first.upsert_mail(make_mail("work:m1"))
    first.close()
    connection: sqlite3.Connection = sqlite3.connect(path)
    connection.execute("DROP TABLE mail_attempts")
    connection.execute("DROP TABLE spend")
    connection.commit()
    connection.close()
    second: Store = Store(path)
    assert not list(tmp_path.glob("*.bak"))
    assert second.get_mail("work:m1") is not None
    assert not second.record_failed_attempt("work:m1", 3, MAX_AGE, "boom")
    second.record_spend("run", False, 5)
    assert second.run_list_cost_cents("run") == 5
    second.close()


def test_spend_since_sums_rows_after_the_moment(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only rows recorded at or after the moment are summed.

    Args:
        store: Fresh store.
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        None.
    """
    reference: datetime = datetime(2026, 12, 20, 12, tzinfo=UTC)
    for offset, cents in ((timedelta(hours=2), 100), (timedelta(hours=1), 150), (timedelta(0), 25)):
        monkeypatch.setattr("pigeon.store._now", lambda offset=offset: reference - offset)
        store.record_spend("run", False, cents)
    assert store.spend_since(reference - timedelta(minutes=90)) == 175


def test_spend_since_is_zero_without_rows(store: Store) -> None:
    """An empty ledger sums to zero.

    Args:
        store: Fresh store.

    Returns:
        None.
    """
    assert store.spend_since(datetime(2026, 1, 1, tzinfo=UTC)) == 0


def test_run_list_cost_sums_one_run(store: Store) -> None:
    """The cost of a run sums only its own rows.

    Args:
        store: Fresh store.

    Returns:
        None.
    """
    store.record_spend("a", False, 100)
    store.record_spend("a", True, 50)
    store.record_spend("b", False, 7)
    assert store.run_list_cost_cents("a") == 150
    assert store.run_list_cost_cents("missing") == 0
