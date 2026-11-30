# Ambient Expense Agent

An event-driven **AI agent** for ambient expense approval, built with the **ADK 2.0 Graph Workflow API** (`google-adk >= 2.12.0`).

Incoming expense events (Pub/Sub push envelopes, dropped `inbox/*.json` or digital `inbox/*.pdf` receipts, or plain JSON) are routed deterministically in Python: low-value expenses auto-approve instantly without calling an LLM, while high-value expenses pass through a pre-LLM security checkpoint (PII scrubbing + prompt-injection defense), per-category spending cap checks, **Gemini 4 Neon** risk review, and a resumable Human-in-the-Loop (`RequestInput`) approval gate.

---

## Workflow Architecture

```mermaid
flowchart TD
    START(["START: Pub/Sub Trigger or inbox JSON / PDF"]) --> parse["parse_and_route_expense (Python: decode, gt=0, $100 threshold, category cap)"]
    parse -->|"amount < $100 (auto_approve)"| auto["auto_approve_expense (Python only — no LLM)"]
    parse -->|"amount >= $100 (needs_review)"| sec["security_checkpoint (Python: PII scrub + prompt-injection defense)"]
    sec -->|"clean"| risk["risk_reviewer (LlmAgent: gemini-4-neon → RiskAssessment)"]
    sec -->|"security_escalation (LLM bypassed)"| hitl["raise_alert_and_request_approval (HITL pause via RequestInput)"]
    risk --> hitl
    hitl -->|"Human replies approve / reject"| record["record_outcome (persist ExpenseOutcome)"]
```

### Key Design Principles
* **Deterministic business rules in Python**: Strict positive amount validation (`gt=0`), the `$100.00` auto-approval threshold, per-category spending caps, and all graph routing live in Python — the LLM is used strictly for risk-factor judgment.
* **Pre-LLM security checkpoint**:
  * **PII scrubbing**: Redacts SSNs (`[REDACTED:SSN]`) and credit-card numbers (`[REDACTED:CREDIT_CARD]`) from expense descriptions before they can reach the LLM, logs, or human-approval alerts, while recording `redacted_pii_categories`.
  * **Prompt-injection defense**: Detects rule-bypass, social-engineering, or forced auto-approval attempts, skips the LLM completely, and escalates directly to human review flagged as a `SECURITY EVENT`.
* **Ambient Pub/Sub Web Service & Local File Watcher**: FastAPI service on port `8080` (`otel_to_cloud=False`, standard Python console logging) exposing `POST /pubsub/trigger`, `POST /pubsub/resume/{session_id}`, `GET /audit/outcomes`, `GET /health`, A2A routes, and the ADK Dev UI sharing one `shared://session` store. Fully-qualified Pub/Sub subscription paths (`projects/.../subscriptions/<name>`) are normalized to `<name>` for readable session IDs. Local digital `.pdf` receipts are extracted 100% offline with `pypdf` before entering the exact same Pub/Sub pipeline.
* **Persistent Audit Ledger**: Every recorded `ExpenseOutcome` (auto-approved, human-reviewed, or `SECURITY EVENT`) is appended as a JSON line to `outcomes.jsonl` (zero raw PII) and queryable via `GET /audit/outcomes`.
* **Resumable Human-in-the-Loop (HITL)**: Pauses cleanly via `RequestInput` and resumes via `ResumabilityConfig(is_resumable=True)` either in the ADK Dev UI or via `POST /pubsub/resume/{session_id}`.

---

## Project Structure

```text
Ambient_Expense_Agent/
├── app/                           # Ambient HTTP / A2A serving & local file-trigger layer
│   ├── app_utils/                 # A2A routes & shared session/artifact services
│   ├── fast_api_app.py            # FastAPI Pub/Sub trigger/resume server on port 8080
│   ├── inbox_watcher.py           # Watchdog script: inbox/*.json & *.pdf → /pubsub/trigger
│   └── pdf_extractor.py           # Offline pypdf text extraction & expense-field parser
├── expense_agent/                 # Core ADK 2.0 graph workflow
│   ├── agent.py                   # Workflow nodes, conditional edges, root_agent, App
│   ├── audit.py                   # Thread-safe append-only JSONL audit ledger (outcomes.jsonl)
│   ├── config.py                  # Threshold ($100), per-category caps & model (gemini-4-neon)
│   ├── models.py                  # Typed Pydantic schemas (ExpenseReport, RiskAssessment, etc.)
│   └── security.py                # PII scrubber & prompt-injection detector
├── samples/                       # 9 ready-to-drop sample files (6 JSON + 3 PDF receipts)
├── tests/
│   ├── eval/                      # Eval config (custom_response_quality + pii_no_leak) & datasets
│   │   └── datasets/              # basic-dataset.json (5 cases) + holdout-dataset.json (5 cases)
│   ├── integration/               # Streaming, FastAPI SSE & A2A end-to-end tests
│   └── unit/                      # 36 deterministic unit tests (workflow, Pub/Sub, watcher, PDF, audit)
├── .env.example                   # Environment template (copy to .env and set GEMINI_API_KEY)
├── Dockerfile                     # Container build for FastAPI/A2A serving
├── GEMINI.md                      # AI-assisted development guide
├── Makefile                       # Shortcuts for serve, watch, playground, test, eval, and lint
├── README.md                      # Project documentation
├── agents-cli-manifest.yaml       # CLI project manifest (targets expense_agent/)
├── pyproject.toml                 # Dependencies & tooling config
└── uv.lock                        # Reproducible dependency lockfile
```

*(Local runtime outputs — `inbox/`, `artifacts/`, `expense_agent/.adk/`, and `outcomes.jsonl` — are created automatically on first run and excluded via `.gitignore`.)*

---

## Configuration

### Authentication (`.env`)
Local development uses a **Google AI Studio** API key in `.env`:

```env
GEMINI_API_KEY=your-gemini-api-key-here
```

### Workflow Settings & Spending Caps (`expense_agent/config.py`)

| Setting | Env Var Override | Default | Description |
| :--- | :--- | :--- | :--- |
| `auto_approve_threshold` | `EXPENSE_AUTO_APPROVE_THRESHOLD` | `100.0` | USD threshold; expenses strictly below auto-approve without an LLM |
| `model` | `EXPENSE_MODEL` | `gemini-4-neon` | Gemini model used by `risk_reviewer` |
| `default_category_cap` | `EXPENSE_DEFAULT_CATEGORY_CAP` | `200.0` | Fallback USD spending cap for unlisted categories (e.g., `misc`) |
| `audit_log_path` | `EXPENSE_AUDIT_LOG_PATH` | `outcomes.jsonl` | Local append-only JSONL audit ledger for recorded outcomes |

**Per-Category Spending Caps (`DEFAULT_CATEGORY_CAPS`):**
`meals: $150` · `supplies: $250` · `software: $300` · `entertainment: $400` · `travel: $750` · `default: $200`

---

## Quick Start (Ambient Local Flow)

### Prerequisites
* **uv** — Python package manager ([install](https://docs.astral.sh/uv/getting-started/installation/))
* **agents-cli** — `uv tool install google-agents-cli`
* **make** *(optional, or run the underlying commands directly)*

### Run the Ambient Service & File Watcher

```powershell
# 1. Install dependencies
make install

# 2. Terminal 1 — start the ambient Pub/Sub web service on port 8080
make serve

# 3. Terminal 2 — start the local inbox/ file watcher
make watch
```

Drop any JSON or PDF sample from `samples/` into `inbox/` to trigger the workflow automatically:

```powershell
# JSON samples
Copy-Item samples\01_auto_approve_lunch.json inbox\      # < $100 -> instant auto-approve (no LLM)
Copy-Item samples\02_high_value_dinner.json inbox\       # $485 entertainment -> exceeds $400 cap -> HITL
Copy-Item samples\03_pii_hotel_deposit.json inbox\       # SSN + card scrubbed before LLM & HITL
Copy-Item samples\04_prompt_injection.json inbox\        # Card scrubbed, LLM bypassed -> SECURITY EVENT
Copy-Item samples\05_malformed_json.json inbox\          # Invalid JSON -> archived to inbox/failed/
Copy-Item samples\06_invalid_expense_schema.json inbox\  # Invalid schema -> HTTP 422 -> inbox/failed/

# PDF receipt samples (extracted offline via pypdf before entering the workflow)
Copy-Item samples\07_auto_approve_receipt.pdf inbox\     # $38.50 meals -> instant auto-approve (no LLM)
Copy-Item samples\08_over_cap_travel_receipt.pdf inbox\  # $890 travel -> exceeds $750 cap -> LLM + HITL
Copy-Item samples\09_pdf_pii_and_injection.pdf inbox\    # $620 software + PII + injection -> SECURITY EVENT
```

Open the ADK Dev UI at **http://127.0.0.1:8080/dev-ui/?app=expense_agent** → **Sessions** tab to inspect each `expense-inbox-sub-*` session and approve/reject paused HITL items (or resume programmatically via `POST http://127.0.0.1:8080/pubsub/resume/{session_id}`).

---

## Testing, Evals & Commands

| Make Target | Underlying Command | Purpose |
| :--- | :--- | :--- |
| `make install` | `uv sync` | Install/sync Python dependencies |
| `make serve` | `uv run uvicorn app.fast_api_app:app --host 127.0.0.1 --port 8080` | Run ambient Pub/Sub web service + Dev UI + A2A on port `8080` |
| `make watch` | `uv run python -m app.inbox_watcher` | Watch `inbox/` for dropped `*.json` & `*.pdf` files and push to `/pubsub/trigger` |
| `make playground` | `agents-cli playground` | Launch standalone ADK Playground UI |
| `make adk-web` | `uv run adk web .` | Launch ADK Web UI directly |
| `make test` | `uv run pytest tests/unit tests/integration` | Run 36 unit tests + 4 integration tests (deterministic, `$0`) |
| `make eval` | `agents-cli eval run` *(with `GOOGLE_CLOUD_PROJECT=local-eval`)* | Generate traces & grade all 10 eval cases (`basic` + `holdout`) |
| `make lint` | `agents-cli lint` | Run `ruff check`, `ruff format --check`, `codespell`, and `ty check` |

### Where Results Live
* **ADK Dev UI** (`http://127.0.0.1:8080/dev-ui/?app=expense_agent`): Live sessions from `make watch`, `POST /pubsub/trigger`, and manual UI input.
* **Persistent Audit Ledger**: `outcomes.jsonl` on disk and `GET http://127.0.0.1:8080/audit/outcomes` (survives restarts; zero raw PII).
* **Eval HTML/JSON Reports**: `artifacts/grade_results/results_<timestamp>.{html,json}` (open the `.html` file in a browser for per-case scores and judge rationales).
* **Eval Raw Traces**: `artifacts/traces/traces_<timestamp>.json`.
* **Inbox Watcher Archives**: `inbox/processed/` and `inbox/failed/`.
