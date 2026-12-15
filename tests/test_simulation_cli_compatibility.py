"""Normal simulation_cli entry, using fake solver identities and no simulation calls."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import principia_core.simulation_cli as cli


BINDING = "SIMULATION_CLI_FOUNDATION_RUNTIME"


@pytest.fixture
def local(tmp_path, monkeypatch):
    appbin = tmp_path / "appbin"
    appbin.mkdir()
    userbin = tmp_path / "userbin"
    userbin.mkdir()
    for command in ("icoFoam", "simpleFoam", "checkMesh"):
        path = appbin / command
        path.write_text("#!/bin/sh\nexit 90\n")
        path.chmod(0o755)
    env = tmp_path / "env.sh"
    env.write_text(f"export WM_PROJECT_VERSION=10 FOAM_APPBIN={appbin} FOAM_USER_APPBIN={userbin}\n")
    monkeypatch.setenv("SIMULATION_CLI_OPENFOAM_ENV", str(env))
    monkeypatch.setenv("SIMULATION_CLI_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("PRINCIPIA_CASE_ROOT", str(tmp_path / "cases"))
    monkeypatch.delenv("SIMULATION_CLI_HPC_CONFIG", raising=False)
    hashes = {path.name: cli.digest(path) for path in appbin.iterdir()}
    monkeypatch.setenv(BINDING, json.dumps({"version": "10", "program_sha256": hashes}))
    case = tmp_path / "cases" / "sample"
    (case / "constant").mkdir(parents=True)
    (case / "system").mkdir()
    (case / "system/blockMeshDict").write_text("hex (0 1 2 3 4 5 6 7) (8 8 1) simpleGrading (1 1 1)")
    (case / "constant/physicalProperties").write_text("viscosityModel constant; nu 0.025;")
    (case / "constant/momentumTransport").write_text("simulationType laminar; laminar { model Newtonian; }")
    return cli.SimulationCLI(), case


def preview(local, command="simpleFoam", args=None, location="local"):
    service, case = local
    return service.execute(command, args or [], str(case), {"short_test": True, "cpus": 1, "memory_mib": 64},
                           10, location, dry_run=True)["plan"]


def test_invalid_local_auto_rejected_before_queue_or_hpc(local):
    service, case = local
    (case / "system/controlDict").write_text('functions { forces { libs ("libforces.so"); } }')
    before = cli.inventory(case)
    with pytest.raises(cli.Problem) as exc:
        preview(local, location="auto")
    assert exc.value.data["category"] == "unsupported"
    assert "laminar.model" in exc.value.data["reason"]
    assert before == cli.inventory(case)
    assert not list(service.root.glob("sim-*"))


def test_ico_checks_only_the_selected_release(local, monkeypatch):
    service, case = local
    assert preview(local, "icoFoam")["compatibility"]["status"] == "ok"
    service.openfoam_env.write_text(service.openfoam_env.read_text().replace("VERSION=10", "VERSION=9"))
    binding = json.loads(cli.os.environ[BINDING])
    binding["version"] = 9
    monkeypatch.setenv(BINDING, json.dumps(binding))
    with pytest.raises(cli.Problem, match="constant/transportProperties"):
        preview(local, "icoFoam")
    (case / "constant/transportProperties").write_text("nu 0.01;")
    assert preview(local, "icoFoam")["compatibility"]["status"] == "ok"


@pytest.mark.parametrize("args", [["-help"], ["-postProcess"], ["-region", "fluid"], ["-listSwitches"]])
def test_flagged_solver_bypasses_case_check(local, args):
    assert "compatibility" not in preview(local, args=args)


def test_no_check_for_other_tools_or_hpc(local):
    service, _ = local
    service.config = {"live_enabled": True, "available_commands": ["simpleFoam"],
                      "grant": {"enabled": True, "max_cpus": 4, "max_memory_mib": 4096, "max_seconds": 600}}
    assert "compatibility" not in preview(local, "checkMesh")
    assert "compatibility" not in preview(local, location="hpc")


@pytest.mark.parametrize("mode", ["unset", "bad_json", "wrong_version", "bad_hash", "user_override", "symlink"])
def test_unknown_or_overridden_runtime_is_not_blocked(local, tmp_path, monkeypatch, mode):
    exe = tmp_path / "appbin/simpleFoam"
    if mode == "unset":
        monkeypatch.delenv(BINDING)
    elif mode == "bad_json":
        monkeypatch.setenv(BINDING, "not-json")
    elif mode == "wrong_version":
        binding = json.loads(cli.os.environ[BINDING])
        binding["version"] = "9"
        monkeypatch.setenv(BINDING, json.dumps(binding))
    elif mode == "bad_hash":
        exe.write_text("#!/bin/sh\nexit 91\n")
    elif mode == "user_override":
        (tmp_path / "userbin/simpleFoam").symlink_to(exe)
    elif mode == "symlink":
        original = exe.rename(exe.with_suffix(".orig"))
        exe.symlink_to(original)
    report = preview(local)["compatibility"]
    assert report["status"] == "unverified" and report["runtime"] is None


@pytest.mark.parametrize("control", ['libs ("myExtension.so");', '#include "custom"', 'libs ($library);'])
def test_dynamic_libraries_are_not_assumed_stock(local, control):
    (local[1] / "system/controlDict").write_text(control)
    assert preview(local)["compatibility"]["status"] == "unverified"


def setup_worker(local, monkeypatch, *, legacy=False):
    service, _ = local
    plan = preview(local, "icoFoam")
    if legacy:
        plan.pop("compatibility")
    name = "sim-" + "0" * 24
    folder = service.root / name
    folder.mkdir()
    (folder / "go").touch()
    state = folder / "task.json"
    cli.write(state, {"task_id": name, "state": "queued", "plan": plan})
    spawn = Mock(side_effect=OSError("simulated spawn, solver not executed"))
    monkeypatch.setattr(cli.subprocess, "Popen", spawn)
    return state, spawn


def test_worker_catches_binary_replacement(local, tmp_path, monkeypatch):
    state, spawn = setup_worker(local, monkeypatch)
    (tmp_path / "appbin/icoFoam").write_text("#!/bin/sh\nexit 92\n")
    cli.worker(str(local[0].root), state.parent.name)
    result = cli.read(state)
    assert result["state"] == "failed"
    assert result["error"]["category"] == "environment_missing"
    assert "changed" in result["error"]["reason"]
    spawn.assert_not_called()


@pytest.mark.parametrize("legacy", [False, True])
def test_worker_only_checks_new_snapshots(local, monkeypatch, legacy):
    state, spawn = setup_worker(local, monkeypatch, legacy=legacy)
    probe = Mock(wraps=cli._local_compatibility)
    monkeypatch.setattr(cli, "_local_compatibility", probe)
    cli.worker(str(local[0].root), state.parent.name)
    assert spawn.call_count == 1
    if legacy:
        probe.assert_not_called()
    else:
        assert probe.call_args.args[0] == state.parent / "case"
        assert cli.read(state)["compatibility"]["status"] == "ok"
