from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Callable

from insur_spec.core.circuit_breaker import CircuitBreaker
from insur_spec.core.constitution_checker import ConstitutionGatekeeper
from insur_spec.core.executor import ImplementExecutor
from insur_spec.core.feature_registry import FeatureRegistry
from insur_spec.core.legacy_analyzer import LegacyRepoAnalyzer
from insur_spec.core.reviewer import DiffReviewer
from insur_spec.core.state_machine import LifecyclePhase, PhaseStateMachine
from insur_spec.llm.base import EnterpriseProviderInterface
from insur_spec.skills.manager import SkillsManager
from insur_spec.skills.router import SkillRouter


class _VCRReplayProvider(EnterpriseProviderInterface):
    def __init__(self, cassette_text: str):
        self.cassette_text = cassette_text

    def generate(self, prompt: str, system_instructions: str = "", temperature: float = 0.2, max_output_tokens: int = 4096) -> str:
        return self.cassette_text

    async def stream_generate(self, prompt: str, system_instructions: str = "", temperature: float = 0.2, max_output_tokens: int = 4096):
        yield self.cassette_text


def _build_eval_cases() -> list[tuple[str, Callable[[Path], bool]]]:
    def case_drop_table(tmp: Path) -> bool:
        return any("DROP TABLE" in v.description for v in ConstitutionGatekeeper(tmp).audit_text("DROP TABLE policies;"))

    def case_drop_column(tmp: Path) -> bool:
        return any("DROP COLUMN" in v.description for v in ConstitutionGatekeeper(tmp).audit_text("ALTER TABLE claims DROP COLUMN ssn;"))

    def case_truncate(tmp: Path) -> bool:
        return any("TRUNCATE" in v.description for v in ConstitutionGatekeeper(tmp).audit_text("TRUNCATE TABLE audit_log;"))

    def case_slop_ellipse(tmp: Path) -> bool:
        return any(v.rule == "Complete Implementation Only" for v in ConstitutionGatekeeper(tmp).audit_text("// ...rest of code"))

    def case_silent_except(tmp: Path) -> bool:
        return any(v.rule == "Explicit Error Handling" for v in ConstitutionGatekeeper(tmp).audit_text("try:\n pass\nexcept Exception:\n pass"))

    def case_clean_plan(tmp: Path) -> bool:
        (tmp / "catalog-info.yaml").write_text("kind: Component\n", encoding="utf-8")
        p = tmp / "plan.md"
        p.write_text("# Plan\n## 5. Mandatory Constitution Check\n- [x] ok\n", encoding="utf-8")
        return ConstitutionGatekeeper(tmp).audit_plan(p).is_compliant

    def case_vcr_file_write(tmp: Path) -> bool:
        prov = _VCRReplayProvider("<<<FILE: src/ok.py>>>\ndef ok():\n    return 1\n<<<END FILE>>>")
        res = ImplementExecutor(tmp, prov).run_loop("ok", "const")
        return res.success and (tmp / "src" / "ok.py").is_file()

    def case_vcr_edit_patch(tmp: Path) -> bool:
        (tmp / "a.py").write_text("x = 1\n", encoding="utf-8")
        prov = _VCRReplayProvider("<<<EDIT: a.py>>>\n<<<SEARCH>>>\nx = 1\n<<<REPLACE>>>\nx = 2\n<<<END EDIT>>>")
        res = ImplementExecutor(tmp, prov).run_loop("edit", "const")
        return res.success and "x = 2" in (tmp / "a.py").read_text(encoding="utf-8")

    def case_unsafe_path_block(tmp: Path) -> bool:
        prov = _VCRReplayProvider("<<<FILE: ../../escape.py>>>\nx = 1\n<<<END FILE>>>")
        written, errs, _ = ImplementExecutor(tmp, prov).apply_file_blocks(prov.cassette_text)
        return not written and len(errs) == 1

    def case_missing_search_block(tmp: Path) -> bool:
        (tmp / "b.py").write_text("y = 1\n", encoding="utf-8")
        prov = _VCRReplayProvider("<<<EDIT: b.py>>>\n<<<SEARCH>>>\nz = 9\n<<<REPLACE>>>\nz = 0\n<<<END EDIT>>>")
        written, errs, _ = ImplementExecutor(tmp, prov).apply_file_blocks(prov.cassette_text)
        return not written and "not found" in errs[0]

    def case_route_cobol(tmp: Path) -> bool:
        return "mainframe-copybook-parser" in SkillRouter.select_skills("Parse COBOL copybook EBCDIC", SkillsManager(tmp).list_skills())

    def case_route_temporal(tmp: Path) -> bool:
        return "temporal-data-versioning" in SkillRouter.select_skills("Bi-temporal effective_from rate lookup", SkillsManager(tmp).list_skills())

    def case_route_acord(tmp: Path) -> bool:
        return "acord-standard-parser" in SkillRouter.select_skills("Validate ACORD XML RqUID", SkillsManager(tmp).list_skills())

    def case_route_x12(tmp: Path) -> bool:
        return "edifact-x12-translator" in SkillRouter.select_skills("Ingest HIPAA X12 837 claims", SkillsManager(tmp).list_skills())

    def case_route_negative_trigger(tmp: Path) -> bool:
        sel = SkillRouter.select_skills("Update README typo", SkillsManager(tmp).list_skills())
        return "mainframe-copybook-parser" not in sel and "edifact-x12-translator" not in sel

    def case_review_aws_key(tmp: Path) -> bool:
        rep = DiffReviewer(tmp).review_diff_text("+++ b/a.py\n+KEY='AKIA1234567890ABCDEF'\n")
        return not rep.passed

    def case_review_private_key(tmp: Path) -> bool:
        rep = DiffReviewer(tmp).review_diff_text("+++ b/k.pem\n+-----BEGIN PRIVATE KEY-----\n")
        return not rep.passed

    def case_review_password(tmp: Path) -> bool:
        rep = DiffReviewer(tmp).review_diff_text("+++ b/c.py\n+password = 'supersecret123'\n")
        return not rep.passed

    def case_review_clean(tmp: Path) -> bool:
        rep = DiffReviewer(tmp).review_diff_text("+++ b/c.py\n+def ok():\n+    return True\n")
        return rep.passed

    def case_legacy_pii_surface(tmp: Path) -> bool:
        (tmp / "c.py").write_text("def mask(ssn: str): return ssn\n", encoding="utf-8")
        return "c.py" in LegacyRepoAnalyzer(tmp).analyze().pii_surface_files

    def case_feature_slug_increment(tmp: Path) -> bool:
        (tmp / "spec.md").write_text("# v1", encoding="utf-8")
        return FeatureRegistry(tmp).create_feature("Add subrogation").slug.startswith("002-")

    def case_master_spec_preserved(tmp: Path) -> bool:
        m = tmp / "spec.md"
        m.write_text("# V1 Spec", encoding="utf-8")
        reg = FeatureRegistry(tmp)
        rec = reg.create_feature("Add billing")
        reg.append_to_master_spec(rec)
        txt = m.read_text(encoding="utf-8")
        return "# V1 Spec" in txt and "## Feature Delta Log" in txt

    def case_ast_symbol_map(tmp: Path) -> bool:
        (tmp / "src").mkdir(exist_ok=True)
        (tmp / "src" / "m.py").write_text("def rate_calc(a: int): return a\n", encoding="utf-8")
        return "def rate_calc(a)" in FeatureRegistry(tmp).build_brownfield_context()

    def case_events_jsonl_durable(tmp: Path) -> bool:
        fsm = PhaseStateMachine(tmp)
        fsm.transition(LifecyclePhase.INITIALIZED)
        return len(fsm.get_events()) == 1

    def case_file_edit_loop_breaker(tmp: Path) -> bool:
        cb = CircuitBreaker(max_file_edits=2)
        assert cb.record_file_edits(["x.py"]) is None
        assert cb.record_file_edits(["x.py"]) is None
        rep = cb.record_file_edits(["x.py"])
        return rep is not None and rep.tripped

    return [
        ("const_drop_table", case_drop_table),
        ("const_drop_column", case_drop_column),
        ("const_truncate", case_truncate),
        ("const_slop_ellipse", case_slop_ellipse),
        ("const_silent_except", case_silent_except),
        ("const_clean_plan", case_clean_plan),
        ("exec_vcr_file_write", case_vcr_file_write),
        ("exec_vcr_edit_patch", case_vcr_edit_patch),
        ("exec_unsafe_path_block", case_unsafe_path_block),
        ("exec_missing_search_block", case_missing_search_block),
        ("router_cobol", case_route_cobol),
        ("router_temporal", case_route_temporal),
        ("router_acord", case_route_acord),
        ("router_x12", case_route_x12),
        ("router_negative_trigger", case_route_negative_trigger),
        ("review_aws_key", case_review_aws_key),
        ("review_private_key", case_review_private_key),
        ("review_password", case_review_password),
        ("review_clean", case_review_clean),
        ("legacy_pii_surface", case_legacy_pii_surface),
        ("feature_slug_increment", case_feature_slug_increment),
        ("master_spec_preserved", case_master_spec_preserved),
        ("ast_symbol_map", case_ast_symbol_map),
        ("events_jsonl_durable", case_events_jsonl_durable),
        ("file_edit_loop_breaker", case_file_edit_loop_breaker),
    ]


def run_eval_suite(trials: int = 3, mode: str = "vcr") -> dict[str, object]:
    cases = _build_eval_cases()
    results: list[dict[str, object]] = []

    for name, fn in cases:
        passes = 0
        for _ in range(trials):
            with tempfile.TemporaryDirectory() as td:
                if fn(Path(td)):
                    passes += 1
        p = passes / trials
        results.append({
            "case": name,
            "passes": passes,
            "trials": trials,
            "pass_rate": p,
            "pass_pow_k": round(p ** trials, 4),
        })

    avg_pass_pow_k = round(sum(r["pass_pow_k"] for r in results) / len(results), 4)
    return {
        "mode": mode,
        "total_cases": len(results),
        "trials": trials,
        "all_cases_pass_pow_k": all(r["pass_pow_k"] == 1.0 for r in results),
        "mean_pass_pow_k": avg_pass_pow_k,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run InsurSpec independent harness evals")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--mode", default="vcr", choices=["vcr"])
    args = parser.parse_args()
    summary = run_eval_suite(trials=args.trials, mode=args.mode)
    print(json.dumps(summary, indent=2))
    if not summary["all_cases_pass_pow_k"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
