"""Simulation command execution MCP."""
import asyncio, os, subprocess, time
from mcp.server.fastmcp import FastMCP
from principia_core.simulation_cli import SimulationCLI, DESCRIPTION, Problem, DEFAULT_TIMEOUT_SECONDS

mcp = FastMCP("simulation_cli", instructions=DESCRIPTION)
_ACTIVE_STATES = {"queued", "running", "submitted", "pending"}


def call(method, *args):
    try:
        return getattr(SimulationCLI(), method)(*args)
    except Problem as e:
        return e.data
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return dict(
            ok=False,
            category="environment_missing",
            reason=str(e),
            suggestion="Inspect runtime and task evidence; do not blindly resubmit.",
        )


def _auto_wait_seconds() -> float:
    try:
        return max(0.0, min(240.0, float(os.environ.get("SIMULATION_CLI_AUTO_WAIT_SECONDS", "0") or "0")))
    except ValueError:
        return 0.0


async def _wait_until_settled(res: dict, max_wait: float) -> dict:
    if max_wait <= 0.0 or not isinstance(res, dict) or not res.get("ok"):
        return res
    task_id = res.get("task_id")
    if not task_id or res.get("state") not in _ACTIVE_STATES:
        return res
    loc = ((res.get("plan") or {}).get("location") or (res.get("request") or {}).get("location") or "local")
    interval = 4.0 if loc == "hpc" else 0.4
    deadline = time.monotonic() + max_wait
    latest = res
    while time.monotonic() < deadline and latest.get("state") in _ACTIVE_STATES:
        await asyncio.sleep(min(interval, max(0.05, deadline - time.monotonic())))
        polled = await asyncio.to_thread(call, "status", task_id)
        if not isinstance(polled, dict) or not polled.get("ok"):
            break
        latest = polled
    return latest


@mcp.tool()
async def execute(
    command: str,
    args: list[str],
    case_path: str,
    resources: dict | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    location: str = "auto",
    dry_run: bool = False,
    request_id: str | None = None,
) -> dict:
    """Execute/submit simulation command; returns persistent task_id. No mandatory evaluation step.
    args are individual argv strings; case_path is below configured root. No physics/numerical dictionaries rewritten.
    resources: cpus, memory_mib, expected_seconds, short_test. Local ceilings: 4 CPUs, 4096 MiB, 180 seconds.
    Defaults are 2 CPUs, 2048 MiB and 60 seconds; request higher resources explicitly.
    Allrun requires reviewed_script_sha256.
    short_test explicitly permits bounded local solver tests; timeout terminates without editing endTime.
    status() lists actual software/commands/limits/script/MPI boundaries. request_id prevents repeat submissions.
    Local commands use snapshots: chain next command with returned result_path.
    HPC fields remain on cluster; remote existing-case continuation is not yet implemented."""
    res = await asyncio.to_thread(
        call, "execute", command, args, case_path, resources, timeout_seconds, location, dry_run, request_id
    )
    if not dry_run:
        res = await _wait_until_settled(res, _auto_wait_seconds())
    return res


@mcp.tool()
async def status(task_id: str | None = None) -> dict:
    """Query task state/exit/location/results after reconnect. Omit ID for capabilities and software versions."""
    res = await asyncio.to_thread(call, "status", task_id)
    if task_id:
        res = await _wait_until_settled(res, min(_auto_wait_seconds(), 180.0))
    return res


@mcp.tool()
async def logs(task_id: str, max_bytes: int = 16384) -> dict:
    """Read latest bounded output, 1..65536 bytes. HPC native fields remain on cluster."""
    return await asyncio.to_thread(call, "logs", task_id, max_bytes)


@mcp.tool()
async def cancel(task_id: str) -> dict:
    """Request cancellation of this recorded local task or owned scheduler job. Poll status for acknowledgement."""
    return await asyncio.to_thread(call, "cancel", task_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
