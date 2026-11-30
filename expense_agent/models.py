"""Typed Pydantic schemas for expense events, risk reviews, and final outcomes."""

from typing import Literal

from pydantic import BaseModel, Field


class ExpenseReport(BaseModel):
    """Normalized expense extracted from a Pub/Sub or local JSON event."""

    amount: float = Field(
        gt=0, description="Expense amount in USD (must be strictly positive)."
    )
    submitter: str = Field(
        description="Name or email of the person submitting the expense."
    )
    category: str = Field(
        description="Expense category (e.g., travel, meals, software)."
    )
    description: str = Field(
        description="Description or business justification for the expense."
    )
    date: str = Field(
        description="Date of the expense (ISO format or human-readable date string)."
    )


class RiskAssessment(BaseModel):
    """Structured risk evaluation produced by the LLM reviewer."""

    risk_level: Literal["low", "medium", "high"] = Field(
        description="Overall risk severity of the expense."
    )
    risk_factors: list[str] = Field(
        default_factory=list,
        description="Specific anomalies, policy concerns, or risk signals identified.",
    )
    summary: str = Field(
        description="Concise explanation of the risk review for the human approver."
    )
    recommendation: Literal["approve", "reject", "needs_more_info"] = Field(
        description="Suggested action for the human reviewer."
    )


class HumanDecision(BaseModel):
    """Normalized human approval decision captured after resuming the workflow."""

    decision: Literal["approved", "rejected"] = Field(
        description="Final human decision."
    )
    notes: str = Field(
        default="",
        description="Optional reviewer comment or raw reply text.",
    )


class SecurityCheckResult(BaseModel):
    """Result of the pre-LLM security checkpoint (PII scrubbing + prompt-injection defense)."""

    scrubbed_expense: ExpenseReport = Field(
        description="Expense report with any SSNs and credit-card numbers redacted."
    )
    redacted_categories: list[str] = Field(
        default_factory=list,
        description="PII categories redacted from the expense description (e.g., SSN, CREDIT_CARD).",
    )
    prompt_injection_detected: bool = Field(
        default=False,
        description="True if prompt-injection or rule-bypass attempts were detected.",
    )
    security_event: bool = Field(
        default=False,
        description="True when the expense must be flagged as a security-related event.",
    )
    injection_signals: list[str] = Field(
        default_factory=list,
        description="Specific prompt-injection rule names triggered.",
    )


class ExpenseOutcome(BaseModel):
    """Final persisted outcome for an expense report."""

    status: Literal["approved", "rejected"] = Field(
        description="Final approval status."
    )
    method: Literal["auto_approved", "human_reviewed"] = Field(
        description="Whether the expense was auto-approved by rule or reviewed by a human."
    )
    expense: ExpenseReport = Field(
        description="The parsed (and scrubbed) expense report."
    )
    risk_assessment: RiskAssessment | None = Field(
        default=None,
        description="LLM risk assessment (populated for clean expenses >= threshold; None if auto-approved or escalated as a security event).",
    )
    security_event: bool = Field(
        default=False,
        description="True if the expense was flagged as a security-related event (e.g. prompt injection).",
    )
    category_cap: float | None = Field(
        default=None,
        description="Configured USD spending cap for the expense's category.",
    )
    policy_cap_exceeded: bool = Field(
        default=False,
        description="True if expense.amount exceeded the configured category spending cap.",
    )
    redacted_pii_categories: list[str] = Field(
        default_factory=list,
        description="PII categories scrubbed before LLM review or human approval.",
    )
    injection_signals: list[str] = Field(
        default_factory=list,
        description="Prompt-injection signals detected, if any.",
    )
    reviewer_notes: str | None = Field(
        default=None,
        description="Human reviewer notes (only populated for human-reviewed expenses).",
    )
    recorded_at: str = Field(
        description="UTC ISO-8601 timestamp when the outcome was recorded."
    )
