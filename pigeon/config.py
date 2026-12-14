"""Runtime settings and model IDs for Pigeon."""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_type_hints

from dotenv import load_dotenv

MODELS: dict[str, str] = {
    "coordinator": "claude-opus-5-5",
    "triage": "claude-haiku-5-5",
    "priority": "claude-sonnet-5-5",
    "verifier": "claude-sonnet-5-5",
    "reply": "claude-sonnet-5-5",
}

_ENV_PREFIX = "PIGEON_"


@dataclass(frozen=True)
class Settings:
    """Runtime configuration, read from PIGEON_<FIELD> environment variables.

    Attributes:
        db_path: SQLite database holding mails, decisions, runs and approvals.
        ids_path: JSON file with the Managed Agents IDs written by `pigeon provision`.
        token_path: Gmail OAuth token file (written with mode 0600).
        credentials_path: Google OAuth client secrets file.
        lookback_hours: Inbox window, in hours, for runs after the first live run.
        backfill_max: Maximum mails fetched on a backfill and in the undecided retry list.
        batch_size: Mails per Managed Agents session.
        body_limit: Maximum characters of a mail body kept for the agents.
        ad_threshold: Triage and verifier ad confidence required by the unsubscribe gate.
        session_budget_cents: Cost cap for one Managed Agents session, in cents.
        accounts_path: Account registry JSON file (no secrets).
        tokens_dir: Directory of per-account Gmail OAuth token files.
        user_email: Mailbox address; resolved from Gmail when empty.
        dry_run_dir: Directory holding one SQLite snapshot per dry run.
        dry_run_keep: Number of newest dry-run snapshots kept; older ones are deleted.
    """

    db_path: Path = Path("pigeon.db")
    ids_path: Path = Path(".pigeon_ids.json")
    token_path: Path = Path("token.json")
    credentials_path: Path = Path("credentials.json")
    lookback_hours: int = 24
    backfill_max: int = 200
    batch_size: int = 40
    body_limit: int = 2000
    ad_threshold: float = 0.9
    session_budget_cents: int = 300
    accounts_path: Path = Path("accounts.json")
    tokens_dir: Path = Path("tokens")
    user_email: str = ""
    dry_run_dir: Path = Path("dry_runs")
    dry_run_keep: int = 20

    @classmethod
    def from_env(cls) -> Settings:
        """Build Settings from PIGEON_* environment variables (after loading .env)."""
        load_dotenv()
        hints = get_type_hints(cls)
        values: dict[str, Any] = {}
        for field in dataclasses.fields(cls):
            raw = os.environ.get(_ENV_PREFIX + field.name.upper())
            if raw is None:
                continue
            values[field.name] = hints[field.name](raw)
        return cls(**values)
