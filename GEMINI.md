# Coding Agent Guide — Ambient Expense Agent

## Project Architecture & Hard Constraints

- **ADK 2.0 Graph Workflow API only**: Always use `google.adk.workflow.Workflow` with function nodes, conditional routing dicts (`(node, {"route_a": target_a, "route_b": target_b})`), typed Pydantic models, and `RequestInput` + `ResumabilityConfig(is_resumable=True)` for HITL. Do **not** use 1.x `SequentialAgent` / `ParallelAgent` / `LoopAgent` or freeform chat-loop handoffs.
- **Separation of concerns**:
  - `expense_agent/` — Core agent workflow (`agent.py`), config (`config.py`), Pydantic models (`models.py`), security controls (`security.py`), and append-only JSONL audit ledger (`audit.py` → `outcomes.jsonl`).
  - `app/` — Ambient HTTP/A2A serving & local trigger layer (`fast_api_app.py` on port `8080`, `inbox_watcher.py` for `*.json` & `*.pdf`, `pdf_extractor.py` offline `pypdf` extraction, `app_utils/`). Never put demo agent code back in `app/`.
- **Deterministic rules stay in Python**:
  - Strict positive amount validation (`gt=0`), the `$100.00` auto-approval threshold, per-category spending caps (`meals: $150`, `supplies: $250`, `software: $300`, `entertainment: $400`, `travel: $750`, `default: $200`), PII scrubbing, prompt-injection detection, and all graph routing must remain deterministic Python code — never delegated to the LLM.
  - The LLM (`risk_reviewer`) is used **only** for risk-factor judgment on clean `>= $100` expenses.
- **Security invariants**:
  - Raw SSNs and credit-card numbers must be redacted to `[REDACTED:SSN]` / `[REDACTED:CREDIT_CARD]` before reaching the LLM, console logs, HITL alerts, or the `outcomes.jsonl` audit ledger, with redacted categories recorded in state and `ExpenseOutcome`.
  - Prompt-injection / rule-bypass attempts must skip `risk_reviewer` completely and route straight to `raise_alert_and_request_approval` flagged as a `SECURITY EVENT`.
  - Local `.pdf` receipts must be extracted offline via `pypdf` before entering the workflow so raw PII and hidden prompt injections never bypass `security_checkpoint`.
- **Ambient serving checklist**:
  - `otel_to_cloud = False` in `app/fast_api_app.py`.
  - Use standard Python `logging` for console logs.
  - Normalize Pub/Sub subscription paths (`projects/.../subscriptions/<name>` → `<name>`) into readable `session_id`s, while keeping `user_id="user"` so triggered sessions appear in the ADK Dev UI (`/dev-ui/?app=expense_agent`).
- **Local-only auth**: Uses Google AI Studio `GEMINI_API_KEY` in `.env` (no cloud deployment planned).

---

## Development Commands

| Command | Purpose |
|---------|---------|
| `make install` | Install/sync dependencies with `uv` |
| `make serve` | Start the ambient Pub/Sub FastAPI web service + Dev UI on port `8080` |
| `make watch` | Watch `inbox/` for dropped `*.json` files and push to `/pubsub/trigger` |
| `make test` | Run all deterministic unit and integration tests (`uv run pytest tests/unit tests/integration`) |
| `make eval` | Generate traces and grade all eval datasets (`basic-dataset.json` + `holdout-dataset.json`) |
| `make lint` | Run `ruff check`, `ruff format --check`, `codespell`, and `ty check` |
| `make playground` | Launch standalone ADK Playground UI |

---

## Operational Guidelines for Coding Agents

- **Code preservation**: Only modify code directly targeted by the user's request. Preserve surrounding code, config values, comments, and formatting.
- **NEVER change the model** (`gemini-4-neon` in `expense_agent/config.py`) unless explicitly asked.
- **Keep unit tests offline and deterministic**: Never assert on LLM prose in `pytest`; behavioral LLM checks belong in `tests/eval/`.
- **Run Python with `uv`**: Always use `uv run ...` or `.venv\Scripts\...`.
- **Stop on repeated errors**: If the same error appears 3+ times, diagnose and fix the root cause instead of retrying.
