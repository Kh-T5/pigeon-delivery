from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pigeon.store import Store
from pigeon.swarm.schema import (
    Category,
    Decision,
    MailItem,
    Signals,
    UnsubscribeInfo,
    split_mail_id,
)


@pytest.fixture
def store(tmp_path):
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
    base = dict(  # noqa: C408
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


def make_decision(mail_id="work:m1", priority=10, flag=False, category=Category.work):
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


def test_mail_roundtrip(store):
    m = make_mail()
    assert not store.has_any_mail()
    store.upsert_mail(m)
    assert store.has_any_mail()
    assert store.get_mail("work:m1") == m
    assert store.get_mail("nope") is None


def test_decision_and_is_decided(store):
    store.upsert_mail(make_mail())
    run = store.start_run(dry_run=False)
    assert not store.is_decided("work:m1")
    d = make_decision()
    store.save_decision(run, d)
    assert store.is_decided("work:m1")
    assert store.get_decision("work:m1") == d
    store.mark_undecided(run, "work:m1")
    assert not store.is_decided("work:m1")
    assert store.get_decision("work:m1") is None


def test_list_mails_filters_flagged_and_sorts_by_priority(store):
    run = store.start_run(dry_run=False)
    old = datetime(2026, 11, 1, tzinfo=UTC)
    store.upsert_mail(make_mail("work:a", date=old))
    store.upsert_mail(make_mail("work:b"))
    store.upsert_mail(make_mail("work:c"))
    store.upsert_mail(make_mail("work:u"))  # undecided
    store.save_decision(run, make_decision("work:a", 20, flag=False))
    store.save_decision(run, make_decision("work:b", 90, flag=True))
    store.save_decision(run, make_decision("work:c", 60, flag=True, category=Category.ad))
    allm = store.list_mails()
    assert [m.id for m, _ in allm][:3] == ["work:b", "work:c", "work:a"]
    assert allm[-1][0].id == "work:u" and allm[-1][1] is None
    assert [m.id for m, _ in store.list_mails(flagged=True)] == ["work:b", "work:c"]
    assert [m.id for m, _ in store.list_mails(flagged=False)] == ["work:a"]
    assert [m.id for m, _ in store.list_mails(category=Category.ad)] == ["work:c"]
    since = datetime(2026, 11, 15, tzinfo=UTC)
    assert {m.id for m, _ in store.list_mails(since=since)} == {"work:b", "work:c", "work:u"}


def test_add_approval_dedupes_pending(store):
    a1 = store.add_approval("work:m1", "delete", ["spam"])
    a2 = store.add_approval("work:m1", "delete", ["again"])
    assert a1 == a2
    assert store.add_approval("work:m1", "unsubscribe", ["x"]) != a1
    pend = store.list_approvals()
    assert len(pend) == 2
    ap = store.get_approval(a1)
    assert ap.reasons == ["spam"] and ap.status == "pending" and ap.resolved_at is None
    store.resolve_approval(a1, "approved")
    ap = store.get_approval(a1)
    assert ap.status == "approved" and ap.resolved_at is not None
    assert len(store.list_approvals()) == 1
    # dedupe spans all statuses: a resolved approval is never recreated
    assert store.ensure_approval("work:m1", "delete", ["new"]) == (a1, False)
    assert len(store.list_approvals()) == 1
    assert store.get_approval(999) is None


def test_actions_log(store):
    store.log_action("work:m1", "trash", "ok", "done")
    store.log_action("work:m2", "label", "failed")
    acts = store.list_actions()
    assert [a.mail_id for a in acts] == ["work:m2", "work:m1"]
    assert acts[1].detail == "done" and acts[1].status == "ok"
    assert len(store.list_actions(limit=1)) == 1


def test_sent_cache_and_unsubscribed(store):
    assert store.get_sent_cache("a@x.com") is None
    store.set_sent_cache("a@x.com", False)
    assert store.get_sent_cache("a@x.com") is False
    store.set_sent_cache("a@x.com", True)
    assert store.get_sent_cache("a@x.com") is True
    assert not store.was_unsubscribed("a@x.com")
    store.mark_unsubscribed("a@x.com")
    store.mark_unsubscribed("a@x.com")
    assert store.was_unsubscribed("a@x.com")


def test_chat_session(store):
    assert store.get_chat_session("work:m1") is None
    store.set_chat_session("work:m1", "s1")
    store.set_chat_session("work:m1", "s2")
    assert store.get_chat_session("work:m1") == "s2"


def test_run_lifecycle_latest_run(store):
    assert store.latest_run() is None
    r1 = store.start_run(dry_run=True)
    r2 = store.start_run(dry_run=False)
    assert r1 != r2
    latest = store.latest_run()
    assert latest.id == r2 and latest.finished_at is None and latest.status == "running"
    store.finish_run(r2, "done", "digest text")
    latest = store.latest_run()
    assert latest.status == "done" and latest.digest == "digest text"
    assert latest.finished_at is not None and latest.dry_run is False
    assert latest.started_at.tzinfo is not None
    assert latest.finished_at - latest.started_at < timedelta(minutes=1)


def test_applied_flag_and_has_live_run(tmp_path):
    store = Store(tmp_path / "s.db")
    store.upsert_mail(make_mail("work:m1"))
    store.save_decision("r", make_decision("work:m1"))
    assert [d.mail_id for _, d in store.list_unapplied_decisions()] == ["work:m1"]
    store.mark_applied("work:m1")
    assert store.list_unapplied_decisions() == []
    assert not store.has_live_run()
    store.finish_run(store.start_run(dry_run=True), "ok", "")
    assert not store.has_live_run()
    store.start_run(dry_run=False)  # unfinished does not count
    assert not store.has_live_run()
    store.finish_run(store.start_run(dry_run=False), "ok", "")
    assert store.has_live_run()


def test_store_concurrent_add_approval_dedupes(store):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=16) as pool:
        ids = list(pool.map(lambda _: store.add_approval("work:m1", "delete", ["r"]), range(64)))
    assert len(set(ids)) == 1
    assert len(store.list_approvals()) == 1


def test_snapshot_copies_data_and_isolates_writes(tmp_path: Path) -> None:
    """A snapshot holds the source data, and its writes never reach the source.

    Args:
        tmp_path: Pytest temporary directory for the source and snapshot files.

    Returns:
        None.
    """
    source_path = tmp_path / "source.db"
    source = Store(source_path)
    source.upsert_mail(make_mail("work:m1"))
    source.save_decision(source.start_run(dry_run=False), make_decision("work:m1"))
    source_bytes_before = source_path.read_bytes()

    snapshot_path = tmp_path / "nested" / "snap.db"
    snapshot = source.snapshot_to(snapshot_path)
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
    memory = Store(Path(":memory:"))
    memory.upsert_mail(make_mail("work:m1"))
    target = tmp_path / "copy.db"
    snapshot = memory.snapshot_to(target)
    try:
        assert snapshot.get_mail("work:m1") is not None
        with pytest.raises(FileExistsError):
            memory.snapshot_to(target)
    finally:
        snapshot.close()
        memory.close()
