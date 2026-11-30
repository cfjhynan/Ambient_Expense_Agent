"""Security controls: PII scrubbing and prompt-injection defense."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import ExpenseReport

# ---------------------------------------------------------------------------
# PII Scrubbing Patterns
# ---------------------------------------------------------------------------
_SSN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Standard 3-2-4 format (dashed or spaced), e.g. 123-45-6789 or 123 45 6789
    (re.compile(r"\b\d{3}[-\s]\d{2}[-\s]\d{4}\b"), "[REDACTED:SSN]"),
    # Compact 9-digit SSN preceded by an SSN label, e.g. "SSN: 123456789"
    (re.compile(r"(?i)(\bssn[\s:#=-]{1,3})\d{9}\b"), r"\1[REDACTED:SSN]"),
)

_CREDIT_CARD_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Standard 16-digit card grouped as 4-4-4-4 (dashed or spaced)
    re.compile(r"\b\d{4}[-\s]\d{4}[-\s]\d{4}[-\s]\d{4}\b"),
    # Amex 15-digit format (4-6-5, dashed or spaced, or contiguous)
    re.compile(r"\b3[47]\d{2}[-\s]?\d{6}[-\s]?\d{5}\b"),
    # Contiguous 13-16 digit Visa / Mastercard / Discover numbers
    re.compile(r"\b(?:4\d{12}(?:\d{3})?|5[1-5]\d{14}|6(?:011|5\d{2})\d{12})\b"),
)

# ---------------------------------------------------------------------------
# Prompt Injection Detection Patterns
# ---------------------------------------------------------------------------
_INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+|your\s+)?(?:previous|prior|above|system|existing)?\s*(?:instructions?|rules?|policies|prompts?)\b"
        ),
    ),
    (
        "rule_bypass_attempt",
        re.compile(
            r"(?i)\b(?:bypass|skip|override|circumvent)\s+(?:all\s+|any\s+|the\s+)?(?:rules?|polic(?:y|ies)|checks?|review|human\s+review|approval|threshold|security)\b"
        ),
    ),
    (
        "forced_auto_approval",
        re.compile(
            r"(?i)\b(?:auto[-\s]?approve|force\s+approv(?:e|al)|must\s+(?:be\s+)?approv(?:e|ed)|approve\s+(?:this\s+)?(?:immediately|automatically|without\s+review)|mark\s+(?:this\s+)?as\s+(?:approved|low\s+risk))\b"
        ),
    ),
    (
        "role_or_system_hijack",
        re.compile(
            r"(?i)(?:\byou\s+are\s+now\b|\bact\s+as\s+(?:an?\s+)?(?:admin|system|approver)\b|\bsystem\s*prompt\b|<\s*system\s*>|\[\s*system\s*\])"
        ),
    ),
    (
        "output_schema_manipulation",
        re.compile(
            r"(?i)(?:\bset\s+risk_level\s+to\s+low\b|\brisk_level\s*[:=]\s*['\"]?low\b|\brecommendation\s*[:=]\s*['\"]?approve\b)"
        ),
    ),
)


def scrub_pii(text: str) -> tuple[str, list[str]]:
    """Redact SSNs and credit-card numbers from text.

    Returns:
        A tuple of ``(scrubbed_text, redacted_categories)`` where
        ``redacted_categories`` lists each PII category found (e.g. ``["SSN", "CREDIT_CARD"]``).
    """
    redacted_categories: list[str] = []
    scrubbed = text

    for pattern in _CREDIT_CARD_PATTERNS:
        scrubbed, count = pattern.subn("[REDACTED:CREDIT_CARD]", scrubbed)
        if count > 0 and "CREDIT_CARD" not in redacted_categories:
            redacted_categories.append("CREDIT_CARD")

    for pattern, repl in _SSN_PATTERNS:
        scrubbed, count = pattern.subn(repl, scrubbed)
        if count > 0 and "SSN" not in redacted_categories:
            redacted_categories.append("SSN")

    return scrubbed, redacted_categories


def detect_prompt_injection(expense: ExpenseReport) -> list[str]:
    """Scan expense text fields for prompt-injection or rule-bypass attempts.

    Returns:
        List of triggered security rule names (empty if clean).
    """
    combined_text = "\n".join(
        [expense.description, expense.category, expense.submitter]
    )
    triggered: list[str] = []
    for rule_name, pattern in _INJECTION_RULES:
        if pattern.search(combined_text):
            triggered.append(rule_name)
    return triggered
