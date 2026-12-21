"""Tests for the command line: account management and helpers, with no mailbox access."""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from pigeon import cli
from pigeon.accounts import secrets
from pigeon.accounts.model import Account, ImapSettings
from pigeon.accounts.registry import AccountRegistry
from pigeon.cli import run_exit_code
from pigeon.config import Settings
from pigeon.gmail.auth import write_token
from pigeon.pipeline import FetchResult, RunSummary
from pigeon.providers.base import ProviderSet
from pigeon.store import Store
from tests.test_store import make_mail


@pytest.mark.parametrize(("status", "expected"), [("ok", 0), ("partial", 0), ("failed", 1)])
def test_run_exit_code_is_nonzero_only_for_failed_runs(status: str, expected: int) -> None:
    """A failed run exits 1 so cron sees it; ok and partial runs exit 0.

    Args:
        status: Final run status put on the summary.
        expected: Exit code the command must return.
    """
    assert run_exit_code(RunSummary(run_id="run_1", status=status)) == expected


class FakeImapConnection:
    """Stand-in for a logged-in IMAP connection."""

    def __init__(self) -> None:
        """Create the connection."""
        self.logged_out: bool = False

    def logout(self) -> None:
        """Record the logout."""
        self.logged_out = True


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Point every path setting at the temporary directory.

    Args:
        tmp_path: Pytest temporary directory.
        monkeypatch: Pytest fixture used to set the environment.

    Returns:
        The settings the commands will read.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PIGEON_DB_PATH", str(tmp_path / "pigeon.db"))
    monkeypatch.setenv("PIGEON_ACCOUNTS_PATH", str(tmp_path / "accounts.json"))
    monkeypatch.setenv("PIGEON_TOKENS_DIR", str(tmp_path / "tokens"))
    monkeypatch.setenv("PIGEON_CREDENTIALS_PATH", str(tmp_path / "credentials.json"))
    return Settings.from_env()


@pytest.fixture
def keyring_entries(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Replace the keyring with a dictionary keyed by username.

    Args:
        monkeypatch: Pytest fixture used to replace the keyring functions.

    Returns:
        The dictionary that holds the stored passwords.
    """
    entries: dict[str, str] = {}

    def fake_set(service: str, username: str, password: str) -> None:
        """Store a password.

        Args:
            service: Keyring service name.
            username: Keyring username.
            password: Password to store.
        """
        entries[username] = password

    def fake_delete(service: str, username: str) -> None:
        """Delete a password.

        Args:
            service: Keyring service name.
            username: Keyring username.
        """
        entries.pop(username, None)

    monkeypatch.setattr(secrets.keyring, "set_password", fake_set)
    monkeypatch.setattr(secrets.keyring, "delete_password", fake_delete)
    return entries


@pytest.fixture
def fake_gmail_signin(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Replace the Gmail sign-in with a fake that writes a token and returns an address.

    Args:
        monkeypatch: Pytest fixture used to replace the sign-in functions.

    Returns:
        A dictionary whose `address` entry is the address the fake profile reports.
    """
    profile: dict[str, str] = {"address": "me@example.com"}

    def fake_get_service(
        credentials_path: Path, token_path: Path, account_id: str, interactive: bool = False
    ) -> object:
        """Write a token file like the real sign-in and return a placeholder service.

        Args:
            credentials_path: Google OAuth client secrets file.
            token_path: Token file of the account.
            account_id: Account identifier.
            interactive: Whether the sign-in may open the browser.

        Returns:
            A placeholder service object.
        """
        assert interactive is True
        write_token(token_path, "{}")
        return object()

    monkeypatch.setattr(cli, "get_service", fake_get_service)
    monkeypatch.setattr(cli, "fetch_profile_address", lambda service: profile["address"])
    return profile


def test_cli_accounts_list_empty(capsys: pytest.CaptureFixture[str], environment: Settings) -> None:
    """Listing with no accounts tells the user to add one.

    Args:
        capsys: Pytest output capture.
        environment: Settings pointing at the temporary directory.
    """
    cli.main(["accounts", "list"])
    assert "No accounts: run `pigeon accounts add` first." in capsys.readouterr().out


def test_cli_add_gmail_registers_profile_address(
    capsys: pytest.CaptureFixture[str],
    environment: Settings,
    fake_gmail_signin: dict[str, str],
) -> None:
    """Adding Gmail registers the address of the signed-in profile and lists it.

    Args:
        capsys: Pytest output capture.
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in that reports `me@example.com`.
    """
    cli.main(["accounts", "add", "gmail", "work", "--name", "Work"])
    accounts: list[Account] = AccountRegistry(environment.accounts_path).load()
    assert [(account.id, account.address, account.display_name) for account in accounts] == [
        ("work", "me@example.com", "Work")
    ]
    assert (environment.tokens_dir / "work.json").exists()
    capsys.readouterr()
    cli.main(["accounts", "list"])
    assert "work  gmail  me@example.com  Work" in capsys.readouterr().out


def test_cli_add_gmail_duplicate_removes_new_token(
    environment: Settings, fake_gmail_signin: dict[str, str]
) -> None:
    """A duplicate address deletes the token written for the rejected account.

    Args:
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in that reports `me@example.com`.
    """
    cli.main(["accounts", "add", "gmail", "work"])
    with pytest.raises(SystemExit) as raised:
        cli.main(["accounts", "add", "gmail", "other"])
    assert "duplicate account" in str(raised.value.code)
    assert not (environment.tokens_dir / "other.json").exists()
    assert (environment.tokens_dir / "work.json").exists()


def list_file_names(directory: Path) -> list[str]:
    """List the names of the files in a directory.

    Args:
        directory: Directory to list.

    Returns:
        The sorted file names, empty when the directory does not exist.
    """
    if not directory.exists():
        return []
    return sorted(path.name for path in directory.iterdir())


def test_cli_auth_gmail_matching_address_replaces_token(
    environment: Settings, fake_gmail_signin: dict[str, str]
) -> None:
    """A sign-in as the registered address replaces the token and leaves no pending file.

    Args:
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in that reports `me@example.com`.

    Returns:
        None.
    """
    cli.main(["accounts", "add", "gmail", "work"])
    token_path: Path = environment.tokens_dir / "work.json"
    token_path.write_text("old")
    fake_gmail_signin["address"] = "ME@Example.com"
    cli.main(["accounts", "auth", "work"])
    assert token_path.read_text() == "{}"
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert list_file_names(environment.tokens_dir) == ["work.json"]


def test_cli_auth_gmail_mismatch_keeps_old_token(
    capsys: pytest.CaptureFixture[str],
    environment: Settings,
    fake_gmail_signin: dict[str, str],
) -> None:
    """Another signed-in address exits non-zero, names both addresses and keeps the token.

    Args:
        capsys: Pytest output capture.
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in whose reported address is changed by the test.

    Returns:
        None.
    """
    cli.main(["accounts", "add", "gmail", "work"])
    token_path: Path = environment.tokens_dir / "work.json"
    token_path.write_text("old")
    registry_before: str = environment.accounts_path.read_text()
    fake_gmail_signin["address"] = "intruder@example.com"
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        cli.main(["accounts", "auth", "work"])
    assert raised.value.code not in (0, None)
    assert "me@example.com" in str(raised.value.code)
    assert "intruder@example.com" in str(raised.value.code)
    assert token_path.read_text() == "old"
    assert list_file_names(environment.tokens_dir) == ["work.json"]
    assert environment.accounts_path.read_text() == registry_before
    assert "Authorized" not in capsys.readouterr().out


def test_cli_auth_gmail_mismatch_without_previous_token_leaves_none(
    environment: Settings, fake_gmail_signin: dict[str, str]
) -> None:
    """A mismatch with no earlier token leaves no token and no pending file.

    Args:
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in whose reported address is changed by the test.

    Returns:
        None.
    """
    cli.main(["accounts", "add", "gmail", "work"])
    (environment.tokens_dir / "work.json").unlink()
    fake_gmail_signin["address"] = "intruder@example.com"
    with pytest.raises(SystemExit):
        cli.main(["accounts", "auth", "work"])
    assert list_file_names(environment.tokens_dir) == []


def test_cli_auth_gmail_removes_stale_pending_token_and_cleans_up_on_error(
    monkeypatch: pytest.MonkeyPatch,
    environment: Settings,
    fake_gmail_signin: dict[str, str],
) -> None:
    """A stale pending file is removed first, and a profile failure deletes the new one.

    Args:
        monkeypatch: Pytest fixture used to make the profile call fail.
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in that reports `me@example.com`.

    Returns:
        None.
    """
    cli.main(["accounts", "add", "gmail", "work"])
    token_path: Path = environment.tokens_dir / "work.json"
    token_path.write_text("old")
    (environment.tokens_dir / "work.json.pending").write_text("stale")

    def failing_profile(service: object) -> str:
        """Fail like a broken profile call.

        Args:
            service: Placeholder service object.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("profile failed")

    monkeypatch.setattr(cli, "fetch_profile_address", failing_profile)
    with pytest.raises(RuntimeError):
        cli.main(["accounts", "auth", "work"])
    assert token_path.read_text() == "old"
    assert list_file_names(environment.tokens_dir) == ["work.json"]


def test_cli_add_imap_checks_login_and_stores_password(
    monkeypatch: pytest.MonkeyPatch,
    environment: Settings,
    keyring_entries: dict[str, str],
) -> None:
    """Adding IMAP asks for the password, checks the login, stores it and registers.

    Args:
        monkeypatch: Pytest fixture used to replace the password prompt and the login.
        environment: Settings pointing at the temporary directory.
        keyring_entries: Fake keyring.
    """
    connection: FakeImapConnection = FakeImapConnection()
    logins: list[tuple[str, str]] = []

    def fake_open_imap(account: Account, password: str) -> FakeImapConnection:
        """Record the login attempt.

        Args:
            account: Account being checked.
            password: Password typed by the user.

        Returns:
            The fake connection.
        """
        logins.append((account.id, password))
        return connection

    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "app-password")
    monkeypatch.setattr(cli, "open_imap", fake_open_imap)
    cli.main(
        [
            "accounts",
            "add",
            "imap",
            "home",
            "--address",
            "Me@iCloud.com",
            "--imap-host",
            "imap.mail.me.com",
            "--smtp-host",
            "smtp.mail.me.com",
        ]
    )
    assert logins == [("home", "app-password")]
    assert connection.logged_out
    assert keyring_entries == {"home": "app-password"}
    account: Account | None = AccountRegistry(environment.accounts_path).get("home")
    assert account is not None
    assert account.imap is not None
    assert (account.address, account.imap.username, account.imap.smtp_port) == (
        "me@icloud.com",
        "Me@iCloud.com",
        587,
    )


def test_cli_remove_deletes_token_and_keeps_mails(
    environment: Settings, fake_gmail_signin: dict[str, str]
) -> None:
    """Removing an account deletes its token and keeps its stored mails.

    Args:
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in that reports `me@example.com`.
    """
    cli.main(["accounts", "add", "gmail", "work"])
    store: Store = Store(environment.db_path)
    store.upsert_mail(make_mail("work:m1"))
    cli.main(["accounts", "remove", "work"])
    assert AccountRegistry(environment.accounts_path).load() == []
    assert not (environment.tokens_dir / "work.json").exists()
    assert store.get_mail("work:m1") is not None


def test_cli_remove_imap_deletes_keyring_entry(
    environment: Settings, keyring_entries: dict[str, str]
) -> None:
    """Removing an IMAP account deletes its password.

    Args:
        environment: Settings pointing at the temporary directory.
        keyring_entries: Fake keyring.
    """
    AccountRegistry(environment.accounts_path).add(
        Account(
            id="home",
            provider="imap",
            address="me@icloud.com",
            imap=ImapSettings(imap_host="i", smtp_host="s", username="me"),
        )
    )
    keyring_entries["home"] = "secret"
    cli.main(["accounts", "remove", "home"])
    assert keyring_entries == {}


def test_cli_remove_unknown_account_exits(environment: Settings) -> None:
    """Removing an unknown account exits with a message.

    Args:
        environment: Settings pointing at the temporary directory.
    """
    with pytest.raises(SystemExit) as raised:
        cli.main(["accounts", "remove", "ghost"])
    assert raised.value.code == "unknown account ghost"


def test_cli_run_without_accounts_exits(environment: Settings) -> None:
    """A live run without accounts exits with the add-account message.

    Args:
        environment: Settings pointing at the temporary directory.
    """
    with pytest.raises(SystemExit) as raised:
        cli.main(["run", "--dry-run"])
    assert raised.value.code == "No accounts: run `pigeon accounts add` first."


def test_cli_approve_prints_auth_required(
    monkeypatch: pytest.MonkeyPatch,
    environment: Settings,
    fake_gmail_signin: dict[str, str],
) -> None:
    """Approving a mail of an account without authorization exits with the auth hint.

    Args:
        monkeypatch: Pytest fixture used to make the Gmail token unusable.
        environment: Settings pointing at the temporary directory.
        fake_gmail_signin: Fake sign-in used to register the account.
    """
    cli.main(["accounts", "add", "gmail", "work"])
    (environment.tokens_dir / "work.json").unlink()
    store: Store = Store(environment.db_path)
    store.upsert_mail(make_mail("work:m1"))
    approval_id: int = store.add_approval("work:m1", "delete", ["ad"])
    with pytest.raises(SystemExit) as raised:
        cli.main(["approve", str(approval_id), "--yes"])
    assert raised.value.code == "run `pigeon accounts auth work` first"


class ClosableProvider:
    """Provider fake that counts closes and accepts every trash.

    Attributes:
        closed: Number of close calls.
    """

    def __init__(self) -> None:
        """Start with no close calls."""
        self.closed: int = 0

    def close(self) -> None:
        """Count a close call.

        Returns:
            None.
        """
        self.closed += 1

    def trash(self, mail: Any) -> bool:
        """Accept the trash call.

        Args:
            mail: The mail to trash, ignored.

        Returns:
            Always True.
        """
        return True


@pytest.mark.parametrize("pipeline_fails", [False, True])
def test_cli_run_closes_providers(
    monkeypatch: pytest.MonkeyPatch, environment: Settings, pipeline_fails: bool
) -> None:
    """A live run builds the providers once and closes them, even when the pipeline fails.

    Args:
        monkeypatch: Pytest fixture used to stub the factory, swarm and pipeline.
        environment: Settings pointing at the temporary directory.
        pipeline_fails: Whether the pipeline raises.
    """
    AccountRegistry(environment.accounts_path).add(
        Account(id="work", provider="gmail", address="me@example.com")
    )
    provider: ClosableProvider = ClosableProvider()
    builds: list[int] = []

    def fake_build_providers(*unused_arguments: Any) -> tuple[ProviderSet, dict[str, str]]:
        """Count the build and return the fake provider.

        Args:
            *unused_arguments: Accounts, settings, store and HTTP client, ignored.

        Returns:
            The providers and no failures.
        """
        builds.append(1)
        return {"work": provider}, {}  # type: ignore[dict-item]

    def fake_run_pipeline(**keyword_arguments: Any) -> RunSummary:
        """Return a summary or fail.

        Args:
            **keyword_arguments: The pipeline arguments, ignored.

        Returns:
            A fixed summary.

        Raises:
            RuntimeError: When the test asks the pipeline to fail.
        """
        if pipeline_fails:
            raise RuntimeError("boom")
        return RunSummary(run_id="r1")

    monkeypatch.setattr(cli, "build_providers", fake_build_providers)
    monkeypatch.setattr(cli, "_swarm", lambda settings: object())
    monkeypatch.setattr(
        "pigeon.pipeline.fetch_for_run",
        lambda *arguments, **keyword_arguments: FetchResult(mails=[], synced={}, errors={}),
    )
    monkeypatch.setattr("pigeon.pipeline.run_pipeline", fake_run_pipeline)
    expected: type[BaseException] = RuntimeError if pipeline_fails else SystemExit
    with pytest.raises(expected):
        cli.main(["run"])
    assert builds == [1]
    assert provider.closed == 1


def test_cli_approve_closes_its_provider(
    monkeypatch: pytest.MonkeyPatch, environment: Settings
) -> None:
    """An approval closes the provider it built.

    Args:
        monkeypatch: Pytest fixture used to stub the provider factory.
        environment: Settings pointing at the temporary directory.
    """
    AccountRegistry(environment.accounts_path).add(
        Account(id="work", provider="gmail", address="me@example.com")
    )
    provider: ClosableProvider = ClosableProvider()
    monkeypatch.setattr(cli, "build_provider", lambda *arguments: provider)
    store: Store = Store(environment.db_path)
    store.upsert_mail(make_mail("work:m1"))
    approval_id: int = store.add_approval("work:m1", "delete", ["ad"])
    cli.main(["approve", str(approval_id), "--yes"])
    assert provider.closed == 1


def park_mail(store: Store, mail_id: str) -> None:
    """Store a mail and fail its triage three times so it gets parked.

    Args:
        store: The store to fill.
        mail_id: Id of the mail to park.

    Returns:
        None.
    """
    store.upsert_mail(make_mail(mail_id))
    for _ in range(3):
        store.record_failed_attempt(mail_id, 3, timedelta(days=7), "boom")


def test_retry_unparks_one_mail(capsys: pytest.CaptureFixture[str], environment: Settings) -> None:
    """`pigeon retry <id>` unparks that mail and says it will be retried.

    Args:
        capsys: Pytest fixture capturing the output.
        environment: Settings pointing at the temporary directory.

    Returns:
        None.
    """
    store: Store = Store(environment.db_path)
    park_mail(store, "work:m1")
    cli.main(["retry", "work:m1"])
    assert "unparked 1 mail(s); they will be retried on the next run" in capsys.readouterr().out
    assert store.is_parked("work:m1") is False


def test_retry_unknown_id_exits_1(
    capsys: pytest.CaptureFixture[str], environment: Settings
) -> None:
    """An id that is not parked is reported and the command exits 1.

    Args:
        capsys: Pytest fixture capturing the output.
        environment: Settings pointing at the temporary directory.

    Returns:
        None.
    """
    with pytest.raises(SystemExit) as raised:
        cli.main(["retry", "x"])
    assert raised.value.code == 1
    assert "not parked: x" in capsys.readouterr().out


def test_retry_parked_unparks_all(
    capsys: pytest.CaptureFixture[str], environment: Settings
) -> None:
    """`pigeon retry --parked` unparks every parked mail.

    Args:
        capsys: Pytest fixture capturing the output.
        environment: Settings pointing at the temporary directory.

    Returns:
        None.
    """
    store: Store = Store(environment.db_path)
    park_mail(store, "work:m1")
    park_mail(store, "work:m2")
    cli.main(["retry", "--parked"])
    assert "unparked 2 mail(s)" in capsys.readouterr().out
    assert store.list_parked_mail_ids() == set()


def test_retry_parked_with_nothing_parked(
    capsys: pytest.CaptureFixture[str], environment: Settings
) -> None:
    """`pigeon retry --parked` with no parked mail says so and exits 0.

    Args:
        capsys: Pytest fixture capturing the output.
        environment: Settings pointing at the temporary directory.

    Returns:
        None.
    """
    cli.main(["retry", "--parked"])
    assert "no parked mail" in capsys.readouterr().out


def test_retry_list_prints_parked_ids(
    capsys: pytest.CaptureFixture[str], environment: Settings
) -> None:
    """`pigeon retry --list` prints the parked ids, one per line, and unparks nothing.

    Args:
        capsys: Pytest fixture capturing the output.
        environment: Settings pointing at the temporary directory.

    Returns:
        None.
    """
    store: Store = Store(environment.db_path)
    park_mail(store, "work:m2")
    park_mail(store, "work:m1")
    cli.main(["retry", "--list"])
    assert capsys.readouterr().out.splitlines() == ["work:m1", "work:m2"]
    assert store.is_parked("work:m1") is True


def test_retry_requires_ids_or_parked(environment: Settings) -> None:
    """`pigeon retry` without ids and without `--parked` is a usage error.

    Args:
        environment: Settings pointing at the temporary directory.

    Returns:
        None.
    """
    with pytest.raises(SystemExit) as raised:
        cli.main(["retry"])
    assert raised.value.code == 2


@pytest.mark.parametrize(
    "extra_arguments",
    [["--list", "x"], ["--list", "--parked"], ["--parked", "x"]],
)
def test_retry_modes_are_mutually_exclusive(
    environment: Settings, extra_arguments: list[str]
) -> None:
    """Combining mail ids, `--parked` and `--list` is a usage error.

    Args:
        environment: Settings pointing at the temporary directory.
        extra_arguments: The conflicting arguments given to `retry`.

    Returns:
        None.
    """
    with pytest.raises(SystemExit) as raised:
        cli.main(["retry", *extra_arguments])
    assert raised.value.code == 2


def test_retry_closes_the_store(monkeypatch: pytest.MonkeyPatch, environment: Settings) -> None:
    """`pigeon retry` closes its store, also when it exits with code 1.

    Args:
        monkeypatch: Pytest fixture used to record the close calls.
        environment: Settings pointing at the temporary directory.

    Returns:
        None.
    """
    close_calls: list[bool] = []
    original_close: Callable[[Store], None] = Store.close

    def recording_close(self: Store) -> None:
        """Record the call, then close the store.

        Args:
            self: The store being closed.

        Returns:
            None.
        """
        close_calls.append(True)
        original_close(self)

    monkeypatch.setattr(Store, "close", recording_close)
    cli.main(["retry", "--list"])
    with pytest.raises(SystemExit):
        cli.main(["retry", "x"])
    assert len(close_calls) == 2


def test_print_summary_shows_cost(capsys: pytest.CaptureFixture[str]) -> None:
    """The run summary shows the list cost, the parked count and the reached cap.

    Args:
        capsys: Pytest fixture capturing the output.

    Returns:
        None.
    """
    cli._print_summary(
        RunSummary(run_id="r", list_cost_cents=151, parked=2, spend_cap_reached=True)
    )
    output: str = capsys.readouterr().out
    assert "list cost $1.51" in output
    assert "parked 2" in output
    assert "daily spend cap reached" in output
