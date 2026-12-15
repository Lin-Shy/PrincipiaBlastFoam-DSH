"""Static compatibility checks for stock Foundation 9/10 incompressible cases.

The caller supplies the operator's selected Foundation major version, never the
FoamFile format version. Only simple literal entries are interpreted. No case
code, includes, environment expansion or solver is executed by this module.

Evidence in the Foundation source trees: icoFoam/createFields.H directly opens
one dictionary. simpleFoam uses singlePhaseTransportModel in v9 and in v10 uses
physicalProperties::findModelDict and viscosityModel::New. Both releases use
momentumTransportModel::readModelDict and laminarModel::New. Loading extra
runtime libraries or using region-specific dictionaries is outside this check.
"""
from __future__ import annotations

import math
from pathlib import Path
import re

# Incompressible registrations in libincompressibleMomentumTransportModels (9),
# also listed by the stock simpleFoam 10-c4cf895ad8fa runtime selection table.
_LAMINAR = {"Stokes", "Giesekus", "Maxwell", "PTT", "generalisedNewtonian", "lambdaThixotropic"}
_TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|[{};]|[^\s{};"/]+|.', re.S)
_VISCOSITY = re.compile(
    r"(?:nu\s+)?(?:\[\s*0\s+2\s+-1\s+0\s+0(?:\s+0\s+0)?\s*\]\s*)?"
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)"
)


def _parse(text: str) -> dict:
    """Preserve dictionary scopes. Defer ambiguous syntax to the native reader."""
    entries = {}
    stack = [entries]
    words = []
    for match in _TOKEN.finditer(text):
        part = match.group()
        if part.isspace() or part.startswith(("//", "/*")):
            continue
        if part in ('/', '"') or '#' in part or '$' in part:
            raise ValueError("directives, substitutions or unsupported syntax")
        if part == "}":
            if words or len(stack) == 1:
                raise ValueError("unexpected dictionary terminator")
            stack.pop()
        elif part in (";", "{"):
            if not words and part == ";":
                continue
            if not words or (part == "{" and len(words) != 1):
                raise ValueError("ambiguous dictionary key")
            key = words[0]
            if not re.fullmatch(r"[A-Za-z_]\w*", key) or key in stack[-1]:
                raise ValueError("nonliteral or duplicate dictionary key")
            if part == "{":
                child = {}
                stack[-1][key] = child
                stack.append(child)
            else:
                stack[-1][key] = " ".join(words[1:])
            words.clear()
        else:
            words.append(part)
    if len(stack) != 1 or words:
        raise ValueError("unterminated entry")
    return entries


def _read(root: Path, names: tuple[str, ...], errors: list, warnings: list):
    for name in names:
        path = root / name
        label = "constant/" + name
        try:
            if path.is_symlink() or root.is_symlink():
                raise ValueError("symbolic link")
            if not path.exists():
                if (root / (name + ".gz")).exists():
                    raise ValueError("compressed dictionary")
                continue
            if not path.is_file() or path.stat().st_size > 262144:
                raise ValueError("not a small regular dictionary")
            data = _parse(path.read_text(encoding="utf-8-sig"))
            if name != names[0]:
                warnings.append(f"{label}: legacy fallback, confirm the selected file in the solver.")
            return label, data
        except (OSError, ValueError) as exc:
            warnings.append(f"{label}: cannot verify statically ({exc}).")
            return label, None
    errors.append(f"Missing constant/{names[0]}. Check the solver and Foundation release.")
    return "constant/" + names[0], None


def _check_viscosity(label, data, solver, version, errors, warnings):
    # icoFoam reads nu directly, independent of the runtime viscosity selector.
    if solver == "simpleFoam":
        key = "transportModel" if version == "9" else "viscosityModel"
        model = data.get(key, data.get("transportModel"))
        if model is None:
            expected = "Newtonian" if version == "9" else "constant"
            errors.append(f"{label}: missing {key}. For constant viscosity specify {key} {expected}.")
        elif model != "Newtonian" and not (version == "10" and model == "constant"):
            warnings.append(f"{label}: viscosity selector outside the verified constant-viscosity subset.")
            return
    if "nu" not in data:
        errors.append(f"{label}: missing top-level kinematic viscosity nu.")
        return
    match = _VISCOSITY.fullmatch(str(data["nu"]))
    if not match:
        warnings.append(f"{label}: check nu using kinematic dimensions [0 2 -1 0 0 0 0].")
    elif not math.isfinite(float(match[1])) or float(match[1]) <= 0:
        errors.append(f"{label}: the viscous flow case requires positive finite nu.")


def _check_momentum(label, data, errors, warnings):
    if "simulationType" not in data:
        errors.append(f"{label}: missing top-level simulationType.")
        return
    if data["simulationType"] != "laminar":
        warnings.append(f"{label}: only the laminar stress selector was audited.")
        return
    # The native constructor defaults to Stokes only when this block is absent.
    if "laminar" not in data:
        return
    block = data["laminar"]
    if not isinstance(block, dict):
        errors.append(f"{label}: laminar must be a subdictionary.")
        return
    model = block.get("model", block.get("laminarModel"))
    if model is None:
        errors.append(f"{label}: laminar subdictionary lacks model or laminarModel.")
    elif not re.fullmatch(r"\w+", str(model)):
        warnings.append(f"{label}: cannot verify nonliteral laminar model.")
    elif model not in _LAMINAR:
        errors.append(
            f"{label}: laminar.model '{model}' is not a stock Foundation laminar stress model. "
            "For a constant-viscosity Newtonian fluid, use simulationType laminar with no "
            "laminar subdictionary (default Stokes), or select Stokes inside laminar. "
            "The viscosity law belongs in the viscosity dictionary."
        )
    elif model != "Stokes":
        warnings.append(f"{label}: '{model}' is registered but its coefficients were not verified.")


def check_openfoam_compatibility(case_dir: str | Path, solver: str, version: str | int) -> dict:
    """Check staged, single-region input. Only 'invalid' is a proven conflict."""
    version = str(version)
    errors: list[str] = []
    warnings: list[str] = []
    result = {"solver": solver, "version": version, "errors": errors, "warnings": warnings}
    if solver not in ("icoFoam", "simpleFoam"):
        return {**result, "status": "not_applicable"}
    if version not in ("9", "10"):
        warnings.append("Only stock Foundation 9 and 10 are covered. Verify the selected runtime.")
        return {**result, "status": "unverified"}
    root = Path(case_dir) / "constant"
    names = ("transportProperties",) if version == "9" else ("physicalProperties",)
    if solver == "simpleFoam" and version == "10":
        names += ("thermophysicalProperties", "transportProperties")
    label, props = _read(root, names, errors, warnings)
    if props is not None:
        _check_viscosity(label, props, solver, version, errors, warnings)
    if solver == "simpleFoam":
        label, momentum = _read(root, ("momentumTransport", "turbulenceProperties"), errors, warnings)
        if momentum is not None:
            _check_momentum(label, momentum, errors, warnings)
    result["status"] = "invalid" if errors else "unverified" if warnings else "ok"
    return result

