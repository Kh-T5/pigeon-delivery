"""HTTP API consumed by the macOS app. See docs/api-contract.md."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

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
)
from pigeon.providers.base import MailProvider, ProviderSet
from pigeon.providers.factory import build_provider
from pigeon.reply import save_draft
from pigeon.store import ActionRecord, Approval, Store
from pigeon.swarm.schema import (
    Category,
    Decision,
    MailItem,
    Signals,
    UnsubscribeInfo,
)

log = logging.getLogger(__name__)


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
        fetch: Fetches the mails of all accounts for one run.
        now: Returns the current time.
    """

    store: Store
    settings: Settings
    accounts: Callable[[], list[Account]]
    providers: Callable[[], tuple[ProviderSet, dict[str, str]]]
    provider_for: Callable[[str], MailProvider]
    swarm: Callable[[], Any]
    reply: Callable[[], Any]
    fetch: Callable[[], FetchResult]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


class MailOut(BaseModel):
    id: str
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


class MailDetailOut(MailOut):
    body: str


class DigestOut(BaseModel):
    run_id: str
    finished_at: datetime | None
    digest: str
    flagged: list[MailOut]


class ApprovalIn(BaseModel):
    approve: bool


class BatchIn(BaseModel):
    ids: list[int]
    approve: bool


class BatchItemOut(BaseModel):
    id: int
    ok: bool
    approval: Approval | None = None
    error: str | None = None


class RunIn(BaseModel):
    dry_run: bool


class ChatIn(BaseModel):
    message: str


class DraftIn(BaseModel):
    body: str


class DraftOut(BaseModel):
    draft_id: str


def _mail_out(mail: MailItem, decision: Decision | None) -> MailOut:
    return MailOut(**mail.model_dump(exclude={"body"}), decision=decision)


def create_app(deps: Deps) -> FastAPI:
    """Build the FastAPI application over a set of dependencies.

    The API only accepts local Host headers, which blocks DNS-rebinding pages from reaching
    it. The `/approvals/batch` route is declared before `/approvals/{approval_id}` so that
    "batch" is not parsed as an id.

    Args:
        deps: The dependencies the endpoints use.

    Returns:
        The configured application.
    """
    app: FastAPI = FastAPI(title="Pigeon")
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
    )
    store: Store = deps.store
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
        return resolve_approval(store, deps.provider_for, approval_id, approve)

    @app.get("/digest/today", response_model=DigestOut)
    def digest_today() -> DigestOut:
        """Return the digest of the latest finished run with today's flagged mails.

        Returns:
            The digest.

        Raises:
            HTTPException: 404 when no run has finished yet.
        """
        run = store.latest_finished_run()
        if run is None:
            raise HTTPException(404, "no run yet")
        since: datetime = deps.now() - timedelta(hours=max(deps.settings.lookback_hours, 24))
        flagged: list[MailOut] = [
            _mail_out(mail, decision)
            for mail, decision in store.list_mails(flagged=True, since=since)
        ]
        return DigestOut(
            run_id=run.id, finished_at=run.finished_at, digest=run.digest, flagged=flagged
        )

    @app.get("/mails", response_model=list[MailOut])
    def list_mails(flagged: bool | None = None, category: Category | None = None) -> list[MailOut]:
        """List mails, optionally filtered.

        Args:
            flagged: Keep only flagged (or only unflagged) mails.
            category: Keep only mails of this category.

        Returns:
            The matching mails with their decisions.
        """
        return [
            _mail_out(mail, decision)
            for mail, decision in store.list_mails(flagged=flagged, category=category)
        ]

    @app.get("/mails/{mail_id}", response_model=MailDetailOut)
    def get_mail(mail_id: str) -> MailDetailOut:
        """Return one mail with its body and decision.

        Args:
            mail_id: Account-scoped mail id.

        Returns:
            The mail detail.
        """
        mail: MailItem = need_mail(mail_id)
        return MailDetailOut(**mail.model_dump(), decision=store.get_decision(mail_id))

    @app.get("/approvals", response_model=list[Approval])
    def list_approvals() -> list[Approval]:
        """List the pending approvals.

        Returns:
            The approvals.
        """
        return store.list_approvals()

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
                log.exception("approval %s failed", approval_id)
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
    def list_actions(limit: int = Query(100, ge=1, le=1000)) -> list[ActionRecord]:
        """List the latest logged actions.

        Args:
            limit: Maximum number of records.

        Returns:
            The records, newest first.
        """
        return store.list_actions(limit)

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
                swarm: Any = deps.swarm()
                providers: ProviderSet | None = None if dry_run else deps.providers()[0]
                fetch: FetchResult = deps.fetch()
                return run_pipeline(
                    settings=deps.settings,
                    fetch=fetch,
                    swarm=swarm,
                    store=store,
                    providers=providers,
                    dry_run=dry_run,
                )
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
        reply: Any = deps.reply()
        chunks: Any = reply.chat(mail, store.get_decision(mail_id), body.message)
        return StreamingResponse(chunks, media_type="text/plain; charset=utf-8")

    @app.post("/mails/{mail_id}/draft", response_model=DraftOut)
    def draft(mail_id: str, body: DraftIn) -> DraftOut:
        """Save a reply draft in the account of the mail. Nothing is sent.

        Args:
            mail_id: Account-scoped mail id.
            body: The reply text.

        Returns:
            The provider draft id.

        Raises:
            HTTPException: 404 for an unknown mail, the error of an unavailable account, or
                502 when the provider fails.
        """
        mail: MailItem = need_mail(mail_id)
        try:
            provider: MailProvider = deps.provider_for(mail.account_id)
            draft_id: str | None = save_draft(provider, mail, body.body)
        except HTTPException:
            raise
        except Exception as error:
            log.exception("draft failed")
            raise HTTPException(502, f"draft failed: {error}") from error
        if draft_id is None:
            raise HTTPException(502, "draft failed")
        return DraftOut(draft_id=draft_id)

    return app


def build_deps(settings: Settings) -> Deps:
    """Build the real dependencies, each created on first use and then cached.

    The account registry is re-read on every `accounts()` call. Providers are cached per
    account id.

    Args:
        settings: Runtime settings.

    Returns:
        The dependencies for `create_app`.
    """
    store: Store = Store(settings.db_path)
    lock: threading.RLock = threading.RLock()
    cache: dict[str, Any] = {}
    registry: AccountRegistry = AccountRegistry(settings.accounts_path)
    provider_cache: dict[str, MailProvider] = {}
    http: httpx.Client = httpx.Client()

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

    def cached_provider(account: Account) -> MailProvider:
        """Build the provider of an account on first use and return the cached one after.

        Args:
            account: The registered account.

        Returns:
            The provider.

        Raises:
            AuthRequired: When the account has no authorization.
        """
        with lock:
            if account.id not in provider_cache:
                provider_cache[account.id] = build_provider(account, settings, store, http)
            return provider_cache[account.id]

    def providers() -> tuple[ProviderSet, dict[str, str]]:
        """Return the available providers and the unavailable ones with their reason.

        Returns:
            The providers by account id, and the `<ExceptionName>: <message>` reasons by
            account id for the accounts that could not be built.
        """
        available: ProviderSet = {}
        unavailable: dict[str, str] = {}
        for account in accounts():
            try:
                available[account.id] = cached_provider(account)
            except Exception as error:  # noqa: BLE001
                unavailable[account.id] = f"{type(error).__name__}: {error}"
        return available, unavailable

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
                    return cached_provider(account)
                except AuthRequired as error:
                    raise HTTPException(503, str(error)) from error
        raise HTTPException(404, f"unknown account {account_id}")

    def ids() -> Any:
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

            return SwarmRunner(anthropic.Anthropic(), ids(), settings.session_budget_cents)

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
                anthropic.Anthropic(), ids(), store, settings.session_budget_cents
            )

        return once("reply", make)

    def fetch() -> FetchResult:
        """Fetch the mails of all accounts for one run.

        Returns:
            The fetch result.
        """
        available: ProviderSet
        unavailable: dict[str, str]
        available, unavailable = providers()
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
