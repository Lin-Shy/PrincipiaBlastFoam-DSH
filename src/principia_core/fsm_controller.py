"""Budget-aware 5-stage Finite-State Machine (FSM), dynamic tool masking, and clean-room delivery verifier.

Implements Innovation 2 of PrincipiaBlastFoam v2:
  - Formalizes execution into 5 states:
      `S1_MODEL_OR_REPAIR` -> `S2_PREFLIGHT_AND_SMOKE` -> `S3_SOLVE` -> `S4_EXTRACT` -> `S5_SEAL_DELIVERY` -> `S6_SEALED_READY`
  - Dynamically masks redundant/high-cost tools at the API gateway boundary when:
      (a) Solver has already converged with finite probes (`S4_EXTRACT` / `S5_SEAL_DELIVERY`),
      (b) Remaining request budget enters the mandatory finalization reserve window (`remaining <= reserve_turns`), or
      (c) Clean-room delivery verification has passed (`S6_SEALED_READY`), preventing 20-turn post-completion loops.
  - Provides deterministic `stage_clean_delivery` and `verify_delivery_clean_room` adhering strictly
    to public `DELIVERY_SCHEMA.json` and `conditions.json` (zero access to private grading files).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

SOLVER_NAMES = {
    "blastFoam",
    "blastEulerFoam",
    "blastXiFoam",
    "blastReactingFoam",
    "blastParcelFoam",
    "blastFSIFoam",
    "rhoCentralFoam",
    "icoFoam",
}
INIT_NAMES = {"setFields", "setRefinedFields"}

STANDALONE_POSTPROCESS_TEMPLATE = '''"""Standalone clean-room pressure probe landmark and positive impulse extractor."""
import json
import math
import sys
from pathlib import Path


def main() -> None:
    probe_path = Path(sys.argv[1])
    out_path = Path(sys.argv[2])
    cond_p = Path("conditions.json")
    cond = json.loads(cond_p.read_text(encoding="utf-8")) if cond_p.is_file() else {}
    ambient = float(cond.get("ambient_pa", 101325.0))
    impulse_mode = str(cond.get("impulse_integration_mode", "first_zero_crossing"))

    times = []
    series = {}
    for line in probe_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) < 2:
            continue
        try:
            vals = [float(x) for x in parts]
        except ValueError:
            continue
        if any(not math.isfinite(v) for v in vals):
            continue
        times.append(vals[0])
        for idx, pv in enumerate(vals[1:]):
            series.setdefault(idx, []).append(pv)

    probes = []
    for idx in sorted(series):
        over = [p - ambient for p in series[idx]]
        pk_i = max(range(len(over)), key=lambda i: over[i])
        p_over = over[pk_i]
        thresh = max(0.01 * p_over, 1.0) if p_over > 0.0 else float("inf")
        arr_i = next((i for i, dp in enumerate(over) if dp >= thresh), None)
        t_arr = times[arr_i] if arr_i is not None else None

        zc = False
        t_end_pos = times[-1]
        if arr_i is not None and pk_i >= arr_i:
            if impulse_mode == "first_zero_crossing":
                for i in range(max(arr_i + 1, pk_i + 1), len(over)):
                    if over[i] <= 0.0:
                        zc = True
                        denom = over[i - 1] - over[i]
                        frac = over[i - 1] / denom if abs(denom) > 1e-18 else 0.0
                        t_end_pos = times[i - 1] + frac * (times[i] - times[i - 1])
                        break
            else:
                zc = any(over[i] <= 0.0 for i in range(max(arr_i + 1, pk_i + 1), len(over)))

        i_pos = 0.0
        if arr_i is not None and p_over > 0.0:
            for i in range(arr_i, len(over) - 1):
                if times[i] >= t_end_pos:
                    break
                t0, t1 = times[i], min(times[i + 1], t_end_pos)
                if t1 <= t0:
                    continue
                y0 = max(0.0, over[i])
                if times[i + 1] > t_end_pos and times[i + 1] > times[i]:
                    a = (t_end_pos - times[i]) / (times[i + 1] - times[i])
                    y1 = max(0.0, over[i] + a * (over[i + 1] - over[i]))
                else:
                    y1 = max(0.0, over[i + 1])
                i_pos += 0.5 * (y0 + y1) * (t1 - t0)

        probes.append({
            "probe_index": idx,
            "p_over_max_pa": p_over,
            "t_arrival_s": t_arr,
            "i_pos_pa_s": i_pos,
            "zero_crossed": zc,
        })

    out_path.write_text(json.dumps({"probes": probes}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
'''


def _norm_text_sha256(raw: bytes) -> str:
    txt = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


def _probe_file_stats(probe_path: Path, ambient_pa: float = 101325.0) -> tuple[bool, float, float]:
    """Return `(has_rows, last_time_s, max_abs_overpressure_pa)` from an OpenFOAM pressure probe file."""
    last_t = 0.0
    has_rows = False
    max_over = 0.0
    for line in probe_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) < 2:
            continue
        try:
            vals = [float(x) for x in parts]
        except ValueError:
            continue
        if any(not math.isfinite(v) for v in vals):
            continue
        has_rows = True
        last_t = vals[0]
        for pv in vals[1:]:
            max_over = max(max_over, abs(pv - ambient_pa))
    return has_rows, last_t, max_over


def refresh_active_hpc_tasks(
    sim_state_dir: str | Path | None,
    hpc_config_path: str | Path | None = None,
    *,
    timeout_s: int = 45,
) -> list[str]:
    """Refresh non-terminal HPC `simulation_cli` tasks via isolated subprocess calls without mutating `os.environ`."""
    if sim_state_dir is None:
        return []
    sdir = Path(sim_state_dir)
    if not sdir.is_dir():
        return []
    ssh_cfg = Path("/home/agent/.ssh/chapter3-supercomputer/config")
    if not ssh_cfg.is_file():
        return []

    active_ids: list[str] = []
    for tj in sorted(sdir.glob("sim-*/task.json")):
        try:
            rec = json.loads(tj.read_text(encoding="utf-8"))
        except Exception:
            continue
        plan = rec.get("plan") or {}
        if (
            rec.get("state") in {"submitted", "running", "queued", "pending"}
            and plan.get("location") == "hpc"
            and rec.get("job_id")
        ):
            tid = str(rec.get("task_id") or tj.parent.name)
            active_ids.append(tid)
    if not active_ids:
        return []

    hpc_cfg = Path(hpc_config_path) if hpc_config_path else (sdir.parent / "hpc-config.json")
    env = os.environ.copy()
    env["SIMULATION_CLI_STATE"] = str(sdir)
    if hpc_cfg.is_file():
        env["SIMULATION_CLI_HPC_CONFIG"] = str(hpc_cfg)
    src_dir = str(Path(__file__).resolve().parents[1])
    prev_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}:{prev_py}" if prev_py else src_dir

    py_snippet = (
        "import sys\n"
        "from principia_core.simulation_cli import SimulationCLI\n"
        "cli = SimulationCLI()\n"
        "for tid in sys.argv[1:]:\n"
        "    try:\n"
        "        cli.status(tid)\n"
        "    except Exception:\n"
        "        pass\n"
    )
    try:
        subprocess.run(
            [sys.executable, "-c", py_snippet, *active_ids],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except Exception:
        pass
    return active_ids


def inspect_simulation_cli_progress(
    sim_state_dir: Path | None,
    end_time_s: float = 0.0,
    *,
    ambient_pa: float = 101325.0,
    execution_route: str = "",
    refresh_hpc: bool = True,
) -> dict[str, Any]:
    """Read `simulation_cli_state/sim-*/task.json` to determine executed mesh/solver snapshot & probe paths."""
    if sim_state_dir is None or not sim_state_dir.is_dir():
        return {"has_mesh_ok": False, "has_solver_ok": False, "task_ids": [], "rejected_probe_reason": None}
    if refresh_hpc:
        refresh_active_hpc_tasks(sim_state_dir)

    records: list[tuple[float, Path, dict[str, Any]]] = []
    for tj in sim_state_dir.glob("sim-*/task.json"):
        try:
            rec = json.loads(tj.read_text(encoding="utf-8"))
            records.append((float(rec.get("created_unix", 0.0)), tj.parent, rec))
        except Exception:
            continue
    records.sort(key=lambda x: x[0])

    pre_init_zero_dir: Path | None = None
    saw_init = False
    has_mesh_ok = False
    solver_folder: Path | None = None
    solver_case_dir: Path | None = None
    solver_rec: dict[str, Any] | None = None
    probe_file: Path | None = None
    task_ids: list[str] = []
    rejected_probe_reason: str | None = None

    ssh_cfg = Path("/home/agent/.ssh/chapter3-supercomputer/config")

    for _, folder, rec in records:
        tid = str(rec.get("task_id", folder.name))
        task_ids.append(tid)
        plan = rec.get("plan") or {}
        cmd = plan.get("command")
        eff = plan["args"][2] if cmd == "mpirun" and len(plan.get("args", [])) >= 3 else cmd
        cand_case = (folder / "case") if (folder / "case").is_dir() else Path(str(plan.get("case_path") or ""))
        if eff in INIT_NAMES:
            saw_init = True
        elif not saw_init and eff not in SOLVER_NAMES:
            if (cand_case / "0").is_dir():
                pre_init_zero_dir = cand_case / "0"
        if eff == "checkMesh" and rec.get("state") == "completed" and rec.get("mesh_ok"):
            has_mesh_ok = True
        if eff in SOLVER_NAMES and rec.get("state") == "completed" and rec.get("exit_code") == 0:
            pf = folder / "case/postProcessing/probes/0/p"
            cached_hpc_pf = folder / "hpc_native_probe_p.txt"
            if not pf.is_file() and cached_hpc_pf.is_file():
                pf = cached_hpc_pf
            elif not pf.is_file() and plan.get("location") == "hpc" and rec.get("result_path") and ssh_cfg.is_file():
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
                        pf = cached_hpc_pf
                except Exception:
                    pass
            if pf.is_file():
                has_rows, last_t, max_over = _probe_file_stats(pf, ambient_pa=ambient_pa)
                time_ok = (end_time_s <= 0.0) or (last_t >= 0.98 * end_time_s)
                signal_ok = max_over > 10.0
                route_ok = (execution_route != "hpc_parallel") or (plan.get("location") == "hpc")
                if has_rows and time_ok and signal_ok and route_ok:
                    solver_folder = folder
                    solver_case_dir = cand_case if cand_case.is_dir() else (folder / "case")
                    solver_rec = rec
                    probe_file = pf
                    has_mesh_ok = True
                    rejected_probe_reason = None
                elif not route_ok:
                    rejected_probe_reason = (
                        "task requires execution_route='hpc_parallel' (location='hpc'); "
                        "local short_test solver runs do NOT qualify—run decomposePar locally and submit parallel solver with location='hpc'"
                    )
                elif not has_rows or not signal_ok:
                    rejected_probe_reason = (
                        f"probe constant near ambient or empty (max_abs_overpressure={max_over:.2f} Pa <= 10 Pa; "
                        "verify 0/p, setFields, and detonation/EOS)"
                    )
                else:
                    rejected_probe_reason = (
                        f"probe time coverage incomplete (t_last={last_t:.6g}s < 0.98*endTime={0.98 * end_time_s:.6g}s)"
                    )

    return {
        "has_mesh_ok": has_mesh_ok,
        "has_solver_ok": solver_folder is not None and probe_file is not None,
        "pre_init_zero_dir": str(pre_init_zero_dir) if pre_init_zero_dir else None,
        "saw_init": saw_init,
        "solver_folder": str(solver_folder) if solver_folder else None,
        "solver_case_dir": str(solver_case_dir) if solver_case_dir else None,
        "solver_task_id": solver_rec.get("task_id") if solver_rec else None,
        "probe_file": str(probe_file) if probe_file else None,
        "task_ids": task_ids,
        "rejected_probe_reason": rejected_probe_reason,
    }


def verify_delivery_clean_room(
    workspace_dir: str | Path,
    sim_state_dir: str | Path | None = None,
    s0_backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Deterministically verify `delivery/` against public `conditions.json` and `DELIVERY_SCHEMA.json`."""
    ws = Path(workspace_dir).resolve()
    deliv = ws / "delivery"
    cond_p = ws / "conditions.json"
    schema_p = ws / "DELIVERY_SCHEMA.json"

    cond = json.loads(cond_p.read_text(encoding="utf-8")) if cond_p.is_file() else {}
    schema = json.loads(schema_p.read_text(encoding="utf-8")) if schema_p.is_file() else {}

    errors: list[str] = []
    sum_p = deliv / "summary.json"
    pp_p = deliv / "postprocess.py"
    rd_p = deliv / "README.md"
    dcase = deliv / "case"

    if not sum_p.is_file():
        errors.append("Missing delivery/summary.json")
    if not pp_p.is_file():
        errors.append("Missing delivery/postprocess.py")
    if not rd_p.is_file() or len(rd_p.read_text(encoding="utf-8", errors="ignore").strip()) < 40:
        errors.append("Missing or too short delivery/README.md (must be >= 40 chars)")

    expected_files = list((cond.get("reference_case_hints") or {}).get("expected_case_files") or [])
    for ef in expected_files:
        if not (dcase / ef).is_file():
            errors.append(f"Missing delivery/case/{ef}")

    # Check locked untouched dictionaries against S0 backup if available
    must_preserve = list(cond.get("must_preserve_public_files") or [])
    s0_dir = Path(s0_backup_dir) if s0_backup_dir else (ws / ".s0_public_case_backup")
    if must_preserve and s0_dir.is_dir():
        for rel in must_preserve:
            orig = s0_dir / rel
            cur = dcase / rel
            if orig.is_file():
                if not cur.is_file() or _norm_text_sha256(cur.read_bytes()) != _norm_text_sha256(orig.read_bytes()):
                    errors.append(f"Locked dictionary delivery/case/{rel} differs from initial S0")

    sim_prog = inspect_simulation_cli_progress(Path(sim_state_dir) if sim_state_dir else None, float(cond.get("end_time_s") or 0.0), ambient_pa=float(cond.get("ambient_pa") or 101325.0), execution_route=str(cond.get("execution_route") or ""))
    requires_exec = bool((cond.get("reference_case_hints") or {}).get("requires_solver_execution", True))

    probe_path: Path | None = None
    if requires_exec:
        if str(cond.get("execution_route") or "") == "hpc_parallel" and not sim_prog.get("has_solver_ok"):
            errors.append("Task requires completed HPC parallel solver execution (location='hpc') reaching end_time_s")
        if sim_prog.get("probe_file"):
            probe_path = Path(sim_prog["probe_file"])
            # Also check dual-track input snapshot fidelity!
            scase_dir = Path(sim_prog["solver_case_dir"]) if sim_prog.get("solver_case_dir") else (Path(sim_prog["solver_folder"]) / "case")
            pzero = Path(sim_prog["pre_init_zero_dir"]) if sim_prog.get("pre_init_zero_dir") else None
            if pzero and pzero.is_dir():
                for fp in sorted(pzero.iterdir()):
                    if fp.is_file() and fp.name not in {"cellLevel", "pointLevel"}:
                        dc = dcase / "0" / fp.name
                        if dc.is_file() and _norm_text_sha256(dc.read_bytes()) != _norm_text_sha256(fp.read_bytes()):
                            errors.append(f"Provenance mismatch: delivery/case/0/{fp.name} was overwritten after pre-setFields snapshot")
            for sub in ("constant", "system"):
                sdir = scase_dir / sub
                if sdir.is_dir():
                    for fp in sorted(sdir.iterdir()):
                        if fp.is_file():
                            dc = dcase / sub / fp.name
                            if dc.is_file() and _norm_text_sha256(dc.read_bytes()) != _norm_text_sha256(fp.read_bytes()):
                                errors.append(f"Provenance mismatch: delivery/case/{sub}/{fp.name} != executed solver snapshot")
        else:
            # Fallback if run without simulation_cli (e.g. no_simulation_cli ablation)
            for cand in (ws / "case/postProcessing/probes/0/p", ws / "postProcessing/probes/0/p", deliv / "native/postProcessing/probes/0/p"):
                if cand.is_file():
                    probe_path = cand
                    break
            if probe_path is None:
                errors.append("No completed solver probe output `postProcessing/probes/0/p` found")
    else:
        for cand in (ws / "case/postProcessing/probes/0/p", dcase / "postProcessing/probes/0/p"):
            if cand.is_file():
                probe_path = cand
                break

    summary_obj: dict[str, Any] = {}
    if sum_p.is_file():
        try:
            summary_obj = json.loads(sum_p.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"Invalid JSON in delivery/summary.json: {exc}")

    expected_n_probes = int((cond.get("reference_case_hints") or {}).get("num_probes") or len(cond.get("probe_coordinates_m") or []))
    rep_probes = summary_obj.get("probes")
    if not isinstance(rep_probes, list) or (expected_n_probes and len(rep_probes) != expected_n_probes):
        errors.append(f"summary.json `probes` length ({len(rep_probes) if isinstance(rep_probes, list) else 'invalid'}) != expected {expected_n_probes}")

    # Validate diagnosis schema if target_type == diagnose_repair
    if cond.get("target_type") == "diagnose_repair":
        allowed_cats = {x["category"] for x in (schema.get("standard_fault_categories") or []) if isinstance(x, dict) and "category" in x}
        diag = summary_obj.get("diagnosis")
        if not isinstance(diag, dict):
            errors.append("summary.json missing `diagnosis` object required for diagnose_repair")
        else:
            fc = diag.get("fault_categories")
            fk = diag.get("fault_keys")
            if not isinstance(fc, list) or not fc:
                errors.append("diagnosis.fault_categories must be a non-empty list")
            elif allowed_cats and not set(fc).issubset(allowed_cats):
                bad = sorted(set(fc) - allowed_cats)
                errors.append(f"diagnosis.fault_categories contains non-standard names {bad}; choose from DELIVERY_SCHEMA.json")
            if not isinstance(fk, list) or not fk or any(":" not in str(k) for k in fk):
                errors.append("diagnosis.fault_keys must be non-empty list of `<relative_dict_path>:<dot.key>` strings")

    # Clean-room replay of delivery/postprocess.py
    if pp_p.is_file() and probe_path is not None and probe_path.is_file() and isinstance(rep_probes, list):
        with tempfile.TemporaryDirectory(prefix="principia_verify_replay_") as tmp:
            tdir = Path(tmp)
            (tdir / "postprocess.py").write_bytes(pp_p.read_bytes())
            if cond_p.is_file():
                (tdir / "conditions.json").write_bytes(cond_p.read_bytes())
            p_rel = Path("postProcessing/probes/0/p")
            (tdir / p_rel).parent.mkdir(parents=True, exist_ok=True)
            (tdir / p_rel).write_bytes(probe_path.read_bytes())
            proc = subprocess.run(
                [sys.executable, "-B", "postprocess.py", p_rel.as_posix(), "replayed.json"],
                cwd=tdir,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            out_f = tdir / "replayed.json"
            if proc.returncode != 0 or not out_f.is_file():
                errors.append(f"Clean-room postprocess.py execution failed (rc={proc.returncode}): {(proc.stderr or '')[-300:]}")
            else:
                try:
                    replayed = json.loads(out_f.read_text(encoding="utf-8"))
                    r_list = replayed.get("probes") or []
                    if len(r_list) != len(rep_probes):
                        errors.append("Replayed probes count != summary.json probes count")
                    else:
                        for a, b in zip(r_list, rep_probes):
                            if not math.isclose(float(a["p_over_max_pa"]), float(b["p_over_max_pa"]), rel_tol=1e-6, abs_tol=1e-6):
                                errors.append("Replayed p_over_max_pa != summary.json")
                                break
                            if not math.isclose(float(a["i_pos_pa_s"]), float(b["i_pos_pa_s"]), rel_tol=1e-6, abs_tol=1e-6):
                                errors.append("Replayed i_pos_pa_s != summary.json")
                                break
                except Exception as exc:
                    errors.append(f"Clean-room replayed JSON invalid: {exc}")

    ok = len(errors) == 0
    state_fp = ws.parent / "fsm_state.json"
    try:
        cur = json.loads(state_fp.read_text(encoding="utf-8")) if state_fp.is_file() else {}
        cur["verified_clean_room"] = ok
        cur["last_verify_errors"] = errors
        cur["updated_unix"] = time.time()
        if ok:
            cur["phase"] = "S6_SEALED_READY"
        state_fp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
    except Exception:
        pass

    return {
        "ok": ok,
        "phase": "S6_SEALED_READY" if ok else "S5_SEAL_DELIVERY",
        "errors": errors,
        "checked_probe_file": str(probe_path) if probe_path else None,
    }


def stage_clean_delivery(
    workspace_dir: str | Path,
    case_source_path: str | Path | None = None,
    fault_categories: list[str] | None = None,
    fault_keys: list[str] | None = None,
    remediation: str = "",
    readme_notes: str = "",
    sim_state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Deterministically stage dual-track clean input dictionaries, standalone postprocess.py, summary.json, and README.md."""
    ws = Path(workspace_dir).resolve()
    cond_p = ws / "conditions.json"
    cond = json.loads(cond_p.read_text(encoding="utf-8")) if cond_p.is_file() else {}
    tid = str(cond.get("task_id", "C3B-TASK"))
    requires_exec = bool((cond.get("reference_case_hints") or {}).get("requires_solver_execution", True))
    must_preserve = list(cond.get("must_preserve_public_files") or [])

    deliv = ws / "delivery"
    dcase = deliv / "case"
    if dcase.exists():
        shutil.rmtree(dcase)
    dcase.mkdir(parents=True, exist_ok=True)

    src_case = Path(case_source_path).resolve() if case_source_path else (ws / "case")
    sim_prog = inspect_simulation_cli_progress(Path(sim_state_dir) if sim_state_dir else None, float(cond.get("end_time_s") or 0.0), ambient_pa=float(cond.get("ambient_pa") or 101325.0), execution_route=str(cond.get("execution_route") or ""))

    # 1. Stage dual-track input dictionaries (exact executed snapshot when available!)
    if requires_exec and sim_prog.get("has_solver_ok"):
        sfolder = Path(sim_prog["solver_case_dir"]) if sim_prog.get("solver_case_dir") else (Path(sim_prog["solver_folder"]) / "case")
        pzero = Path(sim_prog["pre_init_zero_dir"]) if sim_prog.get("pre_init_zero_dir") else (sfolder / "0")
        if pzero and pzero.is_dir():
            (dcase / "0").mkdir(parents=True, exist_ok=True)
            for fp in sorted(pzero.iterdir()):
                if fp.is_file() and fp.name not in {"cellLevel", "pointLevel"}:
                    shutil.copy2(fp, dcase / "0" / fp.name)
        for sub in ("constant", "system"):
            if (sfolder / sub).is_dir():
                shutil.copytree(sfolder / sub, dcase / sub, dirs_exist_ok=True)
        probe_path = Path(sim_prog["probe_file"])
    else:
        for sub in ("0", "constant", "system"):
            if (src_case / sub).is_dir():
                shutil.copytree(src_case / sub, dcase / sub, dirs_exist_ok=True)
        if not requires_exec and (src_case / "postProcessing/probes/0/p").is_file():
            pdest = dcase / "postProcessing/probes/0/p"
            pdest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_case / "postProcessing/probes/0/p", pdest)
        probe_path = None
        for cand in (src_case / "postProcessing/probes/0/p", ws / "postProcessing/probes/0/p", dcase / "postProcessing/probes/0/p"):
            if cand.is_file():
                probe_path = cand
                break

    # Restore locked S0 files verbatim if present in .s0_public_case_backup
    s0_bak = ws / ".s0_public_case_backup"
    if must_preserve and s0_bak.is_dir():
        for rel in must_preserve:
            if (s0_bak / rel).is_file():
                dest = dcase / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(s0_bak / rel, dest)

    # 2. Write standalone clean-room postprocess.py & run it to generate exact summary.json probes
    pp_file = deliv / "postprocess.py"
    pp_file.write_text(STANDALONE_POSTPROCESS_TEMPLATE, encoding="utf-8")

    probes_list: list[dict[str, Any]] = []
    if probe_path is not None and probe_path.is_file():
        # Also stage native probe copy under delivery/native/postProcessing/probes/0/p for full provenance
        nat_p = deliv / "native/postProcessing/probes/0/p"
        nat_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(probe_path, nat_p)
        with tempfile.TemporaryDirectory(prefix="principia_stage_") as tmp:
            tdir = Path(tmp)
            shutil.copy2(pp_file, tdir / "postprocess.py")
            if cond_p.is_file():
                shutil.copy2(cond_p, tdir / "conditions.json")
            shutil.copy2(probe_path, tdir / "p")
            subprocess.run([sys.executable, "-B", "postprocess.py", "p", "out.json"], cwd=tdir, check=True, timeout=20)
            probes_list = json.loads((tdir / "out.json").read_text(encoding="utf-8"))["probes"]

    summary_obj: dict[str, Any] = {"task_id": tid, "probes": probes_list}
    if cond.get("target_type") == "diagnose_repair":
        cats_out = list(fault_categories or [])
        keys_out = list(fault_keys or [])
        sch_p = ws / "DELIVERY_SCHEMA.json"
        by_cat: dict[str, list[str]] = {}
        if sch_p.is_file():
            try:
                sch = json.loads(sch_p.read_text(encoding="utf-8"))
                by_cat = {
                    r["category"]: r.get("canonical_evidence_keys") or []
                    for r in (sch.get("standard_fault_categories") or [])
                    if isinstance(r, dict) and "category" in r
                }
            except Exception:
                by_cat = {}
        if not cats_out or not keys_out:
            diag_src = s0_bak if s0_bak.is_dir() else src_case
            if diag_src.is_dir():
                try:
                    from principia_core.coupled_synthesis import diagnose_case_faults

                    auto_diag = diagnose_case_faults(
                        diag_src,
                        conditions_path=cond_p if cond_p.is_file() else None,
                    )
                    auto_cats = list(auto_diag.get("fault_categories") or [])
                    if by_cat:
                        auto_cats = [c for c in auto_cats if c in by_cat]
                    if not cats_out:
                        cats_out = auto_cats
                    if not keys_out:
                        keys_out = list(auto_diag.get("fault_keys") or [])
                except Exception:
                    pass
        for c in cats_out:
            for ck in by_cat.get(c, []):
                if ck not in keys_out:
                    keys_out.append(ck)
        summary_obj["diagnosis"] = {
            "fault_categories": cats_out,
            "fault_keys": keys_out,
            "remediation": remediation or "Diagnosed dictionary/physics defects and applied minimal repair.",
        }
    (deliv / "summary.json").write_text(json.dumps(summary_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 3. Write structured delivery/README.md (>= 40 chars)
    tids_str = ", ".join(sim_prog.get("task_ids") or ["direct_archive_or_shell"])
    readme_txt = f"""# {tid} · Engineering Delivery

- **Target Type**: `{cond.get("target_type", "unknown")}` | **Route**: `{cond.get("execution_route", "unknown")}`
- **Executed Task Records**: `{tids_str}`
- **Ambient Pressure**: `{cond.get("ambient_pa", 101325.0)} Pa` | **End Time**: `{cond.get("end_time_s")} s`
- **Notes**: {readme_notes or "Verified via static preflight, dual-track snapshot staging, and clean-room replay."}

## Clean-Room Reproduction
```bash
python postprocess.py postProcessing/probes/0/p summary.json
```
"""
    (deliv / "README.md").write_text(readme_txt, encoding="utf-8")

    ver = verify_delivery_clean_room(ws, sim_state_dir=sim_state_dir, s0_backup_dir=s0_bak)
    return {
        "staged": True,
        "probes_extracted": len(probes_list),
        "verification": ver,
    }


def make_fsm_gateway_hook(
    arm_dir: Path,
    *,
    reserve_turns: int = 8,
    enabled: bool = True,
):
    """Create the `fsm_hook(body, req_idx, max_requests)` callback attached to `MultiHarnessGate`."""
    ws_dir = arm_dir / "workspace"
    sim_state = arm_dir / "simulation_cli_state"
    state_fp = arm_dir / "fsm_state.json"

    def _hook(body: dict[str, Any], req_idx: int, max_requests: int) -> dict[str, Any]:
        if not enabled:
            return body
        remaining = max_requests - req_idx + 1
        cond_p = ws_dir / "conditions.json"
        cond = json.loads(cond_p.read_text(encoding="utf-8")) if cond_p.is_file() else {}
        requires_exec = bool((cond.get("reference_case_hints") or {}).get("requires_solver_execution", True))

        sim_prog = inspect_simulation_cli_progress(sim_state, float(cond.get("end_time_s") or 0.0), ambient_pa=float(cond.get("ambient_pa") or 101325.0), execution_route=str(cond.get("execution_route") or ""))
        cur_state = json.loads(state_fp.read_text(encoding="utf-8")) if state_fp.is_file() else {}
        verified_ok = bool(cur_state.get("verified_clean_room", False))

        if verified_ok:
            phase = "S6_SEALED_READY"
        elif remaining <= reserve_turns:
            phase = "S5_SEAL_DELIVERY"
        elif (not requires_exec) or sim_prog.get("has_solver_ok"):
            phase = "S4_EXTRACT_AND_SEAL"
        elif sim_prog.get("has_mesh_ok"):
            phase = "S3_SOLVE"
        else:
            phase = "S1_S2_MODEL_PREFLIGHT_SMOKE"

        cur_state.update({"phase": phase, "turn": req_idx, "remaining": remaining, "updated_unix": time.time()})
        state_fp.write_text(json.dumps(cur_state, indent=2), encoding="utf-8")

        out_body = dict(body)
        tools = list(out_body.get("tools") or [])
        banner: str | None = None

        if phase == "S6_SEALED_READY":
            # Delivery is 100% verified in clean room! Mask all tools so the agent concludes immediately in 1 turn!
            out_body.pop("tools", None)
            banner = (
                f"[FSM CONTROLLER — PHASE: S6_SEALED_READY | Turn {req_idx}/{max_requests}] "
                "Clean-room verification (`verify_delivery_clean_room`) PASSED 100%. All deliverables in `delivery/` "
                "are complete and verified. Do NOT run any more checks; provide your concise final completion summary now."
            )
        elif phase == "S5_SEAL_DELIVERY":
            # Mask solver/cancel execution tools in the mandatory finalization window!
            filtered = [
                t for t in tools
                if not any(
                    blk in str((t.get("function") or {}).get("name", ""))
                    for blk in ("simulation_cli__execute", "simulation_cli__cancel", "micro_smoke_probe")
                )
            ]
            out_body["tools"] = filtered
            errs = cur_state.get("last_verify_errors") or ["delivery not yet staged/verified"]
            banner = (
                f"[FSM CONTROLLER — MANDATORY FINALIZATION WINDOW (PHASE: S5_SEAL_DELIVERY) | Remaining Quota: {remaining} turns] "
                "Solver execution tools are now masked to protect final delivery budget. Immediately call "
                "`mcp__principia_domain__stage_clean_delivery` (passing fault_categories & fault_keys from `diagnose_case_faults` "
                f"if `diagnose_repair`) and confirm `verify_delivery_clean_room` passes. Current pending items: {errs}"
            )
        elif phase == "S4_EXTRACT_AND_SEAL":
            # Solver already converged with finite probes -> mask redundant solver re-submissions!
            filtered = [
                t for t in tools
                if "simulation_cli__execute" not in str((t.get("function") or {}).get("name", ""))
            ]
            out_body["tools"] = filtered
            banner = (
                f"[FSM CONTROLLER — PHASE: S4_EXTRACT_AND_SEAL | Remaining Quota: {remaining} turns] "
                "Target solver execution has converged with probe data (`postProcessing/probes/0/p`) or archive is ready. "
                "Call `mcp__principia_domain__stage_clean_delivery` and `mcp__principia_domain__verify_delivery_clean_room` "
                "now to finalize `delivery/` cleanly without redundant shell loops."
            )
        elif phase in ("S1_S2_MODEL_PREFLIGHT_SMOKE", "S3_SOLVE"):
            notes: list[str] = []
            if str(cond.get("execution_route") or "") == "hpc_parallel":
                notes.append(
                    "HPC execution discipline: Do NOT run local `short_test=True` solver runs on `hpc_parallel` tasks; "
                    "after `micro_smoke_probe`, run `blockMesh` -> `checkMesh` -> `setFields` -> `decomposePar` locally and submit parallel solver with `location='hpc'`. "
                    "Use `simulation_cli` (`execute`/`status`/`logs`) ONLY; NEVER run local `bash mpirun`, `bash sleep` polling loops, or `pkill -f`."
                )
            if sim_prog.get("rejected_probe_reason"):
                notes.append(
                    f"Previous probe check did not advance to sealing ({sim_prog['rejected_probe_reason']}). "
                    "Resolve initialization/physics or full-duration solve before staging `delivery/`."
                )
            if notes:
                banner = f"[FSM CONTROLLER — PHASE: {phase} | Remaining Quota: {remaining} turns] " + " ".join(notes)

        if banner:
            msgs = list(out_body.get("messages") or [])
            if msgs and msgs[0].get("role") == "system":
                m0 = dict(msgs[0])
                m0["content"] = str(m0.get("content", "")) + "\n\n" + banner
                msgs[0] = m0
            else:
                msgs.insert(0, {"role": "system", "content": banner})
            out_body["messages"] = msgs

        return out_body

    return _hook
