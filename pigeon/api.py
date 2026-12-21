"""HTTP API consumed by the macOS app. See docs/api-contract.md."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from pigeon.accounts.errors import AuthRequired
from pigeon.accounts.model import Account
from pigeon.accounts.registry import AccountRegistry, AccountRegistryError
from pigeon.config import Settings
from pigeon.pipeline import (
    FetchResult,
    RunInProgress,
    RunSummary,
    fetch_for_run,
    resolve_approval,
    run_pipeline,
    start_of_local_day,
)
from pigeon.providers.base import MailProvider, ProviderSet
from pigeon.providers.factory import build_provider, build_providers, close_providers
from pigeon.reply import save_draft
from pigeon.store import ActionRecord, Approval, RunRecord, Store
from pigeon.swarm.schema import (
    Category,
    Decision,
    MailItem,
    Signals,
    UnsubscribeInfo,
)

logger = logging.getLogger(__name__)


@dataclass
class Deps:
    """Everything the endpoints need.

    The callables are called only by the endpoints that use them, so the API starts (and
    read-only endpoints work) without any mailbox or Anthropic being set up. A callable may
    raise HTTPException (for example 503). Tests inject fakes and a fixed `now`.

    Attributes:
        store: Persistence layer.
        settings: Runtime settings.
        accounts: Returns the registered accounts.
        providers: Returns the available providers and the reasons for the unavailable ones.
        provider_for: Returns the provider of an account id. Raises HTTPException 404 for an
            unknown account and 503 when the account has no authorization.
        swarm: Returns the batch runner.
        reply: Returns the reply assistant.
        fetch: Fetches the mails of all accounts for one run from the providers the run built
            and the reasons for the accounts that could not be built.
        now: Returns the current time.
    """

    store: Store
    settings: Settings
    accounts: Callable[[], list[Account]]
    providers: Callable[[], tuple[ProviderSet, dict[str, str]]]
    provider_for: Callable[[str], MailProvider]
    swarm: Callable[[], Any]
    reply: Callable[[], Any]
    fetch: Callable[[ProviderSet, dict[str, str]], FetchResult]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


class AccountOut(BaseModel):
    """A registered account as the API shows it, without connection settings.

    Attributes:
        id: Account identifier.
        provider: Provider kind, `gmail` or `imap`.
        address: Mailbox address.
        display_name: Human-readable name, possibly empty.
    """

    id: str
    provider: str
    address: str
    display_name: str


class MailOut(BaseModel):
    """A mail without its body, plus its decision.

    Attributes:
        id: Account-scoped mail id, `<account_id>:<native_id>`.
        account_id: Id of the owning account.
        thread_id: Provider thread id.
        from_name: Sender display name.
        from_addr: Sender address.
        to: Recipients.
        cc: Copy recipients.
        subject: Subject line.
        date: Date of the mail.
        snippet: Short preview.
        labels: Provider labels.
        message_id_header: The Message-ID header, when present.
        list_unsubscribe: Parsed List-Unsubscribe data, when present.
        signals: Facts computed from the mailbox.
        decision: The swarm decision, or None when undecided.
        parked: Whether the mail is parked after repeated failed attempts.
    """

    id: str
    account_id: str
    thread_id: str
    from_name: str
    from_addr: str
    to: list[str]
    cc: list[str]
    subject: str
    date: datetime
    snippet: str
    labels: list[str]
    message_id_header: str | None = None
    list_unsubscribe: UnsubscribeInfo | None = None
    signals: Signals
    decision: Decision | None = None
    parked: bool = False


class MailDetailOut(MailOut):
    """A mail with its body.

    Attributes:
        body: Full text of the mail.
    """

    body: str


class DigestOut(BaseModel):
    """The digest of the latest finished run.

    Attributes:
        run_id: Identifier of the run.
        finished_at: When the run finished, or None.
        digest: Digest text of the run.
        flagged: Today's flagged mails.
        run_list_cost_cents: List cost of the run, in cents.
        today_list_cost_cents: List cost recorded since local midnight, in cents.
        daily_spend_cap_cents: Daily spend cap in cents, 0 when the cap is disabled.
        parked_count: Number of parked mails.
    """

    run_id: str
    finished_at: datetime | None
    digest: str
    flagged: list[MailOut]
    run_list_cost_cents: int
    today_list_cost_cents: int
    daily_spend_cap_cents: int
    parked_count: int


class ApprovalIn(BaseModel):
    """Request to resolve one approval.

    Attributes:
        approve: True to approve, False to reject.
    """

    approve: bool


class BatchIn(BaseModel):
    """Request to resolve several approvals with one decision.

    Attributes:
        ids: Approval identifiers.
        approve: True to approve all, False to reject all.
    """

    ids: list[int]
    approve: bool


class BatchItemOut(BaseModel):
    """Outcome of one approval in a batch.

    Attributes:
        id: Approval identifier.
        ok: Whether the approval was resolved.
        approval: The approval in its final state, when resolved.
        error: The failure reason, when not resolved.
    """

    id: int
    ok: bool
    approval: Approval | None = None
    error: str | None = None


class RunIn(BaseModel):
    """Request to run the pipeline.

    Attributes:
        dry_run: True to run without side effects on the mailbox.
    """

    dry_run: bool


class ChatIn(BaseModel):
    """Request to chat about a mail.

    Attributes:
        message: The user message.
    """

    message: str


class DraftIn(BaseModel):
    """Request to save a reply draft.

    Attributes:
        body: The reply text.
        account_id: Account that receives the draft, defaulting to the mail's own account.
    """

    body: str
    account_id: str | None = None


class DraftOut(BaseModel):
    """Result of saving a draft.

    Attributes:
        draft_id: Provider draft id.
        account_id: Account the draft was saved in.
    """

    draft_id: str
    account_id: str


def _mail_out(mail: MailItem, decision: Decision | None, parked: bool = False) -> MailOut:
    """Convert a mail and its decision to the API shape.

    Args:
        mail: The mail.
        decision: Its decision, or None.
        parked: Whether the mail is parked.

    Returns:
        The mail without body and native id.
    """
    return MailOut(
        **mail.model_dump(exclude={"body", "native_id"}), decision=decision, parked=parked
    )


def create_app(dependencies: Deps) -> FastAPI:
    """Build the FastAPI application over a set of dependencies.

    The API only accepts local Host headers, which blocks DNS-rebinding pages from reaching
    it. The `/approvals/batch` route is declared before `/approvals/{approval_id}` so that
    "batch" is not parsed as an id.

    Args:
        dependencies: The dependencies the endpoints use.

    Returns:
        The configured application.
    """
    app: FastAPI = FastAPI(title="Pigeon")
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
    )
    store: Store = dependencies.store
    run_lock: threading.Lock = threading.Lock()

    def need_mail(mail_id: str) -> MailItem:
        """Load a mail or answer 404.

        Args:
            mail_id: Account-scoped mail id.

        Returns:
            The mail.

        Raises:
            HTTPException: 404 when the mail is unknown.
        """
        mail: MailItem | None = store.get_mail(mail_id)
        if mail is None:
            raise HTTPException(404, f"mail {mail_id} not found")
        return mail

    def approval_provider_for(account_id: str) -> MailProvider:
        """Return the provider of an account for an approval, where 404 means an unknown approval.

        Args:
            account_id: Account the mail of the approval belongs to.

        Returns:
            The provider.

        Raises:
            HTTPException: 503 naming the account when it is not registered or not authorized.
        """
        try:
            return dependencies.provider_for(account_id)
        except HTTPException as error:
            if error.status_code == 404:
                raise HTTPException(
                    503, f"account {account_id} is not registered or was removed"
                ) from error
            raise

    def resolve(approval_id: int, approve: bool) -> Approval:
        """Resolve one approval. A rejection needs no mailbox access.

        Args:
            approval_id: Identifier of the approval.
            approve: True to approve, False to reject.

        Returns:
            The approval in its final state.

        Raises:
            KeyError: If the approval is unknown.
            ValueError: If the approval is not pending.
            HTTPException: When approving and the account of the mail is unavailable.
        """
        approval: Approval | None = store.get_approval(approval_id)
        if approval is None:
            raise KeyError(f"approval {approval_id} not found")
        if approval.status != "pending":
            raise ValueError(f"approval {approval_id} is already {approval.status}")
        built: list[MailProvider] = []

        def tracked_provider_for(account_id: str) -> MailProvider:
            """Build the provider of an account and remember it so it is closed afterwards.

            Args:
                account_id: Account the mail of the approval belongs to.

            Returns:
                The provider.
            """
            provider: MailProvider = approval_provider_for(account_id)
            built.append(provider)
            return provider

        try:
            return resolve_approval(store, tracked_provider_for, approval_id, approve)
        finally:
            close_providers(built)

    @app.get("/accounts", response_model=list[AccountOut])
    def get_accounts() -> list[AccountOut]:
        """List the registered accounts in registry order, without connection settings.

        Returns:
            The accounts.
        """
        return [
            AccountOut(
                id=account.id,
                provider=account.provider,
                address=account.address,
                display_name=account.display_name,
            )
            for account in dependencies.accounts()
        ]

    @app.get("/digest/today", response_model=DigestOut)
    def digest_today(account: Annotated[list[str] | None, Query()] = None) -> DigestOut:
        """Return the digest of the latest finished run with today's flagged mails.

        Args:
            account: Repeatable account ids; filters the flagged mails, not the digest text.

        Returns:
            The digest.

        Raises:
            HTTPException: 404 when no run has finished yet.
        """
        run: RunRecord | None = store.latest_finished_run()
        if run is None:
            raise HTTPException(404, "no run yet")
        since: datetime = dependencies.now() - timedelta(hours=max(dependencies.settings.lookback_hours, 24))
        parked_ids: set[str] = store.list_parked_mail_ids()
        flagged: list[MailOut] = [
            _mail_out(mail, decision, mail.id in parked_ids)
            for mail, decision in store.list_mails(flagged=True, since=since, account_ids=account)
        ]
        cap_usd: float = dependencies.settings.daily_spend_cap_usd
        return DigestOut(
            run_id=run.id,
            finished_at=run.finished_at,
            digest=run.digest,
            flagged=flagged,
            run_list_cost_cents=store.run_list_cost_cents(run.id),
            today_list_cost_cents=store.spend_since(start_of_local_day(dependencies.now())),
            daily_spend_cap_cents=round(cap_usd * 100) if cap_usd > 0 else 0,
            parked_count=len(parked_ids),
        )

    @app.get("/mails", response_model=list[MailOut])
    def list_mails(
        flagged: bool | None = None,
        category: Category | None = None,
        account: Annotated[list[str] | None, Query()] = None,
        parked: bool | None = None,
    ) -> list[MailOut]:
        """List mails, optionally filtered.

        Args:
            flagged: Keep only flagged (or only unflagged) mails.
            category: Keep only mails of this category.
            account: Repeatable account ids; an unknown id matches nothing.
            parked: Keep only parked (or only unparked) mails.

        Returns:
            The matching mails with their decisions.
        """
        parked_ids: set[str] = store.list_parked_mail_ids()
        mails: list[MailOut] = [
            _mail_out(mail, decision, mail.id in parked_ids)
            for mail, decision in store.list_mails(
                flagged=flagged, category=category, account_ids=account
            )
        ]
        if parked is None:
            return mails
        return [mail for mail in mails if mail.parked == parked]

    @app.get("/mails/{mail_id}", response_model=MailDetailOut)
    def get_mail(mail_id: str) -> MailDetailOut:
        """Return one mail with its body and decision.

        Args:
            mail_id: Account-scoped mail id.

        Returns:
            The mail detail.
        """
        mail: MailItem = need_mail(mail_id)
        return MailDetailOut(
            **mail.model_dump(exclude={"native_id"}), decision=store.get_decision(mail_id)
        )

    @app.get("/approvals", response_model=list[Approval])
    def list_approvals(account: Annotated[list[str] | None, Query()] = None) -> list[Approval]:
        """List the pending approvals.

        Args:
            account: Repeatable account ids; an unknown id matches nothing.

        Returns:
            The approvals.
        """
        return store.list_approvals(account_ids=account)

    @app.post("/approvals/batch", response_model=list[BatchItemOut])
    def batch_approvals(body: BatchIn) -> list[BatchItemOut]:
        """Resolve several approvals, reporting the outcome of each.

        Args:
            body: The approval ids and the decision to apply to all.

        Returns:
            One result per id, in order.
        """
        results: list[BatchItemOut] = []
        for approval_id in body.ids:
            try:
                approval: Approval = resolve(approval_id, body.approve)
                results.append(BatchItemOut(id=approval_id, ok=True, approval=approval))
            except KeyError:
                results.append(BatchItemOut(id=approval_id, ok=False, error="not found"))
            except ValueError:
                results.append(BatchItemOut(id=approval_id, ok=False, error="not pending"))
            except HTTPException as error:
                results.append(BatchItemOut(id=approval_id, ok=False, error=str(error.detail)))
            except Exception as error:
                logger.exception("approval %s failed", approval_id)
                results.append(BatchItemOut(id=approval_id, ok=False, error=str(error)))
        return results

    @app.post("/approvals/{approval_id}", response_model=Approval)
    def post_approval(approval_id: int, body: ApprovalIn) -> Approval:
        """Resolve one approval.

        Args:
            approval_id: Identifier of the approval.
            body: The decision.

        Returns:
            The approval in its final state.

        Raises:
            HTTPException: 404 when unknown, 409 when not pending, or the error of an
                unavailable account.
        """
        try:
            return resolve(approval_id, body.approve)
        except KeyError as error:
            raise HTTPException(404, str(error.args[0])) from error
        except ValueError as error:
            raise HTTPException(409, str(error.args[0])) from error

    @app.get("/actions", response_model=list[ActionRecord])
    def list_actions(
        limit: int = Query(100, ge=1, le=1000), account: Annotated[list[str] | None, Query()] = None
    ) -> list[ActionRecord]:
        """List the latest logged actions.

        Args:
            limit: Maximum number of records.
            account: Repeatable account ids; an unknown id matches nothing.

        Returns:
            The records, newest first.
        """
        return store.list_actions(limit, account_ids=account)

    @app.post("/runs", response_model=RunSummary)
    async def post_runs(body: RunIn) -> RunSummary:
        """Run the pipeline once.

        The work runs in a worker thread that takes and releases the run lock itself, so the
        lock is held exactly as long as the thread runs, even if the request is cancelled
        while waiting. The swarm is built first so a missing provisioning fails (503) before
        anything is fetched.

        Args:
            body: Whether to run as a dry run.

        Returns:
            The summary of the run.

        Raises:
            HTTPException: 409 when a run is in progress, 503 when a dependency is missing.
        """
        dry_run: bool = body.dry_run

        def work() -> RunSummary:
            """Run the pipeline under the run lock.

            Returns:
                The summary of the run.

            Raises:
                HTTPException: 409 when a run is in progress.
            """
            if not run_lock.acquire(blocking=False):
                raise HTTPException(409, "run already in progress")
            try:
                if store.has_running_run():
                    raise HTTPException(409, "run already in progress")
                swarm: Any = dependencies.swarm()
                providers: ProviderSet
                unavailable: dict[str, str]
                providers, unavailable = dependencies.providers()
                try:
                    fetch: FetchResult = dependencies.fetch(providers, unavailable)
                    return run_pipeline(
                        settings=dependencies.settings,
                        fetch=fetch,
                        swarm=swarm,
                        store=store,
                        providers=None if dry_run else providers,
                        dry_run=dry_run,
                    )
                finally:
                    close_providers(list(providers.values()))
            except RunInProgress as error:
                raise HTTPException(409, str(error)) from error
            finally:
                run_lock.release()

        return await run_in_threadpool(work)

    @app.post("/mails/{mail_id}/chat")
    def chat(mail_id: str, body: ChatIn) -> StreamingResponse:
        """Stream the reply assistant's answer for one mail.

        Args:
            mail_id: Account-scoped mail id.
            body: The user message.

        Returns:
            A plain-text stream.
        """
        mail: MailItem = need_mail(mail_id)
        reply: Any = dependencies.reply()
        chunks: Any = reply.chat(mail, store.get_decision(mail_id), body.message)
        return StreamingResponse(chunks, media_type="text/plain; charset=utf-8")

    @app.post("/mails/{mail_id}/draft", response_model=DraftOut)
    def draft(mail_id: str, body: DraftIn) -> DraftOut:
        """Save a reply draft in a chosen account, by default the account of the mail.

        Nothing is sent.

        Args:
            mail_id: Account-scoped mail id.
            body: The reply text and the optional target account id.

        Returns:
            The provider draft id and the account that holds it.

        Raises:
            HTTPException: 404 for an unknown mail, 422 for an account not in the registry,
                503 when the account has no authorization, 502 when the provider fails.
        """
        mail: MailItem = need_mail(mail_id)
        target_account_id: str = body.account_id or mail.account_id
        if target_account_id not in {account.id for account in dependencies.accounts()}:
            raise HTTPException(422, f"unknown account {target_account_id}")
        provider: MailProvider | None = None
        try:
            provider = dependencies.provider_for(target_account_id)
            draft_id: str | None = save_draft(provider, mail, body.body)
        except HTTPException:
            raise
        except Exception as error:
            logger.exception("draft failed")
            raise HTTPException(502, f"draft failed: {error}") from error
        finally:
            if provider is not None:
                close_providers([provider])
        if draft_id is None:
            raise HTTPException(502, "draft failed")
        return DraftOut(draft_id=draft_id, account_id=target_account_id)

    return app


def build_deps(settings: Settings) -> Deps:
    """Build the real dependencies, each created on first use and then cached.

    The account registry is re-read on every `accounts()` call. Providers are never cached:
    each `providers()` or `provider_for()` call builds fresh ones from the current registry
    entry, so the per-run Sent lookup memo, the stored credentials and a re-added account
    are never stale.

    Args:
        settings: Runtime settings.

    Returns:
        The dependencies for `create_app`.
    """
    store: Store = Store(settings.db_path)
    lock: threading.RLock = threading.RLock()
    cache: dict[str, Any] = {}
    registry: AccountRegistry = AccountRegistry(settings.accounts_path)
    http_client: httpx.Client = httpx.Client()

    def once(key: str, make: Callable[[], Any]) -> Any:
        """Create a value on first use and return the cached one afterwards.

        Args:
            key: Cache key.
            make: Factory called once.

        Returns:
            The cached value.
        """
        with lock:
            if key not in cache:
                cache[key] = make()
            return cache[key]

    def accounts() -> list[Account]:
        """Return the registered accounts, re-reading the registry on every call.

        Returns:
            The accounts.

        Raises:
            HTTPException: 503 when the registry file is invalid.
        """
        try:
            return registry.load()
        except AccountRegistryError as error:
            raise HTTPException(503, str(error)) from error

    def providers() -> tuple[ProviderSet, dict[str, str]]:
        """Return the available providers and the unavailable ones with their reason.

        Returns:
            The providers by account id, and the `<ExceptionName>: <message>` reasons by
            account id for the accounts that could not be built.
        """
        return build_providers(accounts(), settings, store, http_client)

    def provider_for(account_id: str) -> MailProvider:
        """Return the provider of an account.

        Args:
            account_id: Account identifier.

        Returns:
            The provider.

        Raises:
            HTTPException: 404 for an unknown account, 503 when not authorized.
        """
        for account in accounts():
            if account.id == account_id:
                try:
                    return build_provider(account, settings, store, http_client)
                except AuthRequired as error:
                    raise HTTPException(503, str(error)) from error
        raise HTTPException(404, f"unknown account {account_id}")

    def load_agent_ids() -> Any:
        """Load the provisioned agent ids.

        Returns:
            The ids.

        Raises:
            HTTPException: 503 when `pigeon provision` has not run.
        """
        from pigeon.agents.provision import PigeonIds

        loaded: PigeonIds | None = PigeonIds.load(settings.ids_path)
        if loaded is None:
            raise HTTPException(503, "run `pigeon provision` first")
        return loaded

    def swarm() -> Any:
        """Return the swarm runner.

        Returns:
            The cached runner.
        """

        def make() -> Any:
            """Build the swarm runner.

            Returns:
                The runner.
            """
            import anthropic

            from pigeon.swarm.run import SwarmRunner

            return SwarmRunner(anthropic.Anthropic(), load_agent_ids(), settings.session_budget_cents)

        return once("swarm", make)

    def reply() -> Any:
        """Return the reply assistant.

        Returns:
            The cached assistant.
        """

        def make() -> Any:
            """Build the reply assistant.

            Returns:
                The assistant.
            """
            import anthropic

            from pigeon.reply import ReplyAssistant

            return ReplyAssistant(
                anthropic.Anthropic(), load_agent_ids(), store, settings.session_budget_cents
            )

        return once("reply", make)

    def fetch(available: ProviderSet, unavailable: dict[str, str]) -> FetchResult:
        """Fetch the mails of all accounts for one run.

        Args:
            available: The providers the run built, by account id.
            unavailable: The reasons for the accounts that could not be built.

        Returns:
            The fetch result.
        """
        return fetch_for_run(available, store, settings, unavailable=unavailable)

    return Deps(
        store=store,
        settings=settings,
        accounts=accounts,
        providers=providers,
        provider_for=provider_for,
        swarm=swarm,
        reply=reply,
        fetch=fetch,
    )
