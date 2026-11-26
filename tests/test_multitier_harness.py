from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

import sys
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "experiments/end2end") not in sys.path:
    sys.path.insert(0, str(ROOT / "experiments/end2end"))

import multitier_harness as mh


def _make_sample_public_zip(path: Path, leak: bool = False) -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("TASK.md", "# Sample Task\n")
        zf.writestr("conditions.json", json.dumps({"task_id": "C3B-TEST-01", "tier": "L1", "target_type": "end_to_end", "execution_route": "linux_local", "ambient_pa": 101325.0}))
        zf.writestr("runtime/RUNTIME.json", json.dumps({"schema": "c3-public-runtime-v2"}))
        zf.writestr("runtime/RUNTIME.md", "# Runtime\n")
        if leak:
            zf.writestr("grading/secret_reference.json", "{}")
    path.write_bytes(buf.getvalue())
    return path


def test_leakage_and_stop_guards_reject_invalid_inputs(tmp_path: Path) -> None:
    leaked_zip = _make_sample_public_zip(tmp_path / "leaked.zip", leak=True)
    batch_root = tmp_path / "batch"
    with pytest.raises(ValueError, match="Forbidden grading/reference path"):
        mh.prepare_task_pair(leaked_zip, batch_root, "C3B-TEST-01")

    clean_zip = _make_sample_public_zip(tmp_path / "clean.zip", leak=False)
    batch_root.mkdir(parents=True, exist_ok=True)
    (batch_root / "STOP").write_text("halt", encoding="utf-8")
    with pytest.raises(PermissionError, match="STOP guard active"):
        mh.prepare_task_pair(clean_zip, batch_root, "C3B-TEST-01")


def test_prepare_pair_separates_general_and_professional_arms(tmp_path: Path) -> None:
    clean_zip = _make_sample_public_zip(tmp_path / "clean.zip", leak=False)
    batch_root = tmp_path / "batch"
    manifest = mh.prepare_task_pair(clean_zip, batch_root, "C3B-TEST-01", model_requests_max=35, hpc_jobs_max=0)

    assert manifest["arms"]["general"]["domain_mcp_enabled"] is False
    assert manifest["arms"]["general"]["skills_enabled"] is False
    assert manifest["arms"]["general"]["hpc_enabled"] is False

    assert manifest["arms"]["professional"]["domain_mcp_enabled"] is True
    assert manifest["arms"]["professional"]["domain_workflow_mode"] == "target_state"
    assert manifest["arms"]["professional"]["skills_enabled"] is True
    assert manifest["arms"]["professional"]["spawn_subagents_enabled"] is False
    assert len(manifest["target_state_skills_sha256"]) == 3

    pair_dir = batch_root / "tasks/C3B-TEST-01"
    if (mh.WS / "bin/dsh-dev").is_file():
        prof_check = mh.verify_pair_profiles(pair_dir)
        assert prof_check["verified"] is True
        assert prof_check["arms"]["general"]["has_principia_domain"] is False
        assert prof_check["arms"]["professional"]["has_principia_domain"] is True


def test_seal_arm_delivery_emits_four_group_telemetry(tmp_path: Path) -> None:
    clean_zip = _make_sample_public_zip(tmp_path / "clean.zip", leak=False)
    batch_root = tmp_path / "batch"
    mh.prepare_task_pair(clean_zip, batch_root, "C3B-TEST-01")
    pair_dir = batch_root / "tasks/C3B-TEST-01"
    arm_dir = pair_dir / "professional"

    # Simulate model/ledger.json with 1 settled + 1 unknown request
    (arm_dir / "model").mkdir(parents=True, exist_ok=True)
    (arm_dir / "model/ledger.json").write_text(
        json.dumps({
            "closed": True,
            "events": [
                {"request": 1, "state": "settled", "usage": {"prompt_tokens": 500, "completion_tokens": 120, "prompt_cache_hit_tokens": 200, "total_tokens": 620}},
                {"request": 2, "state": "unknown", "usage": None},
            ],
        }),
        encoding="utf-8",
    )
    # Simulate 1 failed preflight trace + 1 passed preflight trace
    (arm_dir / "tool_traces/t1.json").write_text(json.dumps({"tool": "blast_preflight_check", "ok": False, "errors": ["bad wi"]}), encoding="utf-8")
    (arm_dir / "tool_traces/t2.json").write_text(json.dumps({"tool": "blast_preflight_check", "ok": True, "errors": []}), encoding="utf-8")

    # Simulate checkMesh + blastFoam tasks in simulation_cli_state
    sim1 = arm_dir / "simulation_cli_state/sim-001"
    (sim1 / "case/0").mkdir(parents=True)
    (sim1 / "case/0/p").write_text("uniform 101325;\n", encoding="utf-8")
    (sim1 / "task.json").write_text(
        json.dumps({"task_id": "sim-001", "created_unix": 10.0, "started_unix": 10.0, "finished_unix": 11.5, "state": "completed", "exit_code": 0, "mesh_ok": True, "plan": {"command": "checkMesh", "location": "local", "resources": {"cpus": 2}}}),
        encoding="utf-8",
    )
    sim2 = arm_dir / "simulation_cli_state/sim-002"
    (sim2 / "case/constant").mkdir(parents=True)
    (sim2 / "case/system").mkdir(parents=True)
    (sim2 / "case/postProcessing/probes/0").mkdir(parents=True)
    (sim2 / "case/constant/phaseProperties").write_text("type basic;\n", encoding="utf-8")
    (sim2 / "case/system/controlDict").write_text("application blastFoam;\n", encoding="utf-8")
    (sim2 / "case/postProcessing/probes/0/p").write_text("# Probe 0 (0 0 0)\n0.0 101325\n0.001 150000\n", encoding="utf-8")
    (sim2 / "execution.log").write_text("Time = 0.001\nEnd\n", encoding="utf-8")
    (sim2 / "task.json").write_text(
        json.dumps({"task_id": "sim-002", "created_unix": 12.0, "started_unix": 12.0, "finished_unix": 16.0, "state": "completed", "exit_code": 0, "plan": {"command": "blastFoam", "location": "local", "resources": {"cpus": 2}}}),
        encoding="utf-8",
    )
    (arm_dir / "workspace/delivery/README.md").write_text("# Test delivery readme with sufficient length for check.\n", encoding="utf-8")

    sealed = mh.seal_arm_delivery(pair_dir, "professional", tmp_path / "sealed")
    rec = json.loads(Path(sealed["operator_receipt"]).read_text(encoding="utf-8"))
    assert rec["schema"] == "c3-operator-receipt-v2"
    assert rec["interaction_metrics"]["model_request_rounds"] == 2
    assert rec["interaction_metrics"]["settled_requests"] == 1
    assert rec["interaction_metrics"]["unknown_usage_requests"] == 1
    assert rec["interaction_metrics"]["tokens"]["prompt_tokens"] == 500
    assert rec["interaction_metrics"]["tokens"]["cache_hit_tokens"] == 200
    assert rec["interaction_metrics"]["tokens"]["known_total_tokens"] == 620
    assert rec["interaction_metrics"]["self_correction_loops"]["preflight_or_diagnostic_loops"] == 1
    assert rec["compute_metrics"]["local_wall_time_s"] == 5.5
    assert rec["compute_metrics"]["local_cpu_core_seconds"] == 11.0
    assert "0/p" in rec["solver_task"]["input_snapshot_text_sha256"]
