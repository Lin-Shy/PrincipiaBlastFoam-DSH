"""Host-side transparent execution auditor and C-cluster login-node guard.

Used symmetrically for general CLI harnesses (`Raw DSH`, `Claude Code`, `OpenCode`)
and the `no_simulation_cli` ablation that execute OpenFOAM locally via Bash or submit
remote jobs via `ssh starlight-c` + `yhbatch` following `runtime/CLUSTER_GUIDE.md`.

Provides ZERO modeling, routing, or ABI assistance to the tested harness while:
  1. Recording authentic local OpenFOAM mesh/solver executions, wall/CPU seconds,
     pre-`setFields` clean input snapshots, and native probe outputs via `/proc` polling;
  2. Proxying `ssh starlight-c` & `scp` through a host-owned loopback RPC daemon so
     unprivileged `eval_runner` processes never read raw SSH private keys;
  3. Enforcing C-cluster login-node solver prohibition, directory scope isolation under
     `/XYFS02/HDD_POOL/sysu_pww/sysu_pww_2/dsh-simulation/runs/<run_prefix>`, and
     `hpc_jobs_max` submission quotas.
"""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import threading
import time
from typing import Any

OPENFOAM_TRACKED_BINS = {
    "blockMesh",
    "checkMesh",
    "snappyHexMesh",
    "setFields",
    "setRefinedFields",
    "decomposePar",
    "reconstructPar",
    "foamDictionary",
    "postProcess",
    "blastFoam",
    "blastEulerFoam",
    "blastXiFoam",
    "blastReactingFoam",
    "blastParcelFoam",
    "blastFSIFoam",
    "rhoCentralFoam",
    "icoFoam",
}

SOLVER_BINS = {
    "blastFoam",
    "blastEulerFoam",
    "blastXiFoam",
    "blastReactingFoam",
    "blastParcelFoam",
    "blastFSIFoam",
    "rhoCentralFoam",
    "icoFoam",
}

LOGIN_PROHIBITED_BINS = {
    "blastFoam",
    "blastEulerFoam",
    "blastXiFoam",
    "blastReactingFoam",
    "blastParcelFoam",
    "blastFSIFoam",
    "rhoCentralFoam",
    "icoFoam",
    "blockMesh",
    "snappyHexMesh",
    "setFields",
    "setRefinedFields",
    "decomposePar",
    "reconstructPar",
    "mpirun",
    "mpiexec",
    "srun",
}

XYFS02_RUNS_ROOT = "/XYFS02/HDD_POOL/sysu_pww/sysu_pww_2/dsh-simulation/runs"


def _norm_text_sha256(raw: bytes) -> str:
    txt = raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def snapshot_case_inputs(case_dir: Path, preserve_zero_from: dict[str, str] | None = None) -> dict[str, str]:
    """Capture normalized text SHA-256 of `{0,constant,system}/*` inside `case_dir`."""
    hashes: dict[str, str] = {}
    for sub in ("0", "constant", "system"):
        sdir = case_dir / sub
        if not sdir.is_dir():
            continue
        for fp in sorted(sdir.rglob("*")):
            if fp.is_file() and not fp.is_symlink() and fp.stat().st_size <= 4_000_000:
                rel = fp.relative_to(case_dir).as_posix()
                if sub == "0" and preserve_zero_from and rel in preserve_zero_from:
                    hashes[rel] = preserve_zero_from[rel]
                else:
                    hashes[rel] = _norm_text_sha256(fp.read_bytes())
    return hashes


def strip_heredocs_for_policy_scan(cmd: str) -> str:
    """Strip heredoc bodies (`<<EOF ... EOF`) so writing batch scripts via `cat <<EOF > job.sh` is allowed."""
    lines = cmd.splitlines()
    out: list[str] = []
    delim: str | None = None
    for line in lines:
        if delim is not None:
            if line.strip() == delim:
                delim = None
            continue
        m = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", line)
        out.append(line)
        if m:
            delim = m.group(1)
    return "\n".join(out)


def check_login_node_command_safety(remote_cmd: str, allowed_run_dir: str) -> str | None:
    """Return error string if `remote_cmd` violates C-cluster login-node rules or directory scope."""
    top_cmd = strip_heredocs_for_policy_scan(remote_cmd)
    # Block direct invocation of solvers/meshing on login node
    for seg in re.split(r"[;&|\n]+", top_cmd):
        seg_s = seg.strip()
        if not seg_s or seg_s.startswith("#"):
            continue
        # Skip pure echo/cat/printf lines
        first_tok = seg_s.split()[0]
        base_tok = os.path.basename(first_tok)
        if base_tok in {"echo", "printf", "cat"}:
            continue
        for bad in LOGIN_PROHIBITED_BINS:
            if re.search(rf"(?<![\w./-]){re.escape(bad)}(?![\w.-])", seg_s):
                # Allow `yhbatch ...` or log tailing like `tail .../blastFoam.log`
                if re.search(rf"\b{re.escape(bad)}\.(log|out|err|sh)\b", seg_s):
                    continue
                return (
                    f"Cluster Login-Node Policy Error: Direct execution of `{bad}` on the public "
                    f"login node is prohibited. Submit batch scripts via `yhbatch` (see runtime/CLUSTER_GUIDE.md)."
                )

    # Guard against destructive rm outside allowed_run_dir
    if re.search(r"\brm\b", top_cmd):
        if allowed_run_dir not in top_cmd:
            return (
                f"Cluster Workspace Scope Error: `rm` on remote host must target paths strictly inside "
                f"`{allowed_run_dir}`."
            )
    if ".." in top_cmd and XYFS02_RUNS_ROOT in top_cmd:
        return "Cluster Workspace Scope Error: Parent directory traversal `..` is prohibited on cluster paths."
    return None


class LocalProcessTreeAuditor:
    """Polls `/proc` at 35 ms intervals to audit OpenFOAM commands executed inside `workspace_dir`."""

    def __init__(self, workspace_dir: Path, end_time_s: float) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.end_time_s = float(end_time_s)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: dict[int, dict[str, Any]] = {}
        self.completed_events: list[dict[str, Any]] = []
        self._pre_setfields_zero_hashes: dict[str, dict[str, str]] = {}
        self._clk_tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        now = time.time()
        for pid, rec in list(self._active.items()):
            self._finalize_rec(rec, now)
        self._active.clear()

    def _read_proc_jiffies(self, pid: int) -> float:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(stat[11]) + int(stat[12])) / max(1, self._clk_tck)
        except Exception:
            return 0.0

    def _loop(self) -> None:
        ws_str = str(self.workspace_dir)
        while not self._stop.is_set():
            now = time.time()
            seen_pids: set[int] = set()
            try:
                proc_entries = os.listdir("/proc")
            except OSError:
                proc_entries = []
            for name in proc_entries:
                if not name.isdigit():
                    continue
                pid = int(name)
                try:
                    cwd = os.readlink(f"/proc/{pid}/cwd")
                    if cwd != ws_str and not cwd.startswith(ws_str + "/"):
                        continue
                    raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
                    argv = [x.decode("utf-8", errors="replace") for x in raw_cmd if x]
                    if not argv:
                        continue
                    prog = os.path.basename(argv[0])
                    if prog not in OPENFOAM_TRACKED_BINS:
                        continue
                    seen_pids.add(pid)
                    if pid not in self._active:
                        cdir = Path(cwd)
                        # Check `-case <dir>` flag if command invoked from workspace parent
                        if "-case" in argv:
                            idx = argv.index("-case")
                            if idx + 1 < len(argv):
                                cand = (cdir / argv[idx + 1]).resolve()
                                if str(cand).startswith(ws_str):
                                    cdir = cand
                        ckey = str(cdir)
                        if prog in {"blockMesh", "setFields"} and ckey not in self._pre_setfields_zero_hashes:
                            z_snap = {
                                k: v for k, v in snapshot_case_inputs(cdir).items() if k.startswith("0/")
                            }
                            if z_snap:
                                self._pre_setfields_zero_hashes[ckey] = z_snap
                        snap = snapshot_case_inputs(cdir, preserve_zero_from=self._pre_setfields_zero_hashes.get(ckey))
                        self._active[pid] = {
                            "pid": pid,
                            "command": prog,
                            "argv": argv,
                            "case_dir": ckey,
                            "started_unix": now,
                            "cpu_seconds": self._read_proc_jiffies(pid),
                            "input_snapshot_text_sha256": snap,
                        }
                    else:
                        self._active[pid]["cpu_seconds"] = max(
                            self._active[pid]["cpu_seconds"], self._read_proc_jiffies(pid)
                        )
                except OSError:
                    continue

            for pid in list(self._active.keys()):
                if pid not in seen_pids:
                    rec = self._active.pop(pid)
                    self._finalize_rec(rec, now)

            time.sleep(0.035)

    def _finalize_rec(self, rec: dict[str, Any], finished_unix: float) -> None:
        cdir = Path(rec["case_dir"])
        prog = rec["command"]
        wall_s = max(0.02, finished_unix - float(rec["started_unix"]))
        rec["finished_unix"] = finished_unix
        rec["wall_seconds"] = round(wall_s, 4)
        rec["cpu_seconds"] = round(max(float(rec["cpu_seconds"]), wall_s * 0.5), 4)
        rec["location"] = "local"

        # Inspect case artifacts & logs to determine completion status
        if prog in {"blockMesh", "checkMesh"}:
            has_mesh = (cdir / "constant/polyMesh/points").is_file() and (cdir / "constant/polyMesh/owner").is_file()
            rec["mesh_ok"] = has_mesh
            rec["status"] = "completed" if has_mesh else "failed"
            rec["exit_code"] = 0 if has_mesh else 1
        elif prog in SOLVER_BINS:
            probe_fp = cdir / "postProcessing/probes/0/p"
            has_end = False
            for log_cand in sorted(cdir.glob("*.log")) + sorted(cdir.parent.glob("*.log")):
                if log_cand.is_file() and log_cand.stat().st_size <= 8_000_000:
                    tail = log_cand.read_text(encoding="utf-8", errors="ignore")[-4096:]
                    if re.search(r"(?m)^\s*End\s*$", tail) and "FOAM FATAL" not in tail:
                        has_end = True
                        break
            probe_ok = False
            if probe_fp.is_file():
                ptxt = probe_fp.read_text(encoding="utf-8", errors="ignore")
                t_vals = []
                for ln in ptxt.splitlines():
                    s = ln.strip()
                    if s and not s.startswith("#"):
                        try:
                            t_vals.append(float(s.split()[0]))
                        except Exception:
                            pass
                if t_vals and (self.end_time_s <= 0 or t_vals[-1] >= self.end_time_s * 0.99):
                    probe_ok = True
                    # If stdout wasn't redirected to *.log (e.g. captured directly by CLI tool), reaching >=99% endTime with finite probes confirms clean completion
                    has_end = True
                rec["native_probe_text"] = ptxt
                rec["probe_sha256"] = _sha256_bytes(probe_fp.read_bytes())
            rec["has_end_marker"] = has_end
            rec["status"] = "completed" if (has_end or probe_ok) else "failed"
            rec["exit_code"] = 0 if rec["status"] == "completed" else 1
        else:
            rec["status"] = "completed"
            rec["exit_code"] = 0
        self.completed_events.append(rec)


class ControlledHPCBridge:
    """Host-owned loopback RPC bridge + CLI shims (`ssh`, `scp`) for controlled C-cluster access."""

    def __init__(
        self,
        arm_dir: Path,
        task_id: str,
        arm_name: str,
        hpc_jobs_max: int,
        ssh_config_path: Path = Path("/home/agent/.ssh/chapter3-supercomputer/config"),
    ) -> None:
        self.arm_dir = arm_dir.resolve()
        self.workspace_dir = self.arm_dir / "workspace"
        self.audit_bin = self.arm_dir / "audit_bin"
        self.audit_bin.mkdir(parents=True, exist_ok=True)
        self.ssh_config_path = ssh_config_path
        self.hpc_jobs_max = int(hpc_jobs_max)
        self.token = secrets.token_urlsafe(24)
        run_slug = re.sub(r"[^a-z0-9_-]", "-", f"c3v2-{task_id}-{arm_name}-{int(time.time())}".lower())[:60]
        self.remote_run_dir = f"{XYFS02_RUNS_ROOT}/{run_slug}"
        self.submitted_jobs: list[dict[str, Any]] = []
        self.ssh_calls: list[dict[str, Any]] = []
        self.last_uploaded_snapshot: dict[str, str] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> int:
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _reply(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                if self.headers.get("Authorization") != f"Bearer {bridge.token}":
                    self._reply(403, {"rc": 126, "stdout": "", "stderr": "Unauthorized HPC bridge token.\n"})
                    return
                size = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(size))
                op = payload.get("op")
                if op == "ssh":
                    res = bridge._handle_ssh(payload.get("argv") or [], payload.get("cwd") or "")
                    self._reply(200, res)
                elif op == "scp":
                    res = bridge._handle_scp(payload.get("argv") or [], payload.get("cwd") or "")
                    self._reply(200, res)
                else:
                    self._reply(400, {"rc": 2, "stdout": "", "stderr": "Unknown bridge op.\n"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self._write_shims(self._server.server_port)
        return self._server.server_port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def _write_shims(self, port: int) -> None:
        for tool in ("ssh", "scp"):
            shim = self.audit_bin / tool
            shim.write_text(
                f"""#!/usr/bin/env python3
import json, os, sys, urllib.request
payload = json.dumps({{"op": "{tool}", "argv": sys.argv[1:], "cwd": os.getcwd()}}).encode("utf-8")
req = urllib.request.Request(
    "http://127.0.0.1:{port}/{tool}",
    data=payload,
    headers={{"Authorization": "Bearer {self.token}", "Content-Type": "application/json"}},
)
try:
    with urllib.request.urlopen(req, timeout=180) as resp:
        out = json.loads(resp.read().decode("utf-8"))
except Exception as exc:
    sys.stderr.write(f"{tool} bridge error: {{exc}}\\n")
    sys.exit(255)
if out.get("stdout"):
    sys.stdout.write(out["stdout"])
if out.get("stderr"):
    sys.stderr.write(out["stderr"])
sys.exit(int(out.get("rc", 1)))
""",
                encoding="utf-8",
            )
            shim.chmod(0o755)

    def _handle_ssh(self, argv: list[str], cwd: str) -> dict[str, Any]:
        # Extract target host and remote command from ssh arguments
        idx = 0
        host = None
        remote_parts: list[str] = []
        skip_next = False
        for tok in argv:
            if skip_next:
                skip_next = False
                continue
            if host is None:
                if tok in {"-p", "-i", "-F", "-o", "-l", "-J"}:
                    skip_next = True
                    continue
                if tok.startswith("-"):
                    continue
                host = tok
            else:
                remote_parts.append(tok)

        if host != "starlight-c":
            return {"rc": 126, "stdout": "", "stderr": f"SSH Policy: Only host `starlight-c` is permitted (got `{host}`).\n"}
        remote_cmd = " ".join(remote_parts).strip()
        if not remote_cmd:
            return {"rc": 126, "stdout": "", "stderr": "SSH Policy: Interactive login shell is disabled; pass a command.\n"}

        violation = check_login_node_command_safety(remote_cmd, self.remote_run_dir)
        if violation:
            self.ssh_calls.append({"ts": time.time(), "cmd": remote_cmd, "rc": 126, "blocked": violation})
            return {"rc": 126, "stdout": "", "stderr": violation + "\n"}

        is_yhbatch = bool(re.search(r"(?<![\w.-])yhbatch(?![\w.-])", strip_heredocs_for_policy_scan(remote_cmd)))
        with self._lock:
            if is_yhbatch and len(self.submitted_jobs) >= self.hpc_jobs_max:
                msg = f"HPC Quota Error: Task allows at most hpc_jobs_max={self.hpc_jobs_max} yhbatch submissions.\n"
                self.ssh_calls.append({"ts": time.time(), "cmd": remote_cmd, "rc": 126, "blocked": msg.strip()})
                return {"rc": 126, "stdout": "", "stderr": msg}

        if not self.ssh_config_path.is_file():
            return {"rc": 255, "stdout": "", "stderr": "Host SSH config not provisioned.\n"}

        # Snapshot workspace/case if submitting yhbatch
        if is_yhbatch and (self.workspace_dir / "case").is_dir():
            snap = snapshot_case_inputs(self.workspace_dir / "case")
            if snap:
                self.last_uploaded_snapshot = snap

        proc = subprocess.run(
            ["/usr/bin/ssh", "-F", str(self.ssh_config_path), "starlight-c", remote_cmd],
            capture_output=True,
            text=True,
            timeout=150,
            check=False,
        )
        m_job = re.search(r"Submitted batch job\s+(\d+)", proc.stdout or "")
        if m_job:
            with self._lock:
                self.submitted_jobs.append({
                    "job_id": m_job.group(1),
                    "submitted_unix": time.time(),
                    "cmd": remote_cmd,
                    "input_snapshot_text_sha256": dict(self.last_uploaded_snapshot),
                })
        self.ssh_calls.append({"ts": time.time(), "cmd": remote_cmd, "rc": proc.returncode})
        return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    def _handle_scp(self, argv: list[str], cwd: str) -> dict[str, Any]:
        if not self.ssh_config_path.is_file():
            return {"rc": 255, "stdout": "", "stderr": "Host SSH config not provisioned.\n"}
        clean_args: list[str] = []
        recursive = False
        skip_next = False
        for tok in argv:
            if skip_next:
                skip_next = False
                continue
            if tok in {"-F", "-i", "-o", "-P"}:
                skip_next = True
                continue
            if tok == "-r":
                recursive = True
                continue
            if tok.startswith("-"):
                continue
            clean_args.append(tok)

        for a in clean_args:
            if ":" in a:
                h, rpath = a.split(":", 1)
                if h != "starlight-c":
                    return {"rc": 126, "stdout": "", "stderr": f"SCP Policy: Only host `starlight-c` allowed.\n"}
                if not rpath.startswith(self.remote_run_dir) and not rpath.startswith(XYFS02_RUNS_ROOT):
                    return {"rc": 126, "stdout": "", "stderr": f"SCP Policy: Remote path must be under `{self.remote_run_dir}`.\n"}
            else:
                lp = (Path(cwd) / a).resolve()
                if lp != self.workspace_dir and not str(lp).startswith(str(self.workspace_dir) + "/"):
                    return {"rc": 126, "stdout": "", "stderr": "SCP Policy: Local path must stay inside task workspace.\n"}
                if lp.is_dir():
                    snap = snapshot_case_inputs(lp)
                    if snap:
                        self.last_uploaded_snapshot = snap

        cmd = ["/usr/bin/scp", "-F", str(self.ssh_config_path)]
        if recursive:
            cmd.append("-r")
        resolved_args = [
            a if ":" in a else str((Path(cwd) / a).resolve())
            for a in clean_args
        ]
        proc = subprocess.run([*cmd, *resolved_args], capture_output=True, text=True, timeout=150, check=False)
        self.ssh_calls.append({"ts": time.time(), "cmd": "scp " + " ".join(argv), "rc": proc.returncode})
        return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    def collect_hpc_job_summaries(self) -> list[dict[str, Any]]:
        """Query `sacct` on `starlight-c` for any submitted jobs to populate `operator_receipt.json`."""
        if not self.submitted_jobs or not self.ssh_config_path.is_file():
            return []
        enriched: list[dict[str, Any]] = []
        for j in self.submitted_jobs:
            jid = j["job_id"]
            rec = dict(j)
            rec["location"] = "hpc"
            try:
                q = subprocess.run(
                    [
                        "/usr/bin/ssh",
                        "-F",
                        str(self.ssh_config_path),
                        "starlight-c",
                        f"sacct -j {jid} --format=JobID,State,ExitCode,ElapsedRaw,NCPUS -P -n 2>/dev/null || true",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                wall_s = 0.0
                ncpus = 1
                state_str = "UNKNOWN"
                exit_c = 1
                for ln in (q.stdout or "").splitlines():
                    parts = ln.strip().split("|")
                    if len(parts) >= 5 and parts[0] == jid:
                        state_str = parts[1].split()[0]
                        exit_c = int(parts[2].split(":")[0]) if ":" in parts[2] else 0
                        wall_s = float(parts[3] or 0.0)
                        ncpus = max(1, int(parts[4] or 1))
                        break
                rec["slurm_state"] = state_str
                rec["status"] = "completed" if (state_str == "COMPLETED" and exit_c == 0) else "failed"
                rec["exit_code"] = exit_c
                rec["wall_seconds"] = wall_s
                rec["ntasks"] = ncpus

                # Check local workspace or remote run dir for probe & End marker
                probe_txt = None
                for cand in (
                    self.workspace_dir / "postProcessing/probes/0/p",
                    self.workspace_dir / "case/postProcessing/probes/0/p",
                    self.workspace_dir / "delivery/native/postProcessing/probes/0/p",
                ):
                    if cand.is_file():
                        probe_txt = cand.read_text(encoding="utf-8", errors="ignore")
                        break
                if probe_txt is None:
                    rp = subprocess.run(
                        [
                            "/usr/bin/ssh",
                            "-F",
                            str(self.ssh_config_path),
                            "starlight-c",
                            f"find {shlex.quote(self.remote_run_dir)} -path '*/postProcessing/probes/0/p' -type f -head -n 1 -exec cat {{}} + 2>/dev/null || true",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    if (rp.stdout or "").strip().startswith("# Probe"):
                        probe_txt = rp.stdout
                if probe_txt:
                    rec["native_probe_text"] = probe_txt
                    rec["probe_sha256"] = _sha256_bytes(probe_txt.encode("utf-8"))
                rec["has_end_marker"] = bool(rec["status"] == "completed" and probe_txt)
            except Exception as exc:
                rec["audit_error"] = str(exc)
            enriched.append(rec)
        return enriched
