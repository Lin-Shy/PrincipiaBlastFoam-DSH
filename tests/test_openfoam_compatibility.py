"""Static checks only. No model, installed solver or live run required."""
import pytest

from principia_core.openfoam_compatibility import check_openfoam_compatibility as check


def put(root, name, content):
    folder = root / "constant"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text("FoamFile { version 2.0; object " + name + "; }\n" + content, encoding="utf-8")
    return path


def stock(root, momentum, version=10):
    if version == 10:
        put(root, "physicalProperties", "viscosityModel constant; nu 0.025;")
    else:
        put(root, "transportProperties", "transportModel Newtonian; nu [0 2 -1 0 0 0 0] 0.025;")
    put(root, "momentumTransport", momentum)


@pytest.mark.parametrize("model", ["Newtonian", "linearViscous"])
@pytest.mark.parametrize("version", [9, 10])
def test_invalid_cylinder_stress_model(tmp_path, version, model):
    stock(tmp_path, "simulationType laminar; laminar { model " + model + "; }", version)
    before = {p: p.read_bytes() for p in (tmp_path / "constant").iterdir()}
    report = check(tmp_path, "simpleFoam", version)
    assert report["status"] == "invalid" and len(report["errors"]) == 1
    assert model in report["errors"][0] and "Stokes" in report["errors"][0]
    assert {p: p.read_bytes() for p in (tmp_path / "constant").iterdir()} == before


@pytest.mark.parametrize("version", [9, 10])
@pytest.mark.parametrize("block", [
    "",
    "laminar { model Stokes; }",
    "laminar { laminarModel Stokes; }",
    "laminar { nested { model Newtonian; } model Stokes; }",
    "// laminar { model linearViscous; }\n /* #include $other */ laminar { model /* ... */ Stokes; }",
])
def test_stress_selection_is_scoped(tmp_path, block, version):
    stock(tmp_path, "simulationType laminar; " + block, version)
    assert check(tmp_path, "simpleFoam", str(version))["status"] == "ok"


@pytest.mark.parametrize("text", [
    "simulationType laminar; laminar { model $selector; }",
    'simulationType laminar; #include "stressModel"',
    "simulationType laminar; laminar { model Stokes; model Newtonian; }",
    "simulationType laminar; laminar { model Stokes;",
    "simulationType RAS; RAS { model kEpsilon; }",
    "simulationType laminar; laminar { model Maxwell; }",
])
def test_defer_unresolved_entries_to_native_solver(tmp_path, text):
    stock(tmp_path, text)
    report = check(tmp_path, "simpleFoam", 10)
    assert report["status"] == "unverified" and report["warnings"] and not report["errors"]


def test_present_laminar_subdictionary_must_name_a_model(tmp_path):
    stock(tmp_path, "simulationType laminar; laminar { nested { model Stokes; } }")
    assert check(tmp_path, "simpleFoam", 10)["status"] == "invalid"


@pytest.mark.parametrize("version,filename", [(9, "transportProperties"), (10, "physicalProperties")])
def test_ico_reads_nu_from_exact_file_without_selector(tmp_path, version, filename):
    put(tmp_path, filename, "nu [0 2 -1 0 0 0 0] 1e-05;")
    put(tmp_path, "momentumTransport", "simulationType laminar; laminar { model Newtonian; }")
    assert check(tmp_path, "icoFoam", version)["status"] == "ok"
    assert check(tmp_path, "icoFoam", 19 - version)["status"] == "invalid"


def test_v10_simple_preserves_legacy_fallback_but_prefers_physical(tmp_path):
    put(tmp_path, "transportProperties", "transportModel Newtonian; nu .05;")
    put(tmp_path, "turbulenceProperties", "simulationType laminar;")
    legacy = check(tmp_path, "simpleFoam", 10)
    assert legacy["status"] == "unverified" and not legacy["errors"]
    put(tmp_path, "physicalProperties", "viscosityModel constant; nu -5;")
    assert check(tmp_path, "simpleFoam", 10)["status"] == "invalid"
    put(tmp_path, "physicalProperties", "viscosityModel Newtonian; nu 1e-4;")
    put(tmp_path, "momentumTransport", "simulationType laminar;")
    assert check(tmp_path, "simpleFoam", 10)["status"] == "ok"


@pytest.mark.parametrize("text,expected", [
    ("constants { nu 1e-5; }", "invalid"),
    ("nu 0;", "invalid"),
    ("nu 1e999;", "invalid"),
    ("nu $external;", "unverified"),
    ("nu [0 1 -1 0 0 0 0] 1;", "unverified"),
    ("nu nu [0 2 -1 0 0 0 0] .3;", "ok"),
])
def test_literal_kinematic_viscosity(tmp_path, text, expected):
    put(tmp_path, "physicalProperties", text)
    assert check(tmp_path, "icoFoam", 10)["status"] == expected


def test_missing_required_selectors(tmp_path):
    put(tmp_path, "physicalProperties", "nu 1e-5;")
    put(tmp_path, "momentumTransport", "laminar { model Stokes; }")
    report = check(tmp_path, "simpleFoam", 10)
    assert report["status"] == "invalid"
    assert "viscosityModel" in report["errors"][0] and "simulationType" in report["errors"][1]


def test_unknown_distribution_and_solver_are_not_blocked(tmp_path):
    assert check(tmp_path, "simpleFoam", "v1912")["status"] == "unverified"
    assert check(tmp_path, "otherSolver", 10)["status"] == "not_applicable"


def test_symlink_is_not_followed(tmp_path):
    target = put(tmp_path, "external", "nu -5;")
    (tmp_path / "constant" / "physicalProperties").symlink_to(target)
    assert check(tmp_path, "icoFoam", 10)["status"] == "unverified"

