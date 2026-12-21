"""The `pigeon` command line."""

from __future__ import annotations

import argparse
import getpass
import imaplib
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from pigeon.accounts.errors import AuthRequired
from pigeon.accounts.model import Account, ImapSettings
from pigeon.accounts.registry import AccountRegistry, AccountRegistryError
from pigeon.accounts.secrets import delete_imap_password, set_imap_password
from pigeon.config import Settings
from pigeon.gmail.auth import fetch_profile_address, get_service
from pigeon.pipeline import FetchResult, RunSummary
from pigeon.providers.base import MailProvider, ProviderSet
from pigeon.providers.factory import (
    build_provider,
    build_providers,
    close_providers,
    gmail_token_path,
)
from pigeon.providers.imap import open_imap
from pigeon.store import Approval, Store
from pigeon.swarm.schema import ACCOUNT_ID_PATTERN, MailItem

if TYPE_CHECKING:
    from pigeon.agents.provision import PigeonIds
    from pigeon.swarm.run import SwarmRunner

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"

NO_ACCOUNTS_MESSAGE = "No accounts: run `pigeon accounts add` first."


def _add_accounts_parser(subparsers: Any) -> None:
    """Add the `accounts` command and its subcommands to the parser.

    Args:
        subparsers: The subparser collection of the main parser.

    Returns:
        None.
    """
    accounts_parser: argparse.ArgumentParser = subparsers.add_parser(
        "accounts", help="manage the mail accounts"
    )
    accounts_commands: Any = accounts_parser.add_subparsers(dest="accounts_command", required=True)
    accounts_commands.add_parser("list", help="list the registered accounts")
    add_parser: argparse.ArgumentParser = accounts_commands.add_parser(
        "add", help="register and authorize an account"
    )
    provider_commands: Any = add_parser.add_subparsers(dest="provider", required=True)
    gmail_parser: argparse.ArgumentParser = provider_commands.add_parser(
        "gmail", help="add a Gmail account through the browser sign-in"
    )
    gmail_parser.add_argument("id")
    gmail_parser.add_argument("--name", default="")
    imap_parser: argparse.ArgumentParser = provider_commands.add_parser(
        "imap", help="add an IMAP/SMTP account with a password"
    )
    imap_parser.add_argument("id")
    imap_parser.add_argument("--address", required=True)
    imap_parser.add_argument("--imap-host", required=True)
    imap_parser.add_argument("--imap-port", type=int, default=993)
    imap_parser.add_argument("--smtp-host", required=True)
    imap_parser.add_argument("--smtp-port", type=int, default=587)
    imap_parser.add_argument("--username")
    imap_parser.add_argument("--name", default="")
    auth_parser: argparse.ArgumentParser = accounts_commands.add_parser(
        "auth", help="authorize an account again"
    )
    auth_parser.add_argument("id")
    remove_parser: argparse.ArgumentParser = accounts_commands.add_parser(
        "remove", help="unregister an account and delete its credentials"
    )
    remove_parser.add_argument("id")


def _parser() -> argparse.ArgumentParser:
    """Build the command line parser with every subcommand.

    Returns:
        The configured argument parser.
    """
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog="pigeon", description="Gmail triage with a Claude swarm"
    )
    subparsers: Any = parser.add_subparsers(dest="command", required=True)
    _add_accounts_parser(subparsers)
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
    retry_parser: argparse.ArgumentParser = subparsers.add_parser(
        "retry", help="put parked mails back in the triage queue"
    )
    retry_parser.add_argument("mail_ids", nargs="*", metavar="mail_id")
    retry_parser.add_argument("--parked", action="store_true", help="retry every parked mail")
    retry_parser.add_argument("--list", action="store_true", dest="list_", help="list parked mails")
    serve_parser: argparse.ArgumentParser = subparsers.add_parser(
        "serve", help="start the API server"
    )
    serve_parser.add_argument("--port", type=int, default=8000)
    return parser


def _check_account_id(account_id: str) -> None:
    """Exit with a message when an account id is malformed.

    Args:
        account_id: Identifier typed by the user.

    Returns:
        None.

    Raises:
        SystemExit: With a message when the id does not match the allowed pattern.
    """
    if not re.fullmatch(ACCOUNT_ID_PATTERN, account_id):
        sys.exit(f"invalid account id {account_id!r}: use lowercase letters, digits and dashes")


def _require_account(registry: AccountRegistry, account_id: str) -> Account:
    """Find a registered account or exit.

    Args:
        registry: The account registry.
        account_id: Identifier typed by the user.

    Returns:
        The account.

    Raises:
        SystemExit: With a message when the account is unknown.
    """
    account: Account | None = registry.get(account_id)
    if account is None:
        sys.exit(f"unknown account {account_id}")
    return account


def _authorize_gmail(settings: Settings, account_id: str) -> str:
    """Run the interactive Gmail sign-in of an account and read its address.

    Args:
        settings: Runtime settings.
        account_id: Account identifier, which names the token file.

    Returns:
        The mailbox address of the signed-in profile.
    """
    service: Any = get_service(
        settings.credentials_path,
        gmail_token_path(settings, account_id),
        account_id,
        interactive=True,
    )
    return fetch_profile_address(service)


def _reauthorize_gmail(settings: Settings, account: Account) -> None:
    """Sign in again and replace the token only when the profile is the registered address.

    The sign-in writes to `<token>.pending` next to the token. A matching address moves
    it over the token atomically; any other outcome deletes it and keeps the old token.

    Args:
        settings: Runtime settings.
        account: Registered Gmail account to authorize again.

    Returns:
        None.

    Raises:
        SystemExit: With a message naming both addresses when the signed-in address differs.
    """
    token_path: Path = gmail_token_path(settings, account.id)
    pending_path: Path = token_path.with_name(f"{token_path.name}.pending")
    pending_path.unlink(missing_ok=True)
    try:
        service: Any = get_service(
            settings.credentials_path, pending_path, account.id, interactive=True
        )
        signed_in_address: str = fetch_profile_address(service)
        if signed_in_address.lower() != account.address.lower():
            sys.exit(
                f"signed in as {signed_in_address} but account {account.id} is "
                f"{account.address}; the token was not changed"
            )
        os.replace(pending_path, token_path)
    finally:
        pending_path.unlink(missing_ok=True)


def _check_imap_password(account: Account) -> str:
    """Ask for the IMAP password of an account and check that the login works.

    Args:
        account: Account with IMAP settings.

    Returns:
        The password.

    Raises:
        SystemExit: With a message when the login is rejected.
    """
    password: str = getpass.getpass(f"IMAP password for {account.address}: ")
    try:
        open_imap(account, password).logout()
    except (imaplib.IMAP4.error, OSError) as error:
        sys.exit(f"IMAP login failed: {error}")
    return password


def _accounts_list(registry: AccountRegistry) -> None:
    """Print one line per registered account.

    Args:
        registry: The account registry.

    Returns:
        None.
    """
    accounts: list[Account] = registry.load()
    if not accounts:
        print(NO_ACCOUNTS_MESSAGE)
    for account in accounts:
        print(f"{account.id}  {account.provider}  {account.address}  {account.display_name}")


def _accounts_add_gmail(arguments: argparse.Namespace, settings: Settings) -> None:
    """Sign in a Gmail account and register it under the address of its profile.

    On a registry error the new token file is deleted.

    Args:
        arguments: Parsed arguments (`id`, `name`).
        settings: Runtime settings.

    Returns:
        None.

    Raises:
        SystemExit: With a message when the id is invalid or taken, or the registry
            refuses the account.
    """
    registry: AccountRegistry = AccountRegistry(settings.accounts_path)
    _check_account_id(arguments.id)
    if registry.get(arguments.id) is not None:
        sys.exit(f"duplicate account id: {arguments.id}")
    address: str = _authorize_gmail(settings, arguments.id)
    account: Account = Account(
        id=arguments.id, provider="gmail", address=address, display_name=arguments.name
    )
    try:
        registry.add(account)
    except AccountRegistryError as error:
        gmail_token_path(settings, arguments.id).unlink(missing_ok=True)
        sys.exit(str(error))
    print(f"Added gmail account {account.id} ({account.address})")


def _accounts_add_imap(arguments: argparse.Namespace, settings: Settings) -> None:
    """Check the login of an IMAP account, store its password and register it.

    Args:
        arguments: Parsed arguments (`id`, `address`, hosts, ports, `username`, `name`).
        settings: Runtime settings.

    Returns:
        None.

    Raises:
        SystemExit: With a message when the id is invalid or taken, the login fails, or the
            registry refuses the account.
    """
    registry: AccountRegistry = AccountRegistry(settings.accounts_path)
    _check_account_id(arguments.id)
    if registry.get(arguments.id) is not None:
        sys.exit(f"duplicate account id: {arguments.id}")
    account: Account = Account(
        id=arguments.id,
        provider="imap",
        address=arguments.address,
        display_name=arguments.name,
        imap=ImapSettings(
            imap_host=arguments.imap_host,
            imap_port=arguments.imap_port,
            smtp_host=arguments.smtp_host,
            smtp_port=arguments.smtp_port,
            username=arguments.username or arguments.address,
        ),
    )
    password: str = _check_imap_password(account)
    try:
        registry.add(account)
    except AccountRegistryError as error:
        sys.exit(str(error))
    set_imap_password(account.id, password)
    print(f"Added imap account {account.id} ({account.address})")


def _accounts_auth(arguments: argparse.Namespace, settings: Settings) -> None:
    """Authorize a registered account again.

    Args:
        arguments: Parsed arguments (`id`).
        settings: Runtime settings.

    Returns:
        None.

    Raises:
        SystemExit: With a message when the account is unknown, the IMAP login fails or
            the Gmail sign-in is another address than the registered one.
    """
    registry: AccountRegistry = AccountRegistry(settings.accounts_path)
    account: Account = _require_account(registry, arguments.id)
    if account.provider == "gmail":
        _reauthorize_gmail(settings, account)
    else:
        set_imap_password(account.id, _check_imap_password(account))
    print(f"Authorized account {account.id}")


def _accounts_remove(arguments: argparse.Namespace, settings: Settings) -> None:
    """Unregister an account and delete its credentials. Stored mails stay.

    Args:
        arguments: Parsed arguments (`id`).
        settings: Runtime settings.

    Returns:
        None.

    Raises:
        SystemExit: With a message when the account is unknown.
    """
    registry: AccountRegistry = AccountRegistry(settings.accounts_path)
    _require_account(registry, arguments.id)
    account: Account = registry.remove(arguments.id)
    if account.provider == "gmail":
        gmail_token_path(settings, account.id).unlink(missing_ok=True)
    else:
        delete_imap_password(account.id)
    print(f"Removed account {account.id}; its stored mails are kept")


def _command_accounts(arguments: argparse.Namespace, settings: Settings) -> None:
    """Run one of the `accounts` subcommands.

    Args:
        arguments: Parsed arguments (`accounts_command`, and `provider` for `add`).
        settings: Runtime settings.

    Returns:
        None.
    """
    match arguments.accounts_command:
        case "list":
            _accounts_list(AccountRegistry(settings.accounts_path))
        case "add" if arguments.provider == "gmail":
            _accounts_add_gmail(arguments, settings)
        case "add":
            _accounts_add_imap(arguments, settings)
        case "auth":
            _accounts_auth(arguments, settings)
        case "remove":
            _accounts_remove(arguments, settings)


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
    print(f"list cost ${summary.list_cost_cents / 100:.2f}")
    if summary.parked > 0:
        print(f"parked {summary.parked}")
    if summary.spend_cap_reached:
        print("daily spend cap reached")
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


def _command_run(arguments: argparse.Namespace, settings: Settings) -> None:
    """Run the pipeline once, then print the summary and exit with `run_exit_code`.

    With `--fixture` the mails come from a JSON file, nothing touches a mailbox and the run
    is a dry run on an in-memory store.

    Args:
        arguments: Parsed arguments (`fixture`, `dry_run`).
        settings: Runtime settings.

    Returns:
        None.

    Raises:
        SystemExit: Always, with the exit code of the run, or a message when a run is
            already in progress.
    """
    from pigeon.pipeline import RunInProgress, fetch_for_run, run_pipeline

    _configure_progress_logging()

    if arguments.fixture:
        fixture_mails: list[MailItem] = [
            MailItem.model_validate(entry) for entry in json.loads(arguments.fixture.read_text())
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
    accounts: list[Account] = AccountRegistry(settings.accounts_path).load()
    if not accounts:
        sys.exit(NO_ACCOUNTS_MESSAGE)
    providers: ProviderSet
    errors: dict[str, str]
    providers, errors = build_providers(accounts, settings, store, httpx.Client())
    try:
        fetch: FetchResult = fetch_for_run(providers, store, settings, unavailable=errors)
        summary: RunSummary = run_pipeline(
            settings=settings,
            fetch=fetch,
            swarm=_swarm(settings),
            store=store,
            providers=providers,
            dry_run=arguments.dry_run,
        )
    except RunInProgress as error:
        sys.exit(str(error))
    finally:
        close_providers(list(providers.values()))
    _print_summary(summary)
    sys.exit(run_exit_code(summary))


def _command_approve(
    arguments: argparse.Namespace, settings: Settings, parser: argparse.ArgumentParser
) -> None:
    """List the pending approvals, or approve or reject one.

    Args:
        arguments: Parsed arguments (`list_`, `id`, `yes`, `no`).
        settings: Runtime settings.
        parser: The argument parser, used to report a usage error.

    Returns:
        None.

    Raises:
        SystemExit: With a message when the approval is unknown or not pending.
    """
    store: Store = Store(settings.db_path)
    if arguments.list_:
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
    if arguments.id is None or not (arguments.yes or arguments.no):
        parser.error("approve needs --list, or an ID with --yes or --no")

    from pigeon.pipeline import resolve_approval

    registry: AccountRegistry = AccountRegistry(settings.accounts_path)
    http: httpx.Client = httpx.Client()
    built: list[MailProvider] = []

    def provider_for(account_id: str) -> MailProvider:
        """Build the provider of an account and remember it so it is closed afterwards.

        Args:
            account_id: Account identifier.

        Returns:
            The provider.

        Raises:
            KeyError: When the account is not registered.
            AuthRequired: When the account has no authorization.
        """
        account: Account | None = registry.get(account_id)
        if account is None:
            raise KeyError(f"unknown account {account_id}")
        provider: MailProvider = build_provider(account, settings, store, http)
        built.append(provider)
        return provider

    try:
        result: Approval = resolve_approval(store, provider_for, arguments.id, arguments.yes)
    except (KeyError, ValueError) as error:
        sys.exit(str(error.args[0]) if error.args else str(error))
    finally:
        close_providers(built)
    print(f"approval {result.id}: {result.status}")


def _command_retry(arguments: argparse.Namespace, settings: Settings) -> None:
    """List the parked mails, or unpark some so the next run triages them again.

    Args:
        arguments: Parsed arguments (`list_`, `parked`, `mail_ids`).
        settings: Runtime settings.

    Returns:
        None.

    Raises:
        SystemExit: With code 1 when a given id is not parked.
    """
    store: Store = Store(settings.db_path)
    try:
        parked_ids: set[str] = store.list_parked_mail_ids()
        if arguments.list_:
            for parked_id in sorted(parked_ids):
                print(parked_id)
            return
        if arguments.parked and not parked_ids:
            print("no parked mail")
            return
        requested_ids: list[str] | None = None if arguments.parked else list(arguments.mail_ids)
        unknown_ids: list[str] = [
            mail_id for mail_id in (requested_ids or []) if mail_id not in parked_ids
        ]
        for mail_id in unknown_ids:
            print(f"not parked: {mail_id}")
        unparked_count: int = store.unpark(requested_ids)
        if unparked_count:
            print(f"unparked {unparked_count} mail(s); they will be retried on the next run")
        if unknown_ids:
            sys.exit(1)
    finally:
        store.close()


def _command_serve(arguments: argparse.Namespace, settings: Settings) -> None:
    """Start the API server on localhost.

    Args:
        arguments: Parsed arguments (`port`).
        settings: Runtime settings.

    Returns:
        None.
    """
    import uvicorn

    from pigeon.api import build_deps, create_app

    uvicorn.run(create_app(build_deps(settings)), host="127.0.0.1", port=arguments.port)


def main(argv: list[str] | None = None) -> None:
    """Parse the command line and run the chosen command.

    Args:
        argv: Arguments without the program name; `sys.argv` when None.

    Returns:
        None.

    Raises:
        SystemExit: With the message of an `AuthRequired` or registry error, or the exit code of the
            command.
    """
    parser: argparse.ArgumentParser = _parser()
    arguments: argparse.Namespace = parser.parse_args(argv)
    settings: Settings = Settings.from_env()

    try:
        _dispatch(arguments, settings, parser)
    except (AuthRequired, AccountRegistryError) as error:
        sys.exit(str(error))


def _dispatch(
    arguments: argparse.Namespace, settings: Settings, parser: argparse.ArgumentParser
) -> None:
    """Run the subcommand named in the parsed arguments.

    Args:
        arguments: Parsed arguments.
        settings: Runtime settings.
        parser: The argument parser, used to report a usage error.

    Returns:
        None.
    """
    match arguments.command:
        case "accounts":
            _command_accounts(arguments, settings)
        case "provision":
            import anthropic

            from pigeon.agents.provision import provision

            agent_ids: PigeonIds = provision(anthropic.Anthropic(), settings, SKILLS_DIR)
            print(
                f"Provisioned; ids saved to {settings.ids_path} "
                f"(coordinator {agent_ids.coordinator_id})"
            )
        case "run":
            _command_run(arguments, settings)
        case "approve":
            _command_approve(arguments, settings, parser)
        case "retry":
            selected_modes: int = sum([bool(arguments.mail_ids), arguments.parked, arguments.list_])
            if selected_modes != 1:
                parser.error("retry needs exactly one of: mail ids, --parked, --list")
            _command_retry(arguments, settings)
        case "serve":
            _command_serve(arguments, settings)


if __name__ == "__main__":
    main()
