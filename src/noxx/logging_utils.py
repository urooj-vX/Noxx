"""Timestamped structured JSONL run logger for Noxx."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from noxx.models import utc_now_iso


class RunLogger:
    """Append-only structured JSONL logger per run and shared history."""

    def __init__(self, logs_dir: Path, run_id: str) -> None:
        self.logs_dir = logs_dir
        self.run_id = run_id
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.run_log_path = self.logs_dir / f"run-{run_id}.jsonl"

    def log(
        self,
        event: str,
        *,
        issue_number: int | None = None,
        role: str | None = None,
        attempt: int | None = None,
        level: str = "INFO",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write one timestamped JSON record to the run log."""
        record: dict[str, Any] = {
            "timestamp": utc_now_iso(),
            "run_id": self.run_id,
            "level": level,
            "event": event,
        }
        if issue_number is not None:
            record["issue_number"] = issue_number
        if role is not None:
            record["role"] = role
        if attempt is not None:
            record["attempt"] = attempt
        if details:
            record["details"] = details

        line = json.dumps(record, sort_keys=True)
        with self.run_log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return record
