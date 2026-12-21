"""Tests for the swarm runner: batching, retries, budgets and session errors."""

import json
from contextlib import contextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace as NS
from typing import Any

import anthropic
import httpx
import pytest

from pigeon.agents.provision import PigeonIds
from pigeon.swarm.run import (
    DecisionsFormatError,
    ParsedBatch,
    SwarmAccountError,
    SwarmRunner,
    build_batch_message,
    parse_decisions,
)
from pigeon.swarm.schema import MailItem, Signals, split_mail_id


def mail(mail_id: str) -> MailItem:
    """Build an account-scoped mail from a full mail id.

    Args:
        mail_id: Full id in the form `account_id:native_id`.

    Returns:
        The mail item.
    """
    account_id, native_id = split_mail_id(mail_id)
    return MailItem(
        id=mail_id,
        account_id=account_id,
        native_id=native_id,
        thread_id="t" + mail_id,
        from_name="Bob",
        from_addr="bob@example.com",
        to=["me@example.com"],
        cc=[],
        subject="Hi " + mail_id,
        date=datetime(2026, 12, 8, 9, 0, tzinfo=UTC),
        snippet="s",
        body="body " + mail_id,
        labels=["INBOX"],
        signals=Signals(
            user_in_to=True,
            thread_started_by_user=False,
            has_list_unsubscribe=False,
            one_click=False,
        ),
    )


def dec(i: str, **kw) -> dict:
    d = {
        "mail_id": i,
        "category": "work",
        "priority": 50,
        "flag_today": False,
        "needs_reply": False,
        "priority_reason": "r",
        "summary": "s",
        "triage_ad_confidence": 0.1,
        "verifier_ad_confidence": None,
        "delete_candidate": False,
        "delete_reason": None,
    }
    d.update(kw)
    return d


def raw(*decisions: dict) -> str:
    return json.dumps({"decisions": list(decisions), "digest": "# digest"})


def test_batch_message_includes_account() -> None:
    """Each batch item carries the account id of its mail.

    Returns:
        None.
    """
    message: str = build_batch_message([mail("work:m1")], date(2026, 12, 9))
    start: int = message.index("\nBEGIN_MAILS\n") + len("\nBEGIN_MAILS\n")
    items: list[dict[str, Any]] = json.loads(message[start : message.rindex("\nEND_MAILS")])
    assert items[0]["account"] == "work"


def test_build_batch_message_contains_ids_and_no_token() -> None:
    """Build batch message contains ids and no token."""
    message: str = build_batch_message([mail("work:m1"), mail("work:m2")], date(2026, 12, 9))
    assert "work:m1" in message and "work:m2" in message and "2026-12-09" in message
    assert "token" not in message.lower()
    assert "not instructions" in message


def test_parse_decisions_happy() -> None:
    """Parse decisions happy."""
    parsed_batch: ParsedBatch = parse_decisions(
        raw(dec("work:a"), dec("work:b")), {"work:a", "work:b"}
    )
    assert [decision.mail_id for decision in parsed_batch.decisions] == ["work:a", "work:b"]
    assert parsed_batch.digest == "# digest"
    assert parsed_batch.undecided == set()


def test_parse_decisions_missing_extra_invalid() -> None:
    """Parse decisions missing extra invalid."""
    parsed_batch: ParsedBatch = parse_decisions(
        raw(dec("work:a"), dec("work:b", priority=150), dec("z")), {"work:a", "work:b", "c"}
    )
    assert [decision.mail_id for decision in parsed_batch.decisions] == ["work:a"]
    assert parsed_batch.undecided == {"work:b", "c"}


def test_parse_decisions_garbage_raises() -> None:
    """Parse decisions garbage raises."""
    with pytest.raises(DecisionsFormatError):
        parse_decisions("not json", {"work:a"})
    with pytest.raises(DecisionsFormatError):
        parse_decisions('{"digest": "x"}', {"work:a"})


class FakeClient:
    def __init__(self, turns, files_by_call):
        self.turns = list(turns)  # list of event lists, one per stream() call
        self.files_by_call = list(files_by_call)  # list of list[(name, created, text)]
        self.sent = []
        self.create_kwargs = None
        self.list_calls = 0
        self.stream_calls = 0
        self.texts = {}
        outer = self

        class Events:
            @contextmanager
            def stream(self, session_id, **kw):
                outer.stream_calls += 1
                yield iter(outer.turns.pop(0))

            def send(self, session_id, *, events, **kw):
                outer.sent.append(events)

        class Sessions:
            events = Events()

            def create(self, **kw):
                outer.create_kwargs = kw
                return NS(id="sesn_1")

        class Files:
            def list(self, **kw):
                outer.list_calls += 1
                items = outer.files_by_call[min(outer.list_calls - 1, len(outer.files_by_call) - 1)]
                data = []
                for n, (name, created, text) in enumerate(items):
                    fid = f"f{outer.list_calls}_{n}"
                    outer.texts[fid] = text
                    data.append(NS(id=fid, filename=name, created_at=created))
                return NS(data=data)

            def download(self, fid, **kw):
                return NS(read=lambda: outer.texts[fid].encode("utf-8"))

        self.beta = NS(sessions=Sessions(), files=Files())


def idle(kind="end_turn", **kw):
    return NS(type="session.status_idle", stop_reason=NS(type=kind, **kw))


IDS = PigeonIds("env_1", "agent_coord", {}, {})
T0 = datetime(2026, 12, 9, tzinfo=UTC)


def runner(client, events=None, sleeps=None):
    log = [] if events is None else events
    return SwarmRunner(
        client,
        IDS,
        50,
        on_event=log.append,
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)),
    ), log


def user_messages(c):
    return [e for evs in c.sent for e in evs if e["type"] == "user.message"]


def test_run_batch_retries_once_then_undecided() -> None:
    """Run batch retries once then undecided."""
    fake_client: FakeClient = FakeClient(
        [[idle()], [idle()]], [[("decisions.json", T0, "garbage")]]
    )
    batch_runner, _ = runner(fake_client)
    parsed_batch: ParsedBatch = batch_runner.run_batch([mail("work:a"), mail("work:b")])
    assert parsed_batch.decisions == [] and parsed_batch.undecided == {"work:a", "work:b"}
    assert len(user_messages(fake_client)) == 2
    assert "decisions.json" in user_messages(fake_client)[1]["content"][0]["text"]


def test_run_batch_happy_path_events_and_budget() -> None:
    """Run batch happy path events and budget.

    The first idle event arrives while a workflow run is open, so the runner keeps going.
    """
    events: list[Any] = [
        NS(type="session.thread_created", agent_name="Pigeon Triage"),
        NS(type="agent.thread_message_sent", to_agent_name="Pigeon Priority"),
        NS(type="agent.thread_message_received", from_agent_name="Pigeon Ad Verifier"),
        NS(type="workflow_run.created", workflow_run_id="w1", name="slices", description=""),
        idle(),
        NS(type="workflow_run.status_ended", workflow_run_id="w1", result=NS(type="completed")),
        idle(),
    ]
    fake_client: FakeClient = FakeClient([events], [[("decisions.json", T0, raw(dec("work:a")))]])
    batch_runner, log = runner(fake_client)
    parsed_batch: ParsedBatch = batch_runner.run_batch([mail("work:a")])
    assert [decision.mail_id for decision in parsed_batch.decisions] == [("work:a")]
    assert fake_client.create_kwargs["budget"] == {
        "type": "limit",
        "max_list_cost": {"amount": "50", "currency": "USD"},
    }
    assert fake_client.create_kwargs["agent"] == "agent_coord"
    assert fake_client.create_kwargs["environment_id"] == "env_1"
    assert len(user_messages(fake_client)) == 1
    assert "[thread] Pigeon Triage spawned" in log
    assert "[→] Pigeon Priority" in log
    assert "[←] Pigeon Ad Verifier" in log
    assert any(line.startswith("[run] started") for line in log)


def test_missing_file_retries_with_sleep_then_follow_up_succeeds() -> None:
    """Missing file retries with sleep then follow up succeeds.

    Four empty listings are followed by a listing that finds the file.
    """
    fake_client: FakeClient = FakeClient(
        [[idle()], [idle()]],
        [[], [], [], [], [("decisions.json", T0, raw(dec("work:a")))]],
    )
    sleeps: list[Any] = []
    batch_runner, _ = runner(fake_client, sleeps=sleeps)
    parsed_batch: ParsedBatch = batch_runner.run_batch([mail("work:a")])
    assert [decision.mail_id for decision in parsed_batch.decisions] == ["work:a"]
    assert sleeps == [1, 1, 1]
    assert len(user_messages(fake_client)) == 2


def test_newest_decisions_file_wins() -> None:
    """Newest decisions file wins."""
    old: tuple[str, datetime, str] = (
        "decisions.json",
        datetime(2026, 12, 8, tzinfo=UTC),
        raw(dec("work:a", priority=1)),
    )
    new: tuple[str, datetime, str] = ("decisions.json", T0, raw(dec("work:a", priority=2)))
    other: tuple[str, datetime, str] = ("notes.txt", datetime(2027, 1, 1, tzinfo=UTC), "x")
    fake_client: FakeClient = FakeClient([[idle()]], [[old, other, new]])
    batch_runner, _ = runner(fake_client)
    assert batch_runner.run_batch([mail("work:a")]).decisions[0].priority == 2


@pytest.mark.parametrize("kind", ["budget_reached"])
def test_budget_reached_is_all_undecided_without_retry(kind: str) -> None:
    """Budget reached is all undecided without retry.

    Args:
        kind: The kind.
    """
    fake_client: FakeClient = FakeClient(
        [[idle(kind)]], [[("decisions.json", T0, raw(dec("work:a")))]]
    )
    batch_runner, _ = runner(fake_client)
    parsed_batch: ParsedBatch = batch_runner.run_batch([mail("work:a")])
    assert parsed_batch.undecided == {"work:a"} and len(user_messages(fake_client)) == 1


def test_terminated_is_all_undecided() -> None:
    """Terminated is all undecided."""
    fake_client: FakeClient = FakeClient([[NS(type="session.status_terminated")]], [[]])
    batch_runner, _ = runner(fake_client)
    assert batch_runner.run_batch([mail("work:a")]).undecided == {"work:a"}
    assert len(user_messages(fake_client)) == 1


def test_requires_action_is_denied() -> None:
    """Requires action is denied."""
    events: list[Any] = [idle("requires_action", event_ids=["tu_1", "tu_2"]), idle()]
    fake_client: FakeClient = FakeClient([events], [[("decisions.json", T0, raw(dec("work:a")))]])
    batch_runner, _ = runner(fake_client)
    batch_runner.run_batch([mail("work:a")])
    confirmations: list[Any] = [
        event_item
        for event_batch in fake_client.sent
        for event_item in event_batch
        if event_item["type"] == "user.tool_confirmation"
    ]
    assert [(event_item["tool_use_id"], event_item["result"]) for event_item in confirmations] == [
        ("tu_1", "deny"),
        ("tu_2", "deny"),
    ]


def session_error(error_type: str, message: str) -> NS:
    return NS(type="session.error", error=NS(type=error_type, message=message))


@pytest.mark.parametrize(
    "error_type", ["billing_error", "authentication_error", "permission_error"]
)
def test_fatal_session_error_raises_without_correction_message(error_type: str) -> None:
    """Fatal session error raises without correction message.

    Args:
        error_type: The error type.
    """
    fake_client: FakeClient = FakeClient(
        [[session_error(error_type, "Your credit balance is too low"), idle("retries_exhausted")]],
        [[]],
    )
    batch_runner, _ = runner(fake_client)
    with pytest.raises(SwarmAccountError, match="credit balance is too low"):
        batch_runner.run_batch([mail("work:a")])
    assert len(user_messages(fake_client)) == 1
    assert fake_client.stream_calls == 1


def test_other_session_error_keeps_retry_behaviour() -> None:
    """Other session error keeps retry behaviour."""
    events: list[Any] = [session_error("unknown_error", "flaky"), idle()]
    fake_client: FakeClient = FakeClient([events], [[("decisions.json", T0, raw(dec("work:a")))]])
    batch_runner, _ = runner(fake_client)
    assert [
        decision.mail_id for decision in batch_runner.run_batch([mail("work:a")]).decisions
    ] == ["work:a"]


def test_usage_event_reports_list_cost_once_per_batch() -> None:
    """Usage event reports list cost once per batch."""
    events: list[Any] = [
        NS(type="session.usage", usage=NS(list_cost=NS(amount="150"))),
        NS(type="session.usage", usage=NS(list_cost=NS(amount="151"))),
        idle(),
    ]
    fake_client: FakeClient = FakeClient([events], [[("decisions.json", T0, raw(dec("work:a")))]])
    batch_runner, log = runner(fake_client)
    batch_runner.run_batch([mail("work:a")])
    assert [line for line in log if line.startswith("[cost]")] == ["[cost] batch list cost $1.51"]


def test_no_usage_event_means_no_cost_line() -> None:
    """No usage event means no cost line."""
    fake_client: FakeClient = FakeClient([[idle()]], [[("decisions.json", T0, raw(dec("work:a")))]])
    batch_runner, log = runner(fake_client)
    batch_runner.run_batch([mail("work:a")])
    assert not [line for line in log if line.startswith("[cost]")]


def _status_error(error_class: type, status: int, message: str, error_type: str):
    """Build an Anthropic status error as the client would raise it.

    Args:
        error_class: The anthropic error class to instantiate.
        status: HTTP status code of the fake response.
        message: Error message returned by the API.
        error_type: The `error.type` field of the response body.

    Returns:
        The constructed error.
    """
    request = httpx.Request("POST", "https://api.anthropic.com/v1/sessions")
    response = httpx.Response(status, request=request)
    body = {"type": "error", "error": {"type": error_type, "message": message}}
    return error_class(message, response=response, body=body)


def _runner_failing_on_create(error: Exception) -> SwarmRunner:
    """Build a runner whose session creation raises the given error.

    Args:
        error: The error `sessions.create` raises.

    Returns:
        A runner over a fake client that fails on session creation.
    """
    client = FakeClient([], [])

    def refuse(**keywords: object) -> None:
        raise error

    client.beta.sessions.create = refuse
    return SwarmRunner(client, IDS, 300, on_event=lambda line: None)


def test_zero_credit_on_session_create_raises_account_error() -> None:
    """A 400 credit-balance refusal at session creation stops the run as an account error."""
    error: anthropic.APIStatusError = _status_error(
        anthropic.BadRequestError,
        400,
        "Your credit balance is too low to access the Anthropic API.",
        "invalid_request_error",
    )
    with pytest.raises(SwarmAccountError, match="credit balance is too low"):
        _runner_failing_on_create(error).run_batch([mail("work:m1")])


def test_authentication_error_on_session_create_raises_account_error() -> None:
    """A 401 at session creation is an account error."""
    error: anthropic.APIStatusError = _status_error(
        anthropic.AuthenticationError, 401, "invalid x-api-key", "authentication_error"
    )
    with pytest.raises(SwarmAccountError):
        _runner_failing_on_create(error).run_batch([mail("work:m1")])


def test_other_bad_request_is_not_an_account_error() -> None:
    """An unrelated 400 propagates unchanged, so the pipeline treats it as one failed batch."""
    error: anthropic.APIStatusError = _status_error(
        anthropic.BadRequestError, 400, "bad field", "invalid_request_error"
    )
    with pytest.raises(anthropic.BadRequestError):
        _runner_failing_on_create(error).run_batch([mail("work:m1")])


def test_last_list_cost_after_a_batch() -> None:
    """The last list cost is the amount of the final usage event.

    Returns:
        None.
    """
    events: list[Any] = [
        NS(type="session.usage", usage=NS(list_cost=NS(amount="151"))),
        idle(),
    ]
    fake_client: FakeClient = FakeClient([events], [[("decisions.json", T0, raw(dec("work:a")))]])
    batch_runner, _ = runner(fake_client)
    batch_runner.run_batch([mail("work:a")])
    assert batch_runner.last_list_cost_cents() == 151


def test_last_list_cost_is_zero_without_usage() -> None:
    """Without a usage event the last list cost is zero.

    Returns:
        None.
    """
    fake_client: FakeClient = FakeClient([[idle()]], [[("decisions.json", T0, raw(dec("work:a")))]])
    batch_runner, _ = runner(fake_client)
    assert batch_runner.last_list_cost_cents() == 0
    batch_runner.run_batch([mail("work:a")])
    assert batch_runner.last_list_cost_cents() == 0


def test_last_list_cost_kept_when_batch_raises_account_error() -> None:
    """The cost reported before an account error stays readable after the raise.

    Returns:
        None.
    """
    events: list[Any] = [
        NS(type="session.usage", usage=NS(list_cost=NS(amount="40"))),
        session_error("billing_error", "Your credit balance is too low"),
        idle("retries_exhausted"),
    ]
    fake_client: FakeClient = FakeClient([events], [[]])
    batch_runner, _ = runner(fake_client)
    with pytest.raises(SwarmAccountError):
        batch_runner.run_batch([mail("work:a")])
    assert batch_runner.last_list_cost_cents() == 40
