.PHONY: help install serve watch playground adk-web test eval lint

help: ## Show available make targets
	@echo "Available targets:"
	@echo "  make install      Install project dependencies (uv sync)"
	@echo "  make serve        Run the ambient Pub/Sub FastAPI web service on port 8080"
	@echo "  make watch        Watch inbox/ for dropped *.json files and push to /pubsub/trigger"
	@echo "  make playground   Open the ADK Playground web UI for interactive testing"
	@echo "  make adk-web      Launch ADK Web directly (uv run adk web .)"
	@echo "  make test         Run unit and integration tests"
	@echo "  make eval         Run expense-approval eval suite"
	@echo "  make lint         Run code quality checks"

install: ## Install dependencies with uv
	uv sync

serve: ## Run the ambient Pub/Sub FastAPI service on port 8080
	uv run uvicorn app.fast_api_app:app --host 127.0.0.1 --port 8080

watch: ## Watch inbox/ for new JSON expense files and push them as Pub/Sub triggers
	uv run python -m app.inbox_watcher

playground: ## Open the ADK Playground for testing expense_agent
	agents-cli playground

adk-web: ## Open ADK Web UI directly
	uv run adk web .

test: ## Run unit and integration tests
	uv run pytest tests/unit tests/integration

eval: ## Run the evaluation suite (traces + grading)
	uv run python -c "import os, subprocess, sys; os.environ.setdefault('GOOGLE_CLOUD_PROJECT', 'local-eval'); sys.exit(subprocess.call(['agents-cli', 'eval', 'run']))"

lint: ## Run lint and type checks
	agents-cli lint
