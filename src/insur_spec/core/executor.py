from __future__ import annotations

import difflib
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional
from pydantic import BaseModel, Field

from ..llm.base import EnterpriseProviderInterface
from .circuit_breaker import CircuitBreaker, IncidentReport
from .constitution_checker import ConstitutionGatekeeper
from .telemetry import TelemetryTracer


FILE_BLOCK_PATTERN = re.compile(
    r"<<<FILE:\s*(?P<path>[^\n>]+?)>>>\n(?P<content>.*?)\n<<<END FILE>>>",
    re.DOTALL,
)

EDIT_BLOCK_PATTERN = re.compile(
    r"<<<EDIT:\s*(?P<path>[^\n>]+?)>>>\n<<<SEARCH>>>\n(?P<search>.*?)\n<<<REPLACE>>>\n(?P<replace>.*?)\n<<<END EDIT>>>",
    re.DOTALL,
)


class ExecutionResult(BaseModel):
    success: bool
    files_written: list[str] = Field(default_factory=list)
    diffs: list[str] = Field(default_factory=list)
    attempts: int = 0
    incident: Optional[IncidentReport] = None
    message: str = ""


class ImplementExecutor:
    """Executes spec-driven implementation turns guarded by the Constitution, Sandbox, and 5-Strike Breaker."""

    SECRET_ENV_KEYS = (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "INSURSPEC_SIGNING_KEY",
    )

    def __init__(
        self,
        workspace_root: Path,
        provider: EnterpriseProviderInterface,
        max_strikes: int = CircuitBreaker.MAX_STRIKES,
        sandbox_mode: str = "host",
    ):
        self.workspace_root = workspace_root.resolve()
        self.provider = provider
        self.gatekeeper = ConstitutionGatekeeper(self.workspace_root)
        self.breaker = CircuitBreaker(max_strikes=max_strikes)
        self.tracer = TelemetryTracer(self.workspace_root)
        self.sandbox_mode = sandbox_mode

    def _safe_resolve(self, rel_path: str) -> Optional[Path]:
        cleaned = rel_path.strip().lstrip("/\\")
        target = (self.workspace_root / cleaned).resolve()
        try:
            target.relative_to(self.workspace_root)
            return target
        except ValueError:
            return None

    def _write_or_preview(
        self,
        rel_path: str,
        new_content: str,
        dry_run: bool,
        diffs: list[str],
    ) -> Optional[str]:
        target = self._safe_resolve(rel_path)
        if target is None:
            return f"Blocked unsafe path outside workspace: {rel_path}"

        violations = self.gatekeeper.audit_text(new_content, source_name=rel_path)
        blockers = [v for v in violations if v.severity == "BLOCKER"]
        if blockers:
            msgs = "; ".join(f"{b.article}: {b.description}" for b in blockers)
            return f"Constitution blocked write to {rel_path}: {msgs}"

        old_lines = target.read_text(encoding="utf-8").splitlines(keepends=True) if target.is_file() else []
        new_lines = new_content.splitlines(keepends=True)
        diff_text = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{rel_path}", tofile=f"b/{rel_path}"))
        if diff_text:
            diffs.append(diff_text)

        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new_content, encoding="utf-8")
        return None

    def apply_file_blocks(
        self,
        llm_output: str,
        dry_run: bool = False,
    ) -> tuple[list[str], list[str], list[str]]:
        """Parses <<<FILE>>> and <<<EDIT>>> blocks, audits against Constitution, and writes or previews."""
        written: list[str] = []
        errors: list[str] = []
        diffs: list[str] = []

        for match in FILE_BLOCK_PATTERN.finditer(llm_output):
            rel_path = match.group("path").strip()
            content = match.group("content")
            err = self._write_or_preview(rel_path, content, dry_run, diffs)
            if err:
                errors.append(err)
            else:
                written.append(rel_path)

        for match in EDIT_BLOCK_PATTERN.finditer(llm_output):
            rel_path = match.group("path").strip()
            search = match.group("search")
            replace = match.group("replace")
            target = self._safe_resolve(rel_path)
            if target is None or not target.is_file():
                errors.append(f"Cannot apply <<<EDIT>>> to missing or unsafe path: {rel_path}")
                continue
            existing = target.read_text(encoding="utf-8")
            if search not in existing:
                errors.append(f"<<<SEARCH>>> block not found in {rel_path}")
                continue
            patched = existing.replace(search, replace, 1)
            err = self._write_or_preview(rel_path, patched, dry_run, diffs)
            if err:
                errors.append(err)
            else:
                written.append(rel_path)

        return written, errors, diffs

    def _offload_large_log(self, attempt: int, raw_log: str) -> str:
        """Offloads large logs (>100 lines) to .insur-spec/logs/ and returns a bounded pointer."""
        lines = raw_log.strip().splitlines()
        if len(lines) <= CircuitBreaker.MAX_LOG_LINES:
            return raw_log
        log_dir = self.workspace_root / ".insur-spec" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"attempt_{attempt}.log"
        log_file.write_text(raw_log, encoding="utf-8")
        preview = CircuitBreaker.truncate_log(raw_log)
        return f"{preview}\n\n[Full log offloaded to .insur-spec/logs/attempt_{attempt}.log]"

    def run_loop(
        self,
        tasks_markdown: str,
        system_instructions: str,
        verify_fn: Optional[Callable[[], tuple[bool, str]]] = None,
        dry_run: bool = False,
        active_skills: Optional[list[str]] = None,
        workflow_name: str = "implement",
    ) -> ExecutionResult:
        """Runs up to max_strikes implementation + verification turns."""
        files_written: list[str] = []
        all_diffs: list[str] = []
        feedback = ""

        span_meta = {
            "dry_run": dry_run,
            "sandbox_mode": self.sandbox_mode,
            "insur_spec.workflow": workflow_name,
            "insur_spec.skills": list(active_skills or []),
            "insur_spec.input": TelemetryTracer.preview(tasks_markdown),
        }
        with self.tracer.span("invoke_agent", span_meta) as span_attrs:
            for attempt in range(1, self.breaker.max_strikes + 1):
                prompt = (
                    "Implement the following tasks strictly according to the Governing Constitution and active skills.\n"
                    "For new files use:\n"
                    "<<<FILE: relative/path/to/file.py>>>\n<complete file content>\n<<<END FILE>>>\n"
                    "For targeted edits to existing files use:\n"
                    "<<<EDIT: relative/path/to/file.py>>>\n<<<SEARCH>>>\n<exact lines>\n<<<REPLACE>>>\n<updated lines>\n<<<END EDIT>>>\n\n"
                    f"## Tasks\n{tasks_markdown}\n"
                )
                if feedback:
                    prompt += f"\n## Previous Attempt Failure (Fix Required)\n{feedback}\n"

                with self.tracer.span(
                    "chat",
                    {
                        "attempt": attempt,
                        "insur_spec.workflow": workflow_name,
                        "insur_spec.skills": list(active_skills or []),
                        "gen_ai.prompt.preview": TelemetryTracer.preview(prompt),
                    },
                ) as chat_attrs:
                    llm_response = self.provider.generate(
                        prompt=prompt,
                        system_instructions=system_instructions,
                    )
                    chat_attrs["gen_ai.completion.preview"] = TelemetryTracer.preview(llm_response)

                with self.tracer.span("execute_tool", {"tool": "apply_file_blocks", "attempt": attempt}) as apply_attrs:
                    written, write_errors, diffs = self.apply_file_blocks(llm_response, dry_run=dry_run)
                    apply_attrs["files_written"] = written
                    apply_attrs["write_errors"] = write_errors
                    apply_attrs["diff_count"] = len(diffs)
                files_written.extend(w for w in written if w not in files_written)
                all_diffs.extend(diffs)

                if not dry_run and written:
                    loop_incident = self.breaker.record_file_edits(written)
                    if loop_incident is not None:
                        span_attrs["attempts"] = attempt
                        span_attrs["insur_spec.output"] = "Per-file edit loop detector tripped."
                        return ExecutionResult(
                            success=False,
                            files_written=files_written,
                            diffs=all_diffs,
                            attempts=attempt,
                            incident=loop_incident,
                            message="Per-file edit loop detector tripped.",
                        )

                if write_errors:
                    err_msg = "\n".join(write_errors)
                    incident = self.breaker.record_failure(err_msg, remedy_attempted=f"LLM synthesis attempt {attempt}")
                    if incident.tripped:
                        span_attrs["attempts"] = attempt
                        span_attrs["insur_spec.output"] = "5-Strike Circuit Breaker tripped due to repeated Constitutional/write violations."
                        return ExecutionResult(
                            success=False,
                            files_written=files_written,
                            diffs=all_diffs,
                            attempts=attempt,
                            incident=incident,
                            message="5-Strike Circuit Breaker tripped due to repeated Constitutional/write violations.",
                        )
                    feedback = incident.last_error_sample
                    continue

                if verify_fn is not None and not dry_run:
                    with self.tracer.span("execute_tool", {"tool": "verify_fn", "attempt": attempt}) as verify_attrs:
                        ok, verify_output = verify_fn()
                        verify_attrs["verify_ok"] = ok
                        verify_attrs["verify_output"] = TelemetryTracer.preview(verify_output)
                    if not ok:
                        bounded = self._offload_large_log(attempt, verify_output)
                        incident = self.breaker.record_failure(bounded, remedy_attempted=f"Verification attempt {attempt}")
                        if incident.tripped:
                            span_attrs["attempts"] = attempt
                            span_attrs["insur_spec.output"] = "5-Strike Circuit Breaker tripped during verification."
                            return ExecutionResult(
                                success=False,
                                files_written=files_written,
                                diffs=all_diffs,
                                attempts=attempt,
                                incident=incident,
                                message="5-Strike Circuit Breaker tripped during verification.",
                            )
                        feedback = incident.last_error_sample
                        continue

                self.breaker.record_success()
                span_attrs["attempts"] = attempt
                mode_note = " (dry-run preview)" if dry_run else ""
                msg = f"Implementation verified in {attempt} attempt(s){mode_note}."
                span_attrs["insur_spec.output"] = f"files={files_written}, {msg}"
                return ExecutionResult(
                    success=True,
                    files_written=files_written,
                    diffs=all_diffs,
                    attempts=attempt,
                    message=msg,
                )

            span_attrs["attempts"] = self.breaker.max_strikes
            span_attrs["insur_spec.output"] = "Max attempts exhausted."
            return ExecutionResult(
                success=False,
                files_written=files_written,
                diffs=all_diffs,
                attempts=self.breaker.max_strikes,
                message="Max attempts exhausted.",
            )

    @classmethod
    def sanitized_env(cls) -> dict[str, str]:
        """Returns a copy of os.environ with sensitive API/signing secrets stripped."""
        return {k: v for k, v in os.environ.items() if k not in cls.SECRET_ENV_KEYS}

    @classmethod
    def build_sandboxed_command(cls, command: list[str], cwd: Path, sandbox_mode: str = "host") -> list[str]:
        if sandbox_mode == "docker":
            return [
                "docker", "run", "--rm", "--network=none", "--memory=512m", "--cpus=1",
                "-v", f"{cwd}:/workspace", "-w", "/workspace", "python:3.11-slim", *command,
            ]
        if sandbox_mode == "bubblewrap":
            return [
                "bwrap", "--ro-bind", "/", "/", "--bind", str(cwd), str(cwd),
                "--unshare-net", "--die-with-parent", *command,
            ]
        return command

    @classmethod
    def run_shell_check(cls, command: list[str], cwd: Path, sandbox_mode: str = "host") -> tuple[bool, str]:
        """Executes a verification command with secret-stripped env and optional container/OS sandbox."""
        final_cmd = cls.build_sandboxed_command(command, cwd, sandbox_mode=sandbox_mode)
        try:
            proc = subprocess.run(
                final_cmd,
                cwd=str(cwd),
                env=cls.sanitized_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            return proc.returncode == 0, combined.strip()
        except Exception as e:
            return False, str(e)
