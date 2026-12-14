import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from pigeon.accounts.model import Account
from pigeon.api import Deps, create_app
from pigeon.config import Settings
from pigeon.pipeline import FetchResult, RunSummary
from pigeon.store import Store
from pigeon.swarm.schema import Decision, MailItem, Signals, split_mail_id

NOW = datetime(2026, 12, 8, 18, tzinfo=UTC)


def make_mail(mail_id: str, hour: int = 12, **overrides: Any) -> MailItem:
    """Build an account-scoped mail from a full mail id.

    Args:
        mail_id: Full id in the form `account_id:native_id`.
        hour: Hour of the mail date on 2026-12-08.
        **overrides: Fields that replace the defaults.

    Returns:
        The mail item.
    """
    account_id, native_id = split_mail_id(mail_id)
    base = dict(  # noqa: C408
        id=mail_id, account_id=account_id, native_id=native_id, thread_id="t-" + mail_id, from_name="Ann", from_addr="ann@example.com",
        to=["me@example.com"], cc=[], subject=f"Subject {mail_id}",
        date=datetime(2026, 12, 8, hour, tzinfo=UTC), snippet="snip", body=f"body of {mail_id}",
        labels=["INBOX"],
        signals=Signals(
            user_in_to=True, thread_started_by_user=False,
            has_list_unsubscribe=False, one_click=False,
        ),
    )  # fmt: skip
    base.update(overrides)
    return MailItem(**base)


def make_decision(mail_id, category="work", priority=50, flag=False):
    return Decision(
        mail_id=mail_id, category=category, priority=priority, flag_today=flag,
        needs_reply=flag, priority_reason="why", summary="sum", triage_ad_confidence=0.0,
        delete_candidate=False,
    )  # fmt: skip


class FakeActions:
    """Provider fake that records trash calls and returns a configured draft id."""

    def __init__(self, draft_id: str | None = "d1", trash_ok: bool = True) -> None:
        """Configure the draft id and the trash outcome.

        Args:
            draft_id: Draft id returned by `create_draft`.
            trash_ok: Outcome returned by `trash`.

        Returns:
            None.
        """
        self.draft_id = draft_id
        self.trash_ok = trash_ok
        self.trashed = []

    def trash(self, mail: MailItem) -> bool:
        """Record a trash call.

        Args:
            mail: Mail being trashed.

        Returns:
            The configured trash outcome.
        """
        self.trashed.append(mail.id)
        return self.trash_ok

    def unsubscribe(self, mail: MailItem, allow_get: bool = False) -> bool:
        """Pretend to unsubscribe.

        Args:
            mail: The mail the call is about.
            allow_get: Whether a GET fallback is allowed.

        Returns:
            Always True.
        """
        return True

    def create_draft(self, reply_to: MailItem, body: str) -> str | None:
        """Return the configured draft id.

        Args:
            reply_to: Mail being answered.
            body: Reply body.

        Returns:
            The configured draft id.
        """
        return self.draft_id


class FakeReply:
    def chat(self, mail, decision, message):
        yield "Hello "
        yield f"re {mail.id}: {message}"


class FakeSwarm:
    """Placeholder swarm; the pipeline is stubbed in these tests."""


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
def store(tmp_path):
    return Store(tmp_path / "api.db")


@pytest.fixture
def actions() -> FakeActions:
    """Build a provider fake.

    Returns:
        The fake.
    """
    return FakeActions()


def empty_fetch() -> FetchResult:
    """Build a fetch result without mails, accounts or errors.

    Returns:
        The empty fetch result.
    """
    return FetchResult(mails=[], synced={}, errors={})


def make_deps(store: Store, provider: Any = None, **overrides: Any) -> Deps:
    """Build dependencies around one provider fake, with overridable fields.

    Args:
        store: The store the API serves.
        provider: Provider returned for every account, defaulting to a fresh fake.
        **overrides: `Deps` fields that replace the defaults.

    Returns:
        The dependencies.
    """
    chosen: Any = provider if provider is not None else FakeActions()
    fields: dict[str, Any] = {
        "store": store,
        "settings": Settings(),
        "accounts": lambda: [Account(id="work", provider="gmail", address="me@example.com")],
        "providers": lambda: ({"work": chosen}, {}),
        "provider_for": lambda account_id: chosen,
        "swarm": lambda: FakeSwarm(),
        "reply": lambda: FakeReply(),
        "fetch": empty_fetch,
        "now": lambda: NOW,
    }
    fields.update(overrides)
    return Deps(**fields)


@pytest.fixture
def client(store: Store, actions: FakeActions) -> TestClient:
    """Build a test client over the default dependencies.

    Args:
        store: The store fixture.
        actions: The provider fake or fleet used by the test.

    Returns:
        The client.
    """
    return TestClient(create_app(make_deps(store, actions)))


def seed(store):
    store.upsert_mail(make_mail("work:m1", 9))
    store.upsert_mail(make_mail("work:m2", 10))
    store.upsert_mail(make_mail("work:m3", 11))
    store.upsert_mail(make_mail("work:m4", 12))
    run = store.start_run(False)
    store.save_decision(run, make_decision("work:m1", "work", 40, True))
    store.save_decision(run, make_decision("work:m2", "personal", 90, True))
    store.save_decision(run, make_decision("work:m3", "newsletter", 10, False))
    store.finish_run(run, "done", "# Digest")
    return run


def test_digest_404_when_no_run(client):
    assert client.get("/digest/today").status_code == 404


def test_digest_returns_flagged_sorted(client, store):
    run = seed(store)
    r = client.get("/digest/today")
    assert r.status_code == 200
    body = r.json()
    assert body["run_id"] == run
    assert body["digest"] == "# Digest"
    assert body["finished_at"] is not None
    assert [m["id"] for m in body["flagged"]] == ["work:m2", "work:m1"]
    assert "body" not in body["flagged"][0]
    assert body["flagged"][0]["decision"]["category"] == "personal"


def test_digest_skips_running_run(client, store):
    run = seed(store)
    store.start_run(False)
    body = client.get("/digest/today").json()
    assert body["run_id"] == run and body["digest"] == "# Digest"


def test_digest_flagged_limited_to_window(client, store):
    seed(store)
    store.upsert_mail(make_mail("work:old", date=datetime(2026, 12, 6, 9, tzinfo=UTC)))
    run = store.start_run(False)
    store.save_decision(run, make_decision("work:old", "work", 99, True))
    store.finish_run(run, "ok", "d")
    assert [m["id"] for m in client.get("/digest/today").json()["flagged"]] == [
        "work:m2",
        "work:m1",
    ]


def test_mails_filter_flagged(client, store):
    seed(store)
    assert {m["id"] for m in client.get("/mails").json()} == {
        "work:m1",
        "work:m2",
        "work:m3",
        "work:m4",
    }
    assert [m["id"] for m in client.get("/mails?flagged=true").json()] == ["work:m2", "work:m1"]
    assert [m["id"] for m in client.get("/mails?category=newsletter").json()] == ["work:m3"]
    undecided = next(m for m in client.get("/mails").json() if m["id"] == "work:m4")
    assert undecided["decision"] is None
    assert undecided["date"].endswith(("Z", "+00:00"))


def test_mails_unknown_category_422(client):
    assert client.get("/mails?category=bogus").status_code == 422


def test_mail_404(client):
    assert client.get("/mails/nope").status_code == 404


def test_mail_detail_has_body_and_decision(client, store):
    seed(store)
    j = client.get("/mails/work:m2").json()
    assert j["body"] == "body of work:m2"
    assert j["decision"]["priority"] == 90
    assert client.get("/mails/work:m4").json()["decision"] is None


def test_approve_flow_and_409_on_second_approve(client, store, actions):
    seed(store)
    aid = store.add_approval("work:m3", "delete", ["stale"])
    assert [a["id"] for a in client.get("/approvals").json()] == [aid]
    r = client.post(f"/approvals/{aid}", json={"approve": True})
    assert r.status_code == 200
    assert r.json()["status"] == "done"
    assert actions.trashed == ["work:m3"]
    assert client.post(f"/approvals/{aid}", json={"approve": True}).status_code == 409
    assert client.post("/approvals/999", json={"approve": True}).status_code == 404
    assert client.get("/approvals").json() == []


def test_reject_does_not_need_gmail(store: Store) -> None:
    """Reject does not need gmail.

    Args:
        store: The store fixture.

    Returns:
        None.
    """

    def no_gmail(*arguments: str) -> NoReturn:
        """Fail like a missing Gmail authorization.

        Args:
            *arguments: Ignored, so it serves as `provider_for` too.

        Returns:
            Never returns.

        Raises:
            HTTPException: Always, with status 503.
        """
        raise HTTPException(503, "no gmail")

    deps = make_deps(
        store, providers=no_gmail, provider_for=no_gmail, swarm=no_gmail, reply=no_gmail
    )
    c = TestClient(create_app(deps))
    seed(store)
    aid = store.add_approval("work:m3", "delete", ["stale"])
    r = c.post(f"/approvals/{aid}", json={"approve": False})
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"


def test_batch_approvals_partial_failure(client, store, actions):
    seed(store)
    a1 = store.add_approval("work:m1", "delete", ["x"])
    a2 = store.add_approval("work:m2", "delete", ["y"])
    store.resolve_approval(a2, "rejected")
    a3 = store.add_approval("work:m3", "delete", ["z"])
    r = client.post("/approvals/batch", json={"ids": [a1, a2, 999, a3], "approve": True})
    assert r.status_code == 200
    out = r.json()
    assert [(o["id"], o["ok"], o["error"]) for o in out] == [
        (a1, True, None),
        (a2, False, "not pending"),
        (999, False, "not found"),
        (a3, True, None),
    ]
    assert out[0]["approval"]["status"] == "done"
    assert out[1]["approval"] is None
    assert actions.trashed == ["work:m1", "work:m3"]


def test_actions_limit(client: TestClient, store: Store) -> None:
    """The actions route honours its limit and exposes the account id.

    Args:
        client: The API test client.
        store: The store fixture.

    Returns:
        None.
    """
    for index in range(5):
        store.log_action("work:m1", f"a{index}", "ok", "d")
    rows = client.get("/actions?limit=2").json()
    assert [row["action"] for row in rows] == ["a4", "a3"]
    assert set(rows[0]) == {"id", "account_id", "mail_id", "action", "status", "detail", "at"}


def test_post_runs_dry_run(store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Post runs dry run.

    Args:
        store: The store fixture.
        monkeypatch: Pytest fixture used to patch the environment.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    seen = {}

    def fake_run_pipeline(**kw: Any) -> RunSummary:
        """Record the pipeline arguments and return a fixed summary.

        Args:
            **kw: The keyword arguments of `run_pipeline`.

        Returns:
            A fixed summary.
        """
        seen.update(kw)
        return RunSummary(run_id="r1", processed=2, digest="d")

    monkeypatch.setattr("pigeon.api.run_pipeline", fake_run_pipeline)
    mails = [make_mail("work:m1")]
    swarm = FakeSwarm()
    fetch = FetchResult(mails=mails, synced={}, errors={})
    deps = make_deps(
        store,
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        providers=lambda: pytest.fail("no providers on a dry run"),
        swarm=lambda: swarm,
        fetch=lambda: fetch,
    )
    c = TestClient(create_app(deps))
    r = c.post("/runs", json={"dry_run": True})
    assert r.status_code == 200
    assert r.json()["run_id"] == "r1"
    assert r.json()["processed"] == 2
    assert seen["dry_run"] is True
    assert seen["providers"] is None
    assert seen["swarm"] is swarm
    assert seen["fetch"] is fetch


def test_post_runs_reports_dry_run_store(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The /runs response carries `dry_run_store`: the path for dry runs, empty for live.

    Args:
        store: The real store the API serves.
        monkeypatch: Pytest fixture used to stub the pipeline.
        tmp_path: Pytest temporary directory for the dry-run directory.

    Returns:
        None.
    """

    def fake_run_pipeline(**kw: Any) -> RunSummary:
        """Return a summary that depends on the dry-run flag.

        Args:
            **kw: The keyword arguments of `run_pipeline`.

        Returns:
            A summary with or without a dry-run store path.
        """
        if kw["dry_run"]:
            return RunSummary(run_id="r1", dry_run_store="/snap/x.db")
        return RunSummary(run_id="r2")

    monkeypatch.setattr("pigeon.api.run_pipeline", fake_run_pipeline)
    deps = make_deps(store, settings=Settings(dry_run_dir=tmp_path / "dry_runs"))
    c = TestClient(create_app(deps))
    assert c.post("/runs", json={"dry_run": True}).json()["dry_run_store"] == "/snap/x.db"
    assert c.post("/runs", json={"dry_run": False}).json()["dry_run_store"] == ""


def test_post_runs_live_uses_providers(
    client: TestClient, actions: FakeActions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Post runs live uses providers.

    Args:
        client: The API test client.
        actions: The provider fake or fleet used by the test.
        monkeypatch: Pytest fixture used to patch the environment.

    Returns:
        None.
    """
    seen = {}
    monkeypatch.setattr(
        "pigeon.api.run_pipeline",
        lambda **kw: seen.update(kw) or RunSummary(run_id="r2"),
    )
    assert client.post("/runs", json={"dry_run": False}).status_code == 200
    assert seen["providers"] == {"work": actions}
    assert seen["dry_run"] is False


def test_post_runs_503_without_provisioning(store: Store) -> None:
    """Post runs 503 without provisioning.

    Args:
        store: The store fixture.

    Returns:
        None.
    """

    def missing() -> NoReturn:
        """Fail like a missing provisioning.

        Returns:
            Never returns.

        Raises:
            HTTPException: Always, with status 503.
        """
        raise HTTPException(503, "run `pigeon provision` first")

    deps = make_deps(store, swarm=missing, reply=missing)
    r = TestClient(create_app(deps)).post("/runs", json={"dry_run": False})
    assert r.status_code == 503
    assert r.json()["detail"] == "run `pigeon provision` first"


def test_chat_streams_text(client, store):
    seed(store)
    r = client.post("/mails/work:m1/chat", json={"message": "hi"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "utf-8" in r.headers["content-type"]
    assert r.text == "Hello re work:m1: hi"
    assert client.post("/mails/nope/chat", json={"message": "hi"}).status_code == 404


def test_draft_saved(client, store):
    seed(store)
    r = client.post("/mails/work:m1/draft", json={"body": "Thanks"})
    assert r.status_code == 200
    assert r.json() == {"draft_id": "d1", "account_id": "work"}
    assert client.post("/mails/nope/draft", json={"body": "x"}).status_code == 404


def test_draft_502_on_gmail_failure(client, store, actions):
    seed(store)
    actions.draft_id = None
    r = client.post("/mails/work:m1/draft", json={"body": "Thanks"})
    assert r.status_code == 502


def test_post_runs_requires_body(store: Store) -> None:
    """Post runs requires body.

    Args:
        store: The store fixture.

    Returns:
        None.
    """
    deps = make_deps(store, swarm=lambda: pytest.fail("swarm called"))
    c = TestClient(create_app(deps))
    assert c.post("/runs").status_code == 422
    assert c.post("/runs", json={}).status_code == 422


def test_post_runs_concurrent_returns_409(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Post runs concurrent returns 409.

    Args:
        store: The store fixture.
        monkeypatch: Pytest fixture used to patch the environment.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    started, release = threading.Event(), threading.Event()

    def slow_pipeline(**kw: Any) -> RunSummary:
        """Block until released, then return a fixed summary.

        Args:
            **kw: The keyword arguments of `run_pipeline`.

        Returns:
            A fixed summary.
        """
        started.set()
        release.wait(5)
        return RunSummary(run_id="r1")

    monkeypatch.setattr("pigeon.api.run_pipeline", slow_pipeline)
    deps = make_deps(store, settings=Settings(dry_run_dir=tmp_path / "dry_runs"))
    c = TestClient(create_app(deps))
    first = {}
    t = threading.Thread(target=lambda: first.update(r=c.post("/runs", json={"dry_run": True})))
    t.start()
    assert started.wait(5)
    r = c.post("/runs", json={"dry_run": True})
    assert r.status_code == 409
    assert r.json()["detail"] == "run already in progress"
    release.set()
    t.join(5)
    assert first["r"].status_code == 200
    assert c.post("/runs", json={"dry_run": True}).status_code == 200


def test_run_lock_released_by_worker(store: Store, tmp_path: Path) -> None:
    """Run lock released by worker.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    calls = []

    def swarm() -> FakeSwarm:
        """Fail the first call with a 503, then return a swarm.

        Returns:
            The swarm fake.

        Raises:
            HTTPException: On the first call, with status 503.
        """
        calls.append(1)
        if len(calls) == 1:
            raise HTTPException(503, "run `pigeon provision` first")
        return FakeSwarm()

    deps = make_deps(store, settings=Settings(dry_run_dir=tmp_path / "dry_runs"), swarm=swarm)
    c = TestClient(create_app(deps))
    assert c.post("/runs", json={"dry_run": True}).status_code == 503
    assert c.post("/runs", json={"dry_run": True}).status_code == 200


def test_post_runs_409_when_run_in_progress_elsewhere(store: Store, tmp_path: Path) -> None:
    """Post runs 409 when run in progress elsewhere.

    Args:
        store: The store fixture.
        tmp_path: Pytest temporary directory.

    Returns:
        None.
    """
    store.start_run(False)
    deps = make_deps(
        store,
        settings=Settings(dry_run_dir=tmp_path / "dry_runs"),
        fetch=lambda: pytest.fail("must not fetch"),
    )
    r = TestClient(create_app(deps)).post("/runs", json={"dry_run": True})
    assert r.status_code == 409
    assert r.json()["detail"] == "run already in progress"


def test_untrusted_host_rejected(client):
    assert client.get("/approvals", headers={"host": "evil.example.com"}).status_code == 400
    assert client.get("/approvals", headers={"host": "127.0.0.1:8000"}).status_code == 200
    assert client.get("/approvals", headers={"host": "localhost:8000"}).status_code == 200


TWO_ACCOUNTS: list[Account] = [
    Account(id="work", provider="gmail", address="me@example.com", display_name="Work"),
    Account(id="home", provider="gmail", address="home@example.com"),
]


def seed_two_accounts(store: Store) -> None:
    """Store one flagged mail per account.

    Args:
        store: The store to fill.

    Returns:
        None.
    """
    store.upsert_mail(make_mail("work:m01", 9))
    store.upsert_mail(make_mail("home:m02", 10))
    run_id: str = store.start_run(False)
    store.save_decision(run_id, make_decision("work:m01", "work", 40, True))
    store.save_decision(run_id, make_decision("home:m02", "personal", 90, True))
    store.finish_run(run_id, "done", "# Digest")


@pytest.fixture
def two_account_client(store: Store) -> TestClient:
    """Build a client with two registered accounts and a distinct provider fake for each.

    Args:
        store: The store fixture.

    Returns:
        The client.
    """
    fleet: dict[str, FakeActions] = {
        "work": FakeActions(draft_id="work-draft"),
        "home": FakeActions(draft_id="home-draft"),
    }
    deps: Deps = make_deps(
        store,
        accounts=lambda: TWO_ACCOUNTS,
        providers=lambda: (fleet, {}),
        provider_for=lambda account_id: fleet[account_id],
    )
    seed_two_accounts(store)
    return TestClient(create_app(deps))


def test_mail_out_has_account_id_not_native_id(two_account_client: TestClient) -> None:
    """Mail lists and details carry the account id and hide the native id.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    listed: dict[str, Any] = two_account_client.get("/mails").json()[0]
    detail: dict[str, Any] = two_account_client.get("/mails/home:m02").json()
    assert listed["account_id"] == "home"
    assert "native_id" not in listed
    assert detail["account_id"] == "home"
    assert "native_id" not in detail


def test_get_mail_with_colon_id(two_account_client: TestClient) -> None:
    """A mail id with a colon is used as-is in the path.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    response = two_account_client.get("/mails/work:m01")
    assert response.status_code == 200
    assert response.json()["id"] == "work:m01"


def test_list_mails_repeated_account_filter(two_account_client: TestClient) -> None:
    """The account filter is repeatable and an unknown id matches nothing.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    both = two_account_client.get("/mails", params=[("account", "work"), ("account", "home")])
    only_home = two_account_client.get("/mails", params=[("account", "home")])
    unknown = two_account_client.get("/mails", params=[("account", "gone")])
    assert {mail["id"] for mail in both.json()} == {"work:m01", "home:m02"}
    assert [mail["id"] for mail in only_home.json()] == ["home:m02"]
    assert unknown.status_code == 200
    assert unknown.json() == []


def test_digest_flagged_filtered_by_account(two_account_client: TestClient) -> None:
    """The account filter narrows the flagged mails and keeps the digest text.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    body: dict[str, Any] = two_account_client.get("/digest/today", params={"account": "work"}).json()
    assert [mail["id"] for mail in body["flagged"]] == ["work:m01"]
    assert body["digest"] == "# Digest"


def test_approvals_and_actions_filter_and_expose_account(
    two_account_client: TestClient, store: Store
) -> None:
    """Approvals and actions expose the account id and accept the account filter.

    Args:
        two_account_client: Client over two accounts.
        store: The store behind the client.

    Returns:
        None.
    """
    store.add_approval("work:m01", "delete", ["stale"])
    store.add_approval("home:m02", "delete", ["stale"])
    store.log_action("work:m01", "trash", "ok")
    store.log_action("home:m02", "trash", "ok")
    approvals = two_account_client.get("/approvals", params={"account": "home"}).json()
    actions_log = two_account_client.get("/actions", params={"account": "work"}).json()
    assert [item["account_id"] for item in approvals] == ["home"]
    assert [item["account_id"] for item in actions_log] == ["work"]
    assert len(two_account_client.get("/approvals").json()) == 2


def test_get_accounts_has_no_secret_fields(two_account_client: TestClient) -> None:
    """The accounts route lists the registry in order without connection settings.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    response = two_account_client.get("/accounts")
    assert response.status_code == 200
    assert set(response.json()[0]) == {"id", "provider", "address", "display_name"}
    assert [account["id"] for account in response.json()] == ["work", "home"]


def test_draft_defaults_to_mail_account(two_account_client: TestClient) -> None:
    """Without an account id the draft goes to the account of the mail.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    response = two_account_client.post("/mails/home:m02/draft", json={"body": "Hi"})
    assert response.json() == {"draft_id": "home-draft", "account_id": "home"}


def test_draft_from_other_account(two_account_client: TestClient) -> None:
    """A chosen account receives the draft of a mail of another account.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    response = two_account_client.post(
        "/mails/work:m01/draft", json={"body": "Hi", "account_id": "home"}
    )
    assert response.json() == {"draft_id": "home-draft", "account_id": "home"}


def test_draft_unknown_account_is_422(two_account_client: TestClient) -> None:
    """An account id outside the registry is a 422.

    Args:
        two_account_client: Client over two accounts.

    Returns:
        None.
    """
    response = two_account_client.post(
        "/mails/work:m01/draft", json={"body": "Hi", "account_id": "gone"}
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "unknown account gone"


def test_draft_account_without_auth_is_503(store: Store) -> None:
    """A registered account without authorization gives 503.

    Args:
        store: The store fixture.

    Returns:
        None.
    """

    def unauthorized(account_id: str) -> NoReturn:
        """Fail like an account that needs authorization.

        Args:
            account_id: Ignored.

        Returns:
            Never returns.

        Raises:
            HTTPException: Always, with status 503.
        """
        raise HTTPException(503, "run `pigeon accounts auth` first")

    seed_two_accounts(store)
    deps: Deps = make_deps(store, accounts=lambda: TWO_ACCOUNTS, provider_for=unauthorized)
    response = TestClient(create_app(deps)).post(
        "/mails/work:m01/draft", json={"body": "Hi", "account_id": "home"}
    )
    assert response.status_code == 503


def test_approve_for_removed_account_is_503_and_stays_pending(store: Store) -> None:
    """Approving an approval of a removed account gives 503 and leaves it pending.

    Args:
        store: The store fixture.

    Returns:
        None.
    """

    def removed(account_id: str) -> NoReturn:
        """Fail like an account that is no longer registered.

        Args:
            account_id: The account id asked for.

        Returns:
            Never returns.

        Raises:
            HTTPException: Always, with status 503.
        """
        raise HTTPException(503, f"account {account_id} is not available")

    seed_two_accounts(store)
    approval_id: int = store.add_approval("home:m02", "delete", ["stale"])
    deps: Deps = make_deps(store, provider_for=removed)
    client: TestClient = TestClient(create_app(deps))
    response = client.post(f"/approvals/{approval_id}", json={"approve": True})
    assert response.status_code == 503
    assert client.get("/approvals").json()[0]["status"] == "pending"


def test_run_response_lists_accounts(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run response carries the per-account outcome.

    Args:
        store: The store fixture.
        monkeypatch: Pytest fixture used to stub the pipeline.

    Returns:
        None.
    """

    def fake_run_pipeline(**keyword_arguments: Any) -> RunSummary:
        """Return a summary naming a failing account.

        Args:
            **keyword_arguments: The arguments of `run_pipeline`.

        Returns:
            The summary.
        """
        return RunSummary(
            run_id="r1", status="partial", accounts={"work": "ok", "home": "AuthRequired: expired"}
        )

    monkeypatch.setattr("pigeon.api.run_pipeline", fake_run_pipeline)
    client: TestClient = TestClient(create_app(make_deps(store)))
    body: dict[str, Any] = client.post("/runs", json={"dry_run": True}).json()
    assert body["accounts"] == {"work": "ok", "home": "AuthRequired: expired"}
