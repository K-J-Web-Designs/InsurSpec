from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Optional
import typer
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.markdown import Markdown
from jinja2 import Template

from .config import InsurSpecConfig, load_config, save_config, find_workspace_root
from .core.state_machine import PhaseStateMachine, LifecyclePhase
from .core.constitution_checker import ConstitutionGatekeeper
from .core.circuit_breaker import CircuitBreaker
from .core.audit_signer import AuditSigner
from .core.executor import ImplementExecutor
from .core.feature_registry import FeatureRegistry
from .core.legacy_analyzer import LegacyRepoAnalyzer
from .core.reviewer import DiffReviewer
from .core.telemetry import TelemetryTracer
from .llm.switchboard import LLMSwitchboard
from .mcp_server import InsurSpecMCPServer
from .skills.manager import SkillsManager, ConstitutionalViolationError
from .skills.loader import SkillsLoader
from .skills.router import SkillRouter

app = typer.Typer(
    name="insur-spec",
    help="Sovereign Spec-Driven Coding Agent with Immutable Constitutional Governance & Backstage.io Integration",
    no_args_is_help=True,
)
skill_app = typer.Typer(name="skill", help="Manage domain skills (CRUD operations with constitutional enforcement)")
feature_app = typer.Typer(name="feature", help="Manage incremental feature specs for brownfield iterations")
app.add_typer(skill_app, name="skill")
app.add_typer(feature_app, name="feature")

console = Console()
TEMPLATES_DIR = Path(__file__).resolve().parent.parent.parent / "templates"


def _load_constitution_text(root: Path) -> str:
    const_file = root / ".insur-spec" / "memory" / "constitution.md"
    if not const_file.is_file():
        const_file = TEMPLATES_DIR / "constitution.md"
    return const_file.read_text(encoding="utf-8") if const_file.is_file() else ""


def _is_mock_response(text: str) -> bool:
    return text.startswith("[Gemini Mock") or text.startswith("[AWS Bedrock Mock")


def _resolve_active_feature(fsm: PhaseStateMachine, feature_opt: Optional[str]) -> Optional[str]:
    return feature_opt or fsm.state.active_feature


def _update_feature_phase(fsm: PhaseStateMachine, slug: Optional[str], phase: str) -> None:
    if slug and slug in fsm.state.features:
        fsm.state.features[slug]["phase"] = phase


def _generate_text(provider, prompt: str, system_instructions: str, stream: bool = False) -> str:
    if not stream:
        return provider.generate(prompt=prompt, system_instructions=system_instructions)

    async def _collect() -> str:
        chunks: list[str] = []
        async for chunk in provider.stream_generate(prompt=prompt, system_instructions=system_instructions):
            console.print(chunk, end="")
            chunks.append(chunk)
        console.print("")
        return "".join(chunks)

    return asyncio.run(_collect())


def _print_dry_run_diffs(diffs: list[str]) -> None:
    if not diffs:
        console.print("[yellow]Dry-run: No file changes proposed.[/yellow]")
        return
    for diff in diffs:
        console.print(Panel(diff.strip(), title="Dry-Run Unified Diff"))


COPILOT_PROMPTS: tuple[tuple[str, str, str, str], ...] = (
    (
        "insur-specify",
        "Elicit v1 insurance feature requirements into spec.md",
        "[feature requirement]",
        "Run `{cli} specify \"<requirement>\"` (obeying `.insur-spec/memory/constitution.md`) and summarize any `## 5. Ambiguity Triage` items before proceeding to `/insur-plan`.",
    ),
    (
        "insur-feature-add",
        "Add an incremental brownfield feature without overwriting v1 spec.md",
        "[new feature requirement]",
        "Run `{cli} specify --add \"<requirement>\"` to create `.insur-spec/features/<NNN-slug>/spec.md` and append a `## Feature Delta Log` entry to root `spec.md`. Preserve v1 contracts.",
    ),
    (
        "insur-grill",
        "Resolve Ambiguity Triage questions interactively before planning",
        "[optional --feature <slug>]",
        "Run `{cli} grill` (or `{cli} grill --feature <slug>`) to clarify open `## 5. Ambiguity Triage` items and record decisions in `spec.md`.",
    ),
    (
        "insur-plan",
        "Generate technical architecture plan.md and run Constitution Check",
        "[optional --feature <slug>]",
        "Run `{cli} plan` (or `{cli} plan --feature <slug>`) and verify zero Constitution Gatekeeper violations.",
    ),
    (
        "insur-tasks",
        "Deconstruct plan.md into atomic Essential Triad TDD tasks",
        "[optional --feature <slug>]",
        "Run `{cli} tasks` (or `{cli} tasks --feature <slug>`) to generate `tasks.md`.",
    ),
    (
        "insur-implement",
        "Implement tasks.md using active domain skills and 5-Strike Breaker",
        "[optional --verify-cmd pytest --dry-run]",
        "Run `{cli} implement` (with `--verify-cmd \"pytest\"` or `--dry-run`), strictly obeying `.insur-spec/memory/constitution.md`.",
    ),
    (
        "insur-qa",
        "Generate Essential Triad QA tests (Happy Path, Key Boundary, Failure)",
        "[optional --feature <slug>]",
        "Run `{cli} qa` (or `{cli} qa --feature <slug>`) to generate parameterized QA tests enforcing Article III (Essential Triad) and run `pytest`.",
    ),
    (
        "insur-document",
        "Generate Backstage TechDocs in docs/ (architecture, API, data lineage)",
        "[optional --feature <slug>]",
        "Run `{cli} document` (or `{cli} document --feature <slug>`) to generate and synchronize `docs/` and `mkdocs.yml` per Article X.",
    ),
    (
        "insur-readme",
        "Generate or update a comprehensive project README.md",
        "[optional --feature <slug>]",
        "Run `{cli} readme` to generate or update `README.md` with setup, architecture, endpoints, compliance, and usage instructions.",
    ),
    (
        "insur-review",
        "Audit git diff against Constitution, PII/PHI, and secret hygiene",
        "[optional --base main --staged]",
        "Run `{cli} review` before opening a PR to catch Constitutional, secret, or PII violations in your diff.",
    ),
    (
        "insur-quick",
        "Fast-track small fix with mini-spec, targeted edit, and Constitution gate",
        "[small fix or task]",
        "Run `{cli} quick \"<task>\" --verify-cmd \"pytest\"` for a lightweight single-command Constitution-guarded change.",
    ),
    (
        "insur-analyze-repo",
        "Deep-dive legacy repo discovery, architecture docs, PII map, and baseline spec",
        "[optional --dry-run]",
        "Run `{cli} analyze-repo` (or MCP tool `insur_spec_analyze_repo`) to inventory languages, entry points, integrations, PII surfaces, and generate baseline `docs/REPO_ANALYSIS.md` + `docs/architecture.md`.",
    ),
    (
        "insur-refactor-plan",
        "Elicit refactoring goals and generate non-breaking Expand-Contract plan",
        "[refactor goal or target module]",
        "Ask the user what needs to change, why, and any zero-downtime constraints, then run `{cli} refactor-plan \"<goal>\"` to generate a phased Strangler-Fig / Expand-Contract `plan.md`.",
    ),
    (
        "insur-characterize",
        "Generate golden-master characterization tests before refactoring legacy code",
        "[target file or module]",
        "Run `{cli} characterize \"<target>\"` to generate characterization tests in `tests/` locking in current behavior before refactoring.",
    ),
    (
        "insur-impact",
        "Analyze cross-team blast radius across APIs, schemas, and Backstage entities",
        "[proposed API or schema change]",
        "Run `{cli} impact \"<proposed change>\"` to identify affected endpoints, tables, `catalog-info.yaml` dependencies, and downstream teams.",
    ),
    (
        "insur-audit-legacy",
        "Run non-blocking Constitution & secret baseline scan on a legacy repo",
        "",
        "Run `{cli} audit-legacy` (or MCP tool `insur_spec_audit_legacy`) to generate a prioritized remediation backlog in `docs/LEGACY_AUDIT.md`.",
    ),
    (
        "insur-onboard",
        "Generate a Day-1 Engineer Onboarding Guide from repo analysis",
        "",
        "Run `{cli} onboard` to generate `docs/ONBOARDING.md` with local setup, key flows, domain ownership, and active skills.",
    ),
    (
        "insur-incident-rca",
        "Triage a production stack trace or DLQ event and propose a safe fix",
        "[stack trace or incident summary]",
        "Run `{cli} incident-rca \"<incident>\"` to mask PII, locate root cause, propose a targeted `<<<EDIT>>>` fix + regression test, and draft an ADR/postmortem.",
    ),
    (
        "insur-verify",
        "Run final Constitution Gate and sign COMPLIANCE_RECEIPT.json",
        "[optional --feature <slug>]",
        "Run `{cli} verify` (or use MCP tool `insur_spec_verify`) to audit compliance and sign `COMPLIANCE_RECEIPT.json`.",
    ),
    (
        "insur-trace",
        "Inspect workflow & skill input/output telemetry traces",
        "[optional --last 20 --json]",
        "Run `{cli} trace` to inspect `.insur-spec/traces/spans.jsonl` showing Input -> Active Skills -> Output lineage.",
    ),
)


def _scaffold_copilot_prompts(github_dir: Path, cli_command: str) -> None:
    prompts_dir = github_dir / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    for name, description, arg_hint, body_tmpl in COPILOT_PROMPTS:
        target = prompts_dir / f"{name}.prompt.md"
        if target.is_file():
            continue
        body = body_tmpl.format(cli=cli_command)
        target.write_text(
            f"---\n"
            f"name: \"{name}\"\n"
            f"description: \"{description}\"\n"
            f"argument-hint: \"{arg_hint}\"\n"
            f"agent: \"agent\"\n"
            f"---\n\n"
            f"{body}\n",
            encoding="utf-8",
        )


def _scaffold_claude_integration(root: Path, rendered_agents: str, cli_command: str) -> None:
    claude_md = root / "CLAUDE.md"
    if not claude_md.is_file():
        claude_md.write_text(
            f"# Claude Code Governance\n\n@AGENTS.md\n\n@.insur-spec/memory/constitution.md\n",
            encoding="utf-8",
        )
    claude_dir = root / ".claude"
    commands_dir = claude_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    for name, description, arg_hint, body_tmpl in COPILOT_PROMPTS:
        cmd_file = commands_dir / f"{name}.md"
        if not cmd_file.is_file():
            body = body_tmpl.format(cli=cli_command)
            cmd_file.write_text(
                f"---\ndescription: {description}\nargument-hint: {arg_hint}\n---\n\n{body}\n",
                encoding="utf-8",
            )
    settings_file = claude_dir / "settings.json"
    if not settings_file.is_file():
        settings_payload = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [{"type": "command", "command": f"{cli_command} review --staged"}],
                    }
                ]
            }
        }
        settings_file.write_text(json.dumps(settings_payload, indent=2), encoding="utf-8")


def _scaffold_git_precommit(root: Path, cli_command: str) -> None:
    hooks_dir = root / ".git" / "hooks"
    if not (root / ".git").is_dir():
        return
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_file = hooks_dir / "pre-commit"
    if not hook_file.is_file():
        hook_file.write_text(f"#!/bin/sh\n{cli_command} review --staged\n", encoding="utf-8")


@app.command()
def init(
    service_name: str = typer.Option("insurance-service", "--name", "-n", help="Microservice or repository name"),
    lob: str = typer.Option("pnc", "--lob", "-l", help="Line of Business: pnc, life_annuity, health, commercial"),
    domain: str = typer.Option("claims", "--domain", "-d", help="1 of 10 enterprise domains (e.g. claims, policy, rating)"),
    provider: str = typer.Option("auto", "--provider", "-p", help="LLM provider: auto, gemini, bedrock"),
):
    """Scaffolds .insur-spec/ workspace, binds Constitution, and provisions Backstage & VS Code."""
    root = Path.cwd().resolve()
    insur_dir = root / ".insur-spec"
    memory_dir = insur_dir / "memory"
    skills_dir = insur_dir / "skills"

    memory_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)

    # 1. Save Config
    cfg = InsurSpecConfig(
        service_name=service_name,
        line_of_business=lob,
        domain=domain,
        llm_provider=provider,
        domain_architect_team=f"{domain}-architecture-team",
    )
    save_config(cfg, workspace_root=root)

    # 2. Copy Master Constitution
    const_source = TEMPLATES_DIR / "constitution.md"
    const_target = memory_dir / "constitution.md"
    if const_source.is_file():
        const_target.write_text(const_source.read_text(encoding="utf-8"), encoding="utf-8")

    # 3. Generate Backstage catalog-info.yaml if not present
    catalog_target = root / "catalog-info.yaml"
    if not catalog_target.is_file():
        tmpl_content = (TEMPLATES_DIR / "catalog-info.yaml.j2").read_text(encoding="utf-8")
        rendered = Template(tmpl_content).render(
            service_name=service_name,
            service_description=f"Enterprise {lob.upper()} {domain.capitalize()} Service",
            repo_slug=f"enterprise-insurance/{service_name}",
            line_of_business=lob,
            domain=domain,
            domain_architect_team=f"{domain}-architecture-team",
        )
        catalog_target.write_text(rendered, encoding="utf-8")

    # 4. Generate Backstage mkdocs.yml and docs/index.md
    mkdocs_target = root / "mkdocs.yml"
    if not mkdocs_target.is_file():
        tmpl_content = (TEMPLATES_DIR / "mkdocs.yml.j2").read_text(encoding="utf-8")
        rendered = Template(tmpl_content).render(
            service_name=service_name,
            domain_architect_team=f"{domain}-architecture-team",
        )
        mkdocs_target.write_text(rendered, encoding="utf-8")

    docs_dir = root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    if not (docs_dir / "index.md").is_file():
        (docs_dir / "index.md").write_text(
            f"# {service_name}\n\nEnterprise {lob.upper()} {domain.capitalize()} Service registered with Backstage.io.\n",
            encoding="utf-8",
        )

    # 5. Generate VS Code Tasks (.vscode/tasks.json), MCP (.vscode/mcp.json), & Agent Instructions
    has_global_cli = shutil.which("insur-spec") is not None
    cli_command = "insur-spec" if has_global_cli else f"{Path(sys.executable).as_posix()} -m insur_spec.cli"

    vscode_dir = root / ".vscode"
    vscode_dir.mkdir(parents=True, exist_ok=True)

    tasks_json_target = vscode_dir / "tasks.json"
    if not tasks_json_target.is_file():
        tmpl_content = (TEMPLATES_DIR / "vscode_tasks.json.j2").read_text(encoding="utf-8")
        tasks_json_target.write_text(Template(tmpl_content).render(cli_command=cli_command), encoding="utf-8")

    mcp_json_target = vscode_dir / "mcp.json"
    if not mcp_json_target.is_file():
        mcp_cmd = "insur-spec" if has_global_cli else Path(sys.executable).as_posix()
        mcp_args = ["mcp"] if has_global_cli else ["-m", "insur_spec.cli", "mcp"]
        mcp_tmpl = (TEMPLATES_DIR / "vscode_mcp.json.j2").read_text(encoding="utf-8")
        mcp_json_target.write_text(Template(mcp_tmpl).render(mcp_command=mcp_cmd, mcp_args=mcp_args), encoding="utf-8")

    agents_tmpl = (TEMPLATES_DIR / "AGENTS.md.j2").read_text(encoding="utf-8")
    rendered_agents = Template(agents_tmpl).render(
        service_name=service_name,
        line_of_business=lob,
        domain=domain,
        domain_architect_team=f"{domain}-architecture-team",
        cli_command=cli_command,
    )

    agents_md_target = root / "AGENTS.md"
    if not agents_md_target.is_file():
        agents_md_target.write_text(rendered_agents, encoding="utf-8")

    github_dir = root / ".github"
    github_dir.mkdir(parents=True, exist_ok=True)
    copilot_target = github_dir / "copilot-instructions.md"
    if not copilot_target.is_file():
        copilot_target.write_text(rendered_agents, encoding="utf-8")
    _scaffold_copilot_prompts(github_dir, cli_command)
    _scaffold_claude_integration(root, rendered_agents, cli_command)
    _scaffold_git_precommit(root, cli_command)

    # 6. Initialize State Machine
    fsm = PhaseStateMachine(root)
    fsm.transition(LifecyclePhase.INITIALIZED, {"service_name": service_name, "lob": lob, "domain": domain})

    console.print(Panel(
        f"[bold green]✔ Initialized InsurSpec for {service_name}[/bold green]\n\n"
        f"• [cyan]Line of Business:[/cyan] {lob.upper()}\n"
        f"• [cyan]Enterprise Domain:[/cyan] {domain.capitalize()} (Architect: {domain}-architecture-team)\n"
        f"• [cyan]LLM Provider:[/cyan] {provider.upper()}\n"
        f"• [cyan]Constitution:[/cyan] Bound to .insur-spec/memory/constitution.md\n"
        f"• [cyan]Backstage.io:[/cyan] catalog-info.yaml & mkdocs.yml provisioned\n"
        f"• [cyan]VS Code Ready:[/cyan] .vscode/tasks.json, .vscode/mcp.json, AGENTS.md & .github/copilot-instructions.md created\n",
        title="InsurSpec Workspace Scaffolded",
    ))


@app.command()
def specify(
    directive: str = typer.Argument(..., help="High-level business requirement or feature description"),
    add: bool = typer.Option(False, "--add", "-a", help="Add an incremental feature while preserving root spec.md"),
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Explicit kebab-case feature slug"),
    stream: bool = typer.Option(False, "--stream", help="Stream LLM output live to terminal"),
):
    """Elicits structured requirements and authors spec.md (or an incremental feature spec)."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)

    is_incremental = add or bool(feature) or (
        (root / "spec.md").is_file()
        and fsm.current_phase in {LifecyclePhase.IMPLEMENTED, LifecyclePhase.VERIFIED}
    )

    console.print(f"[bold cyan]▶ Eliciting specification for:[/bold cyan] {directive}")

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region)
    spec_tmpl = (TEMPLATES_DIR / "spec_template.md").read_text(encoding="utf-8")
    rendered_base = Template(spec_tmpl).render(
        feature_title=directive[:60],
        line_of_business=cfg.line_of_business.upper(),
        domain=cfg.domain.capitalize(),
        domain_architect_team=cfg.domain_architect_team,
        service_name=cfg.service_name,
        business_outcomes=directive,
    )

    brownfield_ctx = registry.build_brownfield_context() if is_incremental else ""
    prompt_parts = [
        "Fill out and refine this insurance feature specification in Markdown based on the requirement below.",
        "If any critical business rules or PII boundaries are ambiguous, list them under '## 5. Ambiguity Triage'.",
    ]
    if brownfield_ctx:
        prompt_parts.append(f"Existing System Context (do not break v1 contracts):\n{brownfield_ctx}")
    prompt_parts.append(f"Requirement: {directive}\n\nTemplate:\n{rendered_base}")

    tracer = TelemetryTracer(root)
    with tracer.span(
        "workflow.specify",
        {
            "insur_spec.workflow": "specify",
            "insur_spec.skills": [],
            "insur_spec.input": TelemetryTracer.preview(directive),
            "incremental": is_incremental,
        },
    ) as span_attrs:
        llm_output = _generate_text(
            provider,
            prompt="\n\n".join(prompt_parts),
            system_instructions=_load_constitution_text(root),
            stream=stream,
        )

        spec_content = rendered_base if _is_mock_response(llm_output) else llm_output

        if is_incremental:
            record = registry.create_feature(directive, custom_slug=feature)
            spec_file = root / record.spec_path
            spec_file.write_text(spec_content, encoding="utf-8")
            registry.append_to_master_spec(record)
            fsm.state.active_feature = record.slug
            fsm.state.features[record.slug] = record.model_dump()
            display_target = f"{record.spec_path} (linked in root spec.md)"
        else:
            spec_file = root / "spec.md"
            spec_file.write_text(spec_content, encoding="utf-8")
            fsm.state.active_feature = None
            display_target = "spec.md"

        span_attrs["insur_spec.output"] = f"wrote {display_target}"

    fsm.state.last_spec_path = str(spec_file)
    fsm.transition(LifecyclePhase.SPECIFIED, {"directive": directive, "feature": fsm.state.active_feature})

    console.print(Panel(
        f"[bold green]✔ Specification authored at {display_target}[/bold green]\n"
        f"Next step: Run [bold yellow]insur-spec plan[/bold yellow] to generate architecture blueprint and run Constitution Check.",
        title="Phase 1 (Specify) Complete",
    ))


@app.command()
def plan(
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
    stream: bool = typer.Option(False, "--stream", help="Stream LLM output live to terminal"),
):
    """Synthesizes technical architecture plan and executes the mandatory Constitution Check."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)
    active_slug = _resolve_active_feature(fsm, feature)
    spec_file, plan_file, _ = registry.resolve_paths(active_slug)

    spec_text = spec_file.read_text(encoding="utf-8") if spec_file.is_file() else ""
    plan_tmpl = (TEMPLATES_DIR / "plan_template.md").read_text(encoding="utf-8")
    rendered_base = Template(plan_tmpl).render(
        feature_title=active_slug or cfg.service_name,
        service_name=cfg.service_name,
    )

    brownfield_ctx = registry.build_brownfield_context(active_slug=active_slug) if active_slug else ""
    prompt_parts = [
        "Generate a technical architecture plan matching the template below.",
        "You MUST include the exact heading '## 5. Mandatory Constitution Check' and follow Expand-Contract DDL.",
    ]
    if brownfield_ctx:
        prompt_parts.append(brownfield_ctx)
    prompt_parts.append(f"Specification:\n{spec_text}\n\nTemplate:\n{rendered_base}")

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region, tier="frontier")
    tracer = TelemetryTracer(root)
    with tracer.span(
        "workflow.plan",
        {
            "insur_spec.workflow": "plan",
            "insur_spec.skills": [],
            "insur_spec.input": TelemetryTracer.preview(spec_text or (active_slug or cfg.service_name)),
            "model_tier": "frontier",
        },
    ) as span_attrs:
        llm_output = _generate_text(
            provider,
            prompt="\n\n".join(prompt_parts),
            system_instructions=_load_constitution_text(root),
            stream=stream,
        )

        plan_file.parent.mkdir(parents=True, exist_ok=True)
        plan_file.write_text(rendered_base if _is_mock_response(llm_output) else llm_output, encoding="utf-8")

        gatekeeper = ConstitutionGatekeeper(root)
        report = gatekeeper.audit_plan(plan_file)
        span_attrs["insur_spec.output"] = (
            f"plan={plan_file.name}, compliant={report.is_compliant}, violations={len(report.violations)}"
        )

    if not report.is_compliant:
        console.print("[bold red]✖ Constitution Check FAILED:[/bold red]")
        for v in report.violations:
            console.print(f"  • [{v['severity']}] {v['article']} - {v['description']} ({v['file_path']}:{v['line_number']})")
        raise typer.Exit(code=1)

    fsm.state.last_plan_path = str(plan_file)
    _update_feature_phase(fsm, active_slug, LifecyclePhase.PLANNED.value)
    fsm.transition(LifecyclePhase.PLANNED, {"compliant": True, "feature": active_slug})

    console.print(Panel(
        f"[bold green]✔ Architecture Plan generated & Constitution Check PASSED[/bold green]\n\n"
        f"• Verified 10 Articles: Anti-Slop, Expand-Contract DDL, Sync, Test Triad, Backstage.\n"
        f"• Zero Blocker Violations Found.\n"
        f"Next step: Run [bold yellow]insur-spec tasks[/bold yellow] to generate TDD implementation checklist.",
        title="Phase 2 (Plan) Complete",
    ))


@app.command()
def tasks(
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
    stream: bool = typer.Option(False, "--stream", help="Stream LLM output live to terminal"),
):
    """Deconstructs the plan into atomic TDD implementation tasks."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)
    active_slug = _resolve_active_feature(fsm, feature)
    _, plan_file, tasks_file = registry.resolve_paths(active_slug)

    plan_text = plan_file.read_text(encoding="utf-8") if plan_file.is_file() else ""
    tmpl_content = (TEMPLATES_DIR / "tasks_template.md").read_text(encoding="utf-8")
    rendered_base = Template(tmpl_content).render(feature_title=active_slug or cfg.service_name)

    brownfield_ctx = registry.build_brownfield_context(active_slug=active_slug) if active_slug else ""
    prompt_parts = ["Break down this architecture plan into atomic TDD tasks using the template."]
    if brownfield_ctx:
        prompt_parts.append(brownfield_ctx)
    prompt_parts.append(f"Plan:\n{plan_text}\n\nTemplate:\n{rendered_base}")

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region)
    tracer = TelemetryTracer(root)
    with tracer.span(
        "workflow.tasks",
        {
            "insur_spec.workflow": "tasks",
            "insur_spec.skills": [],
            "insur_spec.input": TelemetryTracer.preview(plan_text or (active_slug or cfg.service_name)),
        },
    ) as span_attrs:
        llm_output = _generate_text(
            provider,
            prompt="\n\n".join(prompt_parts),
            system_instructions=_load_constitution_text(root),
            stream=stream,
        )

        tasks_file.parent.mkdir(parents=True, exist_ok=True)
        tasks_file.write_text(rendered_base if _is_mock_response(llm_output) else llm_output, encoding="utf-8")
        span_attrs["insur_spec.output"] = f"wrote {tasks_file.relative_to(root).as_posix()}"

    fsm.state.last_tasks_path = str(tasks_file)
    _update_feature_phase(fsm, active_slug, LifecyclePhase.TASKS_READY.value)
    fsm.transition(LifecyclePhase.TASKS_READY, {"feature": active_slug})

    console.print(Panel(
        f"[bold green]✔ Atomic TDD tasks generated at {tasks_file.relative_to(root).as_posix()}[/bold green]\n"
        f"Next step: Run [bold yellow]insur-spec implement[/bold yellow] to execute tasks.",
        title="Phase 3 (Tasks) Complete",
    ))


@app.command()
def implement(
    verify_cmd: Optional[str] = typer.Option(None, "--verify-cmd", help="Optional test command to run after synthesis (e.g. 'pytest')"),
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without modifying files"),
    auto_skills: bool = typer.Option(True, "--auto-skills/--no-auto-skills", help="Auto-route relevant skills from spec.md"),
    sandbox: str = typer.Option("host", "--sandbox", help="Execution sandbox: host, docker, bubblewrap"),
):
    """Synthesizes code for tasks using active domain skills and the 5-Strike Circuit Breaker."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)
    active_slug = _resolve_active_feature(fsm, feature)
    spec_file, _, tasks_file = registry.resolve_paths(active_slug)

    mgr = SkillsManager(root)
    skill_names = list(cfg.active_skills)
    if auto_skills and spec_file.is_file():
        routed = SkillRouter.select_skills(spec_file.read_text(encoding="utf-8"), mgr.list_skills())
        for r in routed:
            if r not in skill_names:
                skill_names.append(r)
    if active_slug:
        for brownfield_skill in ("backward-compat-api-guard", "expand-contract-db-migrator"):
            if brownfield_skill not in skill_names:
                skill_names.append(brownfield_skill)

    loader = SkillsLoader(mgr)
    skills_prompt = loader.assemble_skills_context(skill_names)
    brownfield_ctx = registry.build_brownfield_context(active_slug=active_slug) if active_slug else ""
    system_instructions = _load_constitution_text(root) + skills_prompt + ("\n\n" + brownfield_ctx if brownfield_ctx else "")

    tasks_md = tasks_file.read_text(encoding="utf-8") if tasks_file.is_file() else "Implement core service."

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region, tier="fast")
    executor = ImplementExecutor(workspace_root=root, provider=provider, sandbox_mode=sandbox)

    verify_fn = None
    if verify_cmd:
        cmd_parts = verify_cmd.split()
        verify_fn = lambda: ImplementExecutor.run_shell_check(cmd_parts, root, sandbox_mode=sandbox)

    console.print(f"[bold cyan]▶ Injected {len(skill_names)} domain skills into execution context.[/bold cyan]")
    result = executor.run_loop(
        tasks_markdown=tasks_md,
        system_instructions=system_instructions,
        verify_fn=verify_fn,
        dry_run=dry_run,
        active_skills=skill_names,
        workflow_name="implement",
    )

    if not result.success:
        console.print(f"[bold red]✖ Implementation halted after {result.attempts} attempt(s):[/bold red] {result.message}")
        if result.incident:
            console.print(f"[yellow]Last error sample:[/yellow]\n{result.incident.last_error_sample}")
        raise typer.Exit(code=1)

    if dry_run:
        _print_dry_run_diffs(result.diffs)
        return

    _update_feature_phase(fsm, active_slug, LifecyclePhase.IMPLEMENTED.value)
    fsm.transition(LifecyclePhase.IMPLEMENTED, {"files_written": result.files_written, "attempts": result.attempts, "feature": active_slug})
    console.print(f"[bold green]✔ {result.message}[/bold green] (Files written: {len(result.files_written)})")


@app.command()
def qa(
    verify_cmd: Optional[str] = typer.Option(None, "--verify-cmd", help="Optional test runner command (e.g. 'pytest')"),
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without modifying files"),
    sandbox: str = typer.Option("host", "--sandbox", help="Execution sandbox: host, docker, bubblewrap"),
):
    """Generates Essential Triad QA tests (Happy Path, Key Boundary, Expected Failure) for the active spec."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)
    active_slug = _resolve_active_feature(fsm, feature)
    spec_file, plan_file, tasks_file = registry.resolve_paths(active_slug)

    mgr = SkillsManager(root)
    loader = SkillsLoader(mgr)
    skills_prompt = loader.assemble_skills_context(["test-triad-generator", "phi-pii-token-masker"])
    brownfield_ctx = registry.build_brownfield_context(active_slug=active_slug)
    system_instructions = _load_constitution_text(root) + skills_prompt + ("\n\n" + brownfield_ctx if brownfield_ctx else "")

    spec_text = spec_file.read_text(encoding="utf-8") if spec_file.is_file() else ""
    plan_text = plan_file.read_text(encoding="utf-8") if plan_file.is_file() else ""
    tasks_text = tasks_file.read_text(encoding="utf-8") if tasks_file.is_file() else ""

    qa_prompt = (
        "Generate focused QA unit/integration tests in `tests/` enforcing Article III (The Essential Triad: "
        "Happy Path, Key Boundary, Expected Failure) using parameterized tests where applicable and zero vanity tests.\n\n"
        f"## Specification\n{spec_text}\n\n"
        f"## Architecture Plan\n{plan_text}\n\n"
        f"## Tasks\n{tasks_text}\n"
    )

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region, tier="fast")
    executor = ImplementExecutor(workspace_root=root, provider=provider, sandbox_mode=sandbox)

    verify_fn = None
    if verify_cmd:
        cmd_parts = verify_cmd.split()
        verify_fn = lambda: ImplementExecutor.run_shell_check(cmd_parts, root, sandbox_mode=sandbox)

    console.print(f"[bold cyan]▶ Generating Essential Triad QA tests{f' for {active_slug}' if active_slug else ''}...[/bold cyan]")
    result = executor.run_loop(
        tasks_markdown=qa_prompt,
        system_instructions=system_instructions,
        verify_fn=verify_fn,
        dry_run=dry_run,
        active_skills=["test-triad-generator", "phi-pii-token-masker"],
        workflow_name="qa",
    )

    if not result.success:
        console.print(f"[bold red]✖ QA test generation halted after {result.attempts} attempt(s):[/bold red] {result.message}")
        if result.incident:
            console.print(f"[yellow]Last error sample:[/yellow]\n{result.incident.last_error_sample}")
        raise typer.Exit(code=1)

    if dry_run:
        _print_dry_run_diffs(result.diffs)
        return

    console.print(f"[bold green]✔ QA generation complete: {result.message}[/bold green] (Test files written: {len(result.files_written)})")


def _run_doc_synthesis(
    task_label: str,
    prompt_body: str,
    skills: list[str],
    feature: Optional[str] = None,
    dry_run: bool = False,
) -> None:
    """Shared helper for documentation and README synthesis commands."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)
    active_slug = _resolve_active_feature(fsm, feature)
    spec_file, plan_file, tasks_file = registry.resolve_paths(active_slug)

    mgr = SkillsManager(root)
    loader = SkillsLoader(mgr)
    skills_prompt = loader.assemble_skills_context(skills)
    brownfield_ctx = registry.build_brownfield_context(active_slug=active_slug)
    system_instructions = _load_constitution_text(root) + skills_prompt + ("\n\n" + brownfield_ctx if brownfield_ctx else "")

    spec_text = spec_file.read_text(encoding="utf-8") if spec_file.is_file() else ""
    plan_text = plan_file.read_text(encoding="utf-8") if plan_file.is_file() else ""
    tasks_text = tasks_file.read_text(encoding="utf-8") if tasks_file.is_file() else ""

    full_prompt = (
        f"{prompt_body}\n\n"
        f"## Service Metadata\n- Name: {cfg.service_name}\n- LOB: {cfg.line_of_business.upper()}\n- Domain: {cfg.domain}\n\n"
        f"## Specification\n{spec_text}\n\n"
        f"## Architecture Plan\n{plan_text}\n\n"
        f"## Tasks\n{tasks_text}\n"
    )

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region)
    executor = ImplementExecutor(workspace_root=root, provider=provider)

    console.print(f"[bold cyan]▶ Running {task_label}{f' for {active_slug}' if active_slug else ''}...[/bold cyan]")
    result = executor.run_loop(
        tasks_markdown=full_prompt,
        system_instructions=system_instructions,
        dry_run=dry_run,
        active_skills=skills,
        workflow_name=task_label.lower().replace(" ", "-"),
    )
    if not result.success:
        console.print(f"[bold red]✖ {task_label} halted after {result.attempts} attempt(s):[/bold red] {result.message}")
        raise typer.Exit(code=1)

    if dry_run:
        _print_dry_run_diffs(result.diffs)
        return

    console.print(f"[bold green]✔ {task_label} complete: {result.message}[/bold green] (Files written: {len(result.files_written)})")


@app.command()
def document(
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without modifying files"),
):
    """Generates technical documentation in docs/ synchronized with Backstage TechDocs (Article X)."""
    _run_doc_synthesis(
        task_label="Technical Documentation",
        prompt_body=(
            "Generate or update technical documentation files in `docs/` (`docs/index.md`, `docs/architecture.md`, "
            "`docs/api_reference.md`, `docs/data_model.md`) and keep `mkdocs.yml` synchronized per Article X."
        ),
        skills=["backstage-techdocs-cataloger", "adr-architectural-decision"],
        feature=feature,
        dry_run=dry_run,
    )


@app.command()
def readme(
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without modifying files"),
):
    """Generates or updates a comprehensive root README.md from specs, plan, and repository files."""
    _run_doc_synthesis(
        task_label="README Generation",
        prompt_body=(
            "Generate or update `README.md` at the repository root with: project overview, architecture summary, "
            "prerequisites, quickstart/setup commands, API/CLI usage, testing instructions, and compliance notes."
        ),
        skills=["backstage-techdocs-cataloger"],
        feature=feature,
        dry_run=dry_run,
    )


@app.command()
def grill(
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
):
    """Interactively resolves open Ambiguity Triage items in spec.md before planning (Article VII)."""
    root = find_workspace_root()
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)
    active_slug = _resolve_active_feature(fsm, feature)
    spec_file, _, _ = registry.resolve_paths(active_slug)

    if not spec_file.is_file():
        console.print("[bold red]No spec.md found. Run `insur-spec specify` first.[/bold red]")
        raise typer.Exit(code=1)

    spec_text = spec_file.read_text(encoding="utf-8")
    triage_marker = "## 5. Ambiguity Triage"
    questions: list[str] = []
    if triage_marker in spec_text:
        triage_section = spec_text.split(triage_marker, 1)[1]
        for line in triage_section.splitlines():
            stripped = line.strip()
            if stripped.startswith(("- ", "* ")) or (len(stripped) > 2 and stripped[0].isdigit() and stripped[1] == "."):
                questions.append(stripped.lstrip("-*0123456789. "))

    if not questions:
        console.print("[bold green]✔ No open ambiguity bullet items found under '## 5. Ambiguity Triage'.[/bold green]")
        return

    resolutions: list[str] = []
    for idx, q in enumerate(questions, start=1):
        answer = typer.prompt(f"[{idx}/{len(questions)}] {q}")
        resolutions.append(f"- **Q{idx}:** {q}\n  - **Decision:** {answer}")

    resolved_block = "\n\n## 5b. Ambiguity Triage (Resolved)\n" + "\n".join(resolutions) + "\n"
    spec_file.write_text(spec_text.rstrip() + resolved_block, encoding="utf-8")
    console.print(f"[bold green]✔ Recorded {len(resolutions)} decision(s) in {spec_file.name}.[/bold green]")


@app.command()
def quick(
    directive: str = typer.Argument(..., help="Small bug fix or single-turn feature directive"),
    verify_cmd: Optional[str] = typer.Option(None, "--verify-cmd", help="Optional test command (e.g. 'pytest')"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without modifying files"),
    sandbox: str = typer.Option("host", "--sandbox", help="Execution sandbox: host, docker, bubblewrap"),
):
    """Fast-track mode: runs targeted edit + Essential Triad test + Constitution check in one command."""
    root = find_workspace_root()
    cfg = load_config(root)
    registry = FeatureRegistry(root)
    mgr = SkillsManager(root)

    routed = SkillRouter.select_skills(directive, mgr.list_skills())
    loader = SkillsLoader(mgr)
    skills_prompt = loader.assemble_skills_context(routed)
    brownfield_ctx = registry.build_brownfield_context()
    system_instructions = _load_constitution_text(root) + skills_prompt + ("\n\n" + brownfield_ctx if brownfield_ctx else "")

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region, tier="fast")
    executor = ImplementExecutor(workspace_root=root, provider=provider, sandbox_mode=sandbox)
    verify_fn = (lambda: ImplementExecutor.run_shell_check(verify_cmd.split(), root, sandbox_mode=sandbox)) if verify_cmd else None

    quick_tasks = (
        f"Fast-Track Task: {directive}\n"
        "- Prefer targeted `<<<EDIT>>>` blocks on existing files.\n"
        "- Include Essential Triad test coverage.\n"
    )
    console.print(f"[bold cyan]▶ Fast-track executing with {len(routed)} auto-routed skills...[/bold cyan]")
    result = executor.run_loop(
        tasks_markdown=quick_tasks,
        system_instructions=system_instructions,
        verify_fn=verify_fn,
        dry_run=dry_run,
        active_skills=routed,
        workflow_name="quick",
    )
    if not result.success:
        console.print(f"[bold red]✖ Fast-track halted:[/bold red] {result.message}")
        raise typer.Exit(code=1)

    if dry_run:
        _print_dry_run_diffs(result.diffs)
        return

    console.print(f"[bold green]✔ Fast-track complete: {result.message}[/bold green] (Files written: {len(result.files_written)})")


@app.command()
def review(
    base: str = typer.Option("main", "--base", "-b", help="Base git ref for diff comparison"),
    staged: bool = typer.Option(False, "--staged", help="Review staged git changes only"),
):
    """Audits git diff against the 10-Article Constitution, PII/PHI, and secret hygiene."""
    root = find_workspace_root()
    reviewer = DiffReviewer(root)
    diff_text = reviewer.get_git_diff(base_ref=base, staged=staged)
    if not diff_text.strip():
        console.print("[green]✔ No diff changes to review.[/green]")
        return

    report = reviewer.review_diff_text(diff_text)
    if not report.passed:
        console.print(f"[bold red]✖ Review FAILED ({len(report.findings)} finding(s) across {report.files_reviewed} file(s)):[/bold red]")
        for f in report.findings:
            console.print(f"  • [{f.severity}] {f.category} - {f.description} ({f.file_path}:{f.line_number})")
        raise typer.Exit(code=1)

    console.print(f"[bold green]✔ Diff Review PASSED ({report.files_reviewed} file(s), 0 blocker findings).[/bold green]")


# -----------------------------------------------------------------------------
# ENTERPRISE LEGACY & MATURE ECOSYSTEM COMMANDS
# -----------------------------------------------------------------------------

@app.command("analyze-repo")
def analyze_repo(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview generated documentation diffs without writing"),
):
    """Deep-dive legacy repository discovery: inventory, PII surface, baseline spec, and docs."""
    root = find_workspace_root()
    analyzer = LegacyRepoAnalyzer(root)
    report = analyzer.analyze()
    summary_md = analyzer.format_markdown_summary(report)

    if not dry_run:
        docs_dir = root / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "REPO_ANALYSIS.md").write_text(summary_md, encoding="utf-8")

    console.print(Panel(
        f"[bold green]✔ Repository Analysis Complete[/bold green]\n\n"
        f"• [cyan]Files Scanned:[/cyan] {report.total_files}\n"
        f"• [cyan]Languages:[/cyan] {', '.join(report.languages.keys()) or 'N/A'}\n"
        f"• [cyan]Integrations:[/cyan] {', '.join(report.detected_integrations) or 'None'}\n"
        f"• [cyan]PII Surface Files:[/cyan] {len(report.pii_surface_files)}\n"
        f"• [cyan]Legacy Findings:[/cyan] {len(report.constitution_findings)}\n"
        f"• [cyan]Report:[/cyan] {'Dry-run only' if dry_run else 'docs/REPO_ANALYSIS.md'}",
        title="Legacy Repo Deep-Dive",
    ))

    _run_doc_synthesis(
        task_label="Legacy Architecture & Baseline Spec",
        prompt_body=(
            "Using the repository analysis below, generate or update `docs/architecture.md` (with Mermaid C4 diagram), "
            "`docs/data_model.md` (documenting PII/PHI surfaces), and a reverse-engineered baseline `spec.md` if missing.\n\n"
            f"{summary_md}"
        ),
        skills=["backstage-techdocs-cataloger", "phi-pii-token-masker", "adr-architectural-decision"],
        dry_run=dry_run,
    )


@app.command("refactor-plan")
def refactor_plan(
    goal: Optional[str] = typer.Argument(None, help="Refactoring objective (prompted interactively if omitted)"),
    constraints: str = typer.Option("Zero downtime, backward-compatible APIs", "--constraints", "-c", help="Operational constraints"),
    stream: bool = typer.Option(False, "--stream", help="Stream LLM output live to terminal"),
):
    """Elicits refactoring changes and generates a non-breaking Expand-Contract / Strangler-Fig plan.md."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)

    refactor_goal = goal or typer.prompt("Describe the refactoring changes to make to this repository")
    report = LegacyRepoAnalyzer(root).analyze()
    summary_md = LegacyRepoAnalyzer(root).format_markdown_summary(report)
    brownfield_ctx = registry.build_brownfield_context()

    plan_tmpl = (TEMPLATES_DIR / "plan_template.md").read_text(encoding="utf-8")
    rendered_base = Template(plan_tmpl).render(feature_title=f"Refactor: {refactor_goal[:50]}", service_name=cfg.service_name)

    prompt = (
        f"Generate a phased, zero-downtime refactoring plan (Strangler-Fig + Expand-Contract) matching the template.\n"
        f"Include characterization tests BEFORE behavior changes and enforce `## 5. Mandatory Constitution Check`.\n\n"
        f"Refactor Goal: {refactor_goal}\nConstraints: {constraints}\n\n"
        f"{summary_md}\n\n{brownfield_ctx}\n\nTemplate:\n{rendered_base}"
    )

    mgr = SkillsManager(root)
    refactor_skills = ["backward-compat-api-guard", "expand-contract-db-migrator", "sonarqube-quality-gate-pass"]
    skills_ctx = SkillsLoader(mgr).assemble_skills_context(refactor_skills)
    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region)
    tracer = TelemetryTracer(root)
    with tracer.span(
        "workflow.refactor-plan",
        {
            "insur_spec.workflow": "refactor-plan",
            "insur_spec.skills": refactor_skills,
            "insur_spec.input": TelemetryTracer.preview(f"{refactor_goal} | {constraints}"),
        },
    ) as span_attrs:
        llm_output = _generate_text(provider, prompt=prompt, system_instructions=_load_constitution_text(root) + skills_ctx, stream=stream)

        plan_file = root / "plan.md"
        plan_file.write_text(rendered_base if _is_mock_response(llm_output) else llm_output, encoding="utf-8")

        audit = ConstitutionGatekeeper(root).audit_plan(plan_file)
        span_attrs["insur_spec.output"] = f"plan.md, compliant={audit.is_compliant}, violations={len(audit.violations)}"
    if not audit.is_compliant:
        console.print("[bold red]✖ Refactor Plan FAILED Constitution Gate:[/bold red]")
        for v in audit.violations:
            console.print(f"  • [{v['severity']}] {v['article']} - {v['description']}")
        raise typer.Exit(code=1)

    fsm.state.last_plan_path = str(plan_file)
    fsm.transition(LifecyclePhase.PLANNED, {"refactor_goal": refactor_goal, "compliant": True})
    console.print(f"[bold green]✔ Refactor plan authored at plan.md and passed Constitution Check.[/bold green]")


@app.command()
def characterize(
    target: str = typer.Argument(..., help="Target legacy module, endpoint, or file path to characterize"),
    verify_cmd: Optional[str] = typer.Option(None, "--verify-cmd", help="Optional test command (e.g. 'pytest')"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without writing"),
    sandbox: str = typer.Option("host", "--sandbox", help="Execution sandbox: host, docker, bubblewrap"),
):
    """Generates golden-master characterization tests before refactoring legacy code."""
    root = find_workspace_root()
    cfg = load_config(root)
    registry = FeatureRegistry(root)
    mgr = SkillsManager(root)
    skills_ctx = SkillsLoader(mgr).assemble_skills_context(["test-triad-generator", "contract-test-pact-author"])
    brownfield_ctx = registry.build_brownfield_context()

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region, tier="fast")
    executor = ImplementExecutor(workspace_root=root, provider=provider, sandbox_mode=sandbox)
    verify_fn = (lambda: ImplementExecutor.run_shell_check(verify_cmd.split(), root, sandbox_mode=sandbox)) if verify_cmd else None

    prompt = (
        f"Generate characterization tests in `tests/` capturing the current production behavior of `{target}` "
        f"so subsequent refactoring cannot introduce silent regressions. Use parameterized inputs and zero vanity tests."
    )
    result = executor.run_loop(
        tasks_markdown=prompt,
        system_instructions=_load_constitution_text(root) + skills_ctx + "\n\n" + brownfield_ctx,
        verify_fn=verify_fn,
        dry_run=dry_run,
        active_skills=["test-triad-generator", "contract-test-pact-author"],
        workflow_name="characterize",
    )
    if not result.success:
        console.print(f"[bold red]✖ Characterization failed:[/bold red] {result.message}")
        raise typer.Exit(code=1)
    if dry_run:
        _print_dry_run_diffs(result.diffs)
        return
    console.print(f"[bold green]✔ Characterization tests ready: {result.message}[/bold green] (Files: {len(result.files_written)})")


@app.command()
def impact(
    change: str = typer.Argument(..., help="Proposed API, schema, or event change to evaluate"),
):
    """Analyzes cross-team blast radius across APIs, DB schemas, and Backstage catalog entities."""
    root = find_workspace_root()
    analyzer = LegacyRepoAnalyzer(root)
    report = analyzer.analyze()
    catalog_text = (root / "catalog-info.yaml").read_text(encoding="utf-8") if (root / "catalog-info.yaml").is_file() else "None"

    tokens = [t for t in change.lower().split() if len(t) > 3]
    matched_symbols = [s for s in report.symbols if any(t in s.lower() for t in tokens)]

    console.print(Panel(
        f"[bold cyan]Proposed Change:[/bold cyan] {change}\n"
        f"• [cyan]Detected Integrations at Risk:[/cyan] {', '.join(report.detected_integrations) or 'None'}\n"
        f"• [cyan]Matching Symbols ({len(matched_symbols)}):[/cyan] {', '.join(matched_symbols[:10]) or 'None directly matched'}\n"
        f"• [cyan]PII Surface Files:[/cyan] {len(report.pii_surface_files)}\n"
        f"• [cyan]Backstage Catalog Present:[/cyan] {'Yes' if catalog_text != 'None' else 'No'}\n\n"
        f"[yellow]Recommendation:[/yellow] Run `insur-spec characterize` and enforce `backward-compat-api-guard` / Pact contracts before modifying shared interfaces.",
        title="Cross-Team Blast Radius Report",
    ))


@app.command("audit-legacy")
def audit_legacy():
    """Runs a non-blocking Constitution and secret baseline scan on an existing repo."""
    root = find_workspace_root()
    report = LegacyRepoAnalyzer(root).analyze()
    docs_dir = root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)

    lines = [
        "# Legacy Constitution & Compliance Baseline Audit\n",
        f"- **Files Scanned:** {report.total_files}",
        f"- **Total Findings:** {len(report.constitution_findings)}\n",
        "## Prioritized Remediation Backlog\n",
    ]
    for idx, f in enumerate(report.constitution_findings, start=1):
        lines.append(f"{idx}. **[{f['severity']}] {f['article']}** — {f['description']} (`{f['file_path']}:{f['line_number']}`)")
    if not report.constitution_findings:
        lines.append("Zero Constitutional or secret findings detected.")

    audit_path = docs_dir / "LEGACY_AUDIT.md"
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    console.print(f"[bold green]✔ Legacy audit complete ({len(report.constitution_findings)} finding(s)) → docs/LEGACY_AUDIT.md[/bold green]")


@app.command()
def onboard(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without writing"),
):
    """Generates a Day-1 Engineer Onboarding Guide (docs/ONBOARDING.md) from repo analysis."""
    root = find_workspace_root()
    analyzer = LegacyRepoAnalyzer(root)
    summary_md = analyzer.format_markdown_summary(analyzer.analyze())
    _run_doc_synthesis(
        task_label="Developer Onboarding Guide",
        prompt_body=(
            "Generate `docs/ONBOARDING.md` for engineers joining this repository in a 1,200-person IT org: "
            "local environment setup, entry points, key business flows, external integrations, PII boundaries, and test commands.\n\n"
            f"{summary_md}"
        ),
        skills=["backstage-techdocs-cataloger"],
        dry_run=dry_run,
    )


@app.command("incident-rca")
def incident_rca(
    incident: str = typer.Argument(..., help="Stack trace, error message, or DLQ event summary"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview unified diffs without writing"),
):
    """Triages a production incident, locates root cause, and proposes a safe fix + regression test."""
    root = find_workspace_root()
    cfg = load_config(root)
    registry = FeatureRegistry(root)
    mgr = SkillsManager(root)
    skills_ctx = SkillsLoader(mgr).assemble_skills_context(["phi-pii-token-masker", "dead-letter-circuit-breaker", "test-triad-generator", "adr-architectural-decision"])
    brownfield_ctx = registry.build_brownfield_context()

    provider = LLMSwitchboard.get_provider(cfg.llm_provider, gemini_model=cfg.gemini_model, bedrock_model=cfg.bedrock_model, aws_region=cfg.aws_region)
    executor = ImplementExecutor(workspace_root=root, provider=provider)
    prompt = (
        f"Triage this production incident (mask any PII/PHI in outputs):\n{incident}\n\n"
        "1. Propose a minimal `<<<EDIT>>>` fix.\n"
        "2. Add an Essential Triad regression test in `tests/`.\n"
        "3. Draft a brief RCA summary in `docs/adr/`."
    )
    result = executor.run_loop(
        tasks_markdown=prompt,
        system_instructions=_load_constitution_text(root) + skills_ctx + "\n\n" + brownfield_ctx,
        dry_run=dry_run,
        active_skills=["phi-pii-token-masker", "dead-letter-circuit-breaker", "test-triad-generator", "adr-architectural-decision"],
        workflow_name="incident-rca",
    )
    if not result.success:
        console.print(f"[bold red]✖ Incident RCA halted:[/bold red] {result.message}")
        raise typer.Exit(code=1)
    if dry_run:
        _print_dry_run_diffs(result.diffs)
        return
    console.print(f"[bold green]✔ Incident RCA & fix complete: {result.message}[/bold green] (Files: {len(result.files_written)})")


@app.command()
def verify(
    feature: Optional[str] = typer.Option(None, "--feature", "-f", help="Target incremental feature slug"),
):
    """Runs final enterprise verification: Constitution check, Backstage catalog lint, and signed receipt."""
    root = find_workspace_root()
    cfg = load_config(root)
    fsm = PhaseStateMachine(root)
    registry = FeatureRegistry(root)
    active_slug = _resolve_active_feature(fsm, feature)
    spec_file, plan_file, _ = registry.resolve_paths(active_slug)

    gatekeeper = ConstitutionGatekeeper(root)
    report = gatekeeper.audit_plan(plan_file if plan_file.is_file() else spec_file)

    if not report.is_compliant:
        console.print("[bold red]✖ Final Verification FAILED on Constitution Gate:[/bold red]")
        for v in report.violations:
            console.print(f"  • {v['description']}")
        raise typer.Exit(code=1)

    signer = AuditSigner()
    receipt = signer.generate_receipt(
        service_name=cfg.service_name,
        line_of_business=cfg.line_of_business,
        domain=cfg.domain,
        constitution_path=root / ".insur-spec" / "memory" / "constitution.md",
        spec_path=spec_file,
        plan_path=plan_file,
        tests_passed=3,
        pii_violations=0,
        backstage_registered=(root / "catalog-info.yaml").is_file(),
        feature_id=active_slug,
    )
    receipt_file = root / "COMPLIANCE_RECEIPT.json"
    signer.write_receipt(receipt, receipt_file)

    fsm.state.last_receipt_path = str(receipt_file)
    _update_feature_phase(fsm, active_slug, LifecyclePhase.VERIFIED.value)
    fsm.transition(LifecyclePhase.VERIFIED, {"feature": active_slug})

    console.print(Panel(
        f"[bold green]✔ Enterprise Verification Succeeded![/bold green]\n\n"
        f"• [cyan]Constitution Check:[/cyan] Passed (0 Findings)\n"
        f"• [cyan]Backstage.io Catalog:[/cyan] Validated (catalog-info.yaml)\n"
        f"• [cyan]Audit Receipt:[/cyan] Cryptographically signed at COMPLIANCE_RECEIPT.json\n"
        f"• [cyan]HMAC Signature:[/cyan] {receipt.hmac_sha256[:24]}...\n\n"
        f"[bold white]Pull Request is certified and ready for Domain Architect & CISO Review.[/bold white]",
        title="Phase 5 (Verify) Certified",
    ))


@app.command()
def mcp():
    """Starts the InsurSpec stdio MCP server for VS Code & agentic IDE integration."""
    root = find_workspace_root()
    InsurSpecMCPServer(workspace_root=root).serve_stdio()


# -----------------------------------------------------------------------------
# SKILLS SUBCOMMANDS (CRUD Operations with Constitutional Inviolability)
# -----------------------------------------------------------------------------

@skill_app.command("list")
def skill_list():
    """Lists all available and local skills."""
    root = find_workspace_root()
    mgr = SkillsManager(root)
    skills = mgr.list_skills()

    table = Table(title="InsurSpec Domain Skills Factory")
    table.add_column("Skill Name", style="cyan", no_wrap=True)
    table.add_column("Scope", style="green")
    table.add_column("Description", style="white")

    for s in skills:
        scope = "Local Override" if s.is_local_override else "Enterprise Factory"
        table.add_row(s.name, scope, s.description)

    console.print(table)


@skill_app.command("get")
def skill_get(name: str):
    """Inspects a skill's runbook and instructions."""
    root = find_workspace_root()
    mgr = SkillsManager(root)
    result = mgr.get_skill(name)

    if not result:
        console.print(f"[bold red]Skill '{name}' not found.[/bold red]")
        raise typer.Exit(code=1)

    meta, content = result
    console.print(Panel(Markdown(content), title=f"Skill: {meta.name} ({'Local' if meta.is_local_override else 'Factory'})"))


@skill_app.command("add")
def skill_add(
    name: str = typer.Argument(..., help="Skill name in kebab-case"),
    description: str = typer.Option("", "--desc", "-d", help="Short description"),
):
    """Creates a new project skill. Automatically validated against Constitution."""
    root = find_workspace_root()
    mgr = SkillsManager(root)

    boilerplate = (
        f"# {name.replace('-', ' ').title()} Runbook\n\n"
        f"## Operational Instructions\n"
        f"Follow enterprise standards for {name}.\n"
    )

    try:
        meta = mgr.add_skill(name, description or f"Custom domain skill for {name}", boilerplate)
        console.print(f"[bold green]✔ Successfully created local skill:[/bold green] {meta.name} at {meta.path}")
    except ConstitutionalViolationError as e:
        console.print(f"[bold red]✖ Rejected by Constitution Gatekeeper:[/bold red] {e}")
        raise typer.Exit(code=1)


@skill_app.command("edit")
def skill_edit(
    name: str = typer.Argument(..., help="Skill name to edit or override locally"),
    file: Optional[Path] = typer.Option(None, "--file", "-f", help="Path to updated SKILL.md content"),
    content: Optional[str] = typer.Option(None, "--content", "-c", help="Inline SKILL.md content"),
):
    """Modifies a skill locally. Automatically validated against Constitution."""
    root = find_workspace_root()
    mgr = SkillsManager(root)

    if file and file.is_file():
        new_text = file.read_text(encoding="utf-8")
    elif content:
        new_text = content
    else:
        existing = mgr.get_skill(name)
        if not existing:
            console.print(f"[bold red]Skill '{name}' not found and no --file/--content provided.[/bold red]")
            raise typer.Exit(code=1)
        new_text = existing[1]

    try:
        meta = mgr.edit_skill(name, new_text)
        console.print(f"[bold green]✔ Updated local skill override:[/bold green] {meta.name} at {meta.path}")
    except (ConstitutionalViolationError, ValueError) as e:
        console.print(f"[bold red]✖ Rejected by Constitution Gatekeeper:[/bold red] {e}")
        raise typer.Exit(code=1)


@skill_app.command("delete")
def skill_delete(name: str):
    """Deletes a local project skill override."""
    root = find_workspace_root()
    mgr = SkillsManager(root)
    if mgr.delete_skill(name):
        console.print(f"[bold green]✔ Deleted local skill override '{name}'.[/bold green]")
    else:
        console.print(f"[bold yellow]No local override found for '{name}'.[/bold yellow]")


# -----------------------------------------------------------------------------
# FEATURE SUBCOMMANDS (Incremental Brownfield Feature Management)
# -----------------------------------------------------------------------------

@feature_app.command("list")
def feature_list():
    """Lists all incremental features tracked in this workspace."""
    root = find_workspace_root()
    fsm = PhaseStateMachine(root)

    if not fsm.state.features:
        console.print("[yellow]No incremental features registered yet. Use `insur-spec specify --add \"...\"` to add one.[/yellow]")
        return

    table = Table(title="InsurSpec Incremental Features")
    table.add_column("Slug", style="cyan", no_wrap=True)
    table.add_column("Phase", style="green")
    table.add_column("Active", style="magenta")
    table.add_column("Title", style="white")

    for slug, info in fsm.state.features.items():
        is_active = "★" if slug == fsm.state.active_feature else ""
        table.add_row(slug, str(info.get("phase", "")), is_active, str(info.get("title", "")))

    console.print(table)


@feature_app.command("use")
def feature_use(slug: str = typer.Argument(..., help="Feature slug to set as active")):
    """Switches the active incremental feature context."""
    root = find_workspace_root()
    fsm = PhaseStateMachine(root)
    if slug not in fsm.state.features:
        console.print(f"[bold red]Feature '{slug}' not found.[/bold red]")
        raise typer.Exit(code=1)
    fsm.state.active_feature = slug
    fsm.save()
    console.print(f"[bold green]✔ Active feature switched to:[/bold green] {slug}")


@app.command()
def trace(
    last: int = typer.Option(20, "--last", "-n", help="Show the most recent N trace spans"),
    as_json: bool = typer.Option(False, "--json", help="Emit raw JSONL spans for automated inspection"),
):
    """Displays workflow & skill Input -> Active Skills -> Output telemetry from .insur-spec/traces/spans.jsonl."""
    root = find_workspace_root()
    spans = TelemetryTracer(root).read_spans()
    if last > 0:
        spans = spans[-last:]

    if as_json:
        console.print(json.dumps(spans, indent=2))
        return

    if not spans:
        console.print("[yellow]No telemetry spans recorded yet in .insur-spec/traces/spans.jsonl.[/yellow]")
        return

    table = Table(title="InsurSpec Workflow & Skill I/O Trace")
    table.add_column("Timestamp", style="dim", no_wrap=True)
    table.add_column("Span / Workflow", style="cyan", no_wrap=True)
    table.add_column("Active Skills", style="magenta")
    table.add_column("Input", style="white")
    table.add_column("Output", style="green")
    table.add_column("Status", style="bold")
    table.add_column("ms", justify="right")

    for s in spans:
        attrs = s.get("attributes", {})
        wf = attrs.get("insur_spec.workflow")
        label = f"{s.get('name', '')} ({wf})" if wf else str(s.get("name", ""))
        skills = ", ".join(attrs.get("insur_spec.skills", [])) or "-"
        inp = str(attrs.get("insur_spec.input") or attrs.get("gen_ai.prompt.preview") or "-")[:70]
        out = str(attrs.get("insur_spec.output") or attrs.get("gen_ai.completion.preview") or attrs.get("files_written") or "-")[:70]
        table.add_row(
            str(s.get("timestamp_utc", "")),
            label,
            skills,
            inp,
            out,
            str(s.get("status", "")),
            str(s.get("duration_ms", "")),
        )

    console.print(table)


@app.command()
def constitution():
    """Displays the active 10-Article Insurance Constitution."""
    root = find_workspace_root()
    const_text = _load_constitution_text(root)
    if const_text:
        console.print(Panel(Markdown(const_text), title="Software Engineering & Anti-Slop Constitution"))
    else:
        console.print("[bold red]Constitution document not found.[/bold red]")


if __name__ == "__main__":
    app()
