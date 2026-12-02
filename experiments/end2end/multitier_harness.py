"""Unified Linux dual-arm readiness, manifest pinning, and provenance harness for Chapter 3.

Closes prebatch_readiness_20261123 requirements without invoking paid model APIs or
unapproved supercomputer jobs during preparation, profile verification, and mock rehearsal.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
APP = HERE.parents[1]
WS = APP.parents[1]

if str(APP / "src") not in sys.path:
    sys.path.insert(0, str(APP / "src"))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

FORBIDDEN_LEAK_TOKENS = ("grading", "scorecard", "reference_table", "case_reviews", "approved")
ARMS = ("general", "professional")
DEFAULT_RUNTIME_IDENTITY = Path("/opt/OpenFOAM/runtime-identity.json")
DEFAULT_OPENFOAM_ENV = "/opt/OpenFOAM/env.sh"


class _YamlJS(str):
    pass


class _YamlLoader(yaml.SafeLoader):
    pass


_YamlLoader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: _YamlJS(loader.construct_scalar(node)))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_text_sha256(path: Path) -> str:
    txt = path.read_bytes().decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    return sha256_bytes(txt.encode("utf-8"))


def check_stop_guard(batch_root: Path, arm_dir: Path | None = None) -> None:
    if (batch_root / "STOP").exists():
        raise PermissionError(f"Persistent batch STOP guard active at {batch_root / 'STOP'}")
    if arm_dir is not None and (arm_dir / "STOP").exists():
        raise PermissionError(f"Persistent arm STOP guard active at {arm_dir / 'STOP'}")


def validate_public_zip_no_leakage(public_zip: Path, batch_root: Path) -> dict[str, bytes]:
    raw = Path(public_zip).read_bytes()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        members = {n.replace("\\", "/").lstrip("/"): zf.read(n) for n in zf.namelist() if not n.endswith("/")}
    for m in members:
        low = m.lower()
        if any(tok in low for tok in FORBIDDEN_LEAK_TOKENS):
            raise ValueError(f"Forbidden grading/reference path inside public package: {m}")
    for req in ("TASK.md", "conditions.json", "runtime/RUNTIME.json", "runtime/RUNTIME.md"):
        if req not in members:
            raise ValueError(f"Public package missing required member: {req}")
    if batch_root.exists():
        for existing in batch_root.rglob("*"):
            rel_low = existing.relative_to(batch_root).as_posix().lower()
            if any(part in FORBIDDEN_LEAK_TOKENS for part in rel_low.split("/")):
                raise ValueError(f"Forbidden grading/reference material found under batch_root: {existing}")
    return members


def _git_head(repo_dir: Path) -> str:
    if not (repo_dir / ".git").exists():
        return "not_a_git_repo"
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True, timeout=10).strip()


def _skill_manifest(skill_root: Path) -> dict[str, str]:
    return {
        p.relative_to(APP).as_posix(): sha256_file(p)
        for p in sorted(skill_root.rglob("SKILL.md"))
        if p.is_file()
    }


def build_arm_patch(
    arm: str,
    arm_dir: Path,
    model_id: str,
    max_output_tokens: int,
    gate_base_url: str,
    hpc_config_path: str,
) -> list[dict[str, Any]]:
    if arm not in ARMS:
        raise ValueError(f"Unknown arm: {arm}")
    workspace = arm_dir / "workspace"
    sim_state = arm_dir / "simulation_cli_state"
    skill_dirs = [str(APP / "skills/target_state_blastfoam")] if arm == "professional" else []
    python_exe = str(WS / ".venv/bin/python") if (WS / ".venv/bin/python").is_file() else sys.executable
    py_path = f"{APP / 'src'}:{APP}"

    inserts: list[dict[str, Any]] = [
        {
            "id": "shell-failure-propagation",
            "name": (APP / "experiments/end2end/integrated_dev/shell-failure-propagation.mjs").as_uri(),
        },
        {
            "id": "simulation-cli-mcp",
            "name": "@deepseek-ai/dsh-mcp-client",
            "config": {
                "serverName": "simulation_cli",
                "transport": "stdio",
                "command": python_exe,
                "args": ["-m", "mcp_servers.simulation_cli.server"],
                "cwd": str(APP),
                "env": {
                    "PYTHONUTF8": "1",
                    "PYTHONPATH": py_path,
                    "PRINCIPIA_CASE_ROOT": str(workspace),
                    "SIMULATION_CLI_STATE": str(sim_state),
                    "SIMULATION_CLI_OPENFOAM_ENV": DEFAULT_OPENFOAM_ENV,
                    "SIMULATION_CLI_HPC_CONFIG": hpc_config_path,
                    "SIMULATION_CLI_AUTO_WAIT_SECONDS": "45",
                },
                "toolCallTimeoutMs": 60000,
                "failOnStartupError": True,
            },
        },
    ]

    if arm == "professional":
        inserts.insert(
            0,
            {
                "id": "principia-blastfoam-policy",
                "name": (APP / "packages/principia-dsh-bundle/lib/index.js").as_uri(),
            },
        )
        inserts.append(
            {
                "id": "principia-domain-mcp",
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "serverName": "principia_domain",
                    "transport": "stdio",
                    "command": python_exe,
                    "args": ["-m", "mcp_servers.principia_domain.server"],
                    "cwd": str(APP),
                    "env": {
                        "PYTHONUTF8": "1",
                        "PYTHONPATH": py_path,
                        "PRINCIPIA_PROJECT_ROOT": str(APP),
                        "PRINCIPIA_CASE_ROOT": str(workspace),
                        "SIMULATION_CLI_STATE": str(sim_state),
                        "PRINCIPIA_WORKFLOW_MODE": "target_state",
                        "ENABLE_EXECUTION": "false",
                        "REQUIRE_EXECUTION": "false",
                        "PRINCIPIA_TOOL_TRACE_DIR": str(arm_dir / "tool_traces"),
                    },
                    "toolCallTimeoutMs": 60000,
                    "failOnStartupError": True,
                },
            }
        )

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
                                "input": ["text"],
                            }
                        ],
                        "compat": {"thinkingFormat": "deepseek"},
                        "timeoutMs": 210000,
                        "retryPolicy": {"mode": "normal", "maxRetries": 0},
                    }
                }
            },
        },
        {"id": "agent-default-model", "config": {"provider": "chapter3_gate", "model": model_id}},
        {"id": "sandbox-policy", "config": {"mode": "danger-full-access", "workspaceRoot": str(workspace)}},
        {"id": "approval", "config": {"policy": "never"}},
        {"insert": inserts},
    ]


def prepare_task_pair(
    public_zip: Path,
    batch_root: Path,
    task_id: str,
    *,
    model_id: str = "deepseek-v4.1-flash",
    model_requests_max: int = 35,
    max_output_tokens: int = 4096,
    hpc_jobs_max: int = 0,
    hpc_base_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    batch_root = Path(batch_root).resolve()
    batch_root.mkdir(parents=True, exist_ok=True)
    check_stop_guard(batch_root)

    members = validate_public_zip_no_leakage(public_zip, batch_root)
    public_sha = sha256_file(public_zip)
    conditions = json.loads(members["conditions.json"].decode("utf-8"))

    pair_dir = batch_root / "tasks" / task_id
    pair_dir.mkdir(parents=True, exist_ok=False)

    arm_manifests: dict[str, Any] = {}
    for arm in ARMS:
        arm_dir = pair_dir / arm
        ws_dir = arm_dir / "workspace"
        (ws_dir / "case").mkdir(parents=True, exist_ok=True)
        (ws_dir / "delivery").mkdir(parents=True, exist_ok=True)
        (arm_dir / "simulation_cli_state").mkdir(parents=True, exist_ok=True)
        (arm_dir / "tool_traces").mkdir(parents=True, exist_ok=True)
        (arm_dir / "dsh_home").mkdir(parents=True, exist_ok=True)
        (arm_dir / "agents_home").mkdir(parents=True, exist_ok=True)

        for rel, content in members.items():
            dest = ws_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)

        hpc_cfg_str = ""
        if hpc_jobs_max > 0 and hpc_base_config is not None:
            ledger_dir = arm_dir / "hpc_ledger"
            ledger_dir.mkdir(parents=True, exist_ok=True)
            scoped_hpc = json.loads(json.dumps(hpc_base_config))
            scoped_hpc["mpi_launcher"] = "srun_pmix"
            scoped_hpc["mpi_verified"] = True
            scoped_hpc.setdefault("runtime_environment", {})["MPI_BUFFER_SIZE"] = "20000000"
            scoped_hpc["grant"] = {
                **scoped_hpc.get("grant", {}),
                "enabled": True,
                "max_submissions": int(hpc_jobs_max),
                "ledger_path": str(ledger_dir),
            }
            hpc_cfg_file = arm_dir / "hpc-config.json"
            hpc_cfg_file.write_text(json.dumps(scoped_hpc, indent=2) + "\n", encoding="utf-8")
            hpc_cfg_str = str(hpc_cfg_file)

        patch = build_arm_patch(
            arm=arm,
            arm_dir=arm_dir,
            model_id=model_id,
            max_output_tokens=max_output_tokens,
            gate_base_url="http://127.0.0.1:0/v1",
            hpc_config_path=hpc_cfg_str,
        )
        patch_path = arm_dir / "profile.patch.yml"
        patch_path.write_text(json.dumps(patch, indent=2) + "\n", encoding="utf-8")
        arm_manifests[arm] = {
            "arm_dir": str(arm_dir),
            "workspace": str(ws_dir),
            "patch_sha256": sha256_file(patch_path),
            "hpc_enabled": bool(hpc_cfg_str),
            "hpc_jobs_max": int(hpc_jobs_max),
            "domain_mcp_enabled": arm == "professional",
            "domain_workflow_mode": "target_state" if arm == "professional" else None,
            "skills_enabled": arm == "professional",
            "spawn_subagents_enabled": False,
            "delivery_controls_enabled": False,
        }

    manifest = {
        "schema": "c3-multitier-pair-manifest-v1",
        "created_unix": time.time(),
        "task_id": task_id,
        "tier": conditions.get("tier"),
        "target_type": conditions.get("target_type"),
        "execution_route": conditions.get("execution_route"),
        "public_package_sha256": public_sha,
        "upstream_dsh_commit": _git_head(WS / "deepseek-harness"),
        "app_git_commit": _git_head(APP),
        "openfoam_runtime_identity_sha256": (
            sha256_file(DEFAULT_RUNTIME_IDENTITY) if DEFAULT_RUNTIME_IDENTITY.is_file() else None
        ),
        "shared_infrastructure": {
            "model": model_id,
            "temperature": 0,
            "thinking": "disabled",
            "max_retries": 0,
            "http_boundary": "model_budget_errors",
            "shell_policy": "shell-failure-propagation (bash/sh/pwsh)",
            "simulation_service": "simulation_cli (execute/status/logs/cancel)",
            "public_runtime_disclosed": True,
        },
        "controlled_treatment": {
            "general": "DSH base + shared bash error hook + shared simulation_cli; 0 domain MCP, 0 domain skills",
            "professional": "Shared base + principia_domain (8 atomic target_state tools) + 3 target_state blastFoam skills + target_state phase-gate policy",
        },
        "target_state_skills_sha256": _skill_manifest(APP / "skills/target_state_blastfoam"),
        "budgets": {
            "model_requests_max_per_arm": int(model_requests_max),
            "max_output_tokens_per_request": int(max_output_tokens),
            "hpc_jobs_max_per_arm": int(hpc_jobs_max),
            "batch_stop_file": str(batch_root / "STOP"),
        },
        "arms": arm_manifests,
    }
    manifest_path = pair_dir / "deployment-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def verify_pair_profiles(pair_dir: Path) -> dict[str, Any]:
    """Run dsh-dev --profile headless --dump-config on both arms (0 model calls) and verify control separation."""
    pair_dir = Path(pair_dir).resolve()
    dsh_bin = WS / "bin/dsh-dev"
    if not dsh_bin.is_file():
        raise FileNotFoundError(f"Missing Linux DSH entrypoint: {dsh_bin}")

    results: dict[str, Any] = {}
    for arm in ARMS:
        arm_dir = pair_dir / arm
        patch_path = arm_dir / "profile.patch.yml"
        env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))}
        env.update(
            DSH_HOME=str(arm_dir / "dsh_home"),
            DSH_AGENTS_HOME=str(arm_dir / "agents_home"),
            DSH_TELEMETRY_MODE="DISABLED",
            ENABLE_EXECUTION="false",
            REQUIRE_EXECUTION="false",
            PRINCIPIA_WORKFLOW_MODE="target_state",
            PYTHONDONTWRITEBYTECODE="1",
        )
        proc = subprocess.run(
            [str(dsh_bin), "--profile", "headless", "--patch", str(patch_path), "--dump-config"],
            cwd=arm_dir / "workspace",
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        (arm_dir / "dumped-config.yml").write_text(proc.stdout, encoding="utf-8")
        rows = yaml.load(proc.stdout, Loader=_YamlLoader)
        by_id = {r.get("id"): r for r in rows if isinstance(r, dict) and r.get("id")}

        assert by_id["session-title-llm"].get("disabled") is True
        assert by_id["llm-deepseek"].get("disabled") is True
        assert by_id["bash-sandbox"].get("disabled") in (False, None, "false", "process.platform === 'win32'")
        assert "shell-failure-propagation" in by_id
        assert "simulation-cli-mcp" in by_id
        assert not any(k and k.startswith("principia-") and k not in {"principia-blastfoam-policy", "principia-domain-mcp"} for k in by_id)

        skill_dirs = by_id["skill-filesystem"]["config"]["customSkillDirs"]
        if arm == "general":
            assert skill_dirs == []
            assert "principia-domain-mcp" not in by_id
            assert "principia-blastfoam-policy" not in by_id
        else:
            assert len(skill_dirs) == 1 and skill_dirs[0].endswith("skills/target_state_blastfoam")
            assert "principia-domain-mcp" in by_id
            assert by_id["principia-domain-mcp"]["config"]["env"]["PRINCIPIA_WORKFLOW_MODE"] == "target_state"
            assert "principia-blastfoam-policy" in by_id

        results[arm] = {
            "dump_rc": proc.returncode,
            "plugin_count": len(rows),
            "has_bash_sandbox": True,
            "has_shell_failure_propagation": True,
            "has_simulation_cli": True,
            "has_principia_domain": "principia-domain-mcp" in by_id,
            "has_policy": "principia-blastfoam-policy" in by_id,
            "skill_dirs": skill_dirs,
        }
    return {"verified": True, "arms": results}


def _collect_interaction_and_compute_telemetry(
    arm_dir: Path,
    task_records: list[tuple[float, Path, dict[str, Any]]],
    ledger_summary: dict[str, Any],
    attempt_index: int = 1,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Extract Group 3 (interaction/token/tool/retry) & Group 4 (local/HPC compute) metrics."""
    events = ledger_summary.get("events") or []
    settled_reqs = 0
    unknown_reqs = 0
    prompt_tok = 0
    comp_tok = 0
    cache_hit_tok = 0
    cache_write_tok = 0
    total_tok = 0

    for ev in events:
        st = ev.get("state")
        u = ev.get("usage")
        if st in {"settled", "provider_limit_violation"} and isinstance(u, dict):
            settled_reqs += 1
            prompt_tok += int(u.get("prompt_tokens") or 0)
            comp_tok += int(u.get("completion_tokens") or 0)
            p_details = u.get("prompt_tokens_details") or {}
            cache_hit_tok += int(
                u.get("cache_hit_tokens")
                or u.get("prompt_cache_hit_tokens")
                or p_details.get("cached_tokens")
                or 0
            )
            cache_write_tok += int(u.get("cache_write_tokens") or u.get("prompt_cache_miss_tokens") or 0)
            total_tok += int(u.get("total_tokens") or 0)
        else:
            unknown_reqs += 1

    model_budget = {
        "requests_total": len(events),
        "settled_requests": settled_reqs,
        "unknown_usage_requests": unknown_reqs,
        "prompt_tokens": prompt_tok,
        "completion_tokens": comp_tok,
        "cache_hit_tokens": cache_hit_tok,
        "cache_write_tokens": cache_write_tok,
        "total_tokens": total_tok,
        "closed": bool(ledger_summary.get("closed", False)),
    }

    # Tool calls by category: aggregate from tool_traces/, simulation_cli_state/, shell_traces.jsonl, and dsh_home sessions
    cat_counts: dict[str, dict[str, int]] = {}

    def _bump(cat: str, is_err: bool) -> None:
        slot = cat_counts.setdefault(cat, {"calls": 0, "errors": 0})
        slot["calls"] += 1
        if is_err:
            slot["errors"] += 1

    preflight_fail_events = 0
    trace_dir = arm_dir / "tool_traces"
    if trace_dir.is_dir():
        for tf in sorted(trace_dir.glob("*.json")):
            try:
                tr = json.loads(tf.read_text(encoding="utf-8"))
            except Exception:
                continue
            cat = str(tr.get("category") or "principia_domain")
            tname = str(tr.get("tool") or tr.get("name") or "")
            res_obj = tr.get("result") if isinstance(tr.get("result"), dict) else tr
            is_err = bool(tr.get("is_error") or tr.get("status") == "error")
            if tname in {"blast_preflight_check", "diagnostics"} and (
                res_obj.get("ok") is False or bool(res_obj.get("errors"))
            ):
                preflight_fail_events += 1
            _bump(cat, is_err)

    shell_err_recoveries = 0
    shell_trace_fp = arm_dir / "shell_traces.jsonl"
    if shell_trace_fp.is_file():
        prev_shell_err = False
        for line in shell_trace_fp.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            is_err = bool(row.get("is_error") or int(row.get("exit_code") or 0) != 0)
            _bump(str(row.get("category") or "bash"), is_err)
            if prev_shell_err and not is_err:
                shell_err_recoveries += 1
            prev_shell_err = is_err

    # Simulation CLI tasks: compute resources + retry loops + tool counts
    local_wall_s = 0.0
    local_core_s = 0.0
    hpc_wall_s = 0.0
    hpc_req_ch = 0.0
    hpc_alloc_ch = 0.0
    solver_attempts = 0
    mesh_or_solver_failures = 0

    SOLVER_NAMES = {"blastFoam", "blastEulerFoam", "blastXiFoam", "blastReactingFoam", "rhoCentralFoam", "icoFoam"}
    for _, _, rec in task_records:
        plan = rec.get("plan") or {}
        cmd = plan.get("command")
        eff = plan["args"][2] if cmd == "mpirun" and len(plan.get("args", [])) >= 3 else cmd
        loc = plan.get("location") or "local"
        state = rec.get("state")
        rc = rec.get("exit_code")
        is_fail = bool(state != "completed" or (rc is not None and int(rc) != 0) or (eff == "checkMesh" and rec.get("mesh_ok") is False))
        _bump("simulation_cli", is_fail)

        if eff in SOLVER_NAMES:
            solver_attempts += 1
        if eff in SOLVER_NAMES or eff in {"blockMesh", "checkMesh", "snappyHexMesh"}:
            if is_fail:
                mesh_or_solver_failures += 1

        t_start = float(rec.get("started_unix") or rec.get("created_unix") or 0.0)
        t_end = float(rec.get("finished_unix") or rec.get("updated_unix") or t_start)
        wall_s = max(0.0, t_end - t_start)
        res_cfg = plan.get("resources") or {}
        if loc == "hpc":
            hpc_wall_s += wall_s
            ntasks = int(plan.get("ntasks") or res_cfg.get("cpus") or 1)
            nodes = int(plan.get("nodes") or 1)
            cpn = int(plan.get("cores_per_node") or max(64, ntasks))
            hpc_req_ch += (wall_s / 3600.0) * max(1, ntasks)
            hpc_alloc_ch += (wall_s / 3600.0) * max(1, nodes) * cpn
        else:
            local_wall_s += wall_s
            cpus = int(res_cfg.get("cpus") or 1)
            local_core_s += wall_s * max(1, cpus)

    # Also scan DSH session JSONL logs if live DSH ran
    dsh_cats: dict[str, dict[str, int]] = {}
    dsh_home = arm_dir / "dsh_home"
    if dsh_home.is_dir():
        for jf in sorted(dsh_home.rglob("*.jsonl")):
            for line in jf.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("type") in {"tool_result", "toolResult"} or "toolName" in ev:
                    tname = str(ev.get("toolName") or ev.get("name") or "")
                    if not tname:
                        continue
                    is_err = bool(ev.get("isError") or ev.get("is_error"))
                    if "principia_domain" in tname:
                        c = "principia_domain"
                    elif "simulation_cli" in tname:
                        c = "simulation_cli"
                    elif tname in {"bash", "sh", "pwsh"}:
                        c = "bash"
                    else:
                        c = "file_ops"
                    s = dsh_cats.setdefault(c, {"calls": 0, "errors": 0})
                    s["calls"] += 1
                    if is_err:
                        s["errors"] += 1

    for c, s in dsh_cats.items():
        cur = cat_counts.get(c)
        if cur is None or s["calls"] > cur["calls"]:
            cat_counts[c] = {"calls": s["calls"], "errors": max(s["errors"], cur["errors"] if cur else 0)}

    by_category_with_rates = {}
    tot_calls = 0
    tot_errs = 0
    for cname, st in sorted(cat_counts.items()):
        calls = int(st["calls"])
        errs = int(st["errors"])
        tot_calls += calls
        tot_errs += errs
        by_category_with_rates[cname] = {
            "calls": calls,
            "errors": errs,
            "error_rate_pct": round(errs / calls * 100.0, 3) if calls > 0 else 0.0,
        }

    mesh_solver_retries = max(0, solver_attempts - 1) + mesh_or_solver_failures
    # Avoid double counting a failed solver attempt that both incremented solver_attempts and mesh_or_solver_failures
    if solver_attempts > 1 and mesh_or_solver_failures > 0:
        mesh_solver_retries = max(solver_attempts - 1, mesh_or_solver_failures)

    preflight_loops = preflight_fail_events
    total_loops = preflight_loops + mesh_solver_retries + shell_err_recoveries

    interaction_metrics = {
        "model_request_rounds": len(events),
        "settled_requests": settled_reqs,
        "unknown_usage_requests": unknown_reqs,
        "tokens": {
            "prompt_tokens": prompt_tok,
            "completion_tokens": comp_tok,
            "cache_hit_tokens": cache_hit_tok,
            "cache_write_tokens": cache_write_tok,
            "known_total_tokens": total_tok,
            "unknown_usage_requests": unknown_reqs,
        },
        "tool_calls": {
            "total_calls": tot_calls,
            "failed_calls": tot_errs,
            "overall_tool_error_rate_pct": round(tot_errs / tot_calls * 100.0, 3) if tot_calls > 0 else 0.0,
            "by_category": by_category_with_rates,
        },
        "self_correction_loops": {
            "preflight_or_diagnostic_loops": preflight_loops,
            "mesh_or_solver_retry_loops": mesh_solver_retries,
            "shell_or_tool_error_recovery_loops": shell_err_recoveries,
            "total_correction_loops": total_loops,
        },
    }

    compute_metrics = {
        "local_wall_time_s": round(local_wall_s, 4),
        "local_cpu_core_seconds": round(local_core_s, 4),
        "hpc_wall_time_s": round(hpc_wall_s, 4),
        "hpc_requested_core_hours": round(hpc_req_ch, 6),
        "hpc_allocated_node_core_hours": round(hpc_alloc_ch, 6),
        "solver_attempt_count": solver_attempts,
        "attempt_index": int(attempt_index),
    }
    return model_budget, interaction_metrics, compute_metrics


def _collect_interaction_and_compute_telemetry(
    arm_dir: Path,
    task_records: list[tuple[float, Path, dict[str, Any]]],
    ledger_summary: dict[str, Any],
    attempt_index: int = 1,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Extract Group 3 (interaction/token/tool/retry) & Group 4 (local/HPC compute) metrics."""
    events = ledger_summary.get("events") or []
    settled_reqs = 0
    unknown_reqs = 0
    prompt_tok = 0
    comp_tok = 0
    cache_hit_tok = 0
    cache_write_tok = 0
    total_tok = 0

    for ev in events:
        st = ev.get("state")
        u = ev.get("usage")
        if st in {"settled", "provider_limit_violation"} and isinstance(u, dict):
            settled_reqs += 1
            prompt_tok += int(u.get("prompt_tokens") or 0)
            comp_tok += int(u.get("completion_tokens") or 0)
            p_details = u.get("prompt_tokens_details") or {}
            cache_hit_tok += int(
                u.get("cache_hit_tokens")
                or u.get("prompt_cache_hit_tokens")
                or p_details.get("cached_tokens")
                or 0
            )
            cache_write_tok += int(u.get("cache_write_tokens") or u.get("prompt_cache_miss_tokens") or 0)
            total_tok += int(u.get("total_tokens") or 0)
        else:
            unknown_reqs += 1

    model_budget = {
        "requests_total": len(events),
        "settled_requests": settled_reqs,
        "unknown_usage_requests": unknown_reqs,
        "prompt_tokens": prompt_tok,
        "completion_tokens": comp_tok,
        "cache_hit_tokens": cache_hit_tok,
        "cache_write_tokens": cache_write_tok,
        "total_tokens": total_tok,
        "closed": bool(ledger_summary.get("closed", False)),
    }

    # Tool calls by category: aggregate from tool_traces/, simulation_cli_state/, shell_traces.jsonl, and dsh_home sessions
    cat_counts: dict[str, dict[str, int]] = {}

    def _bump(cat: str, is_err: bool) -> None:
        slot = cat_counts.setdefault(cat, {"calls": 0, "errors": 0})
        slot["calls"] += 1
        if is_err:
            slot["errors"] += 1

    preflight_fail_events = 0
    trace_dir = arm_dir / "tool_traces"
    if trace_dir.is_dir():
        for tf in sorted(trace_dir.glob("*.json")):
            try:
                tr = json.loads(tf.read_text(encoding="utf-8"))
            except Exception:
                continue
            cat = str(tr.get("category") or "principia_domain")
            tname = str(tr.get("tool") or tr.get("name") or "")
            res_obj = tr.get("result") if isinstance(tr.get("result"), dict) else tr
            is_err = bool(tr.get("is_error") or tr.get("status") == "error")
            if tname in {"blast_preflight_check", "diagnostics"} and (
                res_obj.get("ok") is False or bool(res_obj.get("errors"))
            ):
                preflight_fail_events += 1
            _bump(cat, is_err)

    shell_err_recoveries = 0
    shell_trace_fp = arm_dir / "shell_traces.jsonl"
    if shell_trace_fp.is_file():
        prev_shell_err = False
        for line in shell_trace_fp.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            is_err = bool(row.get("is_error") or int(row.get("exit_code") or 0) != 0)
            _bump(str(row.get("category") or "bash"), is_err)
            if prev_shell_err and not is_err:
                shell_err_recoveries += 1
            prev_shell_err = is_err

    # Simulation CLI tasks: compute resources + retry loops + tool counts
    local_wall_s = 0.0
    local_core_s = 0.0
    hpc_wall_s = 0.0
    hpc_req_ch = 0.0
    hpc_alloc_ch = 0.0
    solver_attempts = 0
    mesh_or_solver_failures = 0

    SOLVER_NAMES = {"blastFoam", "blastEulerFoam", "blastXiFoam", "blastReactingFoam", "rhoCentralFoam", "icoFoam"}
    for _, _, rec in task_records:
        plan = rec.get("plan") or {}
        cmd = plan.get("command")
        eff = plan["args"][2] if cmd == "mpirun" and len(plan.get("args", [])) >= 3 else cmd
        loc = plan.get("location") or "local"
        state = rec.get("state")
        rc = rec.get("exit_code")
        is_fail = bool(state != "completed" or (rc is not None and int(rc) != 0) or (eff == "checkMesh" and rec.get("mesh_ok") is False))
        _bump("simulation_cli", is_fail)

        if eff in SOLVER_NAMES:
            solver_attempts += 1
        if eff in SOLVER_NAMES or eff in {"blockMesh", "checkMesh", "snappyHexMesh"}:
            if is_fail:
                mesh_or_solver_failures += 1

        t_start = float(rec.get("started_unix") or rec.get("created_unix") or 0.0)
        t_end = float(rec.get("finished_unix") or rec.get("updated_unix") or t_start)
        wall_s = max(0.0, t_end - t_start)
        res_cfg = plan.get("resources") or {}
        if loc == "hpc":
            hpc_wall_s += wall_s
            ntasks = int(plan.get("ntasks") or res_cfg.get("cpus") or 1)
            nodes = int(plan.get("nodes") or 1)
            cpn = int(plan.get("cores_per_node") or max(64, ntasks))
            hpc_req_ch += (wall_s / 3600.0) * max(1, ntasks)
            hpc_alloc_ch += (wall_s / 3600.0) * max(1, nodes) * cpn
        else:
            local_wall_s += wall_s
            cpus = int(res_cfg.get("cpus") or 1)
            local_core_s += wall_s * max(1, cpus)

    # Also scan DSH session JSONL logs if live DSH ran
    dsh_cats: dict[str, dict[str, int]] = {}
    dsh_home = arm_dir / "dsh_home"
    if dsh_home.is_dir():
        for jf in sorted(dsh_home.rglob("*.jsonl")):
            for line in jf.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("type") in {"tool_result", "toolResult"} or "toolName" in ev:
                    tname = str(ev.get("toolName") or ev.get("name") or "")
                    if not tname:
                        continue
                    is_err = bool(ev.get("isError") or ev.get("is_error"))
                    if "principia_domain" in tname:
                        c = "principia_domain"
                    elif "simulation_cli" in tname:
                        c = "simulation_cli"
                    elif tname in {"bash", "sh", "pwsh"}:
                        c = "bash"
                    else:
                        c = "file_ops"
                    s = dsh_cats.setdefault(c, {"calls": 0, "errors": 0})
                    s["calls"] += 1
                    if is_err:
                        s["errors"] += 1

    for c, s in dsh_cats.items():
        cur = cat_counts.get(c)
        if cur is None or s["calls"] > cur["calls"]:
            cat_counts[c] = {"calls": s["calls"], "errors": max(s["errors"], cur["errors"] if cur else 0)}

    by_category_with_rates = {}
    tot_calls = 0
    tot_errs = 0
    for cname, st in sorted(cat_counts.items()):
        calls = int(st["calls"])
        errs = int(st["errors"])
        tot_calls += calls
        tot_errs += errs
        by_category_with_rates[cname] = {
            "calls": calls,
            "errors": errs,
            "error_rate_pct": round(errs / calls * 100.0, 3) if calls > 0 else 0.0,
        }

    mesh_solver_retries = max(0, solver_attempts - 1) + mesh_or_solver_failures
    # Avoid double counting a failed solver attempt that both incremented solver_attempts and mesh_or_solver_failures
    if solver_attempts > 1 and mesh_or_solver_failures > 0:
        mesh_solver_retries = max(solver_attempts - 1, mesh_or_solver_failures)

    preflight_loops = preflight_fail_events
    total_loops = preflight_loops + mesh_solver_retries + shell_err_recoveries

    interaction_metrics = {
        "model_request_rounds": len(events),
        "settled_requests": settled_reqs,
        "unknown_usage_requests": unknown_reqs,
        "tokens": {
            "prompt_tokens": prompt_tok,
            "completion_tokens": comp_tok,
            "cache_hit_tokens": cache_hit_tok,
            "cache_write_tokens": cache_write_tok,
            "known_total_tokens": total_tok,
            "unknown_usage_requests": unknown_reqs,
        },
        "tool_calls": {
            "total_calls": tot_calls,
            "failed_calls": tot_errs,
            "overall_tool_error_rate_pct": round(tot_errs / tot_calls * 100.0, 3) if tot_calls > 0 else 0.0,
            "by_category": by_category_with_rates,
        },
        "self_correction_loops": {
            "preflight_or_diagnostic_loops": preflight_loops,
            "mesh_or_solver_retry_loops": mesh_solver_retries,
            "shell_or_tool_error_recovery_loops": shell_err_recoveries,
            "total_correction_loops": total_loops,
        },
    }

    compute_metrics = {
        "local_wall_time_s": round(local_wall_s, 4),
        "local_cpu_core_seconds": round(local_core_s, 4),
        "hpc_wall_time_s": round(hpc_wall_s, 4),
        "hpc_requested_core_hours": round(hpc_req_ch, 6),
        "hpc_allocated_node_core_hours": round(hpc_alloc_ch, 6),
        "solver_attempt_count": solver_attempts,
        "attempt_index": int(attempt_index),
    }
    return model_budget, interaction_metrics, compute_metrics


def seal_arm_delivery(pair_dir: Path, arm: str, out_dir: Path, *, attempt_index: int = 1) -> dict[str, Any]:
    """Package workspace/delivery/ and build 4-group telemetry operator_receipt.json."""
    pair_dir = Path(pair_dir).resolve()
    arm_dir = pair_dir / arm
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest = json.loads((pair_dir / "deployment-manifest.json").read_text(encoding="utf-8"))
    deliv_root = arm_dir / "workspace/delivery"
    sealed_zip = out_dir / f"{manifest['task_id']}_{arm}_sealed.zip"
    with zipfile.ZipFile(sealed_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if deliv_root.is_dir():
            for fp in sorted(deliv_root.rglob("*")):
                if fp.is_file() and not fp.is_symlink():
                    rel = "delivery/" + fp.relative_to(deliv_root).as_posix()
                    zf.writestr(rel, fp.read_bytes())

    sim_state = arm_dir / "simulation_cli_state"
    task_records: list[tuple[float, Path, dict[str, Any]]] = []
    for tj in sim_state.glob("sim-*/task.json"):
        rec = json.loads(tj.read_text(encoding="utf-8"))
        task_records.append((float(rec.get("created_unix", 0.0)), tj.parent, rec))
    task_records.sort(key=lambda item: item[0])

    # Extract pre-setFields initial 0/* field hashes from the latest pre-initialization task snapshot
    pre_init_zero_hashes: dict[str, str] = {}
    SOLVER_NAMES = {"blastFoam", "blastEulerFoam", "blastXiFoam", "blastReactingFoam", "rhoCentralFoam", "icoFoam"}
    INIT_NAMES = {"setFields", "setRefinedFields"}
    for _, folder, rec in task_records:
        cmd = rec.get("plan", {}).get("command")
        eff = rec["plan"]["args"][2] if cmd == "mpirun" and len(rec["plan"].get("args", [])) >= 3 else cmd
        if eff not in INIT_NAMES and eff not in SOLVER_NAMES:
            cand_zero = folder / "case/0"
            if cand_zero.is_dir():
                pre_init_zero_hashes = {
                    f"0/{fp.name}": normalize_text_sha256(fp)
                    for fp in sorted(cand_zero.iterdir())
                    if fp.is_file() and fp.name not in {"cellLevel", "pointLevel"}
                }

    solver_info: dict[str, Any] | None = None
    mesh_info: dict[str, Any] | None = None
    saw_init = False
    for _, folder, rec in task_records:
        cmd = rec.get("plan", {}).get("command")
        eff = rec["plan"]["args"][2] if cmd == "mpirun" and len(rec["plan"].get("args", [])) >= 3 else cmd
        if eff in INIT_NAMES:
            saw_init = True
        if eff == "checkMesh":
            mesh_info = {
                "task_id": rec["task_id"],
                "status": rec.get("state"),
                "exit_code": rec.get("exit_code"),
                "mesh_ok": rec.get("mesh_ok", False),
                "concave_cells": 0 if rec.get("mesh_ok") else None,
            }
        if eff in SOLVER_NAMES:
            case_snap = folder / "case"
            log_file = folder / "execution.log"
            log_txt = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
            has_end = bool("End" in log_txt and "FOAM FATAL" not in log_txt)
            snap_text_hashes = dict(pre_init_zero_hashes)
            if not saw_init and not snap_text_hashes and (case_snap / "0").is_dir():
                for fp in sorted((case_snap / "0").iterdir()):
                    if fp.is_file() and fp.name not in {"cellLevel", "pointLevel"}:
                        snap_text_hashes[f"0/{fp.name}"] = normalize_text_sha256(fp)
            for sub in ("constant", "system"):
                sdir = case_snap / sub
                if sdir.is_dir():
                    for fp in sorted(sdir.iterdir()):
                        if fp.is_file():
                            snap_text_hashes[f"{sub}/{fp.name}"] = normalize_text_sha256(fp)
            probe_fp = case_snap / "postProcessing/probes/0/p"
            probe_txt = probe_fp.read_text(encoding="utf-8") if probe_fp.is_file() else None
            solver_info = {
                "task_id": rec["task_id"],
                "command": cmd,
                "effective_solver": eff,
                "status": rec.get("state"),
                "exit_code": rec.get("exit_code"),
                "location": rec.get("plan", {}).get("location"),
                "job_id": rec.get("job_id"),
                "has_end_marker": has_end,
                "input_snapshot_text_sha256": snap_text_hashes,
                "probe_sha256": sha256_bytes(probe_txt.encode("utf-8")) if probe_txt is not None else None,
                "native_probe_text": probe_txt,
            }

    ledger_file = arm_dir / "model/ledger.json"
    ledger_summary = json.loads(ledger_file.read_text(encoding="utf-8")) if ledger_file.is_file() else {"events": [], "closed": False}
    model_budget, interaction_metrics, compute_metrics = _collect_interaction_and_compute_telemetry(
        arm_dir, task_records, ledger_summary, attempt_index=attempt_index
    )

    op_receipt = {
        "schema": "c3-operator-receipt-v2",
        "task_id": manifest["task_id"],
        "arm": arm,
        "attempt_index": int(attempt_index),
        "public_package_sha256": manifest["public_package_sha256"],
        "pair_manifest_sha256": sha256_file(pair_dir / "deployment-manifest.json"),
        "total_simulation_cli_tasks": len(task_records),
        "mesh_check_task": mesh_info,
        "solver_task": solver_info,
        "model_budget": model_budget,
        "interaction_metrics": interaction_metrics,
        "compute_metrics": compute_metrics,
    }
    receipt_path = out_dir / f"{manifest['task_id']}_{arm}_operator_receipt.json"
    receipt_path.write_text(json.dumps(op_receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "sealed_zip": str(sealed_zip),
        "sealed_zip_sha256": sha256_file(sealed_zip),
        "operator_receipt": str(receipt_path),
        "operator_receipt_sha256": sha256_file(receipt_path),
    }
