"""One daily run: fetch -> swarm -> policy gate -> Gmail actions / approvals -> store."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime

from pigeon.config import Settings
from pigeon.gmail.actions import GmailActions
from pigeon.gmail.fetch import GmailFetcher
from pigeon.policy import UnsubAction, evaluate_unsubscribe
from pigeon.store import Approval, Store
from pigeon.swarm.run import BatchRunner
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
    """

    run_id: str
    processed: int = 0
    flagged: int = 0
    auto_unsubscribed: int = 0
    approvals_added: int = 0
    undecided: int = 0
    digest: str = ""


def fetch_for_run(
    fetcher: GmailFetcher, store: Store, settings: Settings, now: datetime | None = None
) -> list[MailItem]:
    """Until a live run has finished ok, backfill a month; afterwards look back
    `lookback_hours`, or further to cover the gap since the last ok live run (max a month)."""
    if not store.has_live_run():
        return fetcher.fetch_recent(
            lookback_hours=BACKFILL_HOURS, max_results=settings.backfill_max
        )
    hours = settings.lookback_hours
    last = store.last_ok_live_run_started_at()
    if last is not None:
        gap = ((now or datetime.now(UTC)) - last).total_seconds() / 3600
        hours = min(max(hours, math.ceil(gap)), BACKFILL_HOURS)
    return fetcher.fetch_recent(lookback_hours=hours, max_results=INCREMENTAL_MAX)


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
    for mail in mails:
        store.upsert_mail(mail)
    todo = [mail for mail in mails if not store.is_decided(mail.id)]
    seen = {mail.id for mail in todo}
    todo += [
        mail for mail in store.list_undecided_mails(settings.backfill_max) if mail.id not in seen
    ]
    run_id = store.start_run(dry_run)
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
    makes the run `partial`. Decisions are saved, then applied with `_apply`. On a live run
    every applied decision is marked applied. A live run also applies decisions still
    unapplied in the store, including those saved by earlier dry runs. A dry run never
    applies anything and never calls Gmail. The run is closed with status `ok`
    when every batch ran and nothing is undecided, otherwise `partial`.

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
    summary = RunSummary(run_id=run_id)
    live = actions is not None and not dry_run
    if live:
        actions.ensure_labels()

    digests: list[str] = []
    all_ran = True
    size = settings.batch_size
    for start in range(0, len(todo), size):
        batch = todo[start : start + size]
        try:
            parsed = swarm.run_batch(batch)
        except Exception:
            log.exception("swarm batch failed")
            all_ran = False
            for mail in batch:
                store.mark_undecided(run_id, mail.id)
            summary.undecided += len(batch)
            continue
        by_id = {mail.id: mail for mail in batch}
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

    if live:
        for mail, decision in store.list_unapplied_decisions():
            _apply(mail, decision, settings, store, actions, summary, dry_run=False)
            store.mark_applied(mail.id)

    summary.digest = "\n\n".join(digests) if todo else NO_NEW_MAIL
    status = "ok" if all_ran and summary.undecided == 0 else "partial"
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
        actions.label_category(mail.id, decision.category)
        if decision.flag_today:
            actions.flag_important(mail.id)
    else:
        plan("label_category")
        if decision.flag_today:
            plan("flag_important")

    action, reasons = evaluate_unsubscribe(mail, decision, settings.ad_threshold)
    if action == UnsubAction.AUTO:
        if store.was_unsubscribed(mail.from_addr):
            store.log_action(mail.id, "unsubscribe", "skipped", "sender already unsubscribed")
        elif actions:
            if actions.unsubscribe(mail):
                summary.auto_unsubscribed += 1
        else:
            plan("unsubscribe")
    elif action == UnsubAction.APPROVAL:
        summary.approvals_added += store.ensure_approval(mail.id, "unsubscribe", reasons)[1]

    if decision.delete_candidate:
        reason = decision.delete_reason or "flagged as delete candidate"
        summary.approvals_added += store.ensure_approval(mail.id, "delete", [reason])[1]


def resolve_approval(
    store: Store, actions: GmailActions, approval_id: int, approve: bool
) -> Approval:
    approval = store.get_approval(approval_id)
    if approval is None:
        raise KeyError(f"approval {approval_id} not found")
    # The claim is atomic, so two concurrent approvals can never both run the action.
    if not store.claim_approval(approval_id, "approved" if approve else "rejected"):
        raise ValueError(f"approval {approval_id} is not pending")
    if approve:
        ok = False
        try:
            mail = store.get_mail(approval.mail_id)
            if mail is None:
                ok = False
            elif approval.kind == "delete":
                ok = actions.trash(mail.id)
            else:
                ok = actions.unsubscribe(mail, allow_get=True)
        finally:  # never leave a claimed approval stuck in "approved"
            store.resolve_approval(approval_id, "done" if ok else "failed")
    return store.get_approval(approval_id)
