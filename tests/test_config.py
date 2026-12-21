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


def test_attempt_limits_default_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The attempt limits default to 3 attempts and 7 days, and are read from the environment.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        None.
    """
    assert Settings().max_attempts == 3
    assert Settings().max_attempt_age_days == 7
    monkeypatch.setenv("PIGEON_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("PIGEON_MAX_ATTEMPT_AGE_DAYS", "2")
    settings: Settings = Settings.from_env()
    assert settings.max_attempts == 5
    assert settings.max_attempt_age_days == 2


def test_daily_spend_cap_default_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daily spend cap defaults to 5.0 dollars and is read from the environment.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        None.
    """
    assert Settings().daily_spend_cap_usd == 5.0
    monkeypatch.setenv("PIGEON_DAILY_SPEND_CAP_USD", "2.5")
    assert Settings.from_env().daily_spend_cap_usd == 2.5
