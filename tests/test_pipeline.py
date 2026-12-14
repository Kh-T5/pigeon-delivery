import json
import logging
from pathlib import Path

import pytest

from pigeon.config import Settings
from pigeon.pipeline import fetch_for_run, resolve_approval, run_pipeline
from pigeon.store import Store
from pigeon.swarm.run import ParsedBatch, SwarmAccountError
from pigeon.swarm.schema import Category, Decision, MailItem

FIXTURE = Path(__file__).parent / "fixtures" / "inbox.json"


def load_mails() -> list[MailItem]:
    return [MailItem.model_validate(x) for x in json.loads(FIXTURE.read_text())]


def dec(mail_id, category, priority=10, flag=False, ad=0.0, ver=None, delete=None):
    return Decision(
        mail_id=mail_id,
        category=category,
        priority=priority,
        flag_today=flag,
        needs_reply=flag,
        priority_reason="r",
        summary="s",
        triage_ad_confidence=ad,
        verifier_ad_confidence=ver,
        delete_candidate=delete is not None,
        delete_reason=delete,
    )


CANNED = {
    "work:m01": dec("work:m01", Category.work, 90, True),
    "work:m02": dec("work:m02", Category.work, 85, True),
    "work:m03": dec("work:m03", Category.personal, 60),
    "work:m04": dec("work:m04", Category.transactional),
    "work:m05": dec("work:m05", Category.transactional),
    "work:m06": dec("work:m06", Category.notification, delete="stale build notification"),
    "home:m07": dec("home:m07", Category.notification),
    "home:m08": dec("home:m08", Category.newsletter, ad=0.1),
    "home:m09": dec("home:m09", Category.ad, ad=0.97, ver=0.95),
    "home:m10": dec("home:m10", Category.ad, ad=0.97, ver=0.95),
    "home:m11": dec("home:m11", Category.ad, ad=0.97, ver=0.95),
    "home:m12": dec("home:m12", Category.ad, ad=0.97, ver=0.95),
}


class FakeSwarm:
    def __init__(self, skip=(), fail_on_call=None, account_error_on_call=None):
        self.skip = set(skip)
        self.calls = []
        self.fail_on_call = fail_on_call
        self.account_error_on_call = account_error_on_call

    def run_batch(self, mails):
        self.calls.append([m.id for m in mails])
        if self.fail_on_call == len(self.calls):
            raise RuntimeError("boom")
        if self.account_error_on_call == len(self.calls):
            raise SwarmAccountError("Your credit balance is too low")
        ds = [CANNED[m.id] for m in mails if m.id not in self.skip]
        return ParsedBatch(
            decisions=ds,
            digest=f"digest{len(self.calls)}",
            undecided={m.id for m in mails} & self.skip,
        )


class FakeActions:
    def __init__(self, store, trash_ok=True):
        self.store = store
        self.trash_ok = trash_ok
        self.calls = []

    def ensure_labels(self):
        self.calls.append(("ensure_labels",))

    def label_category(self, mail: MailItem, category: Category) -> bool:
        """Record a label call.

        Args:
            mail: Mail being labelled.
            category: Category label requested.

        Returns:
            Always True.
        """
        self.calls.append(("label", mail.id))
        return True

    def flag_important(self, mail: MailItem) -> bool:
        """Record a flag call.

        Args:
            mail: Mail being flagged.

        Returns:
            Always True.
        """
        self.calls.append(("flag", mail.id))
        return True

    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool:
        """Record an unsubscribe call and mark the sender unsubscribed.

        Args:
            mail: The mail the call is about.
            allow_get: Whether a GET fallback is allowed.

        Returns:
            Always True.
        """
        self.calls.append(("unsub", mail.id, allow_get))
        self.store.mark_unsubscribed(mail.account_id, mail.from_addr)
        return True

    def trash(self, mail: MailItem) -> bool:
        """Record a trash call.

        Args:
            mail: Mail being trashed.

        Returns:
            The configured trash outcome.
        """
        self.calls.append(("trash", mail.id))
        return self.trash_ok


@pytest.fixture(autouse=True)
def run_from_tmp_dir(tmp_path, monkeypatch):
    """Run each test from its temporary directory, so a default `dry_runs/` never lands in the repo.

    Args:
        tmp_path: Pytest temporary directory for the test.
        monkeypatch: Pytest fixture used to change the working directory.

    Returns:
        None.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "p.db")


def kinds(store):
    return sorted((a.mail_id, a.kind) for a in store.list_approvals())


def test_dry_run_leaves_real_store_untouched(store: Store, tmp_path: Path) -> None:
    """A dry run writes everything to its own snapshot and nothing to the real store.

    Args:
        store: The real store, empty before the run.
        tmp_path: Pytest temporary directory holding the dry-run directory.

    Returns:
        None.
    """
    actions = FakeActions(store)
    s = run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=FakeSwarm(),
        store=store,
        actions=actions,
        dry_run=True,
    )
    assert actions.calls == []
    assert s.processed == 12 and s.flagged == 2 and s.auto_unsubscribed == 0
    assert s.digest == "digest1"
    assert not store.has_any_mail()
    assert store.latest_run() is None
    assert store.list_approvals() == []
    assert store.list_actions() == []
    assert not store.is_decided("work:m01")
    dry_path = Path(s.dry_run_store)
    assert dry_path.is_file() and dry_path.parent == tmp_path / "dry_runs"
    dry = Store(dry_path)
    assert kinds(dry) == [
        ("home:m11", "unsubscribe"),
        ("home:m12", "unsubscribe"),
        ("work:m06", "delete"),
    ]
    planned = [a for a in dry.list_actions() if a.detail == "dry-run: unsubscribe"]
    assert {a.mail_id for a in planned} == {"home:m09", "home:m10"}
    assert dry.latest_run().status == "ok"


def test_live_run_reports_no_dry_run_store(store: Store, tmp_path: Path) -> None:
    """A live run reports an empty dry-run store path and creates no dry-run directory.

    Args:
        store: The real store the live run writes to.
        tmp_path: Pytest temporary directory that must stay free of a dry-run directory.

    Returns:
        None.
    """
    s = run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=FakeSwarm(),
        store=store,
        actions=FakeActions(store),
        dry_run=False,
    )
    assert s.dry_run_store == ""
    assert not (tmp_path / "dry_runs").exists()


def test_live_run_flags_and_auto_unsubscribes_only_gated(store):
    actions = FakeActions(store)
    s = run_pipeline(
        settings=Settings(),
        mails=load_mails(),
        swarm=FakeSwarm(),
        store=store,
        actions=actions,
        dry_run=False,
    )
    assert actions.calls[0] == ("ensure_labels",)
    assert sorted(c[1] for c in actions.calls if c[0] == "unsub") == ["home:m09", "home:m10"]
    assert sorted(c[1] for c in actions.calls if c[0] == "flag") == ["work:m01", "work:m02"]
    assert sum(c[0] == "label" for c in actions.calls) == 12
    assert s.auto_unsubscribed == 2 and s.approvals_added == 3
    assert kinds(store) == [
        ("home:m11", "unsubscribe"),
        ("home:m12", "unsubscribe"),
        ("work:m06", "delete"),
    ]
    reasons = {a.mail_id: a.reasons for a in store.list_approvals()}
    assert "user has written to this sender" in reasons["home:m12"]
    assert reasons["work:m06"] == ["stale build notification"]


def test_rerun_is_idempotent(store):
    actions = FakeActions(store)
    kw = {
        "settings": Settings(),
        "mails": load_mails(),
        "swarm": FakeSwarm(),
        "store": store,
        "actions": actions,
        "dry_run": False,
    }
    run_pipeline(**kw)
    before = len(actions.calls)
    s = run_pipeline(**kw)
    assert s.processed == 0
    assert [c for c in actions.calls[before:] if c[0] != "ensure_labels"] == []


def test_auto_with_already_unsubscribed_sender_is_skipped(store: Store) -> None:
    """A sender already unsubscribed in the mail's account is not unsubscribed again.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    store.mark_unsubscribed("home", "promo@dealzone.example.com")
    actions = FakeActions(store)
    run_pipeline(
        settings=Settings(),
        mails=load_mails(),
        swarm=FakeSwarm(),
        store=store,
        actions=actions,
        dry_run=False,
    )
    assert [call[1] for call in actions.calls if call[0] == "unsub"] == ["home:m10"]
    assert any(
        action.mail_id == "home:m09" and action.status == "skipped"
        for action in store.list_actions()
    )


def test_undecided_mails_get_no_actions(store):
    actions = FakeActions(store)
    s = run_pipeline(
        settings=Settings(),
        mails=load_mails(),
        swarm=FakeSwarm(skip={"work:m01", "home:m09"}),
        store=store,
        actions=actions,
        dry_run=False,
    )
    assert s.undecided == 2 and s.processed == 10
    assert not [c for c in actions.calls if len(c) > 1 and c[1] in {"work:m01", "home:m09"}]
    assert not store.is_decided("work:m01")


def test_failed_batch_is_marked_undecided_and_run_is_partial(store, tmp_path):
    swarm = FakeSwarm(fail_on_call=1)
    s = run_pipeline(
        settings=Settings(batch_size=6, dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=swarm,
        store=store,
        actions=None,
        dry_run=True,
    )
    assert len(swarm.calls) == 2
    assert s.undecided == 6 and s.processed == 6
    dry = Store(Path(s.dry_run_store))
    assert dry.latest_run().status == "partial"
    assert dry.get_mail("work:m01") is not None and not dry.is_decided("work:m01")


def _pending(store, mail_id, kind):
    return store.add_approval(mail_id, kind, ["why"])


def test_approve_delete_trashes_and_marks_done(store):
    for m in load_mails():
        store.upsert_mail(m)
    actions = FakeActions(store)
    aid = _pending(store, "work:m06", "delete")
    a = resolve_approval(store, actions, aid, True)
    assert a.status == "done" and ("trash", "work:m06") in actions.calls
    with pytest.raises(ValueError):
        resolve_approval(store, actions, aid, True)


def test_approve_unsubscribe_allows_get(store):
    for m in load_mails():
        store.upsert_mail(m)
    actions = FakeActions(store)
    a = resolve_approval(store, actions, _pending(store, "home:m11", "unsubscribe"), True)
    assert a.status == "done" and ("unsub", "home:m11", True) in actions.calls


def test_approval_on_missing_mail_marks_failed(store: Store) -> None:
    """An approval fails when its action fails or its mail is missing from the store.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    actions = FakeActions(store, trash_ok=False)
    for mail in load_mails():
        store.upsert_mail(mail)
    known_approval_id = _pending(store, "work:m06", "delete")
    assert resolve_approval(store, actions, known_approval_id, True).status == "failed"
    missing_approval_id = _pending(store, "work:ghost", "delete")
    assert resolve_approval(store, actions, missing_approval_id, True).status == "failed"


def test_reject_marks_rejected(store):
    actions = FakeActions(store)
    aid = _pending(store, "work:m06", "delete")
    assert resolve_approval(store, actions, aid, False).status == "rejected"
    assert actions.calls == []


class FakeFetcher:
    def __init__(self):
        self.calls = []

    def fetch_recent(self, lookback_hours, max_results):
        self.calls.append((lookback_hours, max_results))
        return []


def test_fetch_for_run_backfills_on_empty_store(store):
    f = FakeFetcher()
    fetch_for_run(f, store, Settings(backfill_max=77))
    assert f.calls == [(720, 77)]


def test_fetch_for_run_is_incremental_once_live_run_finished(store):
    store.finish_run(store.start_run(dry_run=False), "ok", "")
    f = FakeFetcher()
    fetch_for_run(f, store, Settings(lookback_hours=12))
    assert f.calls == [(12, 500)]


def test_fetch_for_run_backfills_until_first_live_run(store):
    store.upsert_mail(load_mails()[0])
    store.finish_run(store.start_run(dry_run=True), "ok", "")
    f = FakeFetcher()
    fetch_for_run(f, store, Settings(backfill_max=50, lookback_hours=12))
    assert f.calls == [(720, 50)]


def _dry_then_live(store, tmp_path):
    swarm, actions = FakeSwarm(), FakeActions(store)
    settings = Settings(dry_run_dir=tmp_path / "dry_runs")
    kw = {"settings": settings, "mails": load_mails(), "swarm": swarm, "store": store}
    run_pipeline(**kw, actions=actions, dry_run=True)
    live = run_pipeline(**kw, actions=actions, dry_run=False)
    return swarm, actions, live


def test_dry_run_then_live_applies_actions(store, tmp_path):
    swarm, actions, live = _dry_then_live(store, tmp_path)
    assert len(swarm.calls) == 2
    assert sorted(c[1] for c in actions.calls if c[0] == "flag") == ["work:m01", "work:m02"]
    assert sorted(c[1] for c in actions.calls if c[0] == "unsub") == ["home:m09", "home:m10"]
    assert live.auto_unsubscribed == 2
    assert kinds(store) == [
        ("home:m11", "unsubscribe"),
        ("home:m12", "unsubscribe"),
        ("work:m06", "delete"),
    ]
    assert store.list_unapplied_decisions() == []


def test_live_run_does_not_reapply(store, tmp_path):
    _, actions, _ = _dry_then_live(store, tmp_path)
    before = len(actions.calls)
    run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=FakeSwarm(),
        store=store,
        actions=actions,
        dry_run=False,
    )
    assert [c for c in actions.calls[before:] if c[0] != "ensure_labels"] == []


def test_resolved_approval_not_recreated_by_live_run(store):
    """A rejected approval is not recreated when unapplied decisions are applied again.

    Unapplied decisions only remain after a live run that crashed mid-apply, so the test
    simulates that by clearing the applied flag after a live run.

    Args:
        store: The real store.

    Returns:
        None.
    """
    actions = FakeActions(store)
    kw = {"settings": Settings(), "mails": load_mails(), "swarm": FakeSwarm(), "store": store}
    run_pipeline(**kw, actions=actions, dry_run=False)
    for approval in store.list_approvals():
        resolve_approval(store, actions, approval.id, False)
    store.db.execute("UPDATE decisions SET applied = 0")
    store.db.commit()
    live = run_pipeline(**kw, actions=actions, dry_run=False)
    assert store.list_approvals() == []
    assert live.approvals_added == 0


def test_digest_not_blank_after_rerun(store):
    kw = {"settings": Settings(), "mails": load_mails(), "swarm": FakeSwarm(), "store": store}
    run_pipeline(**kw, actions=FakeActions(store), dry_run=False)
    s = run_pipeline(**kw, actions=FakeActions(store), dry_run=False)
    assert s.digest == "No new mail since the last run."
    assert store.latest_run().digest == "No new mail since the last run."


def test_all_undecided_batch_marks_partial(store):
    ids = {m.id for m in load_mails()}
    s = run_pipeline(
        settings=Settings(),
        mails=load_mails(),
        swarm=FakeSwarm(skip=ids),
        store=store,
        actions=FakeActions(store),
        dry_run=False,
    )
    assert s.undecided == 12
    assert store.latest_run().status == "partial"


def test_partial_live_run_keeps_backfill(store):
    run_pipeline(
        settings=Settings(),
        mails=load_mails(),
        swarm=FakeSwarm(skip={"work:m01"}),
        store=store,
        actions=FakeActions(store),
        dry_run=False,
    )
    assert store.latest_run().status == "partial"
    f = FakeFetcher()
    fetch_for_run(f, store, Settings(backfill_max=50))
    assert f.calls == [(720, 50)]


def test_undecided_mails_retried_next_run(store):
    kw = {"settings": Settings(), "store": store, "actions": FakeActions(store), "dry_run": False}
    run_pipeline(**kw, mails=load_mails(), swarm=FakeSwarm(skip={"work:m01", "work:m03"}))
    swarm = FakeSwarm()
    s = run_pipeline(**kw, mails=[], swarm=swarm)
    assert swarm.calls == [["work:m03", "work:m01"]]  # newest first, oldest last
    assert s.processed == 2 and store.is_decided("work:m01")


def test_crash_marks_run_failed(store):
    class Boom(FakeActions):
        def ensure_labels(self):
            raise RuntimeError("labels exploded")

    with pytest.raises(RuntimeError):
        run_pipeline(
            settings=Settings(),
            mails=load_mails(),
            swarm=FakeSwarm(),
            store=store,
            actions=Boom(store),
            dry_run=False,
        )
    run = store.latest_run()
    assert run.status == "failed" and run.finished_at is not None
    assert "labels exploded" in run.digest


def test_double_approve_runs_action_once(store):
    import threading
    import time

    for m in load_mails():
        store.upsert_mail(m)

    class Slow(FakeActions):
        def trash(self, mail_id):
            time.sleep(0.05)
            return super().trash(mail_id)

    actions = Slow(store)
    aid = _pending(store, "work:m06", "delete")
    results = []

    def approve():
        try:
            results.append(resolve_approval(store, actions, aid, True).status)
        except ValueError:
            results.append("not pending")

    threads = [threading.Thread(target=approve) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [c for c in actions.calls if c[0] == "trash"] == [("trash", "work:m06")]
    assert sorted(results) == ["done", "not pending"]


def test_approve_action_exception_marks_failed(store):
    for m in load_mails():
        store.upsert_mail(m)

    class Broken(FakeActions):
        def trash(self, mail_id):
            raise RuntimeError("no gmail")

    aid = _pending(store, "work:m06", "delete")
    with pytest.raises(RuntimeError):
        resolve_approval(store, Broken(store), aid, True)
    assert store.get_approval(aid).status == "failed"


def test_refuses_when_run_in_progress(store, tmp_path):
    from pigeon.pipeline import RunInProgress

    store.start_run(dry_run=False)  # e.g. a cron run in another process
    swarm = FakeSwarm()
    with pytest.raises(RunInProgress):
        run_pipeline(
            settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
            mails=load_mails(),
            swarm=swarm,
            store=store,
            actions=None,
            dry_run=True,
        )
    assert swarm.calls == []
    assert store.has_running_run()


def test_stale_running_run_is_ignored(store):
    from datetime import UTC, datetime, timedelta

    run = store.start_run(dry_run=False)
    old = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    store.db.execute("UPDATE runs SET started_at=? WHERE id=?", (old, run))
    assert not store.has_running_run()


def test_cli_run_refuses_when_run_in_progress(tmp_path, monkeypatch):
    from pigeon.cli import main

    db = tmp_path / "cli.db"
    Store(db).start_run(dry_run=False)
    monkeypatch.setenv("PIGEON_DB_PATH", str(db))
    monkeypatch.setattr(
        "pigeon.cli._service_and_settings", lambda s: pytest.fail("must not touch Gmail")
    )
    with pytest.raises(SystemExit) as exc:
        main(["run"])
    assert "run already in progress" in str(exc.value.code)


def test_fetch_window_covers_gap_since_last_run(store):
    from datetime import UTC, datetime, timedelta

    t0 = datetime(2026, 12, 1, 7, tzinfo=UTC)
    run = store.start_run(dry_run=False)
    store.finish_run(run, "ok", "")
    store.db.execute("UPDATE runs SET started_at=? WHERE id=?", (t0.isoformat(), run))
    assert store.last_ok_live_run_started_at() == t0
    f = FakeFetcher()
    fetch_for_run(f, store, Settings(lookback_hours=24), now=t0 + timedelta(hours=50))
    fetch_for_run(f, store, Settings(lookback_hours=24), now=t0 + timedelta(hours=3))
    fetch_for_run(f, store, Settings(lookback_hours=24), now=t0 + timedelta(days=90))
    assert f.calls == [(50, 500), (24, 500), (720, 500)]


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
    stamps = iter(["20261201T000000Z", "20261202T000000Z", "20261203T000000Z"])
    monkeypatch.setattr("pigeon.pipeline.dry_run_stamp", lambda: next(stamps))
    dry_dir = tmp_path / "dry_runs"
    settings = Settings(dry_run_dir=dry_dir, dry_run_keep=2)
    written: list[Path] = []
    for _ in range(3):
        summary = run_pipeline(
            settings=settings,
            mails=load_mails(),
            swarm=FakeSwarm(),
            store=store,
            actions=None,
            dry_run=True,
        )
        written.append(Path(summary.dry_run_store))
    remaining = sorted(path.name.split("-")[0] for path in dry_dir.glob("*.db"))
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
        mails=load_mails(),
        swarm=FakeSwarm(),
        store=store,
        actions=FakeActions(store),
        dry_run=False,
    )
    swarm = FakeSwarm()
    summary = run_pipeline(
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=swarm,
        store=store,
        actions=FakeActions(store),
        dry_run=True,
    )
    assert swarm.calls == []
    assert summary.processed == 0
    assert summary.digest == "No new mail since the last run."
    assert Path(summary.dry_run_store).is_file()


def test_account_error_stops_run_and_marks_rest_undecided(store, tmp_path):
    swarm = FakeSwarm(account_error_on_call=2)
    summary = run_pipeline(
        settings=Settings(batch_size=5, dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=swarm,
        store=store,
        actions=FakeActions(store),
        dry_run=False,
    )
    assert len(swarm.calls) == 2
    assert summary.processed == 5 and summary.undecided == 7
    assert [m.id for m in load_mails() if not store.is_decided(m.id)] == [
        m.id for m in load_mails()[5:]
    ]
    assert summary.digest.startswith("Run stopped: ")
    assert "credit balance is too low" in summary.digest
    run = store.latest_run()
    assert run.status == "failed" and run.digest == summary.digest
    assert summary.status == "failed"


def test_account_error_on_first_batch_sends_no_further_batch(store, tmp_path):
    swarm = FakeSwarm(account_error_on_call=1)
    summary = run_pipeline(
        settings=Settings(batch_size=5, dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=swarm,
        store=store,
        actions=None,
        dry_run=True,
    )
    assert len(swarm.calls) == 1
    assert summary.processed == 0 and summary.undecided == 12
    assert Store(Path(summary.dry_run_store)).latest_run().status == "failed"


def test_fetch_for_run_logs_window_and_count(store, caplog):
    caplog.set_level(logging.INFO, logger="pigeon")
    fetch_for_run(FakeFetcher(), store, Settings(backfill_max=77))
    assert "fetching mails: backfill, last 720 hours, at most 77" in caplog.text
    assert "fetched 0 mails in" in caplog.text


def test_run_logs_batch_progress(store, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="pigeon")
    run_pipeline(
        settings=Settings(batch_size=5, dry_run_dir=tmp_path / "dry_runs"),
        mails=load_mails(),
        swarm=FakeSwarm(),
        store=store,
        actions=None,
        dry_run=True,
    )
    assert "batch 1/3 started (5 mails)" in caplog.text
    assert "batch 1/3 finished in" in caplog.text and ": 5 decided, 0 undecided" in caplog.text
    assert "batch 3/3 started (2 mails)" in caplog.text
    assert "batch 3/3 finished in" in caplog.text
