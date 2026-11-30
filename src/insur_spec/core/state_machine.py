from __future__ import annotations

import json
import time
from enum import Enum
from pathlib import Path
from typing import Optional, Any
from pydantic import BaseModel, Field


class LifecyclePhase(str, Enum):
    UNINITIALIZED = "UNINITIALIZED"
    INITIALIZED = "INITIALIZED"
    SPECIFIED = "SPECIFIED"
    PLANNED = "PLANNED"
    TASKS_READY = "TASKS_READY"
    IMPLEMENTED = "IMPLEMENTED"
    VERIFIED = "VERIFIED"


class ProjectState(BaseModel):
    current_phase: LifecyclePhase = Field(default=LifecyclePhase.UNINITIALIZED)
    service_name: str = Field(default="")
    constitution_hash: str = Field(default="")
    last_spec_path: Optional[str] = None
    last_plan_path: Optional[str] = None
    last_tasks_path: Optional[str] = None
    last_receipt_path: Optional[str] = None
    active_feature: Optional[str] = None
    features: dict[str, dict[str, Any]] = Field(default_factory=dict)
    consecutive_failures: int = 0
    phase_history: list[dict[str, Any]] = Field(default_factory=list)


class PhaseStateMachine:
    def __init__(self, workspace_root: Path):
        self.workspace_root = workspace_root
        self.state_file = workspace_root / ".insur-spec" / "state.json"
        self.events_file = workspace_root / ".insur-spec" / "events.jsonl"
        self._state = self._load()

    @property
    def current_phase(self) -> LifecyclePhase:
        return self._state.current_phase

    @property
    def state(self) -> ProjectState:
        return self._state

    def _load(self) -> ProjectState:
        if self.state_file.is_file():
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    return ProjectState(**json.load(f))
            except Exception:
                pass
        return ProjectState()

    def save(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(self._state.model_dump(), f, indent=2)

    def emit_event(self, event_type: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Appends an immutable session event to .insur-spec/events.jsonl."""
        self.events_file.parent.mkdir(parents=True, exist_ok=True)
        existing = self.get_events()
        event = {
            "seq": len(existing) + 1,
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event_type": event_type,
            "payload": payload or {},
        }
        with open(self.events_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
        return event

    def get_events(self, after_seq: int = 0) -> list[dict[str, Any]]:
        if not self.events_file.is_file():
            return []
        events: list[dict[str, Any]] = []
        for line in self.events_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if item.get("seq", 0) > after_seq:
                events.append(item)
        return events

    def transition(self, next_phase: LifecyclePhase, details: Optional[dict[str, Any]] = None) -> None:
        entry = {
            "from_phase": self._state.current_phase.value,
            "to_phase": next_phase.value,
            "details": details or {},
        }
        self._state.phase_history.append(entry)
        self._state.current_phase = next_phase
        self.save()
        self.emit_event("phase_transition", entry)
