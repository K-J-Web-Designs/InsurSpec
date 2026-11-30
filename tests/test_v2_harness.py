from pathlib import Path

from evals.harness_eval import run_eval_suite
from insur_spec.core.circuit_breaker import CircuitBreaker
from insur_spec.core.executor import ImplementExecutor
from insur_spec.core.state_machine import LifecyclePhase, PhaseStateMachine
from insur_spec.core.telemetry import TelemetryTracer
from insur_spec.llm.switchboard import LLMSwitchboard


def test_telemetry_tracer_and_durable_events(tmp_path: Path):
    tracer = TelemetryTracer(tmp_path)
    with tracer.span("invoke_agent", {"gen_ai.request.model": "gemini-3.8-flash"}):
        pass
    spans = tracer.read_spans()
    assert len(spans) == 1
    assert spans[0]["name"] == "invoke_agent"
    assert spans[0]["status"] == "OK"

    fsm = PhaseStateMachine(tmp_path)
    fsm.transition(LifecyclePhase.INITIALIZED, {"service": "claims"})
    fsm.transition(LifecyclePhase.SPECIFIED, {"directive": "fnol"})
    events = fsm.get_events()
    assert len(events) == 2
    assert events[1]["seq"] == 2
    assert events[1]["payload"]["to_phase"] == "SPECIFIED"


def test_circuit_breaker_file_loop_and_finops_caps():
    cb = CircuitBreaker(max_file_edits=2, max_tokens=100, max_cost_usd=0.05)
    assert cb.record_file_edits(["src/app.py"]) is None
    assert cb.record_file_edits(["src/app.py"]) is None
    loop_inc = cb.record_file_edits(["src/app.py"])
    assert loop_inc is not None
    assert loop_inc.tripped is True
    assert loop_inc.error_hash == "file-loop"

    assert cb.record_usage(40, 20, 0.01) is None
    fin_inc = cb.record_usage(50, 10, 0.05)
    assert fin_inc is not None
    assert fin_inc.tripped is True
    assert fin_inc.error_hash == "finops-cap"


def test_switchboard_tier_routing_and_sandbox_isolation(tmp_path: Path, monkeypatch):
    frontier = LLMSwitchboard.get_provider("gemini", tier="frontier")
    assert frontier.model_name == "gemini-3.8-pro"
    fast = LLMSwitchboard.get_provider("gemini", tier="fast")
    assert fast.model_name == "gemini-3.8-flash"

    monkeypatch.setenv("GEMINI_API_KEY", "secret-test-key")
    clean_env = ImplementExecutor.sanitized_env()
    assert "GEMINI_API_KEY" not in clean_env

    docker_cmd = ImplementExecutor.build_sandboxed_command(["pytest"], tmp_path, sandbox_mode="docker")
    assert docker_cmd[0] == "docker"
    assert "--network=none" in docker_cmd

    bwrap_cmd = ImplementExecutor.build_sandboxed_command(["pytest"], tmp_path, sandbox_mode="bubblewrap")
    assert bwrap_cmd[0] == "bwrap"
    assert "--unshare-net" in bwrap_cmd


def test_vcr_eval_suite_25_cases_pass_pow_3():
    summary = run_eval_suite(trials=3, mode="vcr")
    assert summary["total_cases"] == 25
    assert summary["all_cases_pass_pow_k"] is True
    assert summary["mean_pass_pow_k"] == 1.0
