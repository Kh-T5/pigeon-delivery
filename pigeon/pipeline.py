"""One daily run: fetch, swarm, policy gate, provider actions on all accounts, approvals, store."""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pigeon.config import Settings
from pigeon.policy import UnsubAction, evaluate_unsubscribe
from pigeon.providers.base import MailProvider, ProviderSet
from pigeon.store import ActionRecord, Approval, Store
from pigeon.swarm.run import BatchRunner, ParsedBatch, SwarmAccountError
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
        accounts: Per account in the fetch, `ok` or the reason the account had a problem.
        parked: Mails this run parked after repeated failures.
        list_cost_cents: List cost of the batches of this run, in cents.
        spend_cap_reached: True when the daily spend cap stopped the run.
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
    accounts: dict[str, str] = field(default_factory=dict)
    parked: int = 0
    list_cost_cents: int = 0
    spend_cap_reached: bool = False


@dataclass
class FetchResult:
    """The mails of one fetch over all accounts, with the outcome per account.

    Attributes:
        mails: Fetched mails of every account that succeeded, newest first.
        synced: Account id to the fetch start time, for successful fetches only.
        errors: Account id to `<ExceptionName>: <message>` for accounts that failed or
            could not be built.
    """

    mails: list[MailItem]
    synced: dict[str, datetime]
    errors: dict[str, str]


def fetch_window(
    synced_at: datetime | None, settings: Settings, now: datetime
) -> tuple[str, int, int]:
    """Choose the fetch mode, look-back window and result cap for one account.

    An account that never synced is in `backfill` mode: a month of mail, capped at
    `backfill_max`. Afterwards the mode is `incremental`: the look-back is `lookback_hours`,
    widened to cover the gap since the last sync (at most a month).

    Args:
        synced_at: The sync watermark of the account, or None when it never synced.
        settings: Runtime settings providing `lookback_hours` and `backfill_max`.
        now: Current time.

    Returns:
        A tuple of the mode name, the look-back in hours and the maximum number of results.
    """
    if synced_at is None:
        return "backfill", BACKFILL_HOURS, settings.backfill_max
    gap_hours: float = (now - synced_at).total_seconds() / 3600
    hours: int = min(max(settings.lookback_hours, math.ceil(gap_hours)), BACKFILL_HOURS)
    return "incremental", hours, INCREMENTAL_MAX


def describe_error(error: BaseException) -> str:
    """Format an exception as `<ExceptionName>: <message>`, cut to 300 characters.

    Args:
        error: The exception to describe.

    Returns:
        The short description.
    """
    return f"{type(error).__name__}: {error}"[:300]


def fetch_for_run(
    providers: ProviderSet,
    store: Store,
    settings: Settings,
    now: datetime | None = None,
    unavailable: dict[str, str] | None = None,
) -> FetchResult:
    """Fetch the mails of every account in parallel and fill the sent signals.

    Each account has its own window: an account without a watermark backfills, any other
    account is incremental. An exception from one provider is recorded in `errors` and
    never blocks the others.

    Args:
        providers: The available providers by account id.
        store: Persistence layer holding the account watermarks.
        settings: Runtime settings providing the look-back and caps.
        now: Current time, defaulting to the UTC clock. Injected by tests.
        unavailable: Accounts the caller could not build, mapped to the reason. They are
            merged into `errors`.

    Returns:
        The merged mails, the fetch start time of each successful account and the errors.
    """
    started_at: datetime = now or datetime.now(UTC)
    result: FetchResult = FetchResult(mails=[], synced={}, errors={})
    windows: dict[str, tuple[str, int, int]] = {
        account_id: fetch_window(store.get_account_synced_at(account_id), settings, started_at)
        for account_id in providers
    }
    if providers:
        with ThreadPoolExecutor(max_workers=len(providers)) as executor:
            futures: dict[str, Future[list[MailItem]]] = {
                account_id: executor.submit(
                    _fetch_account, account_id, provider, windows[account_id]
                )
                for account_id, provider in providers.items()
            }
            for account_id, future in futures.items():
                try:
                    result.mails.extend(future.result())
                    result.synced[account_id] = started_at
                except Exception as error:
                    log.exception("fetch failed for account %s", account_id)
                    result.errors[account_id] = describe_error(error)
    result.errors.update(unavailable or {})
    result.mails.sort(key=lambda mail: mail.date, reverse=True)
    fill_sent_signals(result.mails, providers, unchecked_accounts=result.errors)
    return result


def _fetch_account(
    account_id: str, provider: MailProvider, window: tuple[str, int, int]
) -> list[MailItem]:
    """Fetch the mails of one account and log the window and the elapsed time.

    Args:
        account_id: Identifier of the account, used in the log lines.
        provider: The provider of that account.
        window: The mode name, look-back in hours and result cap from `fetch_window`.

    Returns:
        The fetched mails.
    """
    mode: str
    lookback_hours: int
    max_results: int
    mode, lookback_hours, max_results = window
    log.info(
        "fetching mails: %s, last %d hours, at most %d (account %s)",
        mode,
        lookback_hours,
        max_results,
        account_id,
    )
    started: float = time.monotonic()
    mails: list[MailItem] = provider.fetch_recent(
        lookback_hours=lookback_hours, max_results=max_results
    )
    log.info(
        "fetched %d mails in %.1fs (account %s)", len(mails), time.monotonic() - started, account_id
    )
    return mails


def fill_sent_signals(
    mails: list[MailItem],
    providers: ProviderSet,
    unchecked_accounts: Collection[str] = (),
) -> None:
    """Fill the sent-to signals of each mail from the Sent mail of every account.

    Each distinct sender is looked up once, stopping at the first checked account that says
    yes. Then `user_has_sent_to_sender` is True and `sent_unchecked_accounts` is empty. When no
    account says yes, `user_has_sent_to_sender` stays False and `sent_unchecked_accounts` lists
    the sorted ids of the accounts that could not be checked, so the unsubscribe gate can
    refuse to act on its own. Accounts in `unchecked_accounts` are never asked. A provider that
    raises is logged once and is not asked again during this call; it counts as unchecked for
    every remaining sender.

    Args:
        mails: Fetched mails, updated in place.
        providers: The providers of all accounts.
        unchecked_accounts: Accounts known to be unreachable, for example because their fetch
            failed. They are never asked.

    Returns:
        None.
    """
    verdicts: dict[str, tuple[bool, list[str]]] = {}
    failed_accounts: set[str] = set()
    for mail in mails:
        if mail.from_addr not in verdicts:
            verdicts[mail.from_addr] = _look_up_sent_signals(
                mail.from_addr, providers, set(unchecked_accounts), failed_accounts
            )
        sent: bool
        unchecked: list[str]
        sent, unchecked = verdicts[mail.from_addr]
        mail.signals.user_has_sent_to_sender = sent
        mail.signals.sent_unchecked_accounts = list(unchecked)


def _look_up_sent_signals(
    address: str,
    providers: ProviderSet,
    unreachable_accounts: set[str],
    failed_accounts: set[str],
) -> tuple[bool, list[str]]:
    """Ask the checkable accounts whether the user sent mail to an address.

    Args:
        address: Lowercase sender address.
        providers: The providers of all accounts.
        unreachable_accounts: Accounts that are never asked.
        failed_accounts: Accounts whose lookup already raised during this call. Updated in
            place: a provider that raises is added and the error is logged once.

    Returns:
        A pair. The first item is True when a checked account reported a sent mail. The
        second is the sorted ids of the accounts that could not be checked, empty when the
        first item is True.
    """
    for account_id, provider in providers.items():
        if account_id in unreachable_accounts or account_id in failed_accounts:
            continue
        try:
            if provider.has_sent_to(address):
                return True, []
        except Exception:
            log.exception("sent lookup failed for account %s", account_id)
            failed_accounts.add(account_id)
    return False, sorted(unreachable_accounts | failed_accounts)


def run_pipeline(
    *,
    settings: Settings,
    fetch: FetchResult,
    swarm: BatchRunner,
    store: Store,
    providers: ProviderSet | None,
    dry_run: bool,
) -> RunSummary:
    """Plan and execute one run over the mails of one fetch.

    Upserts the mails, then works on the mails that have no decision yet. Mails left
    undecided by earlier runs are retried too, after the new ones. A run that raises is
    recorded as `failed` before the exception propagates.

    A live run writes to the real store. A dry run never writes to it: it works on a
    per-run snapshot copy in `settings.dry_run_dir`, which starts with the current state,
    so mails and senders already handled are still skipped. The snapshot is kept as the
    log of what the dry run would have done. Older snapshots are pruned to
    `settings.dry_run_keep`. The path is returned in `RunSummary.dry_run_store`.

    On a live run, the sync watermark of each account in `fetch.synced` is stored after the
    upserts, and each provider is prepared once. A provider whose `prepare` raises is
    dropped from this run. Every account with an error makes the run `partial` and is named
    in `RunSummary.accounts` and on the last line of the digest.

    Args:
        settings: Runtime settings (batch size, thresholds, backfill cap).
        fetch: Mails fetched for this run, with the outcome per account.
        swarm: Batch runner that produces decisions.
        store: Persistence layer for mails, decisions, runs and approvals.
        providers: Providers by account id, or None when nothing may touch a mailbox.
        dry_run: When true, decisions are recorded but no mailbox action is taken.

    Returns:
        The `RunSummary` of the completed run.

    Raises:
        RunInProgress: If another run is still running.
        Exception: Any error raised while executing the run, after it is recorded.
    """
    if store.has_running_run():
        raise RunInProgress()
    if not dry_run:
        return _plan_and_execute(
            fetch, settings, swarm, store, providers, dry_run=False, ledger=store
        )
    path: Path = dry_run_path(settings)
    dry_store: Store = create_dry_run_store(store, path)
    try:
        summary: RunSummary = _plan_and_execute(
            fetch, settings, swarm, dry_store, providers, dry_run=True, ledger=store
        )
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

    Raises:
        OSError: If a stale store cannot be deleted.
    """
    if not settings.dry_run_dir.is_dir():
        return []
    dry_run_files: list[Path] = sorted(
        settings.dry_run_dir.glob("*.db"), key=lambda found: found.name
    )
    keep_count: int = max(settings.dry_run_keep, 1)
    stale: list[Path] = dry_run_files[: max(len(dry_run_files) - keep_count, 0)]
    for path in stale:
        path.unlink()
    return stale


def _plan_and_execute(
    fetch: FetchResult,
    settings: Settings,
    swarm: BatchRunner,
    store: Store,
    providers: ProviderSet | None,
    dry_run: bool,
    *,
    ledger: Store,
) -> RunSummary:
    """Upsert the mails, build the work list and run it against one store.

    The work list is the mails without a decision, followed by older undecided mails from
    the store. Parked mails are left out. On a live run the account watermarks are stored
    after the upserts. A run that raises is recorded as `failed` before the exception propagates.

    Args:
        fetch: Mails fetched for this run, with the outcome per account.
        settings: Runtime settings (batch size, thresholds, backfill cap).
        swarm: Batch runner that produces decisions.
        store: The store to write to: the real store, or a dry-run snapshot.
        providers: Providers by account id, or None when nothing may touch a mailbox.
        dry_run: When true, no mailbox action is taken.
        ledger: The real store, which holds the spend ledger even on a dry run.

    Returns:
        The `RunSummary` of the completed run.

    Raises:
        Exception: Any error raised while executing the run, after it is recorded.
    """
    for mail in fetch.mails:
        store.upsert_mail(mail)
    if not dry_run:
        for account_id, synced_at in fetch.synced.items():
            store.set_account_synced_at(account_id, synced_at)
    todo: list[MailItem] = [
        mail
        for mail in fetch.mails
        if not store.is_decided(mail.id) and not store.is_parked(mail.id)
    ]
    seen: set[str] = {mail.id for mail in todo}
    todo += [
        mail for mail in store.list_undecided_mails(settings.backfill_max) if mail.id not in seen
    ]
    run_id: str = store.start_run(dry_run)
    try:
        return _execute_run(
            run_id, todo, fetch, settings, swarm, store, providers, dry_run, ledger=ledger
        )
    except BaseException as error:
        store.finish_run(run_id, "failed", f"Run failed: {type(error).__name__}: {error}"[:500])
        raise


def _execute_run(
    run_id: str,
    todo: list[MailItem],
    fetch: FetchResult,
    settings: Settings,
    swarm: BatchRunner,
    store: Store,
    providers: ProviderSet | None,
    dry_run: bool,
    *,
    ledger: Store,
) -> RunSummary:
    """Decide the work list batch by batch, apply the decisions and close the run.

    Each batch goes to the swarm. A batch that raises marks all its mails undecided and
    makes the run `partial`. A `SwarmAccountError` (billing, authentication or permission)
    stops the run: the failing batch and every later batch are marked undecided, no further
    batch is sent, and the run is closed `failed` with a digest starting with "Run stopped:".
    Decisions are saved, then applied with `_apply`. On a live run every applied decision is
    marked applied, unless its account is not available. A live run also applies decisions
    still unapplied in the store, which a crashed live run or an unavailable account leaves
    behind, even after a stop. A dry run never applies anything and never calls a mailbox.
    Otherwise the run is closed with status `ok` when every batch ran, nothing is undecided
    and every account is fine, else `partial`. When an account has a problem, the digest ends
    with the line `Accounts with problems: <id> (<error>), ...`. Progress is logged per batch.

    Mails the swarm leaves undecided, and mails of a batch that raised, count a failed attempt
    in `store` and may be parked. A saved decision clears the attempts. Before each batch the
    spend of the local day in `ledger` is compared with the daily cap. At the cap, the
    remaining mails are marked undecided without an attempt, no further batch is sent, the
    run is `partial` and the digest starts with the cap notice. After each batch, even one
    that raised, its list cost is recorded in `ledger` and added to the summary.

    Args:
        run_id: Identifier of the `runs` row opened by `run_pipeline`.
        todo: Mails to decide, in the order they should be sent to the swarm.
        fetch: Fetch outcome, giving the per-account report.
        settings: Runtime settings (batch size, ad threshold).
        swarm: Batch runner that produces decisions.
        store: Persistence layer.
        providers: Providers by account id, or None when nothing may touch a mailbox.
        dry_run: When true, `_apply` only logs the planned actions.
        ledger: The real store, which holds the spend ledger even on a dry run.

    Returns:
        The `RunSummary` of the run, with the digest already stored on the run.
    """
    summary: RunSummary = RunSummary(run_id=run_id)
    summary.accounts = {account_id: "ok" for account_id in fetch.synced}
    summary.accounts.update(fetch.errors)
    live: bool = providers is not None and not dry_run
    active: ProviderSet | None = _prepare_providers(providers, summary) if live else None
    attempted: set[str] = set()

    digests: list[str] = []
    all_ran: bool = True
    stop_message: str | None = None
    cap_message: str | None = None
    size: int = settings.batch_size
    total_batches: int = math.ceil(len(todo) / size)
    for index, start in enumerate(range(0, len(todo), size), start=1):
        spent_cents: int = _spent_today_cents(ledger, settings)
        if _cap_reached(spent_cents, settings):
            cap_message = (
                f"Daily spend cap reached: ${spent_cents / 100:.2f} spent today, "
                f"cap ${settings.daily_spend_cap_usd:.2f}."
            )
            log.warning(cap_message)
            for mail in todo[start:]:
                store.mark_undecided(run_id, mail.id)
            summary.undecided += len(todo) - start
            summary.spend_cap_reached = True
            break
        batch: list[MailItem] = todo[start : start + size]
        log.info("batch %d/%d started (%d mails)", index, total_batches, len(batch))
        started: float = time.monotonic()
        try:
            parsed: ParsedBatch = swarm.run_batch(batch)
        except SwarmAccountError as error:
            log.error("batch %d/%d stopped the run: %s", index, total_batches, error)
            stop_message = str(error)
            remaining: list[MailItem] = todo[start:]
            for mail in remaining:
                store.mark_undecided(run_id, mail.id)
            summary.undecided += len(remaining)
            break
        except Exception as error:
            log.exception("swarm batch failed")
            all_ran = False
            for mail in batch:
                store.mark_undecided(run_id, mail.id)
            summary.undecided += len(batch)
            _record_failures(
                store, [mail.id for mail in batch], describe_error(error), settings, summary
            )
            log.info(
                "batch %d/%d finished in %.1fs: 0 decided, %d undecided",
                index,
                total_batches,
                time.monotonic() - started,
                len(batch),
            )
            continue
        finally:
            _record_batch_spend(ledger, swarm, run_id, dry_run, summary)
        by_id: dict[str, MailItem] = {mail.id: mail for mail in batch}
        for mail_id in parsed.undecided:
            store.mark_undecided(run_id, mail_id)
        summary.undecided += len(parsed.undecided)
        _record_failures(store, parsed.undecided, "undecided", settings, summary)
        if parsed.digest:
            digests.append(parsed.digest)
        for decision in parsed.decisions:
            store.save_decision(run_id, decision)
            store.clear_attempts(decision.mail_id)
            summary.processed += 1
            attempted.add(decision.mail_id)
            applied: bool = _apply_guarded(
                by_id[decision.mail_id], decision, settings, store, active, summary, dry_run
            )
            if live and applied:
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
            if mail.id in attempted:
                continue
            if _apply_guarded(mail, decision, settings, store, active, summary, dry_run=False):
                store.mark_applied(mail.id)

    if stop_message is not None:
        digests.insert(0, f"Run stopped: {stop_message}")
    if cap_message is not None:
        digests.insert(0, cap_message)
    summary.digest = "\n\n".join(digests) if todo else NO_NEW_MAIL
    problems: dict[str, str] = {
        account_id: outcome for account_id, outcome in summary.accounts.items() if outcome != "ok"
    }
    if problems:
        listing: str = ", ".join(
            f"{account_id} ({error})" for account_id, error in problems.items()
        )
        summary.digest += f"\nAccounts with problems: {listing}"
    status: str
    if stop_message is not None:
        status = "failed"
    elif all_ran and summary.undecided == 0 and not problems:
        status = "ok"
    else:
        status = "partial"
    summary.status = status
    store.finish_run(run_id, status, summary.digest)
    return summary


def start_of_local_day(moment: datetime) -> datetime:
    """Return local midnight of the local date of a moment.

    Args:
        moment: A timezone-aware moment.

    Returns:
        Midnight of that local calendar day, timezone-aware.
    """
    local_midnight: datetime = moment.astimezone().replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )
    return local_midnight.astimezone()


def _record_batch_spend(
    ledger: Store, swarm: BatchRunner, run_id: str, dry_run: bool, summary: RunSummary
) -> None:
    """Record the list cost of the last batch without ever raising.

    A failing cost read or ledger write is logged and swallowed, so it can neither hide the
    exception of the batch nor fail a run whose batch succeeded. A failing cost read counts
    as zero, and a cost that was read is still added to the summary.

    Args:
        ledger: The real store, which holds the spend ledger.
        swarm: The swarm that ran the batch.
        run_id: The run that spent the money.
        dry_run: Whether the run is a dry run.
        summary: The run summary whose list cost is incremented.

    Returns:
        None.
    """
    batch_cost: int = 0
    try:
        batch_cost = swarm.last_list_cost_cents()
        ledger.record_spend(run_id, dry_run, batch_cost)
    except Exception:
        log.exception("could not record spend for run %s", run_id)
    summary.list_cost_cents += batch_cost


def _spent_today_cents(ledger: Store, settings: Settings) -> int:
    """Read the spend of the local day, or 0 when the cap is disabled.

    Args:
        ledger: The real store holding the spend ledger.
        settings: Runtime settings providing `daily_spend_cap_usd`.

    Returns:
        The list cost recorded since local midnight, in cents.
    """
    if settings.daily_spend_cap_usd <= 0:
        return 0
    return ledger.spend_since(start_of_local_day(datetime.now().astimezone()))


def _cap_reached(spent_cents: int, settings: Settings) -> bool:
    """Tell whether the spend of today reaches the daily cap.

    Args:
        spent_cents: The spend of the local day, in cents.
        settings: Runtime settings providing `daily_spend_cap_usd`.

    Returns:
        True when the cap is enabled and the spend is at or above it.
    """
    return settings.daily_spend_cap_usd > 0 and spent_cents >= round(
        settings.daily_spend_cap_usd * 100
    )


def _record_failures(
    store: Store,
    mail_ids: Iterable[str],
    error: str,
    settings: Settings,
    summary: RunSummary,
) -> None:
    """Count one failed attempt for each mail and count the mails that get parked.

    Args:
        store: The store holding the attempts.
        mail_ids: The mails that were not decided.
        error: Description of the failure.
        settings: Runtime settings providing `max_attempts` and `max_attempt_age_days`.
        summary: Run summary whose `parked` counter is updated in place.

    Returns:
        None.
    """
    max_age: timedelta = timedelta(days=settings.max_attempt_age_days)
    for mail_id in mail_ids:
        if store.record_failed_attempt(mail_id, settings.max_attempts, max_age, error):
            summary.parked += 1
            log.warning("mail %s parked after repeated failures", mail_id)


def _prepare_providers(providers: ProviderSet | None, summary: RunSummary) -> ProviderSet:
    """Prepare every provider once and keep the ones that are ready.

    A provider whose `prepare` raises is left out. Its account reports `prepare failed: ...`
    in `summary.accounts`, unless it already reports an earlier error.

    Args:
        providers: Providers by account id, or None.
        summary: Run summary whose `accounts` report is updated in place.

    Returns:
        The providers that were prepared successfully.
    """
    active: ProviderSet = {}
    for account_id, provider in (providers or {}).items():
        try:
            provider.prepare()
        except Exception as error:
            log.exception("prepare failed for account %s", account_id)
            if summary.accounts.get(account_id, "ok") == "ok":
                summary.accounts[account_id] = f"prepare failed: {describe_error(error)}"
            continue
        active[account_id] = provider
    return active


def _apply_guarded(
    mail: MailItem,
    decision: Decision,
    settings: Settings,
    store: Store,
    providers: ProviderSet | None,
    summary: RunSummary,
    dry_run: bool,
) -> bool:
    """Apply one decision without letting a provider exception stop the run.

    Providers must not raise from their mutating methods, but one that does must not block
    the other accounts. An unexpected exception is logged, recorded as a `failed` `apply`
    action, and noted as the account's problem in `summary.accounts` (unless the account
    already reports an earlier problem). The decision then stays unapplied so a later live
    run replays it. `SwarmAccountError` is never caught here.

    Args:
        mail: The mail the decision is about.
        decision: The decision produced by the swarm.
        settings: Runtime settings (ad threshold for the unsubscribe gate).
        store: Persistence layer for approvals and the action log.
        providers: Active providers by account id, or None when nothing may touch a mailbox.
        summary: Run summary whose counters and account report are updated in place.
        dry_run: When true, planned actions are logged instead of performed.

    Returns:
        True when the decision was applied (or planned), False when it must stay unapplied.
    """
    try:
        return _apply(mail, decision, settings, store, providers, summary, dry_run)
    except SwarmAccountError:
        raise
    except Exception as error:
        description: str = describe_error(error)
        log.exception("apply failed for %s", mail.id)
        store.log_action(mail.id, "apply", "failed", description[:300])
        if summary.accounts.get(mail.account_id, "ok") == "ok":
            summary.accounts[mail.account_id] = f"apply failed: {description}"
        return False


def _apply(
    mail: MailItem,
    decision: Decision,
    settings: Settings,
    store: Store,
    providers: ProviderSet | None,
    summary: RunSummary,
    dry_run: bool,
) -> bool:
    """Apply one decision: label, star, unsubscribe gate and delete approvals.

    With `providers` set, the provider of the mail's account is changed. When that account
    is not in `providers`, the decision is logged as a `skipped` `apply` action (once, not
    again while that entry is still the newest for the mail) and nothing else happens. With
    `providers` None, nothing touches a mailbox. In a dry run each would-be change is logged as a `skipped` action named
    `dry-run: <action>`, and unsubscribes are logged the same way. The unsubscribe gate
    (`evaluate_unsubscribe`) decides between an automatic unsubscribe, an approval, or
    nothing. Delete candidates always become a `delete` approval. Senders already in
    `unsubscribed_senders` are logged as skipped and are not unsubscribed again.

    Args:
        mail: The mail the decision is about.
        decision: The decision produced by the swarm.
        settings: Runtime settings (ad threshold for the unsubscribe gate).
        store: Persistence layer for approvals and the action log.
        providers: Active providers by account id, or None when nothing may touch a mailbox.
        summary: Run summary whose counters are updated in place.
        dry_run: When true, planned actions are logged instead of performed.

    Returns:
        True when the decision was applied (or planned), False when its account is not
        available and the decision must stay unapplied.
    """
    provider: MailProvider | None = None
    if providers is not None:
        provider = providers.get(mail.account_id)
        if provider is None:
            detail: str = f"account {mail.account_id} not available"
            latest: ActionRecord | None = store.latest_action(mail.id)
            already_logged: bool = (
                latest is not None
                and latest.action == "apply"
                and latest.status == "skipped"
                and latest.detail == detail
            )
            if not already_logged:
                store.log_action(mail.id, "apply", "skipped", detail)
            return False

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
    if provider is not None:
        provider.label_category(mail, decision.category)
        if decision.flag_today:
            provider.flag_important(mail)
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
        elif provider is not None:
            if provider.unsubscribe(mail):
                summary.auto_unsubscribed += 1
        else:
            plan("unsubscribe")
    elif action == UnsubAction.APPROVAL:
        summary.approvals_added += store.ensure_approval(mail.id, "unsubscribe", reasons)[1]

    if decision.delete_candidate:
        reason: str = decision.delete_reason or "flagged as delete candidate"
        summary.approvals_added += store.ensure_approval(mail.id, "delete", [reason])[1]
    return True


def resolve_approval(
    store: Store,
    provider_for: Callable[[str], MailProvider] | None,
    approval_id: int,
    approve: bool,
) -> Approval:
    """Approve or reject a pending approval and run its action when approved.

    When approving, the provider of the mail's account is looked up before the approval is
    claimed, so a lookup error (unknown account, missing authorization) propagates and the
    approval stays `pending`. A rejection never looks up a provider. The claim is atomic, so
    two concurrent resolutions can never both run the action. An approved approval ends
    `done` when the action worked and `failed` otherwise, including when the mail is gone.
    It never stays `approved`, even when the action raises.

    Args:
        store: Persistence layer holding the approval and its mail.
        provider_for: Returns the provider of an account id, raising when it is unavailable.
            May be None for a rejection.
        approval_id: Identifier of the approval to resolve.
        approve: True to approve and perform the action, False to reject.

    Returns:
        The approval in its final state.

    Raises:
        KeyError: If the approval does not exist.
        ValueError: If the approval is not pending, or an approval needs a provider
            lookup that was not given.
        Exception: Whatever `provider_for` raises when approving.
    """
    approval: Approval | None = store.get_approval(approval_id)
    if approval is None:
        raise KeyError(f"approval {approval_id} not found")
    mail: MailItem | None = store.get_mail(approval.mail_id)
    provider: MailProvider | None = None
    if approve and mail is not None:
        if provider_for is None:
            raise ValueError("approving needs a provider lookup")
        provider = provider_for(mail.account_id)
    if not store.claim_approval(approval_id, "approved" if approve else "rejected"):
        raise ValueError(f"approval {approval_id} is not pending")
    if approve:
        succeeded: bool = False
        try:
            if provider is None:
                succeeded = False
            elif approval.kind == "delete":
                succeeded = provider.trash(mail)
            else:
                succeeded = provider.unsubscribe(mail, allow_get=True)
        finally:
            store.resolve_approval(approval_id, "done" if succeeded else "failed")
    return store.get_approval(approval_id)
