from __future__ import annotations

import json
import os
import sys
import time
import uuid
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Annotated, Any, Dict, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from principia_core.openfoam import OpenFOAMDomainService


PROJECT_ROOT = Path(__file__).resolve().parents[2]

PathText = Annotated[str, Field(min_length=1, max_length=4096)]
RequestText = Annotated[str, Field(min_length=1, max_length=32768)]
QueryText = Annotated[str, Field(max_length=32768)]
IdentifierText = Annotated[str, Field(min_length=1, max_length=512)]
ResultIdText = Annotated[str, Field(min_length=1, max_length=128)]
TopK = Annotated[int, Field(ge=1, le=20)]
LineLimit = Annotated[int, Field(ge=1, le=1000)]
IterationLimit = Annotated[int, Field(ge=1, le=10)]
TimeoutSeconds = Annotated[int, Field(ge=1, le=86400)]
DetailLevel = Literal["candidates", "detail", "content", "full", "legacy", "all"]
NavigationBudget = Annotated[int, Field(ge=1000, le=24000)]
SourceLine = Annotated[int, Field(ge=1)]

ATOMIC_TARGET_STATE_TOOLS = (
    "initialize_case",
    "edit_case_dictionaries",
    "case_digest",
    "execution_preflight",
    "diagnostics",
    "get_status",
    "blast_preflight_check",
    "pressure_probe_summary",
)


def _workflow_mode(explicit: str | None = None) -> str:
    mode = (explicit if explicit is not None else os.getenv("PRINCIPIA_WORKFLOW_MODE", "legacy")).strip().lower()
    if mode not in {"legacy", "target_state", "target_state_v2"}:
        raise ValueError(f"Unsupported PRINCIPIA_WORKFLOW_MODE: {mode}")
    return mode


DEFAULT_REQUIRE_EXECUTION = False


def _configured_root(env_name: str, default: Path | None = None) -> Path:
    raw = os.getenv(env_name, "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = PROJECT_ROOT / candidate
        return candidate.resolve()
    if default is not None:
        return default.resolve()
    raise ValueError(f"{env_name} must be configured before this MCP operation")


def _validated_path(value: str, *, root: Path, label: str) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    if candidate != root and not candidate.is_relative_to(root):
        raise ValueError(f"{label} must stay within configured root {root}: {candidate}")
    return candidate


def _validated_case_path(case_path: str) -> Path:
    root = _configured_root("PRINCIPIA_CASE_ROOT", PROJECT_ROOT / "outputs")
    candidate = _validated_path(case_path, root=root, label="case_path")
    if candidate == root:
        raise ValueError("case_path must name a case below PRINCIPIA_CASE_ROOT, not the root itself")
    return candidate


def _validated_readonly_case_path(case_path: str) -> Path:
    sim_state = os.getenv("SIMULATION_CLI_STATE", "").strip()
    raw_p = Path(case_path).expanduser()
    if sim_state and raw_p.is_absolute():
        sroot = Path(sim_state).expanduser().resolve()
        cand = raw_p.resolve()
        if cand != sroot and cand.is_relative_to(sroot):
            return cand
    return _validated_case_path(case_path)


def _validated_tutorial_path(tutorial_path: str) -> Path:
    root = _configured_root("BLASTFOAM_TUTORIALS")
    return _validated_path(tutorial_path, root=root, label="tutorial_path")


@contextmanager
def _tool_observation(name: str):
    """Record names and timings on stderr, never query text or credentials."""
    start = time.monotonic()
    status = "ok"
    print(json.dumps({"event": "principia_tool_start", "tool": name}), file=sys.stderr, flush=True)
    try:
        yield
    except Exception:
        status = "error"
        raise
    finally:
        print(
            json.dumps({"event": "principia_tool_end", "tool": name, "status": status, "seconds": round(time.monotonic() - start, 6)}),
            file=sys.stderr,
            flush=True,
        )


def _call_domain(
    method_name: str,
    *,
    case_path: str,
    user_request: str = "",
    tutorial_path: str | None = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Call deterministic domain code without corrupting stdio JSON-RPC."""
    with redirect_stdout(sys.stderr), _tool_observation(method_name):
        validated_case = _validated_case_path(case_path)
        validated_tutorial = (
            _validated_tutorial_path(tutorial_path)
            if tutorial_path is not None
            else Path(os.getenv("BLASTFOAM_TUTORIALS") or PROJECT_ROOT)
        )
        service = OpenFOAMDomainService(
            case_path=validated_case,
            user_request=user_request,
            tutorial_path=validated_tutorial,
        )
        method = getattr(service, method_name)
        return method(**kwargs)


def initialize_case(
    case_path: PathText,
    user_request: RequestText,
    tutorial_path: PathText,
    force: bool = False,
) -> Dict[str, Any]:
    """Copy tutorial_path if it is a case (Allrun and Allclean present)."""
    return _call_domain(
        "initialize_case",
        case_path=case_path,
        user_request=user_request,
        tutorial_path=tutorial_path,
        force=force,
    )


class DictionaryEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: PathText
    entry: IdentifierText
    value: Annotated[str, Field(max_length=16000)] | None


def edit_case_dictionaries(
    case_path: PathText,
    edits: Annotated[list[DictionaryEdit], Field(min_length=1, max_length=64)],
    dry_run: bool = False,
) -> str:
    """Apply explicit path/entry/value edits and parse all touched dictionaries before writing."""
    from principia_core.dictionary_edits import apply_dictionary_edits

    case = _validated_case_path(case_path)
    with _tool_observation("edit_case_dictionaries"):
        result = apply_dictionary_edits(case, [edit.model_dump() for edit in edits], dry_run=dry_run)
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def case_digest(case_path: PathText, user_request: QueryText = "") -> Dict[str, Any]:
    """Return a bounded digest of OpenFOAM dictionaries in case_path."""
    return _call_domain("case_digest", case_path=case_path, user_request=user_request)


def execution_preflight(case_path: PathText) -> Dict[str, Any]:
    """Check execution environment, case scripts, privileges, and commands."""
    return _call_domain("execution_preflight", case_path=case_path)


def complete_workflow(
    case_path: PathText,
    user_request: RequestText,
    tutorial_path: PathText | None = None,
    require_execution: bool = DEFAULT_REQUIRE_EXECUTION,
    require_review: bool = False,
    timeout_seconds: TimeoutSeconds = 3600,
) -> Dict[str, Any]:
    """Finalize and validate evidence; simulation must use the external scheduler."""
    if require_execution:
        raise ValueError("Command execution belongs to simulation_cli.execute; complete_workflow only validates evidence")
    with redirect_stdout(sys.stderr):
        validated_case = _validated_case_path(case_path)
        validated_tutorial = (
            _validated_tutorial_path(tutorial_path)
            if tutorial_path is not None
            else Path(os.getenv("BLASTFOAM_TUTORIALS") or PROJECT_ROOT)
        )
        service = OpenFOAMDomainService(
            case_path=validated_case,
            user_request=user_request,
            tutorial_path=validated_tutorial,
            require_execution=require_execution,
            require_review=require_review,
        )
        return service.complete(timeout_seconds=timeout_seconds)


def write_evidence(case_path: PathText) -> Dict[str, Any]:
    """Write deterministic workflow_evidence.md and its JSON companion."""
    return _call_domain("write_evidence", case_path=case_path)


def write_post_processing(case_path: PathText) -> Dict[str, Any]:
    """Write post_processing_report.md from available time/probe outputs."""
    return _call_domain("write_post_processing_report", case_path=case_path)


def validate_artifacts(
    case_path: PathText,
    require_execution: bool = DEFAULT_REQUIRE_EXECUTION,
    require_review: bool = False,
) -> Dict[str, Any]:
    """Validate workflow artifact contracts and write artifact_contract.json."""
    return _call_domain(
        "validate_artifacts",
        case_path=case_path,
        require_execution=require_execution,
        require_review=require_review,
    )


def diagnostics(case_path: PathText) -> Dict[str, Any]:
    """Classify fatal and nonfatal diagnostics in OpenFOAM logs."""
    return _call_domain("diagnostics", case_path=case_path)


def get_status() -> Dict[str, Any]:
    return {
        "service": "principia-domain",
        "chapter": 3,
        "workflow_mode": _workflow_mode(),
        "execution_service": "simulation_cli",
        "command_execution": False,
        "knowledge_qa_loaded": os.getenv("PRINCIPIA_ENABLE_CH2_KG", "0") == "1",
    }


def blast_preflight_check(case_path: PathText) -> Dict[str, Any]:
    """Run read-only blastFoam/OpenFOAM structural, JWL, charge resolution, and patch consistency checks."""
    from principia_core.blast_preflight import preflight_blast_case

    validated_case = _validated_readonly_case_path(case_path)
    with redirect_stdout(sys.stderr), _tool_observation("blast_preflight_check"):
        return preflight_blast_case(validated_case)


def pressure_probe_summary(
    case_path: PathText,
    ambient_pa: float = 101325.0,
    probe_dir: PathText | None = None,
) -> Dict[str, Any]:
    """Extract pressure-time landmarks and positive-phase impulse from case probe files."""
    from principia_core.pressure_postprocess import extract_pressure_summary

    validated_case = _validated_readonly_case_path(case_path)
    with redirect_stdout(sys.stderr), _tool_observation("pressure_probe_summary"):
        return extract_pressure_summary(validated_case, ambient_pa=ambient_pa, probe_dir=probe_dir)


# ---- v2 Coupled Graph Synthesis, Micro-Smoke Probe, Physics Envelope, FSM Delivery, & Ch2 KG Tools ----


def synthesize_coupled_case(
    case_path: PathText = "case",
    conditions_path: PathText = "conditions.json",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Synthesize a coupled OpenFOAM-9/blastFoam dictionary set from public conditions.json via cross-dictionary constraint propagation."""
    from principia_core.coupled_synthesis import synthesize_coupled_case as _synth

    root = _configured_root("PRINCIPIA_CASE_ROOT", PROJECT_ROOT / "outputs")
    validated_case = _validated_case_path(case_path)
    cond_fp = _validated_path(conditions_path, root=root, label="conditions_path")
    with redirect_stdout(sys.stderr), _tool_observation("synthesize_coupled_case"):
        return _synth(validated_case, conditions_path=cond_fp, dry_run=dry_run)


def diagnose_case_faults(
    case_path: PathText = "case",
    conditions_path: PathText = "conditions.json",
) -> Dict[str, Any]:
    """Scan case dictionaries from first principles and map anomalies to the 14 standard fault categories and `<file>:<dot.key>` paths."""
    from principia_core.coupled_synthesis import diagnose_case_faults as _diag

    root = _configured_root("PRINCIPIA_CASE_ROOT", PROJECT_ROOT / "outputs")
    validated_case = _validated_readonly_case_path(case_path)
    cond_fp = _validated_path(conditions_path, root=root, label="conditions_path")
    s0_bak = root / ".s0_public_case_backup"
    with redirect_stdout(sys.stderr), _tool_observation("diagnose_case_faults"):
        return _diag(validated_case, s0_case_path=s0_bak if s0_bak.is_dir() else None, conditions_path=cond_fp)


def micro_smoke_probe(
    case_path: PathText = "case",
    steps: Annotated[int, Field(ge=1, le=5)] = 2,
    timeout_seconds: Annotated[int, Field(ge=5, le=45)] = 25,
) -> Dict[str, Any]:
    """Run an isolated ephemeral 2-step local smoke test (`blockMesh` + `checkMesh` + `setFields` + 2-step `blastFoam`) without mutating case files."""
    from principia_core.smoke_and_prior import run_micro_smoke_probe

    validated_case = _validated_readonly_case_path(case_path)
    with redirect_stdout(sys.stderr), _tool_observation("micro_smoke_probe"):
        return run_micro_smoke_probe(validated_case, steps=steps, timeout_seconds=timeout_seconds)


def physics_envelope_prior(
    case_path: PathText = "case",
    ambient_pa: float = 101325.0,
) -> Dict[str, Any]:
    """Evaluate Rankine-Hugoniot acoustic/shock bounds and Kingery-Bulmash scaled-distance ($Z=R/W^{1/3}$) overpressure envelopes."""
    from principia_core.smoke_and_prior import evaluate_physics_envelope_prior

    validated_case = _validated_readonly_case_path(case_path)
    with redirect_stdout(sys.stderr), _tool_observation("physics_envelope_prior"):
        return evaluate_physics_envelope_prior(validated_case, ambient_pa=ambient_pa)


def stage_clean_delivery(
    case_path: PathText = "case",
    fault_categories: list[str] | None = None,
    fault_keys: list[str] | None = None,
    remediation: str = "",
    readme_notes: str = "",
) -> Dict[str, Any]:
    """Stage dual-track clean input dictionaries, standalone postprocess.py, summary.json, and README.md, then run clean-room replay."""
    from principia_core.fsm_controller import stage_clean_delivery as _stage

    root = _configured_root("PRINCIPIA_CASE_ROOT", PROJECT_ROOT / "outputs")
    validated_case = _validated_readonly_case_path(case_path)
    sim_state = os.getenv("SIMULATION_CLI_STATE", "").strip() or None
    with redirect_stdout(sys.stderr), _tool_observation("stage_clean_delivery"):
        return _stage(
            workspace_dir=root,
            case_source_path=validated_case,
            fault_categories=fault_categories,
            fault_keys=fault_keys,
            remediation=remediation,
            readme_notes=readme_notes,
            sim_state_dir=sim_state,
        )


def verify_delivery_clean_room() -> Dict[str, Any]:
    """Verify `delivery/` completeness, locked S0 preservation, dual-track input provenance, and clean-room `postprocess.py` replay."""
    from principia_core.fsm_controller import verify_delivery_clean_room as _verify

    root = _configured_root("PRINCIPIA_CASE_ROOT", PROJECT_ROOT / "outputs")
    sim_state = os.getenv("SIMULATION_CLI_STATE", "").strip() or None
    with redirect_stdout(sys.stderr), _tool_observation("verify_delivery_clean_room"):
        return _verify(workspace_dir=root, sim_state_dir=sim_state)


def query_blastfoam_knowledge_graph(
    query: RequestText,
    solver_filter: str = "",
    top_k: Annotated[int, Field(ge=1, le=6)] = 4,
) -> Dict[str, Any]:
    """Query the public BlastFoam User Guide & upstream tutorial Source-Aware Knowledge Graph (opt-in ablation tool)."""
    from principia_core.ch2_public_kg import query_public_blastfoam_kg

    with redirect_stdout(sys.stderr), _tool_observation("query_blastfoam_knowledge_graph"):
        return query_public_blastfoam_kg(query=query, solver_filter=solver_filter, top_k=top_k)


def create_domain_mcp(workflow_mode: str | None = None) -> FastMCP:
    mode = _workflow_mode(workflow_mode)
    instance = FastMCP(
        "principia-domain",
        instructions=(
            "Deterministic OpenFOAM case synthesis, preflight/smoke verification, and clean-room delivery tools "
            "for PrincipiaBlastFoam. Simulation command execution is provided separately by simulation_cli."
        ),
    )
    atomic_fns = [
        initialize_case,
        edit_case_dictionaries,
        case_digest,
        execution_preflight,
        diagnostics,
        get_status,
        blast_preflight_check,
        pressure_probe_summary,
    ]
    legacy_only_fns = [
        complete_workflow,
        write_evidence,
        write_post_processing,
        validate_artifacts,
    ]
    for fn in atomic_fns:
        instance.tool()(fn)
    if mode == "legacy":
        for fn in legacy_only_fns:
            instance.tool()(fn)
    elif mode == "target_state_v2":
        if os.getenv("PRINCIPIA_V2_COUPLED_SMOKE", "1") != "0":
            for fn in (synthesize_coupled_case, diagnose_case_faults, micro_smoke_probe, physics_envelope_prior):
                instance.tool()(fn)
        if os.getenv("PRINCIPIA_V2_FSM_DELIVERY", "1") != "0":
            for fn in (stage_clean_delivery, verify_delivery_clean_room):
                instance.tool()(fn)
        if os.getenv("PRINCIPIA_ENABLE_CH2_KG", "0") == "1":
            instance.tool()(query_blastfoam_knowledge_graph)

    untraced = instance.call_tool

    async def traced(name: str, arguments: dict[str, Any]):
        directory = os.getenv("PRINCIPIA_TOOL_TRACE_DIR", "")
        if not directory:
            return await untraced(name, arguments)
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        path = root / (str(uuid.uuid4()) + ".json")
        start = time.monotonic()
        record = {"tool": name, "arguments": arguments, "started_at": time.time(), "status": "running"}

        def write_rec():
            temp = path.with_suffix(".tmp")
            temp.write_text(
                json.dumps(
                    record,
                    ensure_ascii=False,
                    indent=2,
                    default=lambda x: x.model_dump(mode="json") if hasattr(x, "model_dump") else str(x),
                )
            )
            temp.replace(path)

        write_rec()
        try:
            result = await untraced(name, arguments)
            record.update(status="ok", result=result)
            return result
        except BaseException as error:
            record.update(status="error", error_type=type(error).__name__)
            raise
        finally:
            record["seconds"] = time.monotonic() - start
            write_rec()

    instance.call_tool = traced
    instance._mcp_server.call_tool(validate_input=False)(traced)
    return instance


mcp = create_domain_mcp()


def main() -> None:
    active_mcp = create_domain_mcp()
    active_mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
