"""Tests for the command-line helpers that need no Gmail or Anthropic access."""

import pytest

from pigeon.cli import run_exit_code
from pigeon.pipeline import RunSummary


@pytest.mark.parametrize(("status", "expected"), [("ok", 0), ("partial", 0), ("failed", 1)])
def test_run_exit_code_is_nonzero_only_for_failed_runs(status: str, expected: int) -> None:
    """A failed run exits 1 so cron sees it; ok and partial runs exit 0.

    Args:
        status: Final run status put on the summary.
        expected: Exit code the command must return.
    """
    assert run_exit_code(RunSummary(run_id="run_1", status=status)) == expected
