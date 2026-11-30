"""Ambient expense-approval agent built with the ADK 2.0 Graph Workflow API."""

from __future__ import annotations

import base64
import datetime
import json
import logging
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.context import Context
from google.adk.apps import App, ResumabilityConfig
from google.adk.events.event import Event
from google.adk.events.request_input import RequestInput
from google.adk.models import Gemini
from google.adk.workflow import START, Workflow, node
from google.genai import types

from .audit import append_outcome
from .config import config
from .models import (
    ExpenseOutcome,
    ExpenseReport,
    HumanDecision,
    RiskAssessment,
    SecurityCheckResult,
)
from .security import detect_prompt_injection, scrub_pii

logger = logging.getLogger(__name__)

APPROVAL_INTERRUPT_ID = "human_approval"


def _extract_raw_text(value: Any) -> str:
    """Extract plain text from ADK Content objects or raw strings."""
    if isinstance(value, str):
        return value
    if hasattr(value, "parts") and value.parts:
        return "".join(
            part.text for part in value.parts if getattr(part, "text", None)
        ).strip()
    return str(value)


def _decode_event_payload(node_input: Any) -> dict[str, Any]:
    """Decode an incoming expense event from either Pub/Sub or local plain JSON.

    Supported formats:
    - Real Pub/Sub envelope: ``{"message": {"data": "<base64-json>"}}``
    - Direct data wrapper (base64): ``{"data": "<base64-json>"}``
    - Direct data wrapper (plain JSON dict or JSON string): ``{"data": {...}}``
    - Plain top-level JSON: ``{"amount": ..., "submitter": ..., ...}``
    """
    if isinstance(node_input, dict):
        envelope: Any = node_input
    else:
        raw_text = _extract_raw_text(node_input)
        envelope = json.loads(raw_text)

    if not isinstance(envelope, dict):
        raise ValueError(
            f"Expected JSON object for expense event, got {type(envelope).__name__}"
        )

    # Unwrap Pub/Sub push envelope (`{"message": {"data": ...}}`) or flat `{"data": ...}`
    if isinstance(envelope.get("message"), dict) and "data" in envelope["message"]:
        payload: Any = envelope["message"]["data"]
    elif "data" in envelope:
        payload = envelope["data"]
    else:
        payload = envelope

    # If `data` is a string, try plain JSON first, then base64-encoded JSON (Pub/Sub)
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            decoded_bytes = base64.b64decode(payload)
            payload = json.loads(decoded_bytes.decode("utf-8"))

    if not isinstance(payload, dict):
        raise ValueError(
            f"Decoded expense payload must be a JSON object, got {type(payload).__name__}"
        )

    return payload


def _parse_human_decision(raw_reply: Any) -> HumanDecision:
    """Interpret the human reviewer's reply into a normalized approve/reject decision."""
    if isinstance(raw_reply, dict):
        if "decision" in raw_reply or "status" in raw_reply:
            raw_status = (
                str(raw_reply.get("decision", raw_reply.get("status", "")))
                .strip()
                .lower()
            )
            notes = str(raw_reply.get("notes", raw_reply.get("reason", ""))).strip()
        else:
            text = str(
                raw_reply.get("result", raw_reply.get("response", raw_reply))
            ).strip()
            raw_status = text.lower()
            notes = text
    else:
        text = _extract_raw_text(raw_reply).strip()
        raw_status = text.lower()
        notes = text

    if any(token in raw_status for token in ("reject", "deny", "decline", "no")):
        return HumanDecision(decision="rejected", notes=notes)
    if any(token in raw_status for token in ("approve", "accept", "yes", "ok")):
        return HumanDecision(decision="approved", notes=notes)

    raise ValueError(
        f"Unrecognized human decision '{raw_status}'. Please reply with 'approve' or 'reject'."
    )


# ---------------------------------------------------------------------------
# Node 1: Parse event & deterministic threshold routing (Python only, no LLM)
# ---------------------------------------------------------------------------
def parse_and_route_expense(node_input: Any) -> Event:
    """Extract the ExpenseReport and route strictly by the configured USD threshold."""
    payload = _decode_event_payload(node_input)
    expense = ExpenseReport(**payload)

    # Deterministic business rules in Python — never delegated to the LLM
    route = (
        "auto_approve"
        if expense.amount < config.auto_approve_threshold
        else "needs_review"
    )
    category_cap = config.get_category_cap(expense.category)
    policy_cap_exceeded = expense.amount > category_cap

    logger.info(
        "Parsed expense from %s for $%.2f (category=%s, cap=$%.2f, exceeded=%s, threshold=$%.2f) -> route='%s'",
        expense.submitter,
        expense.amount,
        expense.category,
        category_cap,
        policy_cap_exceeded,
        config.auto_approve_threshold,
        route,
    )
    return Event(
        output=expense.model_dump(),
        route=route,
        state={
            "expense": expense.model_dump(),
            "category_cap": category_cap,
            "policy_cap_exceeded": policy_cap_exceeded,
        },
    )


# ---------------------------------------------------------------------------
# Branch A (< $100): Instant auto-approval (Python only, no LLM)
# ---------------------------------------------------------------------------
def auto_approve_expense(
    node_input: ExpenseReport,
    ctx: Context | None = None,
):
    """Auto-approve expenses strictly below the configured threshold."""
    category_cap = config.get_category_cap(node_input.category)
    outcome = ExpenseOutcome(
        status="approved",
        method="auto_approved",
        expense=node_input,
        category_cap=category_cap,
        policy_cap_exceeded=node_input.amount > category_cap,
        recorded_at=datetime.datetime.now(datetime.UTC).isoformat(),
    )
    session_id = ctx.session.id if ctx and getattr(ctx, "session", None) else None
    append_outcome(outcome, session_id=session_id)
    summary_text = (
        f"AUTO-APPROVED: ${node_input.amount:.2f} ({node_input.category}) "
        f"submitted by {node_input.submitter} on {node_input.date} "
        f"[below ${config.auto_approve_threshold:.2f} threshold]."
    )
    logger.info(summary_text)
    yield Event(
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text=summary_text)],
        )
    )
    yield Event(output=outcome.model_dump(), state={"outcome": outcome.model_dump()})


# ---------------------------------------------------------------------------
# Branch B (>= $100): Security Checkpoint (PII scrubbing + prompt-injection defense)
# ---------------------------------------------------------------------------
def security_checkpoint(node_input: ExpenseReport) -> Event:
    """Scrub SSNs/credit cards from description and block prompt-injection attempts.

    - Personal data (SSN, credit card numbers) is redacted before the expense can
      reach the LLM, logs, or human-approval payload. Redacted categories are
      recorded in workflow state.
    - Prompt-injection / rule-bypass attempts skip the LLM completely and route
      directly to human review flagged as a security-related event.
    - Clean expenses proceed to ``risk_reviewer``.
    """
    scrubbed_description, redacted_categories = scrub_pii(node_input.description)
    scrubbed_expense = node_input.model_copy(
        update={"description": scrubbed_description}
    )

    injection_signals = detect_prompt_injection(scrubbed_expense)
    is_injection = bool(injection_signals)

    security_result = SecurityCheckResult(
        scrubbed_expense=scrubbed_expense,
        redacted_categories=redacted_categories,
        prompt_injection_detected=is_injection,
        security_event=is_injection,
        injection_signals=injection_signals,
    )

    if redacted_categories:
        # Log only the redacted category names — never the raw PII values.
        logger.warning(
            "Security checkpoint redacted PII categories %s from expense submitted by %s.",
            redacted_categories,
            scrubbed_expense.submitter,
        )

    if is_injection:
        logger.warning(
            "SECURITY EVENT: Prompt-injection signals %s detected for expense from %s ($%.2f). "
            "Bypassing LLM reviewer and escalating directly to human review.",
            injection_signals,
            scrubbed_expense.submitter,
            scrubbed_expense.amount,
        )
        route = "security_escalation"
    else:
        logger.info(
            "Security checkpoint passed for expense from %s ($%.2f) -> route='clean'",
            scrubbed_expense.submitter,
            scrubbed_expense.amount,
        )
        route = "clean"

    return Event(
        output=security_result.model_dump(),
        route=route,
        state={
            # Overwrite state['expense'] with the scrubbed copy so downstream
            # nodes (LLM, HITL alert, outcome log) never see raw SSN/card data.
            "expense": scrubbed_expense.model_dump(),
            "security_check": security_result.model_dump(),
            "redacted_pii_categories": redacted_categories,
        },
    )


# ---------------------------------------------------------------------------
# Branch B (>= $100, clean): Step 1 — LLM risk-factor review only
# ---------------------------------------------------------------------------
risk_reviewer = LlmAgent(
    name="risk_reviewer",
    model=Gemini(
        model=config.model,
        retry_options=types.HttpRetryOptions(attempts=3),
    ),
    instruction=(
        "You are an expense risk analyst. Review the following expense report "
        "strictly for risk factors, policy red flags, or anomalies (such as vague "
        "descriptions, unusually high amounts for the category, weekend/personal "
        "spend indicators, or missing business justification).\n\n"
        "Expense report:\n{expense}\n\n"
        "Company policy context (computed deterministically):\n"
        "- Category spending cap: ${category_cap}\n"
        "- Exceeds category cap: {policy_cap_exceeded}\n\n"
        "Do NOT approve or execute anything yourself — only produce a structured "
        "RiskAssessment to inform the human approver."
    ),
    output_schema=RiskAssessment,
    output_key="risk_assessment",
)


# ---------------------------------------------------------------------------
# Branch B (>= $100): Step 2 — Raise alert & pause for human decision (HITL)
# ---------------------------------------------------------------------------
@node(rerun_on_resume=True)
async def raise_alert_and_request_approval(
    ctx: Context,
    node_input: Any,
):
    """Raise an alert (from LLM risk review OR security escalation) and pause via RequestInput."""
    expense = ExpenseReport(**ctx.state["expense"])
    security_check = SecurityCheckResult(**ctx.state["security_check"])
    category_cap = float(
        ctx.state.get("category_cap", config.get_category_cap(expense.category))
    )
    policy_cap_exceeded = bool(
        ctx.state.get("policy_cap_exceeded", expense.amount > category_cap)
    )

    if APPROVAL_INTERRUPT_ID not in ctx.resume_inputs:
        pii_line = (
            f"  PII Redacted: {', '.join(security_check.redacted_categories)}\n"
            if security_check.redacted_categories
            else ""
        )
        cap_line = (
            f"  Policy Cap:   EXCEEDED (${expense.amount:.2f} > ${category_cap:.2f} {expense.category} cap)\n"
            if policy_cap_exceeded
            else f"  Policy Cap:   Within limit (${category_cap:.2f} {expense.category} cap)\n"
        )

        if security_check.security_event:
            signals_block = "\n".join(
                f"  - {sig}" for sig in security_check.injection_signals
            )
            alert_message = (
                "SECURITY EVENT — HUMAN REVIEW REQUIRED (LLM BYPASSED)\n"
                f"  Submitter:   {expense.submitter}\n"
                f"  Amount:      ${expense.amount:.2f}\n"
                f"  Category:    {expense.category}\n"
                f"  Date:        {expense.date}\n"
                f"  Description: {expense.description}\n"
                f"{cap_line}"
                f"{pii_line}"
                "Security Flags (Prompt Injection Detected):\n"
                f"{signals_block}\n"
                "Note: Expense bypassed the LLM reviewer due to suspected prompt injection.\n\n"
                "Reply with 'approve' or 'reject' (optionally followed by reviewer notes)."
            )
            logger.warning("SECURITY ALERT raised for human review:\n%s", alert_message)
        else:
            risk = (
                node_input
                if isinstance(node_input, RiskAssessment)
                else RiskAssessment(**ctx.state["risk_assessment"])
            )
            factors_block = (
                "\n".join(f"  - {factor}" for factor in risk.risk_factors)
                if risk.risk_factors
                else "  - None flagged"
            )
            alert_message = (
                f"EXPENSE APPROVAL REQUIRED (Risk: {risk.risk_level.upper()})\n"
                f"  Submitter:   {expense.submitter}\n"
                f"  Amount:      ${expense.amount:.2f}\n"
                f"  Category:    {expense.category}\n"
                f"  Date:        {expense.date}\n"
                f"  Description: {expense.description}\n"
                f"{cap_line}"
                f"{pii_line}"
                f"Risk Factors:\n{factors_block}\n"
                f"Summary:        {risk.summary}\n"
                f"Recommendation: {risk.recommendation}\n\n"
                "Reply with 'approve' or 'reject' (optionally followed by reviewer notes)."
            )
            logger.warning("Alert raised for human approval:\n%s", alert_message)

        # Emit readable alert text for both ADK Web UI and eval traces before pausing
        yield Event(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=alert_message)],
            )
        )
        yield RequestInput(
            interrupt_id=APPROVAL_INTERRUPT_ID,
            message=alert_message,
        )
        return

    human_decision = _parse_human_decision(ctx.resume_inputs[APPROVAL_INTERRUPT_ID])
    yield Event(
        output=human_decision.model_dump(),
        state={"human_decision": human_decision.model_dump()},
    )


# ---------------------------------------------------------------------------
# Branch B (>= $100): Step 3 — Record final human-reviewed outcome
# ---------------------------------------------------------------------------
def record_outcome(ctx: Context, node_input: HumanDecision):
    """Record the final outcome after the human reviewer approves or rejects."""
    expense = ExpenseReport(**ctx.state["expense"])
    security_check = SecurityCheckResult(**ctx.state["security_check"])
    risk_data = ctx.state.get("risk_assessment")
    risk_assessment = RiskAssessment(**risk_data) if risk_data else None
    category_cap = float(
        ctx.state.get("category_cap", config.get_category_cap(expense.category))
    )
    policy_cap_exceeded = bool(
        ctx.state.get("policy_cap_exceeded", expense.amount > category_cap)
    )

    outcome = ExpenseOutcome(
        status=node_input.decision,
        method="human_reviewed",
        expense=expense,
        risk_assessment=risk_assessment,
        security_event=security_check.security_event,
        category_cap=category_cap,
        policy_cap_exceeded=policy_cap_exceeded,
        redacted_pii_categories=security_check.redacted_categories,
        injection_signals=security_check.injection_signals,
        reviewer_notes=node_input.notes or None,
        recorded_at=datetime.datetime.now(datetime.UTC).isoformat(),
    )

    session_id = ctx.session.id if getattr(ctx, "session", None) else None
    append_outcome(outcome, session_id=session_id)

    security_tag = " [SECURITY EVENT]" if outcome.security_event else ""
    cap_tag = " [POLICY CAP EXCEEDED]" if outcome.policy_cap_exceeded else ""
    pii_tag = (
        f" [PII Redacted: {', '.join(outcome.redacted_pii_categories)}]"
        if outcome.redacted_pii_categories
        else ""
    )
    risk_label = (
        risk_assessment.risk_level
        if risk_assessment
        else "bypassed (security escalation)"
    )
    summary_text = (
        f"OUTCOME RECORDED ({outcome.status.upper()}){security_tag}{cap_tag}{pii_tag}: "
        f"${expense.amount:.2f} ({expense.category}) from {expense.submitter}. "
        f"Risk level: {risk_label}. "
        f"Notes: {outcome.reviewer_notes or 'N/A'}."
    )
    logger.info(summary_text)
    yield Event(
        content=types.Content(
            role="model",
            parts=[types.Part.from_text(text=summary_text)],
        )
    )
    yield Event(output=outcome.model_dump(), state={"outcome": outcome.model_dump()})


# ---------------------------------------------------------------------------
# ADK 2.0 Graph Workflow & Resumable App
# ---------------------------------------------------------------------------
root_agent = Workflow(
    name="ambient_expense_agent",
    description=(
        "Ambient expense-approval graph workflow: decodes Pub/Sub or plain JSON "
        "events, auto-approves below threshold in Python, scrubs PII and blocks "
        "prompt injection at a pre-LLM security checkpoint, and routes clean "
        "high-value expenses through LLM risk review and human-in-the-loop approval."
    ),
    edges=[
        (START, parse_and_route_expense),
        (
            parse_and_route_expense,
            {
                "auto_approve": auto_approve_expense,
                "needs_review": security_checkpoint,
            },
        ),
        (
            security_checkpoint,
            {
                "clean": risk_reviewer,
                "security_escalation": raise_alert_and_request_approval,
            },
        ),
        (risk_reviewer, raise_alert_and_request_approval),
        (raise_alert_and_request_approval, record_outcome),
    ],
)

app = App(
    name="expense_agent",
    root_agent=root_agent,
    resumability_config=ResumabilityConfig(is_resumable=True),
)
