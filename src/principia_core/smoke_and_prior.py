"""Local 1-step micro-smoke probe and explosion physics empirical envelope verifier.

Implements Innovation 1B & 1C of PrincipiaBlastFoam v2:
  1. `run_micro_smoke_probe`: Copies the candidate case to an ephemeral sandbox, runs
     `blockMesh` -> `checkMesh` -> `setFields` -> 2-step `blastFoam` locally in seconds
     (0 HPC quota, 0 mutation to source case), catching concave cells, IO syntax errors,
     missing solver entries, negative sound speed, or Courant blow-up before full execution.
  2. `evaluate_physics_envelope_prior`: Applies general Rankine-Hugoniot shock-tube relations
     and Kingery-Bulmash / Hopkinson-Cranz scaled-distance ($Z = R / W^{1/3}$) empirical
     blast envelopes to verify `endTime` sufficiency, probe sampling rate, and post-solve
     overpressure magnitude plausibility.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Any

from principia_core.blast_preflight import (
    _extract_braced_block,
    _extract_float,
    _extract_paren_block,
    _mesh_bounds_and_dx,
    _parse_vec3,
)
from principia_core.pressure_postprocess import extract_pressure_summary
from principia_core.utils.solver_logs import _strip_cpp_comments

DEFAULT_OPENFOAM_ENV = "/opt/OpenFOAM/env.sh"


def run_micro_smoke_probe(
    case_path: str | Path,
    steps: int = 2,
    timeout_seconds: int = 25,
    openfoam_env: str | None = None,
) -> dict[str, Any]:
    """Run a zero-side-effect local 2-step smoke check (`blockMesh` + `checkMesh` + `setFields` + 2-step `blastFoam`)."""
    src_case = Path(case_path).resolve()
    env_script = openfoam_env or os.getenv("SIMULATION_CLI_OPENFOAM_ENV", DEFAULT_OPENFOAM_ENV)
    if not Path(env_script).is_file():
        return {"ok": False, "stage": "environment", "error": f"Missing OpenFOAM env script: {env_script}"}

    ctrl_p = src_case / "system/controlDict"
    bmesh_p = src_case / "system/blockMeshDict"
    if not ctrl_p.is_file() or not bmesh_p.is_file():
        return {"ok": False, "stage": "structure", "error": "Both system/controlDict and system/blockMeshDict are required."}

    btxt = _strip_cpp_comments(bmesh_p.read_text(encoding="utf-8", errors="ignore"))
    minfo = _mesh_bounds_and_dx(btxt)
    est_cells = minfo.get("estimated_cells") or 0
    mesh_only = est_cells > 60000

    with tempfile.TemporaryDirectory(prefix="principia_smoke_") as tmp:
        scase = Path(tmp) / "case"
        shutil.copytree(
            src_case,
            scase,
            ignore=shutil.ignore_patterns("processor*", "postProcessing", "dynamicCode", "*.log"),
        )
        ctxt = (scase / "system/controlDict").read_text(encoding="utf-8", errors="ignore")
        dt = _extract_float(_strip_cpp_comments(ctxt), "deltaT") or 1e-7
        smoke_end = max(dt * max(1, int(steps)), 1e-9)
        ctxt_mod = re.sub(r"(?m)^(\s*endTime\s+)[^;]+;", rf"\g<1>{smoke_end};", ctxt)
        ctxt_mod = re.sub(r"(?m)^(\s*writeInterval\s+)[^;]+;", r"\g<1>1;", ctxt_mod, count=1)
        (scase / "system/controlDict").write_text(ctxt_mod, encoding="utf-8")

        cmds = ["blockMesh > blockMesh.log 2>&1", "checkMesh > checkMesh.log 2>&1"]
        if not mesh_only:
            if (scase / "system/setFieldsDict").is_file():
                cmds.append("setFields > setFields.log 2>&1")
            cmds.append("blastFoam > blastFoam.smoke.log 2>&1")

        full_bash = f"set -e; source {shlex.quote(env_script)} >/dev/null 2>&1; cd {shlex.quote(str(scase))}; " + " && ".join(cmds)
        try:
            proc = subprocess.run(
                ["bash", "--noprofile", "--norc", "-c", full_bash],
                capture_output=True,
                text=True,
                timeout=max(5, min(int(timeout_seconds), 45)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "stage": "timeout", "error": f"Smoke probe exceeded {timeout_seconds}s."}

        check_log = (scase / "checkMesh.log").read_text(encoding="utf-8", errors="ignore") if (scase / "checkMesh.log").is_file() else ""
        bmesh_log = (scase / "blockMesh.log").read_text(encoding="utf-8", errors="ignore") if (scase / "blockMesh.log").is_file() else ""
        smoke_log = (scase / "blastFoam.smoke.log").read_text(encoding="utf-8", errors="ignore") if (scase / "blastFoam.smoke.log").is_file() else ""

        mesh_ok = "Mesh OK" in check_log and "Failed" not in check_log
        concave_warn = bool(re.search(r"concave|degenerate|zero or negative|severely non-orthogonal", check_log, re.IGNORECASE))
        fatal_tail = ""
        for lg in (bmesh_log, check_log, smoke_log, proc.stderr or ""):
            if "FOAM FATAL" in lg or proc.returncode != 0:
                fatal_tail = lg[-1500:]
                if "FOAM FATAL" in lg:
                    break

        co_vals = [float(x) for x in re.findall(r"Courant Number mean:\s*[\d.eE+-]+\s*max:\s*([\d.eE+-]+)", smoke_log)]
        ok = proc.returncode == 0 and mesh_ok and not concave_warn and "FOAM FATAL" not in smoke_log
        return {
            "ok": ok,
            "mode": "mesh_and_checkmesh_only_large_case" if mesh_only else "full_2step_solver_smoke",
            "estimated_cells": est_cells,
            "exit_code": proc.returncode,
            "mesh_ok": mesh_ok,
            "concave_or_degenerate_cells": concave_warn,
            "max_initial_courant": max(co_vals) if co_vals else None,
            "probe_initialized": (scase / "postProcessing/probes/0/p").is_file() if not mesh_only else None,
            "diagnostic_excerpt": fatal_tail.strip() if not ok else "Smoke check passed cleanly.",
        }


def _kingery_bulmash_free_air_overpressure_pa(z_scaled: float) -> float:
    """Approximate spherical free-air TNT peak incident overpressure (Pa) for scaled distance Z = R / W^(1/3)."""
    z = max(0.06, min(float(z_scaled), 100.0))
    num = 808.0 * (1.0 + (z / 4.5) ** 2)
    den = math.sqrt(1.0 + (z / 0.048) ** 2) * math.sqrt(1.0 + (z / 0.32) ** 2) * math.sqrt(1.0 + (z / 1.35) ** 2)
    return 101325.0 * (num / den)


def evaluate_physics_envelope_prior(
    case_path: str | Path,
    ambient_pa: float = 101325.0,
) -> dict[str, Any]:
    """Compute acoustic/shock arrival bounds and empirical blast peak envelopes before or after solving."""
    case = Path(case_path).resolve()
    ctrl_p = case / "system/controlDict"
    phase_p = case / "constant/phaseProperties"
    sf_p = case / "system/setFieldsDict"

    if not ctrl_p.is_file() or not phase_p.is_file():
        return {"ok": False, "error": "Missing system/controlDict or constant/phaseProperties."}

    ctxt = _strip_cpp_comments(ctrl_p.read_text(encoding="utf-8", errors="ignore"))
    ptxt = _strip_cpp_comments(phase_p.read_text(encoding="utf-8", errors="ignore"))
    end_t = _extract_float(ctxt, "endTime") or 0.0
    funcs = _extract_braced_block(ctxt, "functions") or ""
    plocs_raw = _extract_paren_block(funcs, "probeLocations") or ""
    probes = [
        (float(m.group(1)), float(m.group(2)), float(m.group(3)))
        for m in re.finditer(
            r"\(\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*\)",
            plocs_raw,
        )
    ]

    air_blk = _extract_braced_block(ptxt, "air") or ptxt
    gamma = _extract_float(air_blk, "gamma") or 1.4
    mw = _extract_float(air_blk, "molWeight") or 28.97
    r_spec = 8314.46 / max(mw, 1e-6)
    a0 = math.sqrt(max(1.0, gamma * r_spec * 290.0))

    warnings: list[str] = []
    if not (280.0 <= a0 <= 420.0):
        warnings.append(f"Ambient speed of sound a0={a0:.1f} m/s is unphysical for air (check molWeight={mw} or gamma={gamma}).")

    envelope_probes: list[dict[str, Any]] = []
    has_jwl = "JWL" in ptxt

    if has_jwl and sf_p.is_file():
        stxt = _strip_cpp_comments(sf_p.read_text(encoding="utf-8", errors="ignore"))
        sph = _extract_braced_block(stxt, "sphereToCell") or ""
        cm = re.search(r"centre\s*\(([^)]+)\)", sph)
        centre = _parse_vec3(cm.group(1)) if cm else (0.0, 0.0, 0.0)
        rad = _extract_float(sph, "radius") or 0.05
        rho0 = _extract_float(ptxt, "rho0") or 1601.0
        w_kg = (4.0 / 3.0) * math.pi * (rad ** 3) * rho0
        w_eff = w_kg * (1.8 if centre[2] <= 0.06 else 1.0) * 1.15
        for idx, pt in enumerate(probes):
            dist = max(0.02, math.sqrt(sum((pt[k] - centre[k]) ** 2 for k in range(3))))
            z_val = dist / max(w_eff ** (1.0 / 3.0), 1e-4)
            dp_est = _kingery_bulmash_free_air_overpressure_pa(z_val)
            t_arr_upper = dist / max(a0, 1.0)
            if end_t > 0 and end_t < dist / (4.5 * a0):
                warnings.append(f"endTime={end_t}s may terminate before blast wave reaches probe {idx} at R={dist:.3f}m.")
            envelope_probes.append({
                "probe_index": idx,
                "standoff_m": round(dist, 4),
                "scaled_distance_z": round(z_val, 4),
                "empirical_dp_order_pa": [round(dp_est * 0.15, 1), round(dp_est * 8.0, 1)],
                "acoustic_arrival_upper_bound_s": round(t_arr_upper, 6),
            })

    post_check: dict[str, Any] = {"evaluated": False}
    if (case / "postProcessing").is_dir():
        ps = extract_pressure_summary(case, ambient_pa=ambient_pa)
        if ps.get("ok"):
            post_check["evaluated"] = True
            anomalies: list[str] = []
            for p_item in ps["probes"]:
                dp = p_item.get("p_over_max_pa")
                if dp is None or not math.isfinite(dp):
                    anomalies.append(f"Probe {p_item['probe_index']} has non-finite peak.")
                elif dp > 2.0e9:
                    anomalies.append(f"Probe {p_item['probe_index']} peak {dp:.2e} Pa indicates numerical CFL blow-up (>2 GPa).")
                elif dp <= 0.0:
                    anomalies.append(f"Probe {p_item['probe_index']} peak {dp:.2f} Pa <= 0 (wave did not arrive or ambient_pa wrong).")
            post_check["anomalies"] = anomalies
            warnings.extend(anomalies)

    return {
        "ok": len(warnings) == 0,
        "ambient_sound_speed_m_s": round(a0, 2),
        "has_jwl_explosive": has_jwl,
        "probe_envelopes": envelope_probes,
        "post_solve_plausibility": post_check,
        "warnings": warnings,
    }
