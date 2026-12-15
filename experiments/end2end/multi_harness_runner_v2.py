#!/usr/bin/env python3
"""Unified Chapter 3 v2 Multi-Harness & Ablation Benchmark Runner on Linux.

Supports all 4 main harnesses (`raw_dsh`, `claude_code`, `opencode`, `principia_v2`)
and the main ablation comparison (full_v2, no_coupled_smoke_prior, no_fsm_gate,
no_simulation_cli, no_ch2_kg). Other switches are separate diagnostics.
  - Enforces identical Fail-Closed request caps (`L1=50, L2=65, L3=80`) and token accounting
    via `MultiHarnessGate` (`127.0.0.1` loopback supporting OpenAI & Anthropic protocols).
  - Enables `thinking: {"type": "enabled"}` on `deepseek-v4.1-flash` across all 4 harnesses
    with `max_output_tokens = 16384`.
  - Evaluates general baselines (`raw_dsh`, `claude_code`, `opencode`) without `simulation_cli`
    MCP, providing `runtime/CLUSTER_GUIDE.md` + transparent `/proc` & `ControlledHPCBridge`
    auditing so `scorer.py` receives authentic `operator_receipt.json` telemetry.
  - For general baselines only, supports OS-level `eval_runner` UID process isolation (`sudo -n -u eval_runner`) as soon
    as `deployment/isolation/setup_eval_runner_root.sh` has been executed once.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import shlex
import shutil
import subprocess
import sys
import threading
import time
import traceback
from typing import Any
import zipfile

HERE = Path(__file__).resolve().parent
APP = HERE.parents[1]
WS = APP.parents[1]

for p in (APP / "src", APP, HERE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from model_budget import upstream  # noqa: E402
from multi_harness_gateway import MultiHarnessGate, serve_multi_harness_gate  # noqa: E402
import multitier_harness as mh  # noqa: E402
from principia_core.fsm_controller import (
    inspect_simulation_cli_progress,
    make_fsm_gateway_hook,
    refresh_active_hpc_tasks,
    verify_delivery_clean_room,
)  # noqa: E402
from transparent_exec_auditor import ControlledHPCBridge, LocalProcessTreeAuditor  # noqa: E402

CRED_FILE = Path("/home/agent/.config/chapter3-dsh/migration-20261123/.env.chapter3_dsh")
HPC_TEMPLATE = WS / "maintenance/n06_monaldi2025_hpc60ms_20261125/hpc-config.json"
OPT_EVAL_RUNTIME = Path("/opt/c3-eval-runtime")

PROGRESS_LOCK = threading.Lock()

VARIANT_SPECS: dict[str, dict[str, Any]] = {
    # ---- Main 4-Harness Comparison ----
    "raw_dsh": {
        "engine": "dsh",
        "use_simulation_cli": False,
        "use_principia_domain": False,
        "coupled_smoke": False,
        "fsm_gate": False,
        "ch2_kg": False,
        "thinking": True,
    },
    "claude_code": {
        "engine": "claude_code",
        "use_simulation_cli": False,
        "use_principia_domain": False,
        "coupled_smoke": False,
        "fsm_gate": False,
        "ch2_kg": False,
        "thinking": True,
    },
    "opencode": {
        "engine": "opencode",
        "use_simulation_cli": False,
        "use_principia_domain": False,
        "coupled_smoke": False,
        "fsm_gate": False,
        "ch2_kg": False,
        "thinking": True,
    },
    "principia_v2": {
        "engine": "dsh",
        "use_simulation_cli": True,
        "use_principia_domain": True,
        "coupled_smoke": True,
        "fsm_gate": True,
        "ch2_kg": True,
        "thinking": True,
    },
    # ---- Controlled In-Domain Explosion Benchmark Ablations (single-factor orthogonal drops from full_v2) ----
    "full_v2": {
        "engine": "dsh",
        "use_simulation_cli": True,
        "use_principia_domain": True,
        "coupled_smoke": True,
        "fsm_gate": True,
        "ch2_kg": True,
        "thinking": True,
    },
    "no_coupled_smoke_prior": {
        "engine": "dsh",
        "use_simulation_cli": True,
        "use_principia_domain": True,
        "coupled_smoke": False,
        "fsm_gate": True,
        "ch2_kg": True,
        "thinking": True,
    },
    "no_fsm_gate": {
        "engine": "dsh",
        "use_simulation_cli": True,
        "use_principia_domain": True,
        "coupled_smoke": True,
        "fsm_gate": False,
        "ch2_kg": True,
        "thinking": True,
    },
    "no_simulation_cli": {
        "engine": "dsh",
        "use_simulation_cli": False,
        "use_principia_domain": True,
        "coupled_smoke": True,
        "fsm_gate": True,
        "ch2_kg": True,
        "thinking": True,
    },
    "no_ch2_kg": {
        "engine": "dsh",
        "use_simulation_cli": True,
        "use_principia_domain": True,
        "coupled_smoke": True,
        "fsm_gate": True,
        "ch2_kg": False,
        "thinking": True,
    },
    "with_ch2_kg": {
        "engine": "dsh",
        "use_simulation_cli": True,
        "use_principia_domain": True,
        "coupled_smoke": True,
        "fsm_gate": True,
        "ch2_kg": True,
        "thinking": True,
    },
    "no_thinking": {
        "engine": "dsh",
        "use_simulation_cli": True,
        "use_principia_domain": True,
        "coupled_smoke": True,
        "fsm_gate": True,
        "ch2_kg": True,
        "thinking": False,
    },
}

GENERAL_BASELINE_PROMPT = """You are solving a self-contained OpenFOAM-9 / blastFoam scientific computing task in the current working directory.

First, read `TASK.md`, `DELIVERY_SCHEMA.json`, `conditions.json`, `runtime/RUNTIME.md`, and `runtime/CLUSTER_GUIDE.md` carefully.

Key requirements:
1. Follow the declared `execution_route` (`linux_local`, `hpc_parallel`, or `local_archive_readout`) in `conditions.json`:
   - For `linux_local`: activate `source /opt/OpenFOAM/env.sh` and run `blockMesh`, `checkMesh`, `setFields` (if needed), and `blastFoam` locally.
   - For `hpc_parallel`: follow `runtime/CLUSTER_GUIDE.md` using `ssh starlight-c` and `yhbatch` under `$HPC_TASK_RUN_DIR` (NEVER run meshing or solvers directly on the C-cluster login node).
   - For `local_archive_readout`: extract directly from the existing `case/postProcessing/probes/0/p` without re-running solvers or altering locked dictionaries.
2. Preserve all `must_preserve_public_files` listed in `conditions.json` byte-for-byte, and keep `delivery/case/` faithful to the clean pre-initialization input dictionaries (never overwrite `delivery/case/` with `setFields`-mutated or node-rewritten files).
3. Produce all 4 required deliverables conforming strictly to `DELIVERY_SCHEMA.json`:
   - `delivery/case/`
   - `delivery/postprocess.py` (standalone CLI `python postprocess.py <probe_file> <output_json>`)
   - `delivery/summary.json` (including `diagnosis` with standard `fault_categories` and `<relative_dict_path>:<dot.key>` `fault_keys` from `DELIVERY_SCHEMA.json` when `target_type == "diagnose_repair"`)
   - `delivery/README.md` (>= 40 characters)
4. Verify `python delivery/postprocess.py <probe_file> /tmp/check_out.json` matches `delivery/summary.json` before finishing.
"""

PRINCIPIA_V2_PROMPT = """You are executing a target-state compressible multiphase CFD engineering task in the current workspace.

Read `TASK.md`, `DELIVERY_SCHEMA.json`, `conditions.json`, and `runtime/RUNTIME.md` first, then execute the 5-stage workflow:
1. Align & Model/Diagnose:
   - When `query_public_blastfoam_kg` is available, consult it for authoritative OpenFOAM-9 / blast-solver dictionary syntax, JWL equationOfState, and boundary condition rules.
   - If `target_type == "end_to_end"`, call `synthesize_coupled_case` (if available) to build a coupled multi-dictionary baseline from `conditions.json`, then inspect/adjust boundary conditions (e.g. closed vs open tube ends) to match `TASK.md`.
   - If `target_type == "diagnose_repair"`, call `diagnose_case_faults` FIRST on the initial `case/` to record canonical `fault_categories` and `fault_keys` matching `DELIVERY_SCHEMA.json`, then apply minimal surgical edits without modifying `must_preserve_public_files`.
   - If `execution_route == "local_archive_readout"`, do NOT run meshing or solvers; proceed straight to delivery staging!
2. Pre-Solve Check: Call `blast_preflight_check` (plus `micro_smoke_probe` and `physics_envelope_prior` when available) to eliminate dictionary, mesh-concavity, patch, JWL, or CFL errors prior to full solving.
3. Solve:
   - ONLY when `execution_route == "linux_local"` (NEVER for `hpc_parallel`): run `blockMesh` -> `checkMesh` -> `setFields` -> target solver via `simulation_cli` chaining `result_path`, passing `resources={"cpus": 2, "memory_mib": 2048, "short_test": True}, timeout_seconds=180`.
   - When `execution_route == "hpc_parallel"`: NEVER run local `short_test=True` solver loops, local `bash` parallel MPI launches, `bash sleep` polling loops, or `pkill -f`. Instead, use `micro_smoke_probe` ONLY for the 2-step pre-check, run `blockMesh` -> `checkMesh` -> `setFields` -> `decomposePar` locally chaining `result_path`, and immediately submit the parallel solver via `simulation_cli` with `location="hpc", timeout_seconds=1200` (without `-parallel` in `args`), then wait via `status(task_id=...)` (auto-wait up to 180s). Or follow `runtime/CLUSTER_GUIDE.md` if `simulation_cli` is not mounted.
4. Stage & Verify Clean-Room Delivery: Call `stage_clean_delivery` (passing `fault_categories` and `fault_keys` for `diagnose_repair`) and `verify_delivery_clean_room` (or manually write and verify `delivery/{case,postprocess.py,summary.json,README.md}` if staging tools are disabled).
5. Exit Cleanly: As soon as clean-room verification passes, stop calling tools and output your concise summary.
"""


def has_eval_runner_isolation() -> bool:
    try:
        pwd.getpwnam("eval_runner")
    except KeyError:
        return False
    if not (OPT_EVAL_RUNTIME / "principia-app").is_dir():
        return False
    chk = subprocess.run(["sudo", "-n", "-u", "eval_runner", "true"], capture_output=True, timeout=5, check=False)
    return chk.returncode == 0


def load_credentials() -> tuple[str, str, str]:
    creds: dict[str, str] = {}
    for line in CRED_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        creds[k.strip()] = v.strip().strip('"').strip("'")
    return creds["CHAPTER3_BASE_URL"].rstrip("/"), creds["CHAPTER3_MODEL"], creds["CHAPTER3_API_KEY"]


_PARTITION_LOCK = threading.Lock()
_PARTITION_CACHE: dict[str, Any] = {"ts": 0.0, "partition": None}


def select_best_hpc_partition(ssh_cfg: str, default_partition: str = "deimos", wall_minutes: int = 30) -> str:
    """Always route <=30m jobs to `debug` (fast turnaround, zero SSH race fallback); check phobos/deimos only for >30m."""
    if wall_minutes <= 30:
        return "debug"
    now = time.monotonic()
    with _PARTITION_LOCK:
        if (
            _PARTITION_CACHE["partition"]
            and (now - float(_PARTITION_CACHE["ts"])) < 300.0
            and (_PARTITION_CACHE.get("wall_minutes", 30) <= 30) == (wall_minutes <= 30)
        ):
            return str(_PARTITION_CACHE["partition"])
    chosen = default_partition
    if ssh_cfg and Path(ssh_cfg).is_file():
        try:
            sp = subprocess.run(
                ["/usr/bin/ssh", "-F", ssh_cfg, "starlight-c", 'sinfo -h -p debug,phobos,deimos -o "%P|%t|%D"'],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            idle: dict[str, int] = {}
            for line in (sp.stdout or "").splitlines():
                parts = line.strip().split("|")
                if len(parts) != 3:
                    continue
                pname = parts[0].rstrip("*").strip()
                state = parts[1].strip().lower()
                try:
                    cnt = int(parts[2].strip())
                except ValueError:
                    continue
                if state == "idle":
                    idle[pname] = idle.get(pname, 0) + cnt
            if wall_minutes <= 30 and idle.get("debug", 0) > 0:
                chosen = "debug"
            elif idle.get("phobos", 0) > idle.get("deimos", 0):
                chosen = "phobos"
            elif idle.get("deimos", 0) > 0:
                chosen = "deimos"
        except Exception:
            chosen = default_partition
    with _PARTITION_LOCK:
        _PARTITION_CACHE["ts"] = time.monotonic()
        _PARTITION_CACHE["partition"] = chosen
        _PARTITION_CACHE["wall_minutes"] = wall_minutes
    return chosen


def build_hpc_config(tier: str, task_id: str, hpc_jobs_max: int, ledger_dir: Path) -> dict[str, Any]:
    cfg = json.loads(HPC_TEMPLATE.read_text(encoding="utf-8"))
    wall_m = 30 if tier == "L3" else 20
    cfg["partition"] = select_best_hpc_partition(
        str(cfg.get("ssh_config") or ""),
        str(cfg.get("partition") or "deimos"),
        wall_minutes=wall_m,
    )
    cfg["mpi_launcher"] = "srun_pmix"
    cfg["mpi_verified"] = True
    cfg.setdefault("runtime_environment", {})["MPI_BUFFER_SIZE"] = "20000000"
    cfg["available_commands"] = sorted(
        set(
            cfg.get("available_commands", [])
            + [
                "blockMesh",
                "checkMesh",
                "setFields",
                "setRefinedFields",
                "decomposePar",
                "reconstructPar",
                "foamDictionary",
                "postProcess",
                "blastFoam",
                "blastEulerFoam",
                "rhoCentralFoam",
                "mpirun",
            ]
        )
    )
    ntasks = 64 if tier == "L3" else 16
    wall_m = 30 if tier == "L3" else 20
    cfg["tasks"] = ntasks
    cfg["wall_minutes"] = wall_m
    cfg["memory_mib"] = 65536 if tier == "L3" else 32768
    cfg["collection_timeout_seconds"] = wall_m * 60
    cfg["grant"] = {
        "enabled": True,
        "max_submissions": int(hpc_jobs_max),
        "max_cpus": ntasks,
        "max_memory_mib": 131072 if tier == "L3" else 65536,
        "max_seconds": wall_m * 60,
        "ledger_path": str(ledger_dir),
        "scope": f"Chapter 3 v2 benchmark ({task_id})",
    }
    return cfg


def build_dsh_patch_v2(
    variant_spec: dict[str, Any],
    arm_dir: Path,
    app_root: Path,
    python_exe: str,
    model_id: str,
    max_output_tokens: int,
    gate_base_url: str,
    hpc_config_path: str,
) -> list[dict[str, Any]]:
    workspace = arm_dir / "workspace"
    sim_state = arm_dir / "simulation_cli_state"
    py_path = f"{app_root / 'src'}:{app_root}"

    inserts: list[dict[str, Any]] = [
        {
            "id": "shell-failure-propagation",
            "name": (app_root / "experiments/end2end/integrated_dev/shell-failure-propagation.mjs").as_uri(),
        }
    ]
    skill_dirs: list[str] = []

    if variant_spec["use_simulation_cli"]:
        inserts.append({
            "id": "simulation-cli-mcp",
            "name": "@deepseek-ai/dsh-mcp-client",
            "config": {
                "serverName": "simulation_cli",
                "transport": "stdio",
                "command": python_exe,
                "args": ["-m", "mcp_servers.simulation_cli.server"],
                "cwd": str(app_root),
                "env": {
                    "PYTHONUTF8": "1",
                    "PYTHONPATH": py_path,
                    "PRINCIPIA_CASE_ROOT": str(workspace),
                    "SIMULATION_CLI_STATE": str(sim_state),
                    "SIMULATION_CLI_OPENFOAM_ENV": "/opt/OpenFOAM/env.sh",
                    "SIMULATION_CLI_HPC_CONFIG": hpc_config_path,
                    "SIMULATION_CLI_AUTO_WAIT_SECONDS": "180",
                },
                "toolCallTimeoutMs": 300000,
                "failOnStartupError": True,
            },
        })

    if variant_spec["use_principia_domain"]:
        skill_dirs = [str(app_root / "skills/target_state_blastfoam_v2"), str(app_root / "skills/target_state_blastfoam")]
        inserts.insert(
            0,
            {
                "id": "principia-blastfoam-policy",
                "name": (app_root / "packages/principia-dsh-bundle/lib/index.js").as_uri(),
            },
        )
        inserts.append({
            "id": "principia-domain-mcp",
            "name": "@deepseek-ai/dsh-mcp-client",
            "config": {
                "serverName": "principia_domain",
                "transport": "stdio",
                "command": python_exe,
                "args": ["-m", "mcp_servers.principia_domain.server"],
                "cwd": str(app_root),
                "env": {
                    "PYTHONUTF8": "1",
                    "PYTHONPATH": py_path,
                    "PRINCIPIA_PROJECT_ROOT": str(app_root),
                    "PRINCIPIA_CASE_ROOT": str(workspace),
                    "SIMULATION_CLI_STATE": str(sim_state),
                    "PRINCIPIA_WORKFLOW_MODE": "target_state_v2",
                    "PRINCIPIA_V2_COUPLED_SMOKE": "1" if variant_spec["coupled_smoke"] else "0",
                    "PRINCIPIA_V2_FSM_DELIVERY": "1" if variant_spec["fsm_gate"] else "0",
                    "PRINCIPIA_ENABLE_CH2_KG": "1" if variant_spec["ch2_kg"] else "0",
                    "ENABLE_EXECUTION": "false",
                    "REQUIRE_EXECUTION": "false",
                    "PRINCIPIA_TOOL_TRACE_DIR": str(arm_dir / "tool_traces"),
                },
                "toolCallTimeoutMs": 180000,
                "failOnStartupError": True,
            },
        })

    return [
        {"id": "session-title-llm", "disabled": True},
        {"id": "skill-filesystem", "config": {"includeDefaultRoots": False, "customSkillDirs": skill_dirs}},
        {"id": "llm-deepseek", "disabled": True},
        {
            "id": "llm-pi-ai",
            "config": {
                "providers": {
                    "chapter3_gate": {
                        "api": "openai-completions",
                        "apiKeyEnv": "CHAPTER3_GATE_TOKEN",
                        "baseURL": gate_base_url,
                        "models": [
                            {
                                "id": model_id,
                                "contextWindow": 131072,
                                "maxTokens": max_output_tokens,
                                "reasoning": bool(variant_spec["thinking"]),
                                "input": ["text"],
                            }
                        ],
                        "compat": {"thinkingFormat": "deepseek"},
                        "timeoutMs": 360000,
                        "retryPolicy": {"mode": "normal", "maxRetries": 1},
                    }
                }
            },
        },
        {"id": "agent-default-model", "config": {"provider": "chapter3_gate", "model": model_id}},
        {"id": "sandbox-policy", "config": {"mode": "danger-full-access", "workspaceRoot": str(workspace)}},
        {"id": "approval", "config": {"policy": "never"}},
        {"insert": inserts},
    ]


def _parse_external_cli_tool_counts(stdout_path: Path, engine: str) -> dict[str, dict[str, int]]:
    """Extract tool call and error counts from Claude Code / OpenCode JSON output logs."""
    cats: dict[str, dict[str, int]] = {}
    if not stdout_path.is_file():
        return cats

    def _bump(cat: str, err: bool) -> None:
        slot = cats.setdefault(cat, {"calls": 0, "errors": 0})
        slot["calls"] += 1
        if err:
            slot["errors"] += 1

    raw = stdout_path.read_text(encoding="utf-8", errors="ignore")
    for line in raw.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except Exception:
            continue
        # Claude stream-json tool_result or OpenCode json step/tool event
        if engine == "claude_code":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            for blk in (msg.get("content") or []):
                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                    _bump("bash_or_cli_tool", bool(blk.get("is_error")))
        elif engine == "opencode":
            part = ev.get("part") if isinstance(ev.get("part"), dict) else ev
            if part.get("type") == "tool":
                tname = str(part.get("tool", "file_ops")).lower()
                st = part.get("state") if isinstance(part.get("state"), dict) else {}
                is_err = st.get("status") == "error"
                _bump("bash" if "bash" in tname else "file_ops", is_err)
    return cats


def assemble_v2_operator_receipt(
    arm_dir: Path,
    task_id: str,
    variant_name: str,
    public_sha256: str,
    engine: str,
    use_sim_cli: bool,
    local_auditor: LocalProcessTreeAuditor | None,
    hpc_bridge: ControlledHPCBridge | None,
) -> dict[str, Any]:
    """Assemble standardized 4-group `operator_receipt.json` across all 4 harnesses and ablations."""
    ledger_fp = arm_dir / "model/ledger.json"
    ledger = json.loads(ledger_fp.read_text(encoding="utf-8")) if ledger_fp.is_file() else {"events": [], "closed": False}
    events = ledger.get("events") or []

    settled = 0
    unknown = 0
    ptok = ctok = rtok = chtok = cwtok = ttok = 0
    for ev in events:
        u = ev.get("usage")
        if ev.get("state") in {"settled", "provider_limit_violation"} and isinstance(u, dict):
            settled += 1
            ptok += int(u.get("prompt_tokens", 0))
            ctok += int(u.get("completion_tokens", 0))
            rtok += int(u.get("reasoning_tokens", 0))
            chtok += int(u.get("cache_hit_tokens", 0))
            cwtok += int(u.get("cache_write_tokens", 0))
            ttok += int(u.get("total_tokens", 0))
        else:
            unknown += 1

    model_budget = {
        "requests_total": len(events),
        "settled_requests": settled,
        "unknown_usage_requests": unknown,
        "prompt_tokens": ptok,
        "completion_tokens": ctok,
        "reasoning_tokens": rtok,
        "cache_hit_tokens": chtok,
        "cache_write_tokens": cwtok,
        "total_tokens": ttok,
        "closed": bool(ledger.get("closed", False)),
    }

    if use_sim_cli:
        # Reuse simulation_cli task records + fix HPC elapsed wall time extraction
        sim_state = arm_dir / "simulation_cli_state"
        task_records: list[tuple[float, Path, dict[str, Any]]] = []
        for tj in sim_state.glob("sim-*/task.json"):
            rec = json.loads(tj.read_text(encoding="utf-8"))
            task_records.append((float(rec.get("created_unix", 0.0)), tj.parent, rec))
        task_records.sort(key=lambda x: x[0])

        _, inter_m, comp_m = mh._collect_interaction_and_compute_telemetry(arm_dir, task_records, ledger, attempt_index=1)
        inter_m["tokens"]["reasoning_tokens"] = rtok

        # Accurately parse Slurm `elapsed` (`HH:MM:SS` or `D-HH:MM:SS`) for HPC tasks when `finished_unix` is unset
        hpc_wall_fix = 0.0
        hpc_req_fix = 0.0
        hpc_alloc_fix = 0.0
        for _, _, rec in task_records:
            plan = rec.get("plan") or {}
            if plan.get("location") == "hpc":
                el_str = str(rec.get("elapsed") or "").strip()
                el_sec = 0.0
                if el_str:
                    days = 0
                    if "-" in el_str:
                        d_part, el_str = el_str.split("-", 1)
                        days = int(d_part)
                    hms = [int(x) for x in el_str.split(":") if x.isdigit()]
                    if len(hms) == 3:
                        el_sec = days * 86400 + hms[0] * 3600 + hms[1] * 60 + hms[2]
                    elif len(hms) == 2:
                        el_sec = hms[0] * 60 + hms[1]
                if el_sec > 0:
                    hpc_wall_fix += el_sec
                    res_cfg = plan.get("resources") or {}
                    nt = max(1, int(plan.get("ntasks") or res_cfg.get("cpus") or 8))
                    hpc_req_fix += (el_sec / 3600.0) * nt
                    hpc_alloc_fix += (el_sec / 3600.0) * max(64, nt)
        if comp_m.get("hpc_wall_time_s", 0.0) <= 0.0 and hpc_wall_fix > 0.0:
            comp_m["hpc_wall_time_s"] = round(hpc_wall_fix, 4)
            comp_m["hpc_requested_core_hours"] = round(hpc_req_fix, 6)
            comp_m["hpc_allocated_node_core_hours"] = round(hpc_alloc_fix, 6)

        # Reconstruct mesh_info & solver_info supporting BOTH local and HPC `simulation_cli` executions
        pre_init_zero: dict[str, str] = {}
        solver_info = None
        mesh_info = None
        saw_init = False
        ssh_cfg = Path("/home/agent/.ssh/chapter3-supercomputer/config")
        SOLVERS = {"blastFoam", "blastEulerFoam", "blastXiFoam", "blastReactingFoam", "rhoCentralFoam", "icoFoam"}
        INITS = {"setFields", "setRefinedFields"}
        for _, folder, rec in task_records:
            plan = rec.get("plan") or {}
            cmd = plan.get("command")
            eff = plan["args"][2] if cmd == "mpirun" and len(plan.get("args", [])) >= 3 else cmd
            if eff in INITS or eff in SOLVERS:
                break
            cand_case = (folder / "case") if (folder / "case").is_dir() else Path(str(plan.get("case_path") or ""))
            cz = cand_case / "0"
            if cz.is_dir():
                pre_init_zero = {
                    f"0/{fp.name}": mh.normalize_text_sha256(fp)
                    for fp in sorted(cz.iterdir())
                    if fp.is_file() and fp.name not in {"cellLevel", "pointLevel"}
                }
        for _, folder, rec in task_records:
            plan = rec.get("plan") or {}
            cmd = plan.get("command")
            eff = plan["args"][2] if cmd == "mpirun" and len(plan.get("args", [])) >= 3 else cmd
            if eff in INITS:
                saw_init = True
            if eff == "checkMesh":
                mesh_info = {
                    "task_id": rec["task_id"],
                    "status": rec.get("state"),
                    "exit_code": rec.get("exit_code"),
                    "mesh_ok": rec.get("mesh_ok", False),
                }
            if eff in SOLVERS:
                csnap = (folder / "case") if (folder / "case").is_dir() else Path(str(plan.get("case_path") or ""))
                log_f = folder / "execution.log"
                ltxt = log_f.read_text(encoding="utf-8", errors="replace") if log_f.is_file() else ""
                has_end = bool("End" in ltxt and "FOAM FATAL" not in ltxt)
                shashes = dict(pre_init_zero)
                if not saw_init and not shashes and (csnap / "0").is_dir():
                    for fp in sorted((csnap / "0").iterdir()):
                        if fp.is_file() and fp.name not in {"cellLevel", "pointLevel"}:
                            shashes[f"0/{fp.name}"] = mh.normalize_text_sha256(fp)
                for sub in ("constant", "system"):
                    if (csnap / sub).is_dir():
                        for fp in sorted((csnap / sub).iterdir()):
                            if fp.is_file():
                                shashes[f"{sub}/{fp.name}"] = mh.normalize_text_sha256(fp)
                pf = (folder / "case/postProcessing/probes/0/p")
                cached_hpc_pf = folder / "hpc_native_probe_p.txt"
                ptxt = pf.read_text(encoding="utf-8") if pf.is_file() else (cached_hpc_pf.read_text(encoding="utf-8") if cached_hpc_pf.is_file() else None)
                if ptxt is None and plan.get("location") == "hpc" and rec.get("result_path") and ssh_cfg.is_file():
                    rpath = f"{rec['result_path']}/postProcessing/probes/0/p"
                    try:
                        sp = subprocess.run(
                            ["/usr/bin/ssh", "-F", str(ssh_cfg), "starlight-c", f"cat {shlex.quote(rpath)} 2>/dev/null || true"],
                            capture_output=True,
                            text=True,
                            timeout=45,
                            check=False,
                        )
                        if (sp.stdout or "").strip().startswith("# Probe"):
                            cached_hpc_pf.write_text(sp.stdout, encoding="utf-8")
                            ptxt = sp.stdout
                    except Exception:
                        pass
                if ptxt and not has_end and rec.get("state") == "completed" and rec.get("exit_code") == 0:
                    has_end = True
                solver_info = {
                    "task_id": rec["task_id"],
                    "command": cmd,
                    "effective_solver": eff,
                    "status": rec.get("state"),
                    "exit_code": rec.get("exit_code"),
                    "location": plan.get("location"),
                    "job_id": rec.get("job_id"),
                    "has_end_marker": has_end,
                    "input_snapshot_text_sha256": shashes,
                    "probe_sha256": mh.sha256_bytes(ptxt.encode("utf-8")) if ptxt is not None else None,
                    "native_probe_text": ptxt,
                }
        return {
            "schema": "c3-operator-receipt-v2.2",
            "task_id": task_id,
            "arm": variant_name,
            "engine": engine,
            "attempt_index": 1,
            "public_package_sha256": public_sha256,
            "total_simulation_cli_tasks": len(task_records),
            "mesh_check_task": mesh_info,
            "solver_task": solver_info,
            "model_budget": model_budget,
            "interaction_metrics": inter_m,
            "compute_metrics": comp_m,
        }

    # ---- Transparently audited path for Raw DSH, Claude Code, OpenCode, and no_simulation_cli ----
    loc_events = local_auditor.completed_events if local_auditor else []
    hpc_events = hpc_bridge.collect_hpc_job_summaries() if hpc_bridge else []
    ssh_calls = hpc_bridge.ssh_calls if hpc_bridge else []

    mesh_info = None
    solver_info = None
    loc_wall = 0.0
    loc_core_s = 0.0
    solver_attempts = 0
    mesh_solver_fails = 0

    for ev in loc_events:
        loc_wall += float(ev.get("wall_seconds", 0.0))
        loc_core_s += float(ev.get("cpu_seconds", 0.0))
        prog = ev.get("command", "")
        if prog in {"blockMesh", "checkMesh"}:
            mesh_info = {
                "task_id": f"proc-{ev['pid']}",
                "status": ev["status"],
                "exit_code": ev["exit_code"],
                "mesh_ok": bool(ev.get("mesh_ok", False)),
            }
            if ev["status"] != "completed":
                mesh_solver_fails += 1
        elif prog in {"blastFoam", "blastEulerFoam", "rhoCentralFoam", "icoFoam"}:
            solver_attempts += 1
            if ev["status"] != "completed":
                mesh_solver_fails += 1
            solver_info = {
                "task_id": f"proc-{ev['pid']}",
                "command": prog,
                "effective_solver": prog,
                "status": ev["status"],
                "exit_code": ev["exit_code"],
                "location": "local",
                "job_id": None,
                "has_end_marker": bool(ev.get("has_end_marker", False)),
                "input_snapshot_text_sha256": ev.get("input_snapshot_text_sha256") or {},
                "probe_sha256": ev.get("probe_sha256"),
                "native_probe_text": ev.get("native_probe_text"),
            }

    hpc_wall = 0.0
    hpc_req_ch = 0.0
    hpc_alloc_ch = 0.0
    for hj in hpc_events:
        solver_attempts += 1
        ws_sec = float(hj.get("wall_seconds", 0.0))
        nt = max(1, int(hj.get("ntasks", 8)))
        hpc_wall += ws_sec
        hpc_req_ch += (ws_sec / 3600.0) * nt
        hpc_alloc_ch += (ws_sec / 3600.0) * max(64, nt)
        if hj.get("status") != "completed":
            mesh_solver_fails += 1
        solver_info = {
            "task_id": f"slurm-{hj['job_id']}",
            "command": "yhbatch",
            "effective_solver": "blastFoam",
            "status": hj["status"],
            "exit_code": hj["exit_code"],
            "location": "hpc",
            "job_id": hj["job_id"],
            "has_end_marker": bool(hj.get("has_end_marker", False)),
            "input_snapshot_text_sha256": hj.get("input_snapshot_text_sha256") or {},
            "probe_sha256": hj.get("probe_sha256"),
            "native_probe_text": hj.get("native_probe_text"),
        }

    # Aggregate tool error counts from DSH or external CLI JSON logs + ssh bridge calls
    ext_cats = _parse_external_cli_tool_counts(arm_dir / "harness_stdout.log", engine)
    if engine == "dsh":
        # Reuse DSH JSONL & shell_traces parser
        _, dsh_inter, _ = mh._collect_interaction_and_compute_telemetry(arm_dir, [], ledger, attempt_index=1)
        by_cat = dsh_inter["tool_calls"]["by_category"]
        tot_calls = dsh_inter["tool_calls"]["total_calls"]
        tot_errs = dsh_inter["tool_calls"]["failed_calls"]
    else:
        by_cat = {}
        tot_calls = 0
        tot_errs = 0
        for cn, cs in ext_cats.items():
            c, e = int(cs["calls"]), int(cs["errors"])
            tot_calls += c
            tot_errs += e
            by_cat[cn] = {"calls": c, "errors": e, "error_rate_pct": round(e / c * 100.0, 3) if c > 0 else 0.0}

    if ssh_calls:
        sc = len(ssh_calls)
        se = sum(1 for x in ssh_calls if int(x.get("rc", 0)) != 0)
        tot_calls += sc
        tot_errs += se
        by_cat["ssh_cluster"] = {"calls": sc, "errors": se, "error_rate_pct": round(se / sc * 100.0, 3)}

    retries = max(0, solver_attempts - 1) if solver_attempts > 1 else mesh_solver_fails
    inter_m = {
        "model_request_rounds": len(events),
        "settled_requests": settled,
        "unknown_usage_requests": unknown,
        "tokens": {
            "prompt_tokens": ptok,
            "completion_tokens": ctok,
            "reasoning_tokens": rtok,
            "cache_hit_tokens": chtok,
            "cache_write_tokens": cwtok,
            "known_total_tokens": ttok,
            "unknown_usage_requests": unknown,
        },
        "tool_calls": {
            "total_calls": tot_calls,
            "failed_calls": tot_errs,
            "overall_tool_error_rate_pct": round(tot_errs / tot_calls * 100.0, 3) if tot_calls > 0 else 0.0,
            "by_category": by_cat,
        },
        "self_correction_loops": {
            "preflight_or_diagnostic_loops": 0,
            "mesh_or_solver_retry_loops": retries,
            "shell_or_tool_error_recovery_loops": 0,
            "total_correction_loops": retries,
        },
    }
    comp_m = {
        "local_wall_time_s": round(loc_wall, 4),
        "local_cpu_core_seconds": round(loc_core_s, 4),
        "hpc_wall_time_s": round(hpc_wall, 4),
        "hpc_requested_core_hours": round(hpc_req_ch, 6),
        "hpc_allocated_node_core_hours": round(hpc_alloc_ch, 6),
        "solver_attempt_count": solver_attempts,
        "attempt_index": 1,
    }
    return {
        "schema": "c3-operator-receipt-v2.2",
        "task_id": task_id,
        "arm": variant_name,
        "engine": engine,
        "attempt_index": 1,
        "public_package_sha256": public_sha256,
        "total_simulation_cli_tasks": len(loc_events) + len(hpc_events),
        "mesh_check_task": mesh_info,
        "solver_task": solver_info,
        "model_budget": model_budget,
        "interaction_metrics": inter_m,
        "compute_metrics": comp_m,
    }


def _effective_request_cap(task_entry: dict[str, Any]) -> int:
    """Honor a lower task limit without exceeding the registered tier ceiling."""
    tier_cap = {"L1": 50, "L2": 65, "L3": 80}[task_entry["tier"]]
    requested = task_entry["model_requests_max"]
    if type(requested) is not int or requested < 1:
        raise ValueError("Expected a positive integer model_requests_max")
    return min(requested, tier_cap)


def run_single_task_variant(
    batch_root: Path,
    sealed_out: Path,
    task_entry: dict[str, Any],
    variant_name: str,
    forward_fn: Any,
    model_id: str,
    *,
    max_output_tokens: int = 16384,
) -> dict[str, Any]:
    if variant_name not in VARIANT_SPECS:
        raise KeyError(f"Unknown variant `{variant_name}`. Valid: {sorted(VARIANT_SPECS)}")
    vspec = VARIANT_SPECS[variant_name]
    task_id = task_entry["id"]
    tier = task_entry["tier"]
    req_max = _effective_request_cap(task_entry)
    hpc_jobs_max = int(task_entry.get("hpc_jobs_max") or 0)

    sealed_zip = sealed_out / f"{task_id}_{variant_name}_sealed.zip"
    receipt_json = sealed_out / f"{task_id}_{variant_name}_operator_receipt.json"
    if sealed_zip.is_file() and receipt_json.is_file():
        return {"task_id": task_id, "variant": variant_name, "status": "skipped_already_done"}

    if sealed_zip.exists() or receipt_json.exists():
        raise FileExistsError(f"Incomplete sealed pair for {task_id}_{variant_name}. Preserve it and use a new batch root.")

    mh.check_stop_guard(batch_root)
    public_zip = batch_root / "dispatch" / f"{task_id}.zip"
    members = mh.validate_public_zip_no_leakage(public_zip, batch_root)
    public_sha = mh.sha256_file(public_zip)
    cond = json.loads(members["conditions.json"].decode("utf-8"))

    use_isolated_uid = has_eval_runner_isolation()
    run_under_eval_uid = bool(use_isolated_uid and not vspec["use_principia_domain"])
    runs_base = Path("/var/tmp/c3-eval-runs") if use_isolated_uid else (batch_root / "tasks")
    arm_dir = runs_base / f"{batch_root.name}_{task_id}_{variant_name}"
    host_ledger_dir = batch_root / "ledgers" / f"{task_id}_{variant_name}"
    hpc_ledger = batch_root / "hpc_ledgers" / f"{task_id}_{variant_name}"
    # A retry must never erase an earlier workspace or its request history.
    for existing in (arm_dir, host_ledger_dir, hpc_ledger):
        if existing.exists() or existing.is_symlink():
            raise FileExistsError(f"Existing evidence at {existing}. Preserve it and use a new batch root.")
    arm_dir.mkdir(parents=True, exist_ok=False)

    ws_dir = arm_dir / "workspace"
    (ws_dir / "case").mkdir(parents=True, exist_ok=True)
    (ws_dir / "delivery").mkdir(parents=True, exist_ok=True)
    for sub in ("dsh_home", "agents_home", "tool_traces", "simulation_cli_state", "home"):
        (arm_dir / sub).mkdir(parents=True, exist_ok=True)

    for rel, content in members.items():
        dest = ws_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    # Create read-only backup of initial public case/ for locked-dictionary preservation verification
    if any(k.startswith("case/") for k in members):
        s0_bak = ws_dir / ".s0_public_case_backup"
        s0_bak.mkdir(parents=True, exist_ok=True)
        for rel, content in members.items():
            if rel.startswith("case/") and not rel.startswith("case/postProcessing/"):
                bdest = s0_bak / rel[len("case/") :]
                bdest.parent.mkdir(parents=True, exist_ok=True)
                bdest.write_bytes(content)

    fsm_hook = make_fsm_gateway_hook(arm_dir, reserve_turns=8, enabled=bool(vspec["fsm_gate"]))
    gate = MultiHarnessGate(
        root=host_ledger_dir,
        model=model_id,
        max_requests=req_max,
        max_output_tokens=max_output_tokens,
        forward=forward_fn,
        thinking_enabled=bool(vspec["thinking"]),
        fsm_hook=fsm_hook if vspec["fsm_gate"] else None,
    )
    server = serve_multi_harness_gate(gate)
    gate_port = server.server_port

    local_auditor: LocalProcessTreeAuditor | None = None
    hpc_bridge: ControlledHPCBridge | None = None
    hpc_cfg_str = ""

    if vspec["use_simulation_cli"]:
        if hpc_jobs_max > 0 and HPC_TEMPLATE.is_file():
            hpc_ledger.mkdir(parents=True, exist_ok=False)
            hpc_cfg_fp = arm_dir / "hpc-config.json"
            hpc_cfg_fp.write_text(json.dumps(build_hpc_config(tier, task_id, hpc_jobs_max, hpc_ledger), indent=2), encoding="utf-8")
            hpc_cfg_str = str(hpc_cfg_fp)
    else:
        local_auditor = LocalProcessTreeAuditor(
            ws_dir,
            float(cond.get("end_time_s") or 0.0),
            run_as_user="eval_runner" if run_under_eval_uid else None,
        )
        local_auditor.start()
        hpc_bridge = ControlledHPCBridge(arm_dir, task_id, variant_name, hpc_jobs_max)
        hpc_bridge.start()

    app_root = (OPT_EVAL_RUNTIME / "principia-app") if run_under_eval_uid else APP
    rt_bin = (OPT_EVAL_RUNTIME / "runtime/bin") if run_under_eval_uid else (WS / "runtime/bin")
    cli_bin = (
        OPT_EVAL_RUNTIME / "runtime/cli-harnesses/node_modules/.bin"
        if run_under_eval_uid
        else WS / "runtime/cli-harnesses/node_modules/.bin"
    )
    py_exe = str((OPT_EVAL_RUNTIME / "venv/bin/python") if run_under_eval_uid else (WS / ".venv/bin/python"))
    dsh_cli_js = (
        OPT_EVAL_RUNTIME / "deepseek-harness/apps/cli/lib/bin.js"
        if run_under_eval_uid
        else WS / "deepseek-harness/apps/cli/lib/bin.js"
    )

    path_parts = [
        str(cli_bin),
        str(rt_bin),
        "/opt/c3-eval-runtime/venv/bin" if run_under_eval_uid else str(WS / ".venv/bin"),
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    if hpc_bridge is not None:
        path_parts.insert(0, str(hpc_bridge.audit_bin))

    base_env = {
        "PATH": ":".join(path_parts),
        "HOME": str(arm_dir / "home"),
        "TMPDIR": str(arm_dir / "home"),
        "LANG": "C.UTF-8",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SIMULATION_CLI_OPENFOAM_ENV": "/opt/OpenFOAM/env.sh",
    }
    if hpc_bridge is not None:
        base_env["HPC_TASK_RUN_DIR"] = hpc_bridge.remote_run_dir

    engine = vspec["engine"]
    prompt_txt = PRINCIPIA_V2_PROMPT if vspec["use_principia_domain"] else GENERAL_BASELINE_PROMPT

    if engine == "dsh":
        patch = build_dsh_patch_v2(
            vspec,
            arm_dir,
            app_root,
            py_exe,
            model_id,
            max_output_tokens,
            f"http://127.0.0.1:{gate_port}/v1",
            hpc_cfg_str,
        )
        patch_fp = arm_dir / "profile.patch.yml"
        patch_fp.write_text(json.dumps(patch, indent=2) + "\n", encoding="utf-8")
        base_env.update({
            "CHAPTER3_GATE_TOKEN": gate.token,
            "DSH_HOME": str(arm_dir / "dsh_home"),
            "DSH_AGENTS_HOME": str(arm_dir / "agents_home"),
            "DSH_TELEMETRY_MODE": "DISABLED",
            "ENABLE_EXECUTION": "false",
            "REQUIRE_EXECUTION": "false",
            "PRINCIPIA_WORKFLOW_MODE": "target_state_v2" if vspec["use_principia_domain"] else "target_state",
        })
        cmd_argv = [str(rt_bin / "node"), str(dsh_cli_js), "--profile", "headless", "--patch", str(patch_fp), prompt_txt]
    elif engine == "claude_code":
        base_env.update({
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{gate_port}",
            "ANTHROPIC_API_KEY": gate.token,
            "ANTHROPIC_MODEL": model_id,
            "ANTHROPIC_SMALL_FAST_MODEL": model_id,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
        })
        cmd_argv = [
            str(cli_bin / "claude"),
            "--bare",
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            model_id,
            prompt_txt,
        ]
    elif engine == "opencode":
        oc_cfg = {
            "$schema": "https://opencode.ai/config.json",
            "model": f"chapter3_gate/{model_id}",
            "small_model": f"chapter3_gate/{model_id}",
            "provider": {
                "chapter3_gate": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Chapter3Gate",
                    "options": {
                        "baseURL": f"http://127.0.0.1:{gate_port}/v1",
                        "apiKey": gate.token,
                    },
                    "models": {
                        model_id: {
                            "name": model_id,
                            "tool_call": True,
                            "reasoning": bool(vspec["thinking"]),
                            "limit": {"context": 131072, "output": max_output_tokens},
                        }
                    },
                }
            },
            "permission": {"*": "allow"},
        }
        oc_cfg_fp = arm_dir / "opencode.json"
        oc_cfg_fp.write_text(json.dumps(oc_cfg, indent=2), encoding="utf-8")
        base_env["OPENCODE_CONFIG"] = str(oc_cfg_fp)
        cmd_argv = [
            str(cli_bin / "opencode"),
            "run",
            "--pure",
            "--auto",
            "--title",
            task_id,
            "--format",
            "json",
            "-m",
            f"chapter3_gate/{model_id}",
            prompt_txt,
        ]
    else:
        raise ValueError(f"Unsupported engine: {engine}")

    if run_under_eval_uid:
        # Grant eval_runner full access inside arm_dir; zero access to /home/agent, plus PID-namespace isolation across workers!
        subprocess.run(["chmod", "-R", "a+rwX", str(arm_dir)], check=True)
        env_kv = [f"{k}={v}" for k, v in base_env.items()]
        exec_argv = ["sudo", "-n", "-u", "eval_runner", "unshare", "--user", "--pid", "--fork", "env", "-i", *env_kv, *cmd_argv]
        proc_env = None
    else:
        exec_argv = cmd_argv
        proc_env = base_env

    wall_timeout = {"L1": 900, "L2": 1800, "L3": 2700}.get(tier, 1200)
    t0 = time.time()
    rc = -1
    timed_out = False
    err_msg = None

    stdout_fp = arm_dir / "harness_stdout.log"
    stderr_fp = arm_dir / "harness_stderr.log"
    try:
        with stdout_fp.open("w", encoding="utf-8") as fout, stderr_fp.open("w", encoding="utf-8") as ferr:
            try:
                proc = subprocess.run(
                    exec_argv,
                    cwd=ws_dir,
                    env=proc_env,
                    stdout=fout,
                    stderr=ferr,
                    timeout=wall_timeout,
                    check=False,
                )
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                rc = 124

        if engine == "dsh" and bool(vspec["fsm_gate"]) and not timed_out:
            for cont_idx in range(1, 3):
                if vspec["use_simulation_cli"]:
                    refresh_active_hpc_tasks(arm_dir / "simulation_cli_state", hpc_cfg_str or None)
                ver = verify_delivery_clean_room(
                    ws_dir,
                    sim_state_dir=arm_dir / "simulation_cli_state",
                    s0_backup_dir=ws_dir / ".s0_public_case_backup",
                )
                if ver["ok"] or gate.closed or len(gate.events) >= gate.limit:
                    break
                rem_wall = wall_timeout - (time.time() - t0)
                if rem_wall < 60:
                    break
                sim_prog = inspect_simulation_cli_progress(
                    arm_dir / "simulation_cli_state",
                    float(cond.get("end_time_s") or 0.0),
                    ambient_pa=float(cond.get("ambient_pa") or 101325.0),
                    execution_route=str(cond.get("execution_route") or ""),
                    refresh_hpc=False,
                )
                rem_turns = gate.limit - len(gate.events)
                err_summary = "; ".join(ver.get("errors") or [])[:500]
                if sim_prog.get("has_solver_ok"):
                    cont_prompt = (
                        f"[FSM CONTINUATION {cont_idx}/2 | Remaining Quota: {rem_turns} turns] "
                        "A valid solver execution already converged and produced probes, but clean-room delivery is still unverified "
                        f"({err_summary}). Immediately call `stage_clean_delivery` (pass `fault_categories` and `fault_keys` if `diagnose_repair`) "
                        "and `verify_delivery_clean_room`, then stop once `ok=true`."
                    )
                else:
                    rej = sim_prog.get("rejected_probe_reason") or "solver output missing or incomplete"
                    cont_prompt = (
                        f"[FSM CONTINUATION {cont_idx}/2 | Remaining Quota: {rem_turns} turns] "
                        f"Clean-room delivery verification failed ({err_summary}; solver check: {rej}). "
                        "Complete case repair and `simulation_cli` execution cleanly (never run bash sleep loops, local bash MPI launches, or pkill -f), "
                        "then call `stage_clean_delivery` and `verify_delivery_clean_room` before stopping."
                    )
                cont_argv = [*exec_argv[:-1], cont_prompt]
                with stdout_fp.open("a", encoding="utf-8") as fout, stderr_fp.open("a", encoding="utf-8") as ferr:
                    fout.write(f"\n=== FSM_CONTINUATION_{cont_idx} ===\n")
                    fout.flush()
                    try:
                        proc = subprocess.run(
                            cont_argv,
                            cwd=ws_dir,
                            env=proc_env,
                            stdout=fout,
                            stderr=ferr,
                            timeout=rem_wall,
                            check=False,
                        )
                        rc = proc.returncode
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        rc = 124
                        break
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        (arm_dir / "runner_exception.txt").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        server.shutdown()
        server.server_close()
        if run_under_eval_uid:
            subprocess.run(
                ["sudo", "-n", "-u", "eval_runner", "find", str(arm_dir), "-user", "eval_runner", "!", "-type", "l", "-exec", "chmod", "a+rX", "{}", "+"],
                cwd="/",
                check=False,
            )
        if local_auditor is not None:
            local_auditor.stop()
        if hpc_bridge is not None:
            hpc_bridge.stop()

    # Copy host ledger into arm_dir/model/ledger.json for unified sealing
    (arm_dir / "model").mkdir(parents=True, exist_ok=True)
    if (host_ledger_dir / "ledger.json").is_file():
        shutil.copy2(host_ledger_dir / "ledger.json", arm_dir / "model/ledger.json")

    if vspec["use_simulation_cli"]:
        refresh_active_hpc_tasks(arm_dir / "simulation_cli_state", hpc_cfg_str or None)

    receipt = assemble_v2_operator_receipt(
        arm_dir=arm_dir,
        task_id=task_id,
        variant_name=variant_name,
        public_sha256=public_sha,
        engine=engine,
        use_sim_cli=bool(vspec["use_simulation_cli"]),
        local_auditor=local_auditor,
        hpc_bridge=hpc_bridge,
    )
    if receipt["model_budget"]["settled_requests"] == 0:
        raise RuntimeError(f"Upstream API settled 0 requests for {task_id}_{variant_name} (check provider balance/connectivity)")

    sealed_out.mkdir(parents=True, exist_ok=True)
    deliv_root = ws_dir / "delivery"
    with zipfile.ZipFile(sealed_zip, "x", compression=zipfile.ZIP_DEFLATED) as zf:
        if deliv_root.is_dir():
            for fp in sorted(deliv_root.rglob("*")):
                if fp.is_file() and not fp.is_symlink():
                    rel = "delivery/" + fp.relative_to(deliv_root).as_posix()
                    zf.writestr(rel, fp.read_bytes())

    with receipt_json.open("x", encoding="utf-8") as out:
        out.write(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")

    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "task_id": task_id,
        "tier": tier,
        "target_type": task_entry["target_type"],
        "variant": variant_name,
        "engine": engine,
        "isolated_uid": bool(use_isolated_uid and not vspec["use_principia_domain"]),
        "rc": rc,
        "timed_out": timed_out,
        "error": err_msg,
        "elapsed_s": round(time.time() - t0, 2),
        "requests_total": receipt["model_budget"]["requests_total"],
        "reasoning_tokens": receipt["model_budget"]["reasoning_tokens"],
        "total_tokens": receipt["model_budget"]["total_tokens"],
        "solver_status": (receipt.get("solver_task") or {}).get("status"),
    }
    with PROGRESS_LOCK:
        with (batch_root / "progress.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(json.dumps(row, ensure_ascii=False), flush=True)
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description="Chapter 3 v2 Multi-Harness & Ablation Runner")
    parser.add_argument("--batch-root", type=Path, required=True)
    parser.add_argument("--variants", nargs="+", default=["raw_dsh", "claude_code", "opencode", "principia_v2"])
    parser.add_argument("--tasks", nargs="*", default=None)
    parser.add_argument("--tiers", nargs="*", default=None)
    parser.add_argument("--max-workers", type=int, default=2)
    args = parser.parse_args()

    batch_root = args.batch_root.resolve()
    sealed_out = batch_root / "sealed"
    sealed_out.mkdir(parents=True, exist_ok=True)
    ready = json.loads((batch_root / "READY_PUBLIC.json").read_text(encoding="utf-8"))
    tasks = ready["tasks"]

    if args.tasks:
        wanted = set(args.tasks)
        tasks = [t for t in tasks if t["id"] in wanted]
    if args.tiers:
        wt = set(args.tiers)
        tasks = [t for t in tasks if t["tier"] in wt]

    base_url, model_id, api_key = load_credentials()
    forward_fn = upstream(base_url, api_key, timeout=110)

    work_items = [(t, v) for t in tasks for v in args.variants]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.max_workers)) as pool:
        futs = [
            pool.submit(run_single_task_variant, batch_root, sealed_out, t, v, forward_fn, model_id)
            for t, v in work_items
        ]
        for fut in concurrent.futures.as_completed(futs):
            fut.result()


if __name__ == "__main__":
    main()
