"""Comprehensive offline unit & mock end-to-end verification for Chapter 3 v2 upgrade.

Executes with ZERO paid model API calls and ZERO supercomputer job submissions.
Verifies:
  1. `MultiHarnessGate` OpenAI + Anthropic `/v1/messages` translation, thinking mode,
     multi-turn `reasoning_content` preservation, and fail-closed quota lock.
  2. `ControlledHPCBridge` & `check_login_node_command_safety` blocking login-node solvers
     while permitting heredoc batch script generation.
  3. `LocalProcessTreeAuditor` `/proc` tracking of real local `blockMesh` + `setFields` + `blastFoam`.
  4. `synthesize_coupled_case`, `diagnose_case_faults`, `run_micro_smoke_probe`,
     `evaluate_physics_envelope_prior`, `stage_clean_delivery`, and `verify_delivery_clean_room`.
  5. `query_public_blastfoam_kg` Source-Aware KG public snapshot retrieval.
  6. Real `claude --bare -p`, real `opencode run --pure --auto`, and real `dsh` config dump
     against a local mock `MultiHarnessGate` (0 external network calls).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

import pytest

APP = Path(__file__).resolve().parents[1]
WS = APP.parents[1]
END2END = APP / "experiments/end2end"
for p in (APP / "src", APP, END2END):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from multi_harness_gateway import MultiHarnessGate, serve_multi_harness_gate  # noqa: E402
from multi_harness_runner_v2 import VARIANT_SPECS, build_dsh_patch_v2  # noqa: E402
from principia_core.ch2_public_kg import query_public_blastfoam_kg  # noqa: E402
from principia_core.coupled_synthesis import diagnose_case_faults, synthesize_coupled_case  # noqa: E402
from principia_core.fsm_controller import make_fsm_gateway_hook, stage_clean_delivery, verify_delivery_clean_room  # noqa: E402
from principia_core.smoke_and_prior import evaluate_physics_envelope_prior, run_micro_smoke_probe  # noqa: E402
from transparent_exec_auditor import ControlledHPCBridge, LocalProcessTreeAuditor, check_login_node_command_safety  # noqa: E402


def _mock_sse_reply(content: str = "Task complete.", reasoning: str = "Step-by-step physics check.", tool_calls: list | None = None) -> bytes:
    delta: dict = {}
    if reasoning:
        delta["reasoning_content"] = reasoning
    if content:
        delta["content"] = content
    if tool_calls:
        delta["tool_calls"] = tool_calls
    c1 = {
        "id": "chatcmpl-mock1",
        "model": "deepseek-v4.1-flash",
        "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if tool_calls else "stop"}],
    }
    c2 = {
        "id": "chatcmpl-mock1",
        "model": "deepseek-v4.1-flash",
        "choices": [],
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "completion_tokens_details": {"reasoning_tokens": 20},
            "prompt_tokens_details": {"cached_tokens": 64},
            "total_tokens": 165,
        },
    }
    return f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n".encode("utf-8")


def test_multi_harness_gateway_openai_and_anthropic_thinking(tmp_path: Path) -> None:
    seen_bodies: list[dict] = []

    def fake_forward(body: dict) -> bytes:
        seen_bodies.append(body)
        return _mock_sse_reply("Final answer OK", "Checked CFL and JWL.")

    gate = MultiHarnessGate(
        root=tmp_path / "ledger",
        model="deepseek-v4.1-flash",
        max_requests=2,
        max_output_tokens=16384,
        forward=fake_forward,
        thinking_enabled=True,
    )
    srv = serve_multi_harness_gate(gate)
    port = srv.server_port
    try:
        # 1. Free count_tokens call (must NOT consume request quota!)
        req_ct = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/messages/count_tokens",
            data=json.dumps({"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "hello"}]}).encode(),
            headers={"x-api-key": gate.token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req_ct, timeout=10) as r:
            assert json.loads(r.read())["input_tokens"] >= 1
        assert len(gate.events) == 0

        # 2. Anthropic /v1/messages streaming call with assistant tool_use history missing thinking
        anth_payload = {
            "model": "deepseek-v4.1-flash",
            "max_tokens": 4096,
            "stream": True,
            "system": "You are an engineer.",
            "messages": [
                {"role": "user", "content": "Run check"},
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "toolu_01", "name": "Bash", "input": {"command": "ls"}}],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_01", "content": "TASK.md"}],
                },
            ],
        }
        req_anth = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/messages",
            data=json.dumps(anth_payload).encode(),
            headers={"x-api-key": gate.token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req_anth, timeout=10) as r:
            sse_txt = r.read().decode("utf-8")
            assert "event: message_start" in sse_txt
            assert "thinking_delta" in sse_txt
            assert "Final answer OK" in sse_txt

        assert seen_bodies[0]["thinking"] == {"type": "enabled"}
        # Assistant message with tool_calls must automatically carry reasoning_content string!
        asst_msgs = [m for m in seen_bodies[0]["messages"] if m["role"] == "assistant"]
        assert "reasoning_content" in asst_msgs[0]

        # 3. Non-streaming OpenAI /v1/chat/completions call (as used by OpenCode non-stream fallback)
        oai_payload = {
            "model": "deepseek-v4.1-flash",
            "stream": False,
            "messages": [{"role": "user", "content": "Summarize"}],
        }
        req_oai = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=json.dumps(oai_payload).encode(),
            headers={"Authorization": f"Bearer {gate.token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req_oai, timeout=10) as r:
            j = json.loads(r.read())
            assert j["choices"][0]["message"]["content"] == "Final answer OK"
            assert j["usage"]["reasoning_tokens"] == 20

        # 4. 3rd request must fail closed (non-retryable 400 budget exhausted)
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_oai, timeout=10)
        assert exc_info.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_login_node_safety_and_hpc_bridge(tmp_path: Path) -> None:
    run_dir = "/XYFS02/HDD_POOL/sysu_pww/sysu_pww_2/dsh-simulation/runs/c3v2-test-01"
    # Direct solver on login node -> blocked
    err1 = check_login_node_command_safety(f"cd {run_dir}/case && blastFoam", run_dir)
    assert err1 is not None and "Login-Node Policy Error" in err1

    # Heredoc writing job.sh containing blastFoam + yhbatch -> allowed!
    heredoc_cmd = f"""mkdir -p {run_dir}/logs && cat <<'EOF' > {run_dir}/job.sh
#!/bin/bash
blockMesh
srun --mpi=pmix blastFoam -parallel
EOF
cd {run_dir} && yhbatch job.sh"""
    assert check_login_node_command_safety(heredoc_cmd, run_dir) is None

    # Destructive rm outside run_dir -> blocked!
    err2 = check_login_node_command_safety("rm -rf /XYFS02/HDD_POOL/sysu_pww/sysu_pww_2/dsh-simulation/runs/other", run_dir)
    assert err2 is not None and "Scope Error" in err2

    # Quota 0 blocks yhbatch via real shim
    arm_dir = tmp_path / "arm"
    (arm_dir / "workspace").mkdir(parents=True)
    bridge = ControlledHPCBridge(arm_dir, "C3B-L1-E01", "claude_code", hpc_jobs_max=0)
    bridge.start()
    try:
        proc = subprocess.run(
            [str(bridge.audit_bin / "ssh"), "starlight-c", f"cd {bridge.remote_run_dir} && yhbatch job.sh"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 126
        assert "hpc_jobs_max=0" in proc.stderr
    finally:
        bridge.stop()


def test_coupled_synthesis_smoke_probe_auditor_and_fsm(tmp_path: Path) -> None:
    arm_dir = tmp_path / "arm"
    ws = arm_dir / "workspace"
    (ws / "case").mkdir(parents=True)
    (ws / "delivery").mkdir(parents=True)

    cond = {
        "task_id": "C3B-L1-E01",
        "tier": "L1",
        "target_type": "end_to_end",
        "execution_route": "linux_local",
        "solver": "blastFoam",
        "ambient_pa": 100000.0,
        "end_time_s": 0.0001,
        "probe_coordinates_m": [[0.6, 0.0, 0.0], [0.7, 0.0, 0.0], [0.8, 0.0, 0.0]],
        "impulse_integration_mode": "first_zero_crossing",
        "must_preserve_public_files": [],
        "reference_case_hints": {
            "num_probes": 3,
            "requires_solver_execution": True,
            "expected_case_files": [
                "0/T", "0/U", "0/p", "0/rho",
                "constant/phaseProperties",
                "system/blockMeshDict", "system/controlDict",
                "system/fvSchemes", "system/fvSolution", "system/setFieldsDict",
            ],
        },
        "physical_specification_summary": {
            "geometry_type": "1d_shock_tube",
            "tube_length_m": 1.0,
            "mesh_block_divisions": ["80 1 1"],
            "has_jwl_explosive": False,
            "gamma": "1.4",
            "molWeight": "28.97",
            "setFields_box": "(-0.01 -0.02 -0.02) (0.5 0.02 0.02)",
            "setFields_values": [
                {"field": "p", "value": "100000.0"},
                {"field": "rho", "value": "0.125"},
                {"field": "T", "value": "278.7"},
                {"field": "p", "value": "1000000.0"},
                {"field": "rho", "value": "1.0"},
                {"field": "T", "value": "348.4"},
            ],
        },
    }
    (ws / "conditions.json").write_text(json.dumps(cond, indent=2), encoding="utf-8")
    (ws / "DELIVERY_SCHEMA.json").write_text(json.dumps({"standard_fault_categories": []}), encoding="utf-8")

    # 1. Coupled dictionary synthesis
    syn = synthesize_coupled_case(ws / "case", conditions_path=ws / "conditions.json")
    assert syn["ok"] is True
    assert len(syn["files_synthesized"]) == 10

    # 2. Physics prior & 2-step micro-smoke probe
    prior = evaluate_physics_envelope_prior(ws / "case", ambient_pa=100000.0)
    assert prior["ok"] is True
    if Path("/opt/OpenFOAM/env.sh").is_file():
        smoke = run_micro_smoke_probe(ws / "case", steps=2, timeout_seconds=30)
        assert smoke["ok"] is True
        assert smoke["mesh_ok"] is True

        # 3. Real local execution audited by LocalProcessTreeAuditor
        auditor = LocalProcessTreeAuditor(ws, end_time_s=0.0001)
        auditor.start()
        try:
            subprocess.run(
                [
                    "bash", "--noprofile", "--norc", "-c",
                    f"source /opt/OpenFOAM/env.sh >/dev/null 2>&1 && cd {ws / 'case'} && "
                    "blockMesh > blockMesh.log 2>&1 && setFields > setFields.log 2>&1 && blastFoam > blastFoam.log 2>&1",
                ],
                check=True,
                timeout=45,
            )
        finally:
            auditor.stop()

        cmds_seen = [e["command"] for e in auditor.completed_events]
        assert "blastFoam" in cmds_seen
        solver_ev = [e for e in auditor.completed_events if e["command"] == "blastFoam"][-1]
        assert solver_ev["status"] == "completed"
        assert solver_ev["has_end_marker"] is True

        # 4. Stage clean delivery & verify clean-room replay + FSM S6 tool masking
        staged = stage_clean_delivery(ws, case_source_path=ws / "case")
        assert staged["verification"]["ok"] is True
        hook = make_fsm_gateway_hook(arm_dir, reserve_turns=8, enabled=True)
        masked_body = hook(
            {"messages": [{"role": "user", "content": "check"}], "tools": [{"type": "function", "function": {"name": "mcp__simulation_cli__execute"}}]},
            req_idx=10,
            max_requests=50,
        )
        assert "tools" not in masked_body
        assert "S6_SEALED_READY" in masked_body["messages"][0]["content"]


def test_diagnose_case_faults_and_ch2_kg(tmp_path: Path) -> None:
    # Build a JWL wedge case and inject composite faults
    cdir = tmp_path / "faulty_case"
    cond_p = tmp_path / "conditions.json"
    cond_p.write_text(
        json.dumps({
            "ambient_pa": 101325.0,
            "end_time_s": 0.00035,
            "probe_coordinates_m": [[0.25, 0.0, 0.3], [0.5, 0.0, 0.3]],
            "reference_case_hints": {"expected_case_files": ["0/alpha.c4", "0/p", "0/U", "0/T", "0/rho.air", "0/rho.c4"]},
            "physical_specification_summary": {
                "geometry_type": "axisymmetric_wedge_5deg",
                "wedge_radius_m": 1.1,
                "wedge_height_z_m": 1.1,
                "mesh_block_divisions": ["55 1 55"],
                "has_jwl_explosive": True,
                "A": "609770000.0",  # 1000x too small -> jwl_unit_scale_error
                "B": "12950000.0",
                "setFields_centre": "(0.0 0.0 0.3)",
                "setFields_radius": "0.05",
                "detonation_points_m": [[3.5, 0.0, 3.5]],  # outside charge -> detonation_point_outside_charge
            },
        }),
        encoding="utf-8",
    )
    synthesize_coupled_case(cdir, conditions_path=cond_p)
    # Also inject float writeInterval on timeStep
    ctrl = (cdir / "system/controlDict").read_text(encoding="utf-8").replace("writeInterval   1;", "writeInterval   0.002;")
    (cdir / "system/controlDict").write_text(ctrl, encoding="utf-8")

    diag = diagnose_case_faults(cdir, conditions_path=cond_p)
    assert "write_interval_type_conflict" in diag["fault_categories"]
    assert "detonation_point_outside_charge" in diag["fault_categories"]
    assert "jwl_unit_scale_error" in diag["fault_categories"]
    assert "system/controlDict:functions.probes.writeInterval" in diag["fault_keys"]

    # Test Chapter 2 Source-Aware KG public snapshot retrieval
    kg_res = query_public_blastfoam_kg("JWL equationOfState detonation initiation points", solver_filter="blastFoam")
    assert kg_res["ok"] is True
    assert len(kg_res["manual_evidence"]) >= 1


def test_real_claude_opencode_and_dsh_clis_against_mock_gateway(tmp_path: Path) -> None:
    rt_bin = WS / "runtime/bin"
    claude_bin = rt_bin / "claude"
    opencode_bin = rt_bin / "opencode"
    dsh_bin = WS / "bin/dsh-dev"

    gate = MultiHarnessGate(
        root=tmp_path / "cli_ledger",
        model="deepseek-v4.1-flash",
        max_requests=10,
        max_output_tokens=4096,
        forward=lambda body: _mock_sse_reply("Mock CLI verification succeeded.", "Verified prompt."),
        thinking_enabled=True,
    )
    srv = serve_multi_harness_gate(gate)
    port = srv.server_port
    try:
        # 1. Real Claude Code CLI (`--bare -p`)
        if claude_bin.is_file():
            c_env = {
                "PATH": f"{rt_bin}:/usr/bin:/bin",
                "HOME": str(tmp_path / "chome"),
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                "ANTHROPIC_API_KEY": gate.token,
                "ANTHROPIC_MODEL": "deepseek-v4.1-flash",
                "ANTHROPIC_SMALL_FAST_MODEL": "deepseek-v4.1-flash",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "DISABLE_TELEMETRY": "1",
            }
            (tmp_path / "chome").mkdir()
            cp = subprocess.run(
                [str(claude_bin), "--bare", "-p", "--dangerously-skip-permissions", "--model", "deepseek-v4.1-flash", "Say OK"],
                cwd=tmp_path,
                env=c_env,
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            assert cp.returncode == 0, f"Claude Code failed: {cp.stderr}\n{cp.stdout}"
            assert "Mock CLI verification succeeded" in cp.stdout

        # 2. Real OpenCode CLI (`opencode run --pure --auto`)
        if opencode_bin.is_file():
            oc_home = tmp_path / "ochome"
            oc_home.mkdir()
            oc_cfg = {
                "$schema": "https://opencode.ai/config.json",
                "model": "chapter3_gate/deepseek-v4.1-flash",
                "small_model": "chapter3_gate/deepseek-v4.1-flash",
                "provider": {
                    "chapter3_gate": {
                        "npm": "@ai-sdk/openai-compatible",
                        "name": "Chapter3Gate",
                        "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": gate.token},
                        "models": {
                            "deepseek-v4.1-flash": {
                                "name": "deepseek-v4.1-flash",
                                "tool_call": True,
                                "reasoning": True,
                                "limit": {"context": 131072, "output": 4096},
                            }
                        },
                    }
                },
                "permission": {"*": "allow"},
            }
            cfg_p = tmp_path / "opencode.json"
            cfg_p.write_text(json.dumps(oc_cfg), encoding="utf-8")
            oc_env = {
                "PATH": f"{rt_bin}:/usr/bin:/bin",
                "HOME": str(oc_home),
                "OPENCODE_CONFIG": str(cfg_p),
            }
            op = subprocess.run(
                [str(opencode_bin), "run", "--pure", "--auto", "--format", "json", "-m", "chapter3_gate/deepseek-v4.1-flash", "Say OK"],
                cwd=tmp_path,
                env=oc_env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            assert op.returncode == 0, f"OpenCode failed: {op.stderr}\n{op.stdout}"
            assert "Mock CLI verification succeeded" in op.stdout

        # 3. Verify DSH config dumps for both `raw_dsh` (no simulation_cli) and `principia_v2`
        if dsh_bin.is_file():
            for vname in ("raw_dsh", "principia_v2", "with_ch2_kg"):
                adir = tmp_path / vname
                (adir / "workspace").mkdir(parents=True)
                (adir / "dsh_home").mkdir()
                (adir / "agents_home").mkdir()
                patch = build_dsh_patch_v2(
                    VARIANT_SPECS[vname],
                    adir,
                    APP,
                    str(WS / ".venv/bin/python"),
                    "deepseek-v4.1-flash",
                    16384,
                    f"http://127.0.0.1:{port}/v1",
                    "",
                )
                pf = adir / "patch.yml"
                pf.write_text(json.dumps(patch), encoding="utf-8")
                dp = subprocess.run(
                    [str(dsh_bin), "--profile", "headless", "--patch", str(pf), "--dump-config"],
                    cwd=adir / "workspace",
                    env={
                        "PATH": f"{WS / 'bin'}:{WS / '.venv/bin'}:{rt_bin}:/usr/bin:/bin",
                        "DSH_HOME": str(adir / "dsh_home"),
                        "DSH_AGENTS_HOME": str(adir / "agents_home"),
                        "DSH_TELEMETRY_MODE": "DISABLED",
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=True,
                )
                if vname == "raw_dsh":
                    assert "simulation-cli-mcp" not in dp.stdout
                    assert "principia-domain-mcp" not in dp.stdout
                else:
                    assert "simulation-cli-mcp" in dp.stdout
                    assert "principia-domain-mcp" in dp.stdout

        assert len(gate.events) >= 2
        assert all(ev["state"] == "settled" for ev in gate.events)
    finally:
        srv.shutdown()
        srv.server_close()
