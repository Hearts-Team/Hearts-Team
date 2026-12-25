"""One bounded, content-free timing summary per browser tool invocation."""

import json
import logging
from collections import Counter
from contextlib import contextmanager
from time import monotonic

from app.core.usage import active_usage

from .verification import REASONS

logger = logging.getLogger("uvicorn.error.hearts.browser")


class BrowserTimings:
    def __init__(self):
        self.started = monotonic()
        self.ms = Counter()
        self.steps = 0
        self.queued_at = None

    @contextmanager
    def measure(self, name: str):
        start = monotonic()
        try:
            yield
        finally:
            self.ms[name] += round((monotonic() - start) * 1000)

    def queue(self, waiting: bool):
        if waiting:
            self.queued_at = monotonic()
        elif self.queued_at is not None:
            self.ms["queue"] += round((monotonic() - self.queued_at) * 1000)
            self.queued_at = None

    def record(self, page: dict):
        # Never forward arbitrary worker data to logs, the model, or run events.
        timings = page.pop("timings_ms", {})
        if isinstance(timings, dict):
            for key in ("setup", "action", "wait", "observe", "capture"):
                value = timings.get(key)
                if type(value) is int and 0 <= value <= 130_000:
                    self.ms[key] += value

    def finish(self, task_id, calls, reason):
        self.queue(False)
        self.ms["total"] = round((monotonic() - self.started) * 1000)
        summary = {
            "event": "browser_use",
            "task_id": str(task_id),
            "steps": self.steps,
            "model_calls": calls,
            "ms": dict(self.ms),
            "reason": reason if reason in REASONS or reason in {None, "cancelled"} else "unknown",
        }
        tracker = active_usage.get()
        if tracker and tracker.task_id == task_id and (parent := tracker.log.parent_call_id):
            summary["run_id"] = str(tracker.run_id)
            summary["parent_call_id"] = str(parent)
        logger.info("%s", json.dumps(summary, separators=(",", ":")))
