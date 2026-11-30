from __future__ import annotations

import hashlib
from typing import Optional
from pydantic import BaseModel, Field


class IncidentReport(BaseModel):
    tripped: bool = False
    strike_count: int = 0
    error_hash: str = ""
    last_error_sample: str = ""
    attempted_remedies: list[str] = Field(default_factory=list)
    suggested_human_actions: list[str] = Field(default_factory=list)


class CircuitBreaker:
    """Enforces Article VIII: 5-Strike Circuit Breaker, File-Edit Loop Detection & FinOps Caps."""

    MAX_STRIKES = 5
    MAX_FILE_EDITS = 4
    DIAGNOSIS_SHIFT_STRIKE = 3
    MAX_LOG_LINES = 100

    def __init__(
        self,
        max_strikes: int = MAX_STRIKES,
        max_file_edits: int = MAX_FILE_EDITS,
        max_tokens: Optional[int] = None,
        max_cost_usd: Optional[float] = None,
    ):
        self.max_strikes = max_strikes
        self.max_file_edits = max_file_edits
        self.max_tokens = max_tokens
        self.max_cost_usd = max_cost_usd
        self.strike_count = 0
        self.last_error_signature = ""
        self.history: list[str] = []
        self.file_edit_counts: dict[str, int] = {}
        self.total_tokens: int = 0
        self.total_cost_usd: float = 0.0

    def compute_signature(self, error_text: str) -> str:
        # Normalize whitespace and numbers to capture semantic error shape
        cleaned = " ".join(error_text.strip().split())[:500]
        return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]

    def record_failure(self, error_message: str, remedy_attempted: str = "") -> IncidentReport:
        sig = self.compute_signature(error_message)
        truncated_error = self.truncate_log(error_message)

        if sig == self.last_error_signature:
            self.strike_count += 1
        else:
            self.strike_count = 1
            self.last_error_signature = sig

        self.history.append(remedy_attempted or f"Attempt {self.strike_count} on error {sig}")

        if self.strike_count >= self.max_strikes:
            return IncidentReport(
                tripped=True,
                strike_count=self.strike_count,
                error_hash=sig,
                last_error_sample=truncated_error,
                attempted_remedies=self.history[-self.max_strikes:],
                suggested_human_actions=[
                    "Check external dependency or network boundary (database connection, API gateway).",
                    "Verify compiler / typing mismatch that cannot be deduced autonomously.",
                    "Review git diff to roll back recent circular edits.",
                ],
            )

        return IncidentReport(
            tripped=False,
            strike_count=self.strike_count,
            error_hash=sig,
            last_error_sample=truncated_error,
            attempted_remedies=self.history[-3:],
            suggested_human_actions=[],
        )

    def record_file_edits(self, file_paths: list[str]) -> Optional[IncidentReport]:
        """Trips if the same file is edited repeatedly beyond max_file_edits in a single loop."""
        for path in file_paths:
            self.file_edit_counts[path] = self.file_edit_counts.get(path, 0) + 1
            if self.file_edit_counts[path] > self.max_file_edits:
                return IncidentReport(
                    tripped=True,
                    strike_count=self.file_edit_counts[path],
                    error_hash="file-loop",
                    last_error_sample=f"File '{path}' edited {self.file_edit_counts[path]} times (limit: {self.max_file_edits}).",
                    attempted_remedies=self.history[-self.max_strikes:],
                    suggested_human_actions=[
                        f"Inspect '{path}' for circular edits and clarify requirements.",
                        "Run `insur-spec grill` or split the task into smaller units.",
                    ],
                )
        return None

    def record_usage(self, input_tokens: int, output_tokens: int, cost_usd: float = 0.0) -> Optional[IncidentReport]:
        """Trips if cumulative session token or FinOps dollar budgets are exceeded."""
        self.total_tokens += input_tokens + output_tokens
        self.total_cost_usd += cost_usd
        over_tokens = self.max_tokens is not None and self.total_tokens > self.max_tokens
        over_cost = self.max_cost_usd is not None and self.total_cost_usd > self.max_cost_usd
        if over_tokens or over_cost:
            return IncidentReport(
                tripped=True,
                strike_count=self.strike_count,
                error_hash="finops-cap",
                last_error_sample=f"FinOps budget exceeded (tokens={self.total_tokens}, cost_usd=${self.total_cost_usd:.4f}).",
                attempted_remedies=self.history[-3:],
                suggested_human_actions=["Increase FinOps budget or switch to 'fast' model tier."],
            )
        return None

    def record_success(self) -> None:
        self.strike_count = 0
        self.last_error_signature = ""
        self.history.clear()
        self.file_edit_counts.clear()

    @classmethod
    def truncate_log(cls, raw_log: str, max_lines: int = MAX_LOG_LINES) -> str:
        """Enforces token budget by capping logs to max_lines lines."""
        lines = raw_log.strip().splitlines()
        if len(lines) <= max_lines:
            return raw_log
        
        half = max_lines // 2
        head = "\n".join(lines[:half])
        tail = "\n".join(lines[-half:])
        omitted = len(lines) - max_lines
        return f"{head}\n\n[... {omitted} lines truncated by InsurSpec Token Governor ...]\n\n{tail}"
