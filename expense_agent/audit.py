"""Append-only local JSONL audit ledger for recorded expense outcomes."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from .config import config
from .models import ExpenseOutcome

logger = logging.getLogger(__name__)
_WRITE_LOCK = threading.Lock()


def get_audit_log_path(log_path: Path | str | None = None) -> Path:
    """Resolve the active audit ledger path (explicit arg > env var > config default)."""
    if log_path is not None:
        return Path(log_path)
    return Path(os.getenv("EXPENSE_AUDIT_LOG_PATH", config.audit_log_path))


def append_outcome(
    outcome: ExpenseOutcome,
    *,
    session_id: str | None = None,
    log_path: Path | str | None = None,
) -> Path:
    """Append a single recorded ExpenseOutcome as a JSON line (thread-safe)."""
    target = get_audit_log_path(log_path)
    record: dict[str, Any] = {
        "session_id": session_id,
        **outcome.model_dump(),
    }
    line = json.dumps(record, ensure_ascii=False) + "\n"

    with _WRITE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)

    logger.info(
        "Appended audit ledger entry to %s (session_id=%s, status=%s, method=%s)",
        target,
        session_id,
        outcome.status,
        outcome.method,
    )
    return target


def read_outcomes(log_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Read all recorded outcomes from the JSONL audit ledger."""
    target = get_audit_log_path(log_path)
    if not target.exists():
        return []

    records: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if line:
                records.append(json.loads(line))
    return records
