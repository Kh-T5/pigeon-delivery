"""Tests for the settings loaded from the environment."""

from pathlib import Path

import pytest

from pigeon.config import Settings


def test_defaults():
    s = Settings()
    assert s.db_path == Path("pigeon.db")
    assert s.batch_size == 40
    assert s.ad_threshold == 0.9
    assert s.lookback_hours == 24
    assert s.backfill_max == 200
    assert s.body_limit == 2000


def test_from_env_overrides(monkeypatch):
    monkeypatch.setenv("PIGEON_AD_THRESHOLD", "0.95")
    assert Settings.from_env().ad_threshold == 0.95


def test_settings_reads_accounts_path_and_tokens_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """The accounts registry path and tokens directory come from the environment.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """
    assert Settings().accounts_path == Path("accounts.json")
    assert Settings().tokens_dir == Path("tokens")
    monkeypatch.setenv("PIGEON_ACCOUNTS_PATH", "/tmp/x/accounts.json")
    monkeypatch.setenv("PIGEON_TOKENS_DIR", "/tmp/x/tokens")
    settings: Settings = Settings.from_env()
    assert settings.accounts_path == Path("/tmp/x/accounts.json")
    assert settings.tokens_dir == Path("/tmp/x/tokens")


def test_settings_no_longer_has_token_path_or_user_email() -> None:
    """The single-account settings are gone."""
    settings: Settings = Settings()
    assert not hasattr(settings, "token_path")
    assert not hasattr(settings, "user_email")
