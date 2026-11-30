# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Ambient FastAPI web service accepting Pub/Sub trigger messages on port 8080."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

from a2a.server.tasks import InMemoryTaskStore
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner
from google.genai import types
from pydantic import BaseModel

from app.app_utils import services
from app.app_utils.a2a import attach_a2a_routes

load_dotenv()

# Standard Python logging for console output
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",") if os.getenv("ALLOW_ORIGINS") else None
)
otel_to_cloud = False

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def normalize_subscription_name(subscription: str | None) -> str:
    """Normalize a fully-qualified Pub/Sub subscription path into a short, readable name.

    Example:
        ``projects/my-gcp-project/subscriptions/expense-events-sub``
        -> ``expense-events-sub``
    """
    if not subscription or not subscription.strip():
        return "local-pubsub"

    short_name = subscription.strip().rstrip("/").rsplit("/", 1)[-1]
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "-", short_name).strip("-")
    return sanitized or "local-pubsub"


class ResumeRequest(BaseModel):
    """Payload to resume a paused HITL expense session."""

    decision: str
    notes: str = ""
    subscription: str | None = None


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    from expense_agent.agent import app as adk_app
    from expense_agent.agent import root_agent

    runner = Runner(
        app=adk_app,
        session_service=services.get_session_service(),
        artifact_service=services.get_artifact_service(),
        auto_create_session=True,
    )
    app.state.runner = runner
    app.state.agent_app_name = adk_app.name
    await attach_a2a_routes(
        app,
        agent=root_agent,
        runner=runner,
        task_store=InMemoryTaskStore(),
        rpc_path=f"/a2a/{adk_app.name}",
    )
    logger.info(
        "Ambient expense service ready on port 8080 (app=%s, otel_to_cloud=%s)",
        adk_app.name,
        otel_to_cloud,
    )
    yield


app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=True,
    artifact_service_uri=services.ARTIFACT_SERVICE_URI,
    allow_origins=allow_origins,
    session_service_uri=services.SESSION_SERVICE_URI,
    otel_to_cloud=otel_to_cloud,
    lifespan=lifespan,
)
app.title = "ambient-expense-agent"
app.description = "Ambient Pub/Sub event-driven expense-approval service"


@app.get("/health")
async def health() -> dict[str, str]:
    """Basic readiness probe."""
    return {"status": "ok", "agent": "expense_agent"}


@app.get("/audit/outcomes")
async def get_audit_outcomes() -> dict[str, Any]:
    """Return all expense outcomes persisted in the local JSONL audit ledger."""
    from expense_agent.audit import read_outcomes

    outcomes = read_outcomes()
    return {"count": len(outcomes), "outcomes": outcomes}


@app.post("/pubsub/trigger")
async def pubsub_trigger(request: Request) -> dict[str, Any]:
    """Accept a Pub/Sub push message (or local JSON event) and feed it into the workflow.

    Normalizes the Pub/Sub ``subscription`` path (e.g.
    ``projects/<proj>/subscriptions/<name>``) down to ``<name>`` so ADK session
    records stay concise and human-readable.
    """
    try:
        body: Any = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid JSON payload: {exc}"
        ) from exc

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object payload.")

    raw_subscription = body.get("subscription")
    short_sub = normalize_subscription_name(
        raw_subscription if isinstance(raw_subscription, str) else None
    )

    msg = body.get("message") if isinstance(body.get("message"), dict) else {}
    message_id = msg.get("messageId") or msg.get("message_id") or uuid.uuid4().hex[:8]
    session_id = f"{short_sub}-{message_id}"

    logger.info(
        "Received Pub/Sub trigger: subscription='%s' (raw=%r) -> session_id='%s'",
        short_sub,
        raw_subscription,
        session_id,
    )

    runner: Runner = request.app.state.runner
    new_message = types.Content(
        role="user",
        parts=[types.Part.from_text(text=json.dumps(body))],
    )

    outcome: Any = None
    interrupt_id: str | None = None
    alert_message: str | None = None

    # Use ADK Web UI's default user_id ("user") so triggered sessions appear
    # immediately in /dev-ui/?app=expense_agent, while keeping the normalized
    # short subscription name in the human-readable session_id.
    try:
        async for event in runner.run_async(
            user_id="user",
            session_id=session_id,
            new_message=new_message,
        ):
            if event.output is not None:
                outcome = event.output
            if event.content and event.content.parts:
                for part in event.content.parts:
                    fc = getattr(part, "function_call", None)
                    if fc and fc.name == "adk_request_input":
                        args = fc.args or {}
                        interrupt_id = args.get("interruptId") or fc.id
                        alert_message = args.get("message")
    except Exception as exc:
        logger.exception("Workflow failed for session_id='%s'", session_id)
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if interrupt_id is not None:
        logger.info(
            "Session '%s' paused for human approval (interrupt_id='%s')",
            session_id,
            interrupt_id,
        )
        return {
            "status": "awaiting_human_approval",
            "subscription": short_sub,
            "session_id": session_id,
            "interrupt_id": interrupt_id,
            "alert_message": alert_message,
        }

    logger.info("Session '%s' completed automatically.", session_id)
    return {
        "status": "completed",
        "subscription": short_sub,
        "session_id": session_id,
        "outcome": outcome,
    }


@app.post("/pubsub/resume/{session_id}")
async def pubsub_resume(
    session_id: str, payload: ResumeRequest, request: Request
) -> dict[str, Any]:
    """Resume a paused HITL session with a human approve/reject decision."""
    short_sub = normalize_subscription_name(payload.subscription)
    if not payload.subscription and "-" in session_id:
        # Infer short subscription prefix when omitted (e.g. "expense-sub-msg123")
        short_sub = session_id.rsplit("-", 1)[0]

    reply_text = (
        f"{payload.decision} - {payload.notes}".strip(" -")
        if payload.notes
        else payload.decision
    )
    logger.info(
        "Resuming session '%s' (subscription='%s') with decision='%s'",
        session_id,
        short_sub,
        payload.decision,
    )

    from expense_agent.agent import APPROVAL_INTERRUPT_ID

    runner: Runner = request.app.state.runner
    new_message = types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=APPROVAL_INTERRUPT_ID,
                    name="adk_request_input",
                    response={"result": reply_text},
                )
            )
        ],
    )

    outcome: Any = None
    async for event in runner.run_async(
        user_id="user",
        session_id=session_id,
        new_message=new_message,
    ):
        if event.output is not None:
            outcome = event.output

    return {
        "status": "completed",
        "subscription": short_sub,
        "session_id": session_id,
        "outcome": outcome,
    }


# Main execution
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)
