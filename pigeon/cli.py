"""The `pigeon` command line."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from pigeon.config import Settings
from pigeon.pipeline import RunSummary

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pigeon", description="Gmail triage with a Claude swarm")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("auth", help="authorize Gmail access")
    sub.add_parser("provision", help="create the Managed Agents environment, skills and agents")
    run = sub.add_parser("run", help="triage the inbox")
    run.add_argument("--dry-run", action="store_true", help="decide but take no Gmail actions")
    run.add_argument("--fixture", type=Path, help="JSON list of mails; implies --dry-run, no Gmail")
    appr = sub.add_parser("approve", help="list or resolve pending approvals")
    appr.add_argument("id", nargs="?", type=int)
    appr.add_argument("--list", action="store_true", dest="list_")
    grp = appr.add_mutually_exclusive_group()
    grp.add_argument("--yes", action="store_true")
    grp.add_argument("--no", action="store_true")
    serve = sub.add_parser("serve", help="start the API server")
    serve.add_argument("--port", type=int, default=8000)
    return p


def _service_and_settings(settings: Settings):
    from pigeon.gmail.auth import get_service

    service = get_service(settings)
    if not settings.user_email:
        profile = service.users().getProfile(userId="me").execute()
        settings = Settings(**{**settings.__dict__, "user_email": profile["emailAddress"]})
    return service, settings


def _swarm(settings: Settings):
    import anthropic

    from pigeon.agents.provision import PigeonIds
    from pigeon.swarm.run import SwarmRunner

    ids = PigeonIds.load(settings.ids_path)
    if ids is None:
        sys.exit("No provisioned agents found: run `pigeon provision` first.")
    return SwarmRunner(anthropic.Anthropic(), ids, settings.session_budget_cents)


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
    logger = logging.getLogger("pigeon")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))
    logger.addHandler(handler)


def _cmd_run(args, settings: Settings) -> None:
    from pigeon.pipeline import fetch_for_run, run_pipeline

    _configure_progress_logging()
    from pigeon.store import Store
    from pigeon.swarm.schema import MailItem

    if args.fixture:
        mails = [MailItem.model_validate(x) for x in json.loads(args.fixture.read_text())]
        summary = run_pipeline(
            settings=settings,
            mails=mails,
            swarm=_swarm(settings),
            store=Store(Path(":memory:")),
            actions=None,
            dry_run=True,
        )
        _print_summary(summary)
        sys.exit(run_exit_code(summary))

    import httpx

    from pigeon.gmail.actions import GmailActions
    from pigeon.gmail.fetch import GmailFetcher
    from pigeon.pipeline import RunInProgress
    from pigeon.swarm.schema import INTERIM_ACCOUNT_ID

    store = Store(settings.db_path)
    if store.has_running_run():  # e.g. a run started from the app's API
        sys.exit("run already in progress")
    service, settings = _service_and_settings(settings)
    fetcher = GmailFetcher(
        service, store, INTERIM_ACCOUNT_ID, settings.user_email, settings.body_limit
    )
    mails = fetch_for_run(fetcher, store, settings)
    try:
        with httpx.Client() as http:
            summary = run_pipeline(
                settings=settings,
                mails=mails,
                swarm=_swarm(settings),
                store=store,
                actions=GmailActions(service, store, http),
                dry_run=args.dry_run,
            )
    except RunInProgress as e:
        sys.exit(str(e))
    _print_summary(summary)
    sys.exit(run_exit_code(summary))


def _cmd_approve(args, settings: Settings, parser: argparse.ArgumentParser) -> None:
    from pigeon.store import Store

    store = Store(settings.db_path)
    if args.list_:
        pending = store.list_approvals()
        if not pending:
            print("No pending approvals.")
        for a in pending:
            mail = store.get_mail(a.mail_id)
            subject = mail.subject if mail else "(mail not in store)"
            print(f"[{a.id}] {a.kind} {a.mail_id}: {subject}")
            for reason in a.reasons:
                print(f"      - {reason}")
        return
    if args.id is None or not (args.yes or args.no):
        parser.error("approve needs --list, or an ID with --yes or --no")

    import httpx

    from pigeon.gmail.actions import GmailActions
    from pigeon.pipeline import resolve_approval

    service, _ = _service_and_settings(settings)
    try:
        with httpx.Client() as http:
            result = resolve_approval(store, GmailActions(service, store, http), args.id, args.yes)
    except (KeyError, ValueError) as e:
        sys.exit(str(e.args[0]) if e.args else str(e))
    print(f"approval {result.id}: {result.status}")


def _cmd_serve(args, settings: Settings) -> None:
    import uvicorn

    from pigeon.api import build_deps, create_app

    uvicorn.run(create_app(build_deps(settings)), host="127.0.0.1", port=args.port)


def main(argv: list[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    from pigeon.gmail.auth import AuthRequired

    try:
        _dispatch(args, settings, parser)
    except AuthRequired as e:
        sys.exit(str(e))


def _dispatch(args, settings: Settings, parser: argparse.ArgumentParser) -> None:
    match args.command:
        case "auth":
            from pigeon.gmail.auth import get_service

            get_service(settings, interactive=True)
            print(f"Authorized; token saved to {settings.token_path}")
        case "provision":
            import anthropic

            from pigeon.agents.provision import provision

            ids = provision(anthropic.Anthropic(), settings, SKILLS_DIR)
            print(
                f"Provisioned; ids saved to {settings.ids_path} (coordinator {ids.coordinator_id})"
            )
        case "run":
            _cmd_run(args, settings)
        case "approve":
            _cmd_approve(args, settings, parser)
        case "serve":
            _cmd_serve(args, settings)


if __name__ == "__main__":
    main()
