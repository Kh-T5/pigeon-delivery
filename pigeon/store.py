"""SQLite persistence for mails, decisions, runs, approvals and caches."""

import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from pigeon.swarm.schema import Category, Decision, MailItem, split_mail_id

logger = logging.getLogger(__name__)

SCHEMA_VERSION: int = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS mails (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    date TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS mails_account_date ON mails (account_id, date);
CREATE TABLE IF NOT EXISTS decisions (
    mail_id TEXT PRIMARY KEY,
    run_id TEXT,
    category TEXT NOT NULL,
    priority INTEGER NOT NULL,
    flag_today INTEGER NOT NULL,
    data TEXT NOT NULL,
    applied INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS runs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    dry_run INTEGER NOT NULL,
    status TEXT NOT NULL,
    digest TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mail_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    reasons TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS action_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mail_id TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sent_cache (addr TEXT PRIMARY KEY, has_sent INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS unsubscribed_senders (
    account_id TEXT NOT NULL,
    addr TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (account_id, addr)
);
CREATE TABLE IF NOT EXISTS account_sync (
    account_id TEXT PRIMARY KEY,
    synced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_sessions (mail_id TEXT PRIMARY KEY, session_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mail_attempts (
    mail_id TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL,
    first_attempt_at TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    parked_at TEXT
);
CREATE TABLE IF NOT EXISTS spend (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    list_cost_cents INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS spend_at ON spend (at);
"""


def _now() -> datetime:
    """Return the current time in UTC.

    Returns:
        The current timezone-aware UTC datetime.
    """
    return datetime.now(UTC)


def _timestamp(moment: datetime) -> str:
    """Serialize a datetime as a UTC ISO string, treating naive values as UTC.

    Args:
        moment: The datetime to serialize.

    Returns:
        The ISO 8601 string in UTC.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _parse_timestamp(text: str | None) -> datetime | None:
    """Parse an ISO string back into a datetime.

    Args:
        text: The ISO string, or None or empty for no value.

    Returns:
        The parsed datetime, or None when `text` is empty.
    """
    return datetime.fromisoformat(text) if text else None


class RunRecord(BaseModel):
    """A stored pipeline run."""

    id: str
    started_at: datetime
    finished_at: datetime | None
    dry_run: bool
    status: str
    digest: str


class Approval(BaseModel):
    """A stored approval request for a destructive action."""

    id: int
    account_id: str
    mail_id: str
    kind: Literal["delete", "unsubscribe"]
    reasons: list[str]
    status: str
    created_at: datetime
    resolved_at: datetime | None


class ActionRecord(BaseModel):
    """A stored entry of the action log."""

    id: int
    account_id: str
    mail_id: str
    action: str
    status: Literal["ok", "failed", "skipped"]
    detail: str
    at: datetime


def _placeholders(values: list[str]) -> str:
    """Build a comma-separated list of SQL placeholders.

    Args:
        values: The values the placeholders stand for.

    Returns:
        One `?` per value, joined by commas.
    """
    return ", ".join("?" for _ in values)


ACCOUNT_OF_MAIL_ID_SQL = "substr(mail_id, 1, instr(mail_id, ':') - 1)"


def _locked(method: Callable[..., Any]) -> Callable[..., Any]:
    """Serialize DB access: one sqlite connection is shared across threads.

    Args:
        method: The `Store` method to wrap.

    Returns:
        The wrapped method that holds the store lock while it runs.
    """

    @wraps(method)
    def wrapper(self: "Store", *arguments: Any, **keyword_arguments: Any) -> Any:
        """Run the wrapped method under the store lock.

        Args:
            self: The store instance.
            *arguments: Positional arguments of the wrapped method.
            **keyword_arguments: Keyword arguments of the wrapped method.

        Returns:
            Whatever the wrapped method returns.
        """
        with self._lock:
            return method(self, *arguments, **keyword_arguments)

    return wrapper


class Store:
    """SQLite-backed state shared by the pipeline, the API and the CLI."""

    def __init__(self, path: Path) -> None:
        """Open the database at `path` and create or migrate its tables.

        Args:
            path: Location of the SQLite file.
        """
        self._lock = threading.RLock()
        self._move_legacy_database_aside(path)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.db.commit()

    @staticmethod
    def _move_legacy_database_aside(path: Path) -> None:
        """Rename a pre-multi-account database so a fresh one is created.

        A file is legacy when it has a `mails` table and a `user_version` below
        `SCHEMA_VERSION`. It is renamed to `<name>.v1-<UTC stamp>.bak` in the same
        directory and a warning is logged. In-memory databases are never touched.

        Args:
            path: Location of the SQLite file the store is about to open.

        Returns:
            None.
        """
        if str(path) == ":memory:" or not path.is_file():
            return
        connection: sqlite3.Connection = sqlite3.connect(str(path))
        try:
            has_mails: bool = (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mails'"
                ).fetchone()
                is not None
            )
            version: int = connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()
        if not has_mails or version >= SCHEMA_VERSION:
            return
        stamp: str = _now().strftime("%Y%m%dT%H%M%SZ")
        backup_path: Path = path.with_name(f"{path.name}.v1-{stamp}.bak")
        path.rename(backup_path)
        logger.warning("moved pre-multi-account database to %s and created a new one", backup_path)

    def snapshot_to(self, path: Path) -> "Store":
        """Copy the whole database into a new SQLite file and open it.

        The copy is made with `sqlite3.Connection.backup` while holding the lock, so it is
        consistent even when other threads write. Writes to the returned store never reach
        this one, and the file at `path` is created by the copy.

        Args:
            path: Location of the new database file. Its parent directory is created.

        Returns:
            A new `Store` opened on the copy at `path`.

        Raises:
            FileExistsError: If `path` already exists.
        """
        if path.exists():
            raise FileExistsError(f"snapshot path already exists: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(path))
            try:
                self.db.backup(target)
            finally:
                target.close()
        return Store(path)

    def close(self) -> None:
        """Close the database connection. The store must not be used afterwards.

        Returns:
            None.
        """
        with self._lock:
            self.db.close()

    @_locked
    def upsert_mail(self, mail: MailItem) -> None:
        """Insert a mail or update it when its id already exists.

        Args:
            mail: The mail to store.

        Returns:
            None.
        """
        self.db.execute(
            "INSERT INTO mails (id, account_id, date, data) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET account_id=excluded.account_id, "
            "date=excluded.date, data=excluded.data",
            (mail.id, mail.account_id, _timestamp(mail.date), mail.model_dump_json()),
        )
        self.db.commit()

    @_locked
    def get_mail(self, mail_id: str) -> MailItem | None:
        """Fetch one stored mail.

        Args:
            mail_id: The mail id.

        Returns:
            The mail, or None when it is unknown.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT data FROM mails WHERE id=?", (mail_id,)
        ).fetchone()
        return MailItem.model_validate_json(row["data"]) if row else None

    @_locked
    def has_any_mail(self) -> bool:
        """Tell whether at least one mail is stored.

        Returns:
            True when the mails table is not empty.
        """
        return self.db.execute("SELECT 1 FROM mails LIMIT 1").fetchone() is not None

    @_locked
    def list_undecided_mails(self, limit: int) -> list[MailItem]:
        """Stored mails without a decision, newest first (oldest last).

        Args:
            limit: Maximum number of mails to return.

        Returns:
            The undecided mails, newest first.
        """
        rows: sqlite3.Cursor = self.db.execute(
            "SELECT m.data FROM mails m LEFT JOIN decisions d ON d.mail_id = m.id "
            "LEFT JOIN mail_attempts a ON a.mail_id = m.id "
            "WHERE d.mail_id IS NULL AND a.parked_at IS NULL ORDER BY m.date DESC LIMIT ?",
            (limit,),
        )
        return [MailItem.model_validate_json(row["data"]) for row in rows]

    @_locked
    def is_decided(self, mail_id: str) -> bool:
        """Tell whether a mail already has a decision.

        Args:
            mail_id: The mail id.

        Returns:
            True when a decision is stored for the mail.
        """
        return (
            self.db.execute("SELECT 1 FROM decisions WHERE mail_id=?", (mail_id,)).fetchone()
            is not None
        )

    @_locked
    def start_run(self, dry_run: bool) -> str:
        """Record the start of a run.

        Args:
            dry_run: Whether the run applies no side effects.

        Returns:
            The new run id.
        """
        run_id: str = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO runs (id, started_at, dry_run, status) VALUES (?, ?, ?, 'running')",
            (run_id, _timestamp(_now()), int(dry_run)),
        )
        self.db.commit()
        return run_id

    @_locked
    def finish_run(self, run_id: str, status: str, digest: str) -> None:
        """Record the end of a run.

        Args:
            run_id: The run id.
            status: The final status.
            digest: The digest text of the run.

        Returns:
            None.
        """
        self.db.execute(
            "UPDATE runs SET finished_at=?, status=?, digest=? WHERE id=?",
            (_timestamp(_now()), status, digest, run_id),
        )
        self.db.commit()

    @_locked
    def has_running_run(self, max_age_hours: int = 2) -> bool:
        """Tell whether a run is still 'running' and recent (older ones are stale).

        Args:
            max_age_hours: Age in hours after which a running run counts as stale.

        Returns:
            True when a running run started within `max_age_hours`.
        """
        cutoff: str = _timestamp(_now() - timedelta(hours=max_age_hours))
        return (
            self.db.execute(
                "SELECT 1 FROM runs WHERE status='running' AND started_at >= ? LIMIT 1", (cutoff,)
            ).fetchone()
            is not None
        )

    @_locked
    def last_ok_live_run_started_at(self) -> datetime | None:
        """Return when the last successful live run started.

        Returns:
            The start time, or None when there is no such run.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT started_at FROM runs WHERE dry_run=0 AND status='ok' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return _parse_timestamp(row["started_at"]) if row else None

    @_locked
    def has_live_run(self) -> bool:
        """Tell whether a successful live run exists.

        Returns:
            True when at least one live run finished with status 'ok'.
        """
        return (
            self.db.execute("SELECT 1 FROM runs WHERE dry_run=0 AND status='ok' LIMIT 1").fetchone()
            is not None
        )

    @_locked
    def latest_run(self) -> RunRecord | None:
        """Return the newest run, whatever its status.

        Returns:
            The newest run, or None when there is none.
        """
        return self._run(self.db.execute("SELECT * FROM runs ORDER BY seq DESC LIMIT 1").fetchone())

    @_locked
    def latest_finished_run(self) -> RunRecord | None:
        """The newest run that is no longer running.

        Returns:
            The newest finished run, or None when there is none.
        """
        return self._run(
            self.db.execute(
                "SELECT * FROM runs WHERE status != 'running' ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        )

    @staticmethod
    def _run(row: sqlite3.Row | None) -> RunRecord | None:
        """Convert a runs row into a record.

        Args:
            row: The database row, or None.

        Returns:
            The record, or None when `row` is None.
        """
        if not row:
            return None
        return RunRecord(
            id=row["id"],
            started_at=_parse_timestamp(row["started_at"]),
            finished_at=_parse_timestamp(row["finished_at"]),
            dry_run=bool(row["dry_run"]),
            status=row["status"],
            digest=row["digest"],
        )

    @_locked
    def save_decision(self, run_id: str, decision: Decision) -> None:
        """Insert or update the decision of a mail.

        Args:
            run_id: The run that produced the decision.
            decision: The decision to store.

        Returns:
            None.
        """
        self.db.execute(
            "INSERT INTO decisions (mail_id, run_id, category, priority, flag_today, data) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(mail_id) DO UPDATE SET "
            "run_id=excluded.run_id, category=excluded.category, priority=excluded.priority, "
            "flag_today=excluded.flag_today, data=excluded.data",
            (
                decision.mail_id,
                run_id,
                str(decision.category),
                decision.priority,
                int(decision.flag_today),
                decision.model_dump_json(),
            ),
        )
        self.db.commit()

    @_locked
    def mark_undecided(self, run_id: str, mail_id: str) -> None:
        """Drop the decision of a mail so it is decided again.

        Args:
            run_id: The current run id (unused, kept for the call signature).
            mail_id: The mail id.

        Returns:
            None.
        """
        self.db.execute("DELETE FROM decisions WHERE mail_id=?", (mail_id,))
        self.db.commit()

    @_locked
    def mark_applied(self, mail_id: str) -> None:
        """Mark the decision of a mail as applied to Gmail.

        Args:
            mail_id: The mail id.

        Returns:
            None.
        """
        self.db.execute("UPDATE decisions SET applied=1 WHERE mail_id=?", (mail_id,))
        self.db.commit()

    @_locked
    def list_unapplied_decisions(self) -> list[tuple[MailItem, Decision]]:
        """List decisions not yet applied, oldest mail first.

        Returns:
            Pairs of mail and decision.
        """
        rows: sqlite3.Cursor = self.db.execute(
            "SELECT m.data AS mail, d.data AS decision FROM decisions d "
            "JOIN mails m ON m.id = d.mail_id WHERE d.applied = 0 ORDER BY m.date"
        )
        return [
            (
                MailItem.model_validate_json(row["mail"]),
                Decision.model_validate_json(row["decision"]),
            )
            for row in rows
        ]

    @_locked
    def get_decision(self, mail_id: str) -> Decision | None:
        """Fetch the decision of a mail.

        Args:
            mail_id: The mail id.

        Returns:
            The decision, or None when there is none.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT data FROM decisions WHERE mail_id=?", (mail_id,)
        ).fetchone()
        return Decision.model_validate_json(row["data"]) if row else None

    @_locked
    def list_mails(
        self,
        flagged: bool | None = None,
        category: Category | None = None,
        since: datetime | None = None,
        account_ids: list[str] | None = None,
    ) -> list[tuple[MailItem, Decision | None]]:
        """List mails with their decision, best priority first.

        Args:
            flagged: When set, keep only mails whose today flag equals it.
            category: When set, keep only mails of this category.
            since: When set, keep only mails dated at or after it.
            account_ids: When non-empty, keep only mails of these accounts.

        Returns:
            Pairs of mail and decision (None when undecided).
        """
        sql: str = (
            "SELECT m.data AS mail, d.data AS decision FROM mails m "
            "LEFT JOIN decisions d ON d.mail_id = m.id WHERE 1=1"
        )
        parameters: list[Any] = []
        if flagged is not None:
            sql += " AND d.flag_today = ?"
            parameters.append(int(flagged))
        if category is not None:
            sql += " AND d.category = ?"
            parameters.append(str(category))
        if since is not None:
            sql += " AND m.date >= ?"
            parameters.append(_timestamp(since))
        if account_ids:
            sql += f" AND m.account_id IN ({_placeholders(account_ids)})"
            parameters.extend(account_ids)
        sql += " ORDER BY d.priority IS NULL, d.priority DESC, m.date DESC"
        return [
            (
                MailItem.model_validate_json(row["mail"]),
                Decision.model_validate_json(row["decision"]) if row["decision"] else None,
            )
            for row in self.db.execute(sql, parameters)
        ]

    def add_approval(
        self, mail_id: str, kind: Literal["delete", "unsubscribe"], reasons: list[str]
    ) -> int:
        """Create an approval (see `ensure_approval`) and return its id.

        Args:
            mail_id: The mail the approval is about.
            kind: The action to approve.
            reasons: Why the action is proposed.

        Returns:
            The approval id.
        """
        return self.ensure_approval(mail_id, kind, reasons)[0]

    @_locked
    def ensure_approval(
        self, mail_id: str, kind: Literal["delete", "unsubscribe"], reasons: list[str]
    ) -> tuple[int, bool]:
        """Create the approval for (mail, kind) unless one exists, whatever its status.

        A resolved approval is never recreated.

        Args:
            mail_id: The mail the approval is about.
            kind: The action to approve.
            reasons: Why the action is proposed.

        Returns:
            The approval id and whether it was just created.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT id FROM approvals WHERE mail_id=? AND kind=? ORDER BY id LIMIT 1",
            (mail_id, kind),
        ).fetchone()
        if row:
            return row["id"], False
        cursor: sqlite3.Cursor = self.db.execute(
            "INSERT INTO approvals (mail_id, kind, reasons, status, created_at) "
            "VALUES (?, ?, ?, 'pending', ?)",
            (mail_id, kind, json.dumps(reasons), _timestamp(_now())),
        )
        self.db.commit()
        return cursor.lastrowid, True

    @staticmethod
    def _approval(row: sqlite3.Row) -> Approval:
        """Convert an approvals row into a record.

        Args:
            row: The database row.

        Returns:
            The approval record.
        """
        return Approval(
            id=row["id"],
            account_id=split_mail_id(row["mail_id"])[0],
            mail_id=row["mail_id"],
            kind=row["kind"],
            reasons=json.loads(row["reasons"]),
            status=row["status"],
            created_at=_parse_timestamp(row["created_at"]),
            resolved_at=_parse_timestamp(row["resolved_at"]),
        )

    @_locked
    def list_approvals(
        self, status: str = "pending", account_ids: list[str] | None = None
    ) -> list[Approval]:
        """List approvals with a given status, oldest first.

        Args:
            status: The status to filter on.
            account_ids: When non-empty, keep only approvals of these accounts.

        Returns:
            The matching approvals.
        """
        sql: str = "SELECT * FROM approvals WHERE status=?"
        parameters: list[str] = [status]
        if account_ids:
            sql += f" AND {ACCOUNT_OF_MAIL_ID_SQL} IN ({_placeholders(account_ids)})"
            parameters.extend(account_ids)
        rows: sqlite3.Cursor = self.db.execute(sql + " ORDER BY id", parameters)
        return [self._approval(row) for row in rows]

    @_locked
    def get_approval(self, approval_id: int) -> Approval | None:
        """Fetch one approval.

        Args:
            approval_id: The approval id.

        Returns:
            The approval, or None when it is unknown.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT * FROM approvals WHERE id=?", (approval_id,)
        ).fetchone()
        return self._approval(row) if row else None

    @_locked
    def claim_approval(self, approval_id: int, status: Literal["approved", "rejected"]) -> bool:
        """Atomically move a pending approval to `status`.

        Args:
            approval_id: The approval id.
            status: The new status.

        Returns:
            True when the approval was pending and is now claimed, False otherwise.
        """
        cursor: sqlite3.Cursor = self.db.execute(
            "UPDATE approvals SET status=?, resolved_at=? WHERE id=? AND status='pending'",
            (status, _timestamp(_now()), approval_id),
        )
        self.db.commit()
        return cursor.rowcount == 1

    @_locked
    def resolve_approval(
        self, approval_id: int, status: Literal["approved", "rejected", "done", "failed"]
    ) -> None:
        """Set the final status of an approval.

        Args:
            approval_id: The approval id.
            status: The new status.

        Returns:
            None.
        """
        self.db.execute(
            "UPDATE approvals SET status=?, resolved_at=? WHERE id=?",
            (status, _timestamp(_now()), approval_id),
        )
        self.db.commit()

    @_locked
    def log_action(
        self,
        mail_id: str,
        action: str,
        status: Literal["ok", "failed", "skipped"],
        detail: str = "",
    ) -> None:
        """Append an entry to the action log.

        Args:
            mail_id: The mail the action was about.
            action: The action name.
            status: The outcome.
            detail: Free-form detail text.

        Returns:
            None.
        """
        self.db.execute(
            "INSERT INTO action_log (mail_id, action, status, detail, at) VALUES (?, ?, ?, ?, ?)",
            (mail_id, action, status, detail, _timestamp(_now())),
        )
        self.db.commit()

    @_locked
    def latest_action(self, mail_id: str) -> ActionRecord | None:
        """Read the newest action log entry of one mail.

        Args:
            mail_id: The account-scoped mail id.

        Returns:
            The newest entry for the mail, or None when it has none.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT * FROM action_log WHERE mail_id=? ORDER BY id DESC LIMIT 1", (mail_id,)
        ).fetchone()
        if row is None:
            return None
        return ActionRecord(
            id=row["id"],
            account_id=split_mail_id(row["mail_id"])[0],
            mail_id=row["mail_id"],
            action=row["action"],
            status=row["status"],
            detail=row["detail"],
            at=_parse_timestamp(row["at"]),
        )

    @_locked
    def list_actions(
        self, limit: int = 100, account_ids: list[str] | None = None
    ) -> list[ActionRecord]:
        """List the newest action log entries.

        Args:
            limit: Maximum number of entries.
            account_ids: When non-empty, keep only entries of these accounts.

        Returns:
            The entries, newest first.
        """
        sql: str = "SELECT * FROM action_log"
        parameters: list[Any] = []
        if account_ids:
            sql += f" WHERE {ACCOUNT_OF_MAIL_ID_SQL} IN ({_placeholders(account_ids)})"
            parameters.extend(account_ids)
        parameters.append(limit)
        rows: sqlite3.Cursor = self.db.execute(sql + " ORDER BY id DESC LIMIT ?", parameters)
        return [
            ActionRecord(
                id=row["id"],
                account_id=split_mail_id(row["mail_id"])[0],
                mail_id=row["mail_id"],
                action=row["action"],
                status=row["status"],
                detail=row["detail"],
                at=_parse_timestamp(row["at"]),
            )
            for row in rows
        ]

    @_locked
    def get_sent_cache(self, address: str) -> bool | None:
        """Look up whether the user ever wrote to an address.

        Args:
            address: The email address.

        Returns:
            The cached answer, or None when not cached.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT has_sent FROM sent_cache WHERE addr=?", (address,)
        ).fetchone()
        return None if row is None else bool(row["has_sent"])

    @_locked
    def set_sent_cache(self, address: str, has_sent: bool) -> None:
        """Cache whether the user ever wrote to an address.

        Args:
            address: The email address.
            has_sent: The answer to cache.

        Returns:
            None.
        """
        self.db.execute(
            "INSERT INTO sent_cache (addr, has_sent) VALUES (?, ?) "
            "ON CONFLICT(addr) DO UPDATE SET has_sent=excluded.has_sent",
            (address, int(has_sent)),
        )
        self.db.commit()

    @_locked
    def was_unsubscribed(self, account_id: str, address: str) -> bool:
        """Tell whether an account already unsubscribed from a sender.

        Args:
            account_id: The account the unsubscribe was made from.
            address: The sender address.

        Returns:
            True when the sender is recorded as unsubscribed for that account.
        """
        return (
            self.db.execute(
                "SELECT 1 FROM unsubscribed_senders WHERE account_id=? AND addr=?",
                (account_id, address),
            ).fetchone()
            is not None
        )

    @_locked
    def mark_unsubscribed(self, account_id: str, address: str) -> None:
        """Record that an account unsubscribed from a sender.

        Args:
            account_id: The account the unsubscribe was made from.
            address: The sender address.

        Returns:
            None.
        """
        self.db.execute(
            "INSERT OR IGNORE INTO unsubscribed_senders (account_id, addr, at) VALUES (?, ?, ?)",
            (account_id, address, _timestamp(_now())),
        )
        self.db.commit()

    @_locked
    def get_account_synced_at(self, account_id: str) -> datetime | None:
        """Return the sync watermark of an account.

        Args:
            account_id: The account id.

        Returns:
            The last sync time, or None when the account never synced.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT synced_at FROM account_sync WHERE account_id=?", (account_id,)
        ).fetchone()
        return _parse_timestamp(row["synced_at"]) if row else None

    @_locked
    def set_account_synced_at(self, account_id: str, synced_at: datetime) -> None:
        """Store the sync watermark of an account.

        Args:
            account_id: The account id.
            synced_at: The sync time.

        Returns:
            None.
        """
        self.db.execute(
            "INSERT INTO account_sync (account_id, synced_at) VALUES (?, ?) "
            "ON CONFLICT(account_id) DO UPDATE SET synced_at=excluded.synced_at",
            (account_id, _timestamp(synced_at)),
        )
        self.db.commit()

    @_locked
    def get_chat_session(self, mail_id: str) -> str | None:
        """Fetch the assistant chat session of a mail.

        Args:
            mail_id: The mail id.

        Returns:
            The session id, or None when there is none.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT session_id FROM chat_sessions WHERE mail_id=?", (mail_id,)
        ).fetchone()
        return row["session_id"] if row else None

    @_locked
    def set_chat_session(self, mail_id: str, session_id: str) -> None:
        """Store the assistant chat session of a mail.

        Args:
            mail_id: The mail id.
            session_id: The session id.

        Returns:
            None.
        """
        self.db.execute(
            "INSERT INTO chat_sessions (mail_id, session_id) VALUES (?, ?) "
            "ON CONFLICT(mail_id) DO UPDATE SET session_id=excluded.session_id",
            (mail_id, session_id),
        )
        self.db.commit()

    @_locked
    def clear_chat_session(self, mail_id: str) -> None:
        """Forget the assistant chat session of a mail.

        Args:
            mail_id: The mail id.

        Returns:
            None.
        """
        self.db.execute("DELETE FROM chat_sessions WHERE mail_id=?", (mail_id,))
        self.db.commit()

    @_locked
    def record_failed_attempt(
        self, mail_id: str, max_attempts: int, max_age: timedelta, error: str
    ) -> bool:
        """Count one failed triage attempt and park the mail when it keeps failing.

        The age limit counts from the first attempt, not from the mail date.

        Args:
            mail_id: The mail id.
            max_attempts: Attempts after which the mail is parked.
            max_age: Time since the first attempt after which the mail is parked.
            error: Description of the failure, truncated to 500 characters.

        Returns:
            True only when this call parked the mail.
        """
        now: datetime = _now()
        row: sqlite3.Row | None = self.db.execute(
            "SELECT attempts, first_attempt_at, parked_at FROM mail_attempts WHERE mail_id = ?",
            (mail_id,),
        ).fetchone()
        if row is None:
            attempts: int = 1
            first_attempt_at: datetime = now
            already_parked: bool = False
        else:
            attempts = row["attempts"] + 1
            first_attempt_at = datetime.fromisoformat(row["first_attempt_at"])
            already_parked = row["parked_at"] is not None
        should_park: bool = attempts >= max_attempts or now - first_attempt_at >= max_age
        parked_at: str | None = _timestamp(now) if should_park else None
        self.db.execute(
            "INSERT INTO mail_attempts (mail_id, attempts, first_attempt_at, last_error, parked_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(mail_id) DO UPDATE SET "
            "attempts = excluded.attempts, last_error = excluded.last_error, "
            "parked_at = COALESCE(mail_attempts.parked_at, excluded.parked_at)",
            (mail_id, attempts, _timestamp(first_attempt_at), error[:500], parked_at),
        )
        self.db.commit()
        return should_park and not already_parked

    @_locked
    def clear_attempts(self, mail_id: str) -> None:
        """Forget the attempts of a mail, called when it gets a decision.

        Args:
            mail_id: The mail id.
        """
        self.db.execute("DELETE FROM mail_attempts WHERE mail_id = ?", (mail_id,))
        self.db.commit()

    @_locked
    def is_parked(self, mail_id: str) -> bool:
        """Tell whether a mail is parked.

        Args:
            mail_id: The mail id.

        Returns:
            True when the mail is parked.
        """
        row: sqlite3.Row | None = self.db.execute(
            "SELECT 1 FROM mail_attempts WHERE mail_id = ? AND parked_at IS NOT NULL",
            (mail_id,),
        ).fetchone()
        return row is not None

    @_locked
    def list_parked_mail_ids(self) -> set[str]:
        """List the ids of every parked mail.

        Returns:
            The parked mail ids.
        """
        rows: sqlite3.Cursor = self.db.execute(
            "SELECT mail_id FROM mail_attempts WHERE parked_at IS NOT NULL"
        )
        return {row["mail_id"] for row in rows}

    @_locked
    def unpark(self, mail_ids: Collection[str] | None) -> int:
        """Release parked mails so that the next run tries them again.

        Args:
            mail_ids: The mails to release, or None to release every parked mail.

        Returns:
            How many parked mails were released.
        """
        statement: str = "DELETE FROM mail_attempts WHERE parked_at IS NOT NULL"
        parameters: tuple[str, ...] = ()
        if mail_ids is not None:
            parameters = tuple(mail_ids)
            if not parameters:
                return 0
            placeholders: str = ", ".join("?" for _ in parameters)
            statement += f" AND mail_id IN ({placeholders})"
        cursor: sqlite3.Cursor = self.db.execute(statement, parameters)
        self.db.commit()
        return cursor.rowcount

    @_locked
    def record_spend(self, run_id: str, dry_run: bool, list_cost_cents: int) -> None:
        """Append one batch cost to the spend ledger.

        Args:
            run_id: The run that spent the money.
            dry_run: Whether the run was a dry run.
            list_cost_cents: List cost of the batch, in cents.
        """
        self.db.execute(
            "INSERT INTO spend (run_id, dry_run, list_cost_cents, at) VALUES (?, ?, ?, ?)",
            (run_id, int(dry_run), list_cost_cents, _timestamp(_now())),
        )
        self.db.commit()

    @_locked
    def spend_since(self, moment: datetime) -> int:
        """Sum the list cost recorded at or after a moment.

        Args:
            moment: Start of the window.

        Returns:
            The total list cost in cents, 0 when nothing was recorded.
        """
        row: sqlite3.Row = self.db.execute(
            "SELECT COALESCE(SUM(list_cost_cents), 0) AS total FROM spend WHERE at >= ?",
            (_timestamp(moment),),
        ).fetchone()
        return int(row["total"])

    @_locked
    def run_list_cost_cents(self, run_id: str) -> int:
        """Sum the list cost recorded for one run.

        Args:
            run_id: The run id.

        Returns:
            The total list cost in cents, 0 when nothing was recorded.
        """
        row: sqlite3.Row = self.db.execute(
            "SELECT COALESCE(SUM(list_cost_cents), 0) AS total FROM spend WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return int(row["total"])
