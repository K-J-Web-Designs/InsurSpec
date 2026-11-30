from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional


_SECRET_REDACT_PATTERNS = (
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(api[_-]?key|password|secret|token)\s*[:=]\s*['\"]?[^\s'\"]+"),
)


class TelemetryTracer:
    """Emits OpenTelemetry GenAI semantic-convention spans to .insur-spec/traces/spans.jsonl."""

    def __init__(self, workspace_root: Path):
        self.workspace_root = workspace_root.resolve()
        self.trace_file = self.workspace_root / ".insur-spec" / "traces" / "spans.jsonl"

    @staticmethod
    def preview(text: str, max_chars: int = 240) -> str:
        """Returns a single-line, secret-redacted, bounded preview for trace I/O."""
        if not text:
            return ""
        redacted = text
        for pat in _SECRET_REDACT_PATTERNS:
            redacted = pat.sub("[REDACTED]", redacted)
        collapsed = " ".join(redacted.split())
        if len(collapsed) <= max_chars:
            return collapsed
        return collapsed[: max_chars - 3] + "..."

    @contextmanager
    def span(
        self,
        name: str,
        attributes: Optional[dict[str, Any]] = None,
    ) -> Iterator[dict[str, Any]]:
        start = time.perf_counter()
        attrs: dict[str, Any] = dict(attributes or {})
        record: dict[str, Any] = {
            "name": name,
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "attributes": attrs,
            "status": "OK",
        }
        try:
            yield attrs
        except Exception as exc:
            record["status"] = "ERROR"
            attrs["error.message"] = str(exc)
            raise
        finally:
            record["duration_ms"] = round((time.perf_counter() - start) * 1000, 2)
            self._write_span(record)

    def _write_span(self, record: dict[str, Any]) -> None:
        self.trace_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.trace_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def read_spans(self) -> list[dict[str, Any]]:
        if not self.trace_file.is_file():
            return []
        spans: list[dict[str, Any]] = []
        for line in self.trace_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                spans.append(json.loads(line))
        return spans
