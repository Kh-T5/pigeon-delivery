"""The `pigeon` command line."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pigeon.config import Settings
from pigeon.pipeline import FetchResult, RunSummary
from pigeon.providers.base import MailProvider
from pigeon.store import Approval, Store
from pigeon.swarm.schema import MailItem

if TYPE_CHECKING:
    from pigeon.agents.provision import PigeonIds
    from pigeon.providers.gmail import GmailProvider
    from pigeon.swarm.run import SwarmRunner

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"


def _parser() -> argparse.ArgumentParser:
    """Build the command line parser with every subcommand.

    Returns:
        The configured argument parser.
    """
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog="pigeon", description="Gmail triage with a Claude swarm"
    )
    subparsers: Any = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("auth", help="authorize Gmail access")
    subparsers.add_parser(
        "provision", help="create the Managed Agents environment, skills and agents"
    )
    run_parser: argparse.ArgumentParser = subparsers.add_parser("run", help="triage the inbox")
    run_parser.add_argument(
        "--dry-run", action="store_true", help="decide but take no Gmail actions"
    )
    run_parser.add_argument(
        "--fixture", type=Path, help="JSON list of mails; implies --dry-run, no Gmail"
    )
    approve_parser: argparse.ArgumentParser = subparsers.add_parser(
        "approve", help="list or resolve pending approvals"
    )
    approve_parser.add_argument("id", nargs="?", type=int)
    approve_parser.add_argument("--list", action="store_true", dest="list_")
    decision_group: Any = approve_parser.add_mutually_exclusive_group()
    decision_group.add_argument("--yes", action="store_true")
    decision_group.add_argument("--no", action="store_true")
    serve_parser: argparse.ArgumentParser = subparsers.add_parser(
        "serve", help="start the API server"
    )
    serve_parser.add_argument("--port", type=int, default=8000)
    return parser


def _interim_provider(settings: Settings, store: Store) -> GmailProvider:
    """Build the Gmail provider of the single interim account.

    Until the account registry exists, the one Gmail account is served under the id
    `INTERIM_ACCOUNT_ID`. Its address comes from the settings, or from the Gmail profile.

    Args:
        settings: Runtime settings.
        store: Store used by the provider for the sent cache and the action log.

    Returns:
        The provider.

    Raises:
        AuthRequired: When Gmail is not authorized.
    """
    import httpx

    from pigeon.accounts.model import Account
    from pigeon.gmail.auth import get_service
    from pigeon.providers.gmail import GmailProvider
    from pigeon.swarm.schema import INTERIM_ACCOUNT_ID

    service: Any = get_service(settings)
    address: str = settings.user_email
    if not address:
        profile: dict[str, Any] = service.users().getProfile(userId="me").execute()
        address = profile["emailAddress"]
    account: Account = Account(id=INTERIM_ACCOUNT_ID, provider="gmail", address=address)
    return GmailProvider(account, service, store, httpx.Client(), settings.body_limit)


def _swarm(settings: Settings) -> SwarmRunner:
    """Build the swarm runner from the provisioned agent ids.

    Args:
        settings: Runtime settings.

    Returns:
        The swarm runner.

    Raises:
        SystemExit: With a message when no agents are provisioned.
    """
    import anthropic

    from pigeon.agents.provision import PigeonIds
    from pigeon.swarm.run import SwarmRunner

    agent_ids: PigeonIds | None = PigeonIds.load(settings.ids_path)
    if agent_ids is None:
        sys.exit("No provisioned agents found: run `pigeon provision` first.")
    return SwarmRunner(anthropic.Anthropic(), agent_ids, settings.session_budget_cents)


def _print_summary(summary: RunSummary) -> None:
    """Print the counts of a run, its digest and, for dry runs, the dry-run store path.

    Args:
        summary: The summary returned by `run_pipeline`.

    Returns:
        None.
    """
    print(
        f"run {summary.run_id}: processed={summary.processed} flagged={summary.flagged} "
        f"auto_unsubscribed={summary.auto_unsubscribed} "
        f"approvals_added={summary.approvals_added} undecided={summary.undecided} "
        f"status={summary.status}"
    )
    if summary.dry_run_store:
        print(f"dry-run store: {summary.dry_run_store}")
    if summary.digest:
        print(f"\n{summary.digest}")


def run_exit_code(summary: RunSummary) -> int:
    """Choose the process exit code of `pigeon run`, so cron and scripts can see a stopped run.

    Args:
        summary: The summary returned by the pipeline.

    Returns:
        1 when the run ended `failed` (for example stopped by an Anthropic account error),
        otherwise 0. A `partial` run exits 0: its undecided mails are retried next run.
    """
    return 1 if summary.status == "failed" else 0


def _configure_progress_logging() -> None:
    """Send the `pigeon` logger's INFO progress lines to stderr, leaving other loggers alone.

    Returns:
        None.
    """
    logger: logging.Logger = logging.getLogger("pigeon")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return
    handler: logging.Handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))
    logger.addHandler(handler)


def _cmd_run(args: argparse.Namespace, settings: Settings) -> None:
    """Run the pipeline once, then print the summary and exit with `run_exit_code`.

    With `--fixture` the mails come from a JSON file, nothing touches a mailbox and the run
    is a dry run on an in-memory store.

    Args:
        args: Parsed arguments (`fixture`, `dry_run`).
        settings: Runtime settings.

    Returns:
        None.

    Raises:
        SystemExit: Always, with the exit code of the run, or a message when a run is
            already in progress.
    """
    from pigeon.pipeline import RunInProgress, fetch_for_run, run_pipeline
    from pigeon.swarm.schema import INTERIM_ACCOUNT_ID

    _configure_progress_logging()

    if args.fixture:
        fixture_mails: list[MailItem] = [
            MailItem.model_validate(entry) for entry in json.loads(args.fixture.read_text())
        ]
        fixture_summary: RunSummary = run_pipeline(
            settings=settings,
            fetch=FetchResult(mails=fixture_mails, synced={}, errors={}),
            swarm=_swarm(settings),
            store=Store(Path(":memory:")),
            providers=None,
            dry_run=True,
        )
        _print_summary(fixture_summary)
        sys.exit(run_exit_code(fixture_summary))

    store: Store = Store(settings.db_path)
    if store.has_running_run():
        sys.exit("run already in progress")
    provider: GmailProvider = _interim_provider(settings, store)
    providers: dict[str, MailProvider] = {INTERIM_ACCOUNT_ID: provider}
    fetch: FetchResult = fetch_for_run(providers, store, settings)
    try:
        summary: RunSummary = run_pipeline(
            settings=settings,
            fetch=fetch,
            swarm=_swarm(settings),
            store=store,
            providers=providers,
            dry_run=args.dry_run,
        )
    except RunInProgress as error:
        sys.exit(str(error))
    _print_summary(summary)
    sys.exit(run_exit_code(summary))


def _cmd_approve(
    args: argparse.Namespace, settings: Settings, parser: argparse.ArgumentParser
) -> None:
    """List the pending approvals, or approve or reject one.

    Args:
        args: Parsed arguments (`list_`, `id`, `yes`, `no`).
        settings: Runtime settings.
        parser: The argument parser, used to report a usage error.

    Returns:
        None.

    Raises:
        SystemExit: With a message when the approval is unknown or not pending.
    """
    store: Store = Store(settings.db_path)
    if args.list_:
        pending: list[Approval] = store.list_approvals()
        if not pending:
            print("No pending approvals.")
        for approval in pending:
            mail: MailItem | None = store.get_mail(approval.mail_id)
            subject: str = mail.subject if mail else "(mail not in store)"
            print(f"[{approval.id}] {approval.kind} {approval.mail_id}: {subject}")
            for reason in approval.reasons:
                print(f"      - {reason}")
        return
    if args.id is None or not (args.yes or args.no):
        parser.error("approve needs --list, or an ID with --yes or --no")

    from pigeon.pipeline import resolve_approval
    from pigeon.swarm.schema import INTERIM_ACCOUNT_ID

    interim_provider: GmailProvider = _interim_provider(settings, store)

    def provider_for(account_id: str) -> MailProvider:
        """Return the interim provider.

        Args:
            account_id: Account identifier.

        Returns:
            The provider.

        Raises:
            KeyError: When the account is unknown.
        """
        if account_id != INTERIM_ACCOUNT_ID:
            raise KeyError(f"account {account_id} not found")
        return interim_provider

    try:
        result: Approval = resolve_approval(store, provider_for, args.id, args.yes)
    except (KeyError, ValueError) as error:
        sys.exit(str(error.args[0]) if error.args else str(error))
    print(f"approval {result.id}: {result.status}")


def _cmd_serve(args: argparse.Namespace, settings: Settings) -> None:
    """Start the API server on localhost.

    Args:
        args: Parsed arguments (`port`).
        settings: Runtime settings.

    Returns:
        None.
    """
    import uvicorn

    from pigeon.api import build_deps, create_app

    uvicorn.run(create_app(build_deps(settings)), host="127.0.0.1", port=args.port)


def main(argv: list[str] | None = None) -> None:
    """Parse the command line and run the chosen command.

    Args:
        argv: Arguments without the program name; `sys.argv` when None.

    Returns:
        None.

    Raises:
        SystemExit: With the message of an `AuthRequired` error, or the exit code of the
            command.
    """
    parser: argparse.ArgumentParser = _parser()
    args: argparse.Namespace = parser.parse_args(argv)
    settings: Settings = Settings.from_env()
    from pigeon.gmail.auth import AuthRequired

    try:
        _dispatch(args, settings, parser)
    except AuthRequired as error:
        sys.exit(str(error))


def _dispatch(
    args: argparse.Namespace, settings: Settings, parser: argparse.ArgumentParser
) -> None:
    """Run the subcommand named in the parsed arguments.

    Args:
        args: Parsed arguments.
        settings: Runtime settings.
        parser: The argument parser, used to report a usage error.

    Returns:
        None.
    """
    match args.command:
        case "auth":
            from pigeon.gmail.auth import get_service

            get_service(settings, interactive=True)
            print(f"Authorized; token saved to {settings.token_path}")
        case "provision":
            import anthropic

            from pigeon.agents.provision import provision

            agent_ids: PigeonIds = provision(anthropic.Anthropic(), settings, SKILLS_DIR)
            print(
                f"Provisioned; ids saved to {settings.ids_path} "
                f"(coordinator {agent_ids.coordinator_id})"
            )
        case "run":
            _cmd_run(args, settings)
        case "approve":
            _cmd_approve(args, settings, parser)
        case "serve":
            _cmd_serve(args, settings)


if __name__ == "__main__":
    main()
