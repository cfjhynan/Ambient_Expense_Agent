"""Shared pytest fixtures to keep test runs isolated from workspace runtime files."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_audit_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Route audit ledger writes to a temporary file so pytest never pollutes outcomes.jsonl."""
    monkeypatch.setenv("EXPENSE_AUDIT_LOG_PATH", str(tmp_path / "outcomes.jsonl"))
