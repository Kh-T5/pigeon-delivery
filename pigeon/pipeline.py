"""One daily run: fetch -> swarm -> policy gate -> Gmail actions / approvals -> store."""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pigeon.config import Settings
from pigeon.gmail.actions import GmailActions
from pigeon.gmail.fetch import GmailFetcher
from pigeon.policy import UnsubAction, evaluate_unsubscribe
from pigeon.store import Approval, Store
from pigeon.swarm.run import BatchRunner, SwarmAccountError
from pigeon.swarm.schema import Decision, MailItem

log = logging.getLogger(__name__)

BACKFILL_HOURS = 24 * 30
INCREMENTAL_MAX = 500
NO_NEW_MAIL = "No new mail since the last run."


class RunInProgress(RuntimeError):
    """Another run (possibly in another process) is still running."""

    def __init__(self) -> None:
        super().__init__("run already in progress")


@dataclass
class RunSummary:
    """Counts and digest produced by one pipeline run.

    Attributes:
        run_id: Identifier of the `runs` row written for this run.
        processed: Decisions produced by the swarm during this run.
        flagged: Decisions flagged for today.
        auto_unsubscribed: Unsubscribes performed automatically (live runs only).
        approvals_added: Approvals newly created by this run.
        undecided: Mails the swarm could not decide, left for the next run.
        digest: Markdown digest of the run, or the no-new-mail notice.
        dry_run_store: Path of the per-run dry-run database, empty for live runs.
        status: Final status of the run: `ok`, `partial` or `failed`.
    """

    run_id: str
    processed: int = 0
    flagged: int = 0
    auto_unsubscribed: int = 0
    approvals_added: int = 0
    undecided: int = 0
    digest: str = ""
    dry_run_store: str = ""
    status: str = ""


def fetch_window(
    store: Store, settings: Settings, now: datetime | None = None
) -> tuple[str, int, int]:
    """Choose the fetch mode, look-back window and result cap for this run.

    Until a live run has finished ok, the mode is `backfill`: a month of mail, capped at
    `backfill_max`. Afterwards the mode is `incremental`: the look-back is `lookback_hours`,
    widened to cover the gap since the last ok live run (at most a month).

    Args:
        store: Persistence layer holding the run history.
        settings: Runtime settings providing `lookback_hours` and `backfill_max`.
        now: Current time, defaulting to the UTC clock. Injected by tests.

    Returns:
        A tuple of the mode name, the look-back in hours and the maximum number of results.
    """
    if not store.has_live_run():
        return "backfill", BACKFILL_HOURS, settings.backfill_max
    hours = settings.lookback_hours
    last = store.last_ok_live_run_started_at()
    if last is not None:
        gap = ((now or datetime.now(UTC)) - last).total_seconds() / 3600
        hours = min(max(hours, math.ceil(gap)), BACKFILL_HOURS)
    return "incremental", hours, INCREMENTAL_MAX


def fetch_for_run(
    fetcher: GmailFetcher, store: Store, settings: Settings, now: datetime | None = None
) -> list[MailItem]:
    """Fetch the mails for one run and log the window and the elapsed time.

    Args:
        fetcher: Gmail fetcher used to list and parse the mails.
        store: Persistence layer holding the run history.
        settings: Runtime settings providing the look-back and caps.
        now: Current time, defaulting to the UTC clock. Injected by tests.

    Returns:
        The fetched mails.
    """
    mode: str
    lookback_hours: int
    max_results: int
    mode, lookback_hours, max_results = fetch_window(store, settings, now)
    log.info(
        "fetching mails: %s, last %d hours, at most %d", mode, lookback_hours, max_results
    )
    started: float = time.monotonic()
    mails: list[MailItem] = fetcher.fetch_recent(
        lookback_hours=lookback_hours, max_results=max_results
    )
    log.info("fetched %d mails in %.1fs", len(mails), time.monotonic() - started)
    return mails


def run_pipeline(
    *,
    settings: Settings,
    mails: list[MailItem],
    swarm: BatchRunner,
    store: Store,
    actions: GmailActions | None,
    dry_run: bool,
) -> RunSummary:
    """Plan and execute one run over the given mails.

    Upserts the mails, then works on the mails that have no decision yet. Mails left
    undecided by earlier runs are retried too, after the new ones. A run that raises is
    recorded as `failed` before the exception propagates.

    A live run writes to the real store. A dry run never writes to it: it works on a
    per-run snapshot copy in `settings.dry_run_dir`, which starts with the current state,
    so mails and senders already handled are still skipped. The snapshot is kept as the
    log of what the dry run would have done. Older snapshots are pruned to
    `settings.dry_run_keep`. The path is returned in `RunSummary.dry_run_store`.

    Args:
        settings: Runtime settings (batch size, thresholds, backfill cap).
        mails: Mails fetched for this run.
        swarm: Batch runner that produces decisions.
        store: Persistence layer for mails, decisions, runs and approvals.
        actions: Gmail actions, or None when nothing may touch Gmail.
        dry_run: When true, decisions are recorded but no Gmail action is taken.

    Returns:
        The `RunSummary` of the completed run.

    Raises:
        RunInProgress: If another run is still running.
        Exception: Any error raised while executing the run, after it is recorded.
    """
    if store.has_running_run():
        raise RunInProgress()
    if not dry_run:
        return _plan_and_execute(mails, settings, swarm, store, actions, dry_run=False)
    path: Path = dry_run_path(settings)
    dry_store: Store = create_dry_run_store(store, path)
    try:
        summary: RunSummary = _plan_and_execute(mails, settings, swarm, dry_store, actions, dry_run=True)
    finally:
        dry_store.close()
        prune_dry_runs(settings)
    summary.dry_run_store = str(path)
    return summary


def dry_run_stamp() -> str:
    """Return the current UTC time as a sortable `%Y%m%dT%H%M%SZ` string.

    Returns:
        The timestamp used as the prefix of dry-run store file names.
    """
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def dry_run_path(settings: Settings) -> Path:
    """Build the path of a new dry-run database file.

    The name is the UTC timestamp, then a dash, then eight hex characters of a UUID. Names
    therefore sort by time, and two dry runs in the same second still get different files.

    Args:
        settings: Runtime settings providing `dry_run_dir`.

    Returns:
        A path inside `dry_run_dir` that does not exist yet.
    """
    return settings.dry_run_dir / f"{dry_run_stamp()}-{uuid.uuid4().hex[:8]}.db"


def create_dry_run_store(store: Store, path: Path) -> Store:
    """Copy the live store into a new file for one dry run to write into.

    Args:
        store: The real store whose current state is copied.
        path: Location of the new file. Its parent directory is created.

    Returns:
        A `Store` opened on the copy at `path`.

    Raises:
        FileExistsError: If `path` already exists.
    """
    return store.snapshot_to(path)


def prune_dry_runs(settings: Settings) -> list[Path]:
    """Delete the oldest dry-run stores so that at most `dry_run_keep` remain.

    Only files matching `*.db` in `dry_run_dir` are considered. They are sorted by name,
    which starts with the UTC timestamp, so the newest files are kept. At least one file
    is always kept, so the store of the latest dry run is never deleted, even when
    `dry_run_keep` is 0 or negative.

    Args:
        settings: Runtime settings providing `dry_run_dir` and `dry_run_keep`.

    Returns:
        The paths that were deleted, oldest first. Empty when nothing was deleted.
    """
    if not settings.dry_run_dir.is_dir():
        return []
    files = sorted(settings.dry_run_dir.glob("*.db"), key=lambda found: found.name)
    keep = max(settings.dry_run_keep, 1)
    stale = files[: max(len(files) - keep, 0)]
    for path in stale:
        path.unlink()
    return stale


def _plan_and_execute(
    mails: list[MailItem],
    settings: Settings,
    swarm: BatchRunner,
    store: Store,
    actions: GmailActions | None,
    dry_run: bool,
) -> RunSummary:
    """Upsert the mails, build the work list and run it against one store.

    The work list is the mails without a decision, followed by older undecided mails from
    the store. A run that raises is recorded as `failed` before the exception propagates.

    Args:
        mails: Mails fetched for this run.
        settings: Runtime settings (batch size, thresholds, backfill cap).
        swarm: Batch runner that produces decisions.
        store: The store to write to: the real store, or a dry-run snapshot.
        actions: Gmail actions, or None when nothing may touch Gmail.
        dry_run: When true, no Gmail action is taken.

    Returns:
        The `RunSummary` of the completed run.

    Raises:
        Exception: Any error raised while executing the run, after it is recorded.
    """
    for mail in mails:
        store.upsert_mail(mail)
    todo: list[MailItem] = [mail for mail in mails if not store.is_decided(mail.id)]
    seen: set[str] = {mail.id for mail in todo}
    todo += [
        mail for mail in store.list_undecided_mails(settings.backfill_max) if mail.id not in seen
    ]
    run_id: str = store.start_run(dry_run)
    try:
        return _execute_run(run_id, todo, settings, swarm, store, actions, dry_run)
    except BaseException as error:
        store.finish_run(run_id, "failed", f"Run failed: {type(error).__name__}: {error}"[:500])
        raise


def _execute_run(
    run_id: str,
    todo: list[MailItem],
    settings: Settings,
    swarm: BatchRunner,
    store: Store,
    actions: GmailActions | None,
    dry_run: bool,
) -> RunSummary:
    """Decide the work list batch by batch, apply the decisions and close the run.

    Each batch goes to the swarm. A batch that raises marks all its mails undecided and
    makes the run `partial`. A `SwarmAccountError` (billing, authentication or permission)
    stops the run: the failing batch and every later batch are marked undecided, no further
    batch is sent, and the run is closed `failed` with a digest starting with "Run stopped:".
    Decisions are saved, then applied with `_apply`. On a live run every applied decision is
    marked applied. A live run also applies decisions still unapplied in the store, which
    only a live run that crashed mid-apply leaves behind, even after a stop. A dry run never
    applies anything and never calls Gmail. Otherwise the run is closed with status `ok` when
    every batch ran and nothing is undecided, else `partial`. Progress is logged per batch.

    Args:
        run_id: Identifier of the `runs` row opened by `run_pipeline`.
        todo: Mails to decide, in the order they should be sent to the swarm.
        settings: Runtime settings (batch size, ad threshold).
        swarm: Batch runner that produces decisions.
        store: Persistence layer.
        actions: Gmail actions, or None when nothing may touch Gmail.
        dry_run: When true, `_apply` only logs the planned actions.

    Returns:
        The `RunSummary` of the run, with the digest already stored on the run.
    """
    summary: RunSummary = RunSummary(run_id=run_id)
    live: bool = actions is not None and not dry_run
    if live:
        actions.ensure_labels()

    digests: list[str] = []
    all_ran: bool = True
    stop_message: str | None = None
    size: int = settings.batch_size
    total_batches: int = math.ceil(len(todo) / size)
    for index, start in enumerate(range(0, len(todo), size), start=1):
        batch: list[MailItem] = todo[start : start + size]
        log.info("batch %d/%d started (%d mails)", index, total_batches, len(batch))
        started: float = time.monotonic()
        try:
            parsed = swarm.run_batch(batch)
        except SwarmAccountError as error:
            log.error("batch %d/%d stopped the run: %s", index, total_batches, error)
            stop_message = str(error)
            remaining: list[MailItem] = todo[start:]
            for mail in remaining:
                store.mark_undecided(run_id, mail.id)
            summary.undecided += len(remaining)
            break
        except Exception:
            log.exception("swarm batch failed")
            all_ran = False
            for mail in batch:
                store.mark_undecided(run_id, mail.id)
            summary.undecided += len(batch)
            log.info(
                "batch %d/%d finished in %.1fs: 0 decided, %d undecided",
                index,
                total_batches,
                time.monotonic() - started,
                len(batch),
            )
            continue
        by_id: dict[str, MailItem] = {mail.id: mail for mail in batch}
        for mail_id in parsed.undecided:
            store.mark_undecided(run_id, mail_id)
        summary.undecided += len(parsed.undecided)
        if parsed.digest:
            digests.append(parsed.digest)
        for decision in parsed.decisions:
            store.save_decision(run_id, decision)
            summary.processed += 1
            _apply(
                by_id[decision.mail_id],
                decision,
                settings,
                store,
                actions if live else None,
                summary,
                dry_run,
            )
            if live:
                store.mark_applied(decision.mail_id)
        log.info(
            "batch %d/%d finished in %.1fs: %d decided, %d undecided",
            index,
            total_batches,
            time.monotonic() - started,
            len(parsed.decisions),
            len(parsed.undecided),
        )

    if live:
        for mail, decision in store.list_unapplied_decisions():
            _apply(mail, decision, settings, store, actions, summary, dry_run=False)
            store.mark_applied(mail.id)

    if stop_message is not None:
        digests.insert(0, f"Run stopped: {stop_message}")
    summary.digest = "\n\n".join(digests) if todo else NO_NEW_MAIL
    status: str
    if stop_message is not None:
        status = "failed"
    elif all_ran and summary.undecided == 0:
        status = "ok"
    else:
        status = "partial"
    summary.status = status
    store.finish_run(run_id, status, summary.digest)
    return summary


def _apply(
    mail: MailItem,
    decision: Decision,
    settings: Settings,
    store: Store,
    actions: GmailActions | None,
    summary: RunSummary,
    dry_run: bool,
) -> None:
    """Apply one decision: label, star, unsubscribe gate and delete approvals.

    With `actions` set, Gmail is changed. With `actions` None, nothing touches Gmail. In a
    dry run each would-be Gmail change is logged as a `skipped` action named
    `dry-run: <action>`, and unsubscribes are logged the same way. The unsubscribe gate
    (`evaluate_unsubscribe`) decides between an automatic unsubscribe, an approval, or
    nothing. Delete candidates always become a `delete` approval. Senders already in
    `unsubscribed_senders` are logged as skipped and are not unsubscribed again.

    Args:
        mail: The mail the decision is about.
        decision: The decision produced by the swarm.
        settings: Runtime settings (ad threshold for the unsubscribe gate).
        store: Persistence layer for approvals and the action log.
        actions: Gmail actions, or None when nothing may touch Gmail.
        summary: Run summary whose counters are updated in place.
        dry_run: When true, planned actions are logged instead of performed.

    Returns:
        None.
    """

    def plan(action: str) -> None:
        """Log one planned Gmail action when this is a dry run.

        Args:
            action: Name of the action that would have run.

        Returns:
            None.
        """
        if dry_run:
            store.log_action(mail.id, action, "skipped", f"dry-run: {action}")

    if decision.flag_today:
        summary.flagged += 1
    if actions:
        actions.label_category(mail, decision.category)
        if decision.flag_today:
            actions.flag_important(mail)
    else:
        plan("label_category")
        if decision.flag_today:
            plan("flag_important")

    action: UnsubAction
    reasons: list[str]
    action, reasons = evaluate_unsubscribe(mail, decision, settings.ad_threshold)
    if action == UnsubAction.AUTO:
        if store.was_unsubscribed(mail.account_id, mail.from_addr):
            store.log_action(mail.id, "unsubscribe", "skipped", "sender already unsubscribed")
        elif actions:
            if actions.unsubscribe(mail):
                summary.auto_unsubscribed += 1
        else:
            plan("unsubscribe")
    elif action == UnsubAction.APPROVAL:
        summary.approvals_added += store.ensure_approval(mail.id, "unsubscribe", reasons)[1]

    if decision.delete_candidate:
        reason: str = decision.delete_reason or "flagged as delete candidate"
        summary.approvals_added += store.ensure_approval(mail.id, "delete", [reason])[1]


def resolve_approval(
    store: Store, actions: GmailActions, approval_id: int, approve: bool
) -> Approval:
    """Approve or reject a pending approval and run its Gmail action when approved.

    The approval is claimed atomically, so two concurrent resolutions can never both run
    the action. An approved approval ends `done` when the action worked and `failed`
    otherwise, including when the mail is gone. It never stays `approved`, even when the
    action raises.

    Args:
        store: Persistence layer holding the approval and its mail.
        actions: Gmail actions used to trash the mail or unsubscribe from the sender.
        approval_id: Identifier of the approval to resolve.
        approve: True to approve and perform the action, False to reject.

    Returns:
        The approval in its final state.

    Raises:
        KeyError: If the approval does not exist.
        ValueError: If the approval is not pending.
    """
    approval: Approval | None = store.get_approval(approval_id)
    if approval is None:
        raise KeyError(f"approval {approval_id} not found")
    if not store.claim_approval(approval_id, "approved" if approve else "rejected"):
        raise ValueError(f"approval {approval_id} is not pending")
    if approve:
        succeeded: bool = False
        try:
            mail: MailItem | None = store.get_mail(approval.mail_id)
            if mail is None:
                succeeded = False
            elif approval.kind == "delete":
                succeeded = actions.trash(mail)
            else:
                succeeded = actions.unsubscribe(mail, allow_get=True)
        finally:
            store.resolve_approval(approval_id, "done" if succeeded else "failed")
    return store.get_approval(approval_id)
