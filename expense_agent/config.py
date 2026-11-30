"""Configuration for the ambient expense-approval workflow."""

import os
from dataclasses import dataclass, field

DEFAULT_CATEGORY_CAPS: dict[str, float] = {
    "meals": 150.0,
    "supplies": 250.0,
    "software": 300.0,
    "entertainment": 400.0,
    "travel": 750.0,
}


@dataclass(frozen=True)
class ExpenseAgentConfig:
    """Centralized settings for threshold routing, category caps, and LLM risk review."""

    # Expenses strictly below this USD amount are auto-approved without an LLM call.
    auto_approve_threshold: float = float(
        os.getenv("EXPENSE_AUTO_APPROVE_THRESHOLD", "100.0")
    )

    # Model used strictly for risk-factor judgment on expenses >= threshold.
    model: str = os.getenv("EXPENSE_MODEL", "gemini-4-neon")

    # Per-category USD spending caps checked deterministically in Python.
    category_caps: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CATEGORY_CAPS)
    )

    # Conservative fallback cap for categories not listed in category_caps (e.g. "misc").
    default_category_cap: float = float(
        os.getenv("EXPENSE_DEFAULT_CATEGORY_CAP", "200.0")
    )

    # Local append-only JSONL audit ledger for all recorded ExpenseOutcomes.
    audit_log_path: str = os.getenv("EXPENSE_AUDIT_LOG_PATH", "outcomes.jsonl")

    def get_category_cap(self, category: str) -> float:
        """Return the configured USD spending cap for a category (case-insensitive)."""
        return self.category_caps.get(
            category.strip().lower(), self.default_category_cap
        )


config = ExpenseAgentConfig()
