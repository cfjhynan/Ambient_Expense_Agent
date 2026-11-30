"""Local file-system watcher that turns dropped JSON or PDF files into Pub/Sub triggers.

Drop any ``.json`` or digital ``.pdf`` expense file into ``inbox/`` and this watcher
automatically:
1. Extracts expense fields offline (``pypdf`` for ``.pdf``, raw JSON for ``.json``).
2. Wraps the JSON in a standard base64 Cloud Pub/Sub push envelope.
3. POSTs it to ``http://127.0.0.1:8080/pubsub/trigger``.
4. Logs the outcome (or HITL session link) and moves the file to
   ``inbox/processed/`` (or ``inbox/failed/`` on error).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from app.pdf_extractor import extract_expense_from_pdf

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {".json", ".pdf"}

DEFAULT_INBOX_DIR = Path(os.getenv("EXPENSE_INBOX_DIR", "inbox"))
DEFAULT_TRIGGER_URL = os.getenv(
    "EXPENSE_TRIGGER_URL", "http://127.0.0.1:8080/pubsub/trigger"
)
DEFAULT_SUBSCRIPTION = os.getenv(
    "EXPENSE_SUBSCRIPTION", "projects/local-dev/subscriptions/expense-inbox-sub"
)


def build_pubsub_envelope(
    raw_json_bytes: bytes,
    message_id: str,
    subscription: str = DEFAULT_SUBSCRIPTION,
) -> dict[str, Any]:
    """Validate raw JSON bytes and wrap them in a Cloud Pub/Sub push envelope."""
    # Fail fast if the dropped file is not valid JSON
    parsed = json.loads(raw_json_bytes.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(
            f"Expected JSON object in expense file, got {type(parsed).__name__}"
        )

    encoded = base64.b64encode(raw_json_bytes).decode("utf-8")
    return {
        "subscription": subscription,
        "message": {
            "data": encoded,
            "messageId": message_id,
        },
    }


def _move_file(src: Path, dest_dir: Path) -> Path:
    """Move ``src`` into ``dest_dir``, adding a timestamp suffix if a file already exists."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / src.name
    if target.exists():
        stem = src.stem
        suffix = src.suffix
        target = dest_dir / f"{stem}_{int(time.time())}{suffix}"
    shutil.move(str(src), str(target))
    return target


def process_expense_file(
    file_path: Path,
    *,
    trigger_url: str = DEFAULT_TRIGGER_URL,
    subscription: str = DEFAULT_SUBSCRIPTION,
    inbox_dir: Path | None = None,
    post_fn: Callable[..., Any] = requests.post,
) -> dict[str, Any] | None:
    """Read one JSON or PDF file from ``inbox/``, push it to ``/pubsub/trigger``, and archive it."""
    if not file_path.exists() or not file_path.is_file():
        return None
    suffix = file_path.suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        return None

    base_dir = inbox_dir or file_path.parent
    processed_dir = base_dir / "processed"
    failed_dir = base_dir / "failed"

    # Briefly retry reading in case the OS is still flushing a newly copied file
    raw_bytes: bytes = b""
    for attempt in range(3):
        try:
            raw_bytes = file_path.read_bytes()
            if raw_bytes.strip():
                break
        except PermissionError:
            if attempt == 2:
                raise
        time.sleep(0.1)

    try:
        if suffix == ".pdf":
            extracted = extract_expense_from_pdf(file_path)
            payload_bytes = json.dumps(extracted).encode("utf-8")
        else:
            payload_bytes = raw_bytes

        envelope = build_pubsub_envelope(
            payload_bytes,
            message_id=file_path.stem,
            subscription=subscription,
        )
        resp = post_fn(trigger_url, json=envelope, timeout=120)
        if resp.status_code != 200:
            raise RuntimeError(f"Trigger returned HTTP {resp.status_code}: {resp.text}")
        result: dict[str, Any] = resp.json()
    except Exception as exc:
        logger.error("Failed to process '%s': %s", file_path.name, exc)
        if file_path.exists():
            moved = _move_file(file_path, failed_dir)
            logger.info("Moved failed file to %s", moved)
        return None

    moved = _move_file(file_path, processed_dir)
    status = result.get("status")
    session_id = result.get("session_id")
    if status == "awaiting_human_approval":
        logger.warning(
            "HITL PAUSED [%s] -> session_id='%s' | Review at http://127.0.0.1:8080/dev-ui/?app=expense_agent (archived: %s)",
            file_path.name,
            session_id,
            moved,
        )
    else:
        outcome_status = (result.get("outcome") or {}).get("status", status)
        logger.info(
            "COMPLETED [%s] -> status='%s', session_id='%s' (archived: %s)",
            file_path.name,
            outcome_status,
            session_id,
            moved,
        )
    return result


class _InboxEventHandler(FileSystemEventHandler):
    """Watchdog handler that triggers on newly created or moved-in JSON files."""

    def __init__(self, inbox_dir: Path, trigger_url: str, subscription: str) -> None:
        super().__init__()
        self.inbox_dir = inbox_dir.resolve()
        self.trigger_url = trigger_url
        self.subscription = subscription

    def _handle(self, path_str: str) -> None:
        path = Path(path_str).resolve()
        # Only process top-level .json / .pdf files inside inbox/ (ignore processed/ and failed/)
        if (
            path.parent != self.inbox_dir
            or path.suffix.lower() not in SUPPORTED_EXTENSIONS
        ):
            return
        process_expense_file(
            path,
            trigger_url=self.trigger_url,
            subscription=self.subscription,
            inbox_dir=self.inbox_dir,
        )

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._handle(str(event.src_path))

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory and getattr(event, "dest_path", None):
            self._handle(str(event.dest_path))


def run_watcher(
    inbox_dir: Path = DEFAULT_INBOX_DIR,
    trigger_url: str = DEFAULT_TRIGGER_URL,
    subscription: str = DEFAULT_SUBSCRIPTION,
) -> None:
    """Start the blocking file-system watcher on ``inbox_dir``."""
    inbox_dir = inbox_dir.resolve()
    inbox_dir.mkdir(parents=True, exist_ok=True)
    (inbox_dir / "processed").mkdir(exist_ok=True)
    (inbox_dir / "failed").mkdir(exist_ok=True)

    logger.info(
        "Watching '%s' for *.json and *.pdf expense files -> %s (subscription=%s)",
        inbox_dir,
        trigger_url,
        subscription,
    )

    # Sweep any files already sitting in inbox/ before starting the observer
    for existing in sorted(
        p
        for p in inbox_dir.iterdir()
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
    ):
        process_expense_file(
            existing,
            trigger_url=trigger_url,
            subscription=subscription,
            inbox_dir=inbox_dir,
        )

    handler = _InboxEventHandler(inbox_dir, trigger_url, subscription)
    observer = Observer()
    observer.schedule(handler, str(inbox_dir), recursive=False)
    observer.start()
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        logger.info("Stopping inbox watcher...")
    finally:
        observer.stop()
        observer.join()


if __name__ == "__main__":
    run_watcher()
