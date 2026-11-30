"""Offline, deterministic PDF text extraction and expense-field parsing.

Uses ``pypdf`` locally with zero LLM calls so raw PII and prompt-injection text
embedded in a PDF receipt stay on-device until the workflow's Python
``security_checkpoint`` scrubs and inspects them.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pypdf import PdfReader

_AMOUNT_RE = re.compile(
    r"(?i)\b(?:amount|total(?:\s+due|\s+paid)?|grand\s+total)\s*[:=-]\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)"
)
_SUBMITTER_RE = re.compile(
    r"(?im)^\s*(?:submitter|submitted\s+by|employee|from)\s*[:=-]\s*(.+?)\s*$"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CATEGORY_RE = re.compile(r"(?im)^\s*category\s*[:=-]\s*([A-Za-z0-9_-]+)\s*$")
_DATE_LABELED_RE = re.compile(r"(?im)^\s*(?:date|receipt\s+date)\s*[:=-]\s*(.+?)\s*$")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_DESCRIPTION_RE = re.compile(
    r"(?im)^\s*(?:description|memo|notes|details|item)\s*[:=-]\s*(.+?)\s*$"
)

_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "travel",
        ("flight", "hotel", "airlines", "amtrak", "train", "uber", "lyft", "lodging"),
    ),
    (
        "meals",
        ("lunch", "dinner", "breakfast", "coffee", "bagel", "cafe", "restaurant"),
    ),
    ("software", ("license", "saas", "ide", "subscription", "cloud", "software")),
    ("supplies", ("cable", "keyboard", "mouse", "monitor", "notebook", "supplies")),
    ("entertainment", ("steakhouse", "tickets", "concert", "hospitality", "event")),
)


def extract_text_from_pdf(file_path: Path) -> str:
    """Extract concatenated text from all pages of a digital PDF file."""
    reader = PdfReader(str(file_path))
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    text = "\n".join(p for p in pages if p).strip()
    if not text:
        raise ValueError(
            f"No extractable text found in '{file_path.name}' "
            "(scanned image-only PDFs require OCR)."
        )
    return text


def _infer_category(text: str) -> str:
    """Infer an expense category from receipt text when no Category label is present."""
    lowered = text.lower()
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(kw in lowered for kw in keywords):
            return category
    return "misc"


def parse_expense_from_pdf_text(text: str) -> dict[str, Any]:
    """Parse structured ``ExpenseReport`` fields deterministically from PDF text."""
    amount_match = _AMOUNT_RE.search(text)
    if not amount_match:
        raise ValueError("Could not find an Amount or Total field in PDF text.")
    amount = float(amount_match.group(1).replace(",", ""))

    submitter_match = _SUBMITTER_RE.search(text)
    if submitter_match:
        submitter = submitter_match.group(1).strip()
    else:
        email_match = _EMAIL_RE.search(text)
        if not email_match:
            raise ValueError("Could not find a Submitter or email address in PDF text.")
        submitter = email_match.group(0).strip()

    category_match = _CATEGORY_RE.search(text)
    category = (
        category_match.group(1).strip().lower()
        if category_match
        else _infer_category(text)
    )

    date_match = _DATE_LABELED_RE.search(text)
    if date_match:
        date = date_match.group(1).strip()
    else:
        iso_match = _ISO_DATE_RE.search(text)
        if not iso_match:
            raise ValueError("Could not find a Date field in PDF text.")
        date = iso_match.group(0)

    # Combine explicit Description/Notes lines (or fall back to full text) so any
    # hidden PII or prompt-injection text in the PDF reaches security_checkpoint.
    desc_lines = [m.group(1).strip() for m in _DESCRIPTION_RE.finditer(text)]
    description = " | ".join(desc_lines) if desc_lines else " ".join(text.split())

    return {
        "amount": amount,
        "submitter": submitter,
        "category": category,
        "description": description,
        "date": date,
    }


def extract_expense_from_pdf(file_path: Path) -> dict[str, Any]:
    """Read a local PDF receipt and return a normalized ExpenseReport dict."""
    text = extract_text_from_pdf(file_path)
    return parse_expense_from_pdf_text(text)
