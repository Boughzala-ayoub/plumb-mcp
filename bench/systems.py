"""Launch and teardown of the systems under test (PLAN 4.1), each inside its own accounting Job Object.

- plumb: `.venv/Scripts/plumb-mcp.exe`. Plumb's own Job (kill-on-close, 3072 MB commit cap) nests inside ours.
- official_warm: the driver launches `blender --online-mode --background <scene> --command blender_mcp --port N`
  (isolated BLENDER_USER_RESOURCES with the extension installed) and `blender-mcp`; both go into ONE accounting
  Job, so CPU-seconds and PeakJobMemoryUsed cover the whole launch-to-teardown window (H10, H12).
- official_cli: the official server through the disclosed stdin shim, a port nothing listens on, and the same
  isolated profile. Every `*_for_cli` call starts a Blender that is born inside the Job.

Accounting jobs have no memory cap (`mem_mb=None`), so they never interfere with Plumb's inner cap. The mcp stdio
client passes only a safe environment subset, so every BLENDER_* / PLUMB_* variable is explicit (Phase 0 #5) and
recorded. Teardown order: close the client, count orphans, read job stats, then close the job (which kills
whatever is left, so an orphan is counted before it is cleaned up).
"""
import collections
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import psutil

from driver import Session, drain, make_call, spawn_in_job
from sampler import tree
from plumb_mcp.winjob import Job

ROOT = Path(__file__).resolve().parents[1]
BLENDER = Path(os.environ.get("PLUMB_BLENDER") or Path(os.environ.get("LOCALAPPDATA", ""))
               / "plumb/blender/blender-5.2.5-windows-x64/blender.exe")
ISO = ROOT / "third_party" / "blender_user"
PLUMB_EXE = ROOT / ".venv" / "Scripts" / "plumb-mcp.exe"
OFFICIAL_EXE = ROOT / ".venv-official" / "Scripts" / "blender-mcp.exe"
OFFICIAL_PY = ROOT / ".venv-official" / "Scripts" / "python.exe"
SHIM = ROOT / "bench" / "official_cli_shim.py"
SYSTEMS = ("plumb", "official_warm", "official_cli")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_open(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return True
    except OSError:
        return False


def alive(pid):
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


class System:
    """Base: one accounting Job, one MCP session, a call log. Subclasses define launch()."""
    name = None

    def __init__(self, work, start_blend=None, env_extra=None):
        self.work = Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        self.start_blend = Path(start_blend) if start_blend else None
        self.env_extra = dict(env_extra or {})
        self.calls, self.session, self.job = [], None, None
        self.seen_pids = set()  # every process ever seen in the tree (orphan accounting)
        self.t0 = None

    # ------------------------------------------------------------------ lifecycle

    def launch(self):
        self.job = Job(mem_mb=None)
        t = time.perf_counter()
        self._launch()
        self.launch_ms = round((time.perf_counter() - t) * 1000, 1)
        self.t0 = time.perf_counter()
        return self

    def roots(self):
        return [p for p in (self.session.proc.pid if self.session and self.session.proc else None,) if p]

    def server_pids(self):
        """The MCP server's own processes (console-script launcher, venv redirector, interpreter, their conhosts):
        the tree minus blender.exe, Plumb's native helper and everything under them."""
        if not (self.session and self.session.proc):
            return []
        out, skip = [], set()
        for p in tree([self.session.proc.pid]):  # psutil lists a parent before its children
            try:
                if p.ppid() in skip or p.name().lower() == "blender.exe" or "plumb_mcp.native" in " ".join(p.cmdline()):
                    skip.add(p.pid)
                    continue
            except psutil.Error:
                continue
            out.append(p.pid)
        return out

    def note_tree(self):
        for r in self.roots():
            try:
                p = psutil.Process(r)
                self.seen_pids |= {p.pid} | {c.pid for c in p.children(recursive=True)}
            except psutil.Error:
                pass

    def teardown(self, linger_s=3.0):
        """Close politely, wait, count survivors of everything ever seen, read the job, close the job."""
        self.note_tree()
        if self.session:
            self.session.close()
        self._stop_extra()
        deadline = time.time() + linger_s
        while time.time() < deadline and any(alive(p) for p in self.seen_pids):
            time.sleep(0.1)
        orphans = sorted((p, psutil.Process(p).name()) for p in self.seen_pids if alive(p))
        stats = self.job.stats()
        self.job.close()
        return {"orphans_at_teardown": orphans, "job": stats}

    def _stop_extra(self):
        pass

    # ------------------------------------------------------------------ calls

    def call(self, tool, tag=None, read_timeout_s=None, **args):
        """read_timeout_s is the client's MCP read timeout; every other keyword is a tool argument (so Plumb's own
        run_python timeout_s reaches the tool)."""
        t_start = time.perf_counter() - (self.t0 or time.perf_counter())
        res, terr, ms = self.session.call(tool, args, read_timeout_s)
        c = make_call(tool, tag, t_start, res, terr, ms)
        self.calls.append(c)
        if len(self.calls) % 10 == 1:
            self.note_tree()
        return c


class Plumb(System):
    name = "plumb"

    def _launch(self):
        env = {"PLUMB_BLENDER": str(BLENDER), "PLUMB_SCRATCH_DIR": str(self.work / "scratch"),
               "PLUMB_IDLE_S": "900", **self.env_extra}
        self.env = env
        self.session = Session([str(PLUMB_EXE)], env, self.job).open()

    def status(self):
        """Untimed: PIDs and worker latencies (not logged as a trace call)."""
        res, _, _ = self.session.call("status", {})
        import json
        return json.loads(res.content[0].text)["result"]


class _Official(System):
    def exec(self, code, tag=None, read_timeout_s=None, blend=None):
        """execute_blender_code (warm) or execute_blender_code_for_cli (cli). Returns (call, result, error)."""
        if self.name == "official_cli":
            c = self.call("execute_blender_code_for_cli", tag=tag, read_timeout_s=read_timeout_s,
                          blend_file=str(blend or self.blend), code=code)
            res = c["payload"] if c.ok and isinstance(c["payload"], dict) else None
        else:
            c = self.call("execute_blender_code", tag=tag, read_timeout_s=read_timeout_s, code=code)
            res = c["payload"].get("result") if c.ok else None
        return c, res, (None if c.ok else c["error"])


class OfficialWarm(_Official):
    name = "official_warm"

    def _launch(self):
        self.blender_log = collections.deque(maxlen=300)
        self.port = free_port()
        self.blender = None
        self.relaunch_blender(self.start_blend)
        env = {"BLENDER_USER_RESOURCES": str(ISO), "BLENDER_PATH": str(BLENDER),
               "BLENDER_MCP_HOST": "127.0.0.1", "BLENDER_MCP_PORT": str(self.port), **self.env_extra}
        self.env = env
        self.session = Session([str(OFFICIAL_EXE)], env, self.job).open()

    def relaunch_blender(self, blend, timeout_s=120):
        """(Re)start the warm Blender with the add-on bridge, the way a user would. Returns ms until the port opens."""
        if self.blender is not None and self.blender.poll() is None:
            self.blender.kill()
            self.blender.wait(30)
        t = time.perf_counter()
        # No --factory-startup: the warm instance loads the isolated prefs with the extension enabled.
        self.blender = spawn_in_job([str(BLENDER), "--online-mode", "--background", str(blend), "--command",
                                     "blender_mcp", "--port", str(self.port)], self.job,
                                    env={**os.environ, "BLENDER_USER_RESOURCES": str(ISO)},
                                    stderr=subprocess.STDOUT)
        self.seen_pids.add(self.blender.pid)
        threading.Thread(target=drain, args=(self.blender.stdout, self.blender_log), daemon=True).start()
        deadline = time.time() + timeout_s
        while not port_open(self.port):
            if self.blender.poll() is not None or time.time() > deadline:
                raise RuntimeError("warm official Blender never opened its port:\n" + "\n".join(self.blender_log))
            time.sleep(0.05)
        return round((time.perf_counter() - t) * 1000, 1)

    def roots(self):
        return super().roots() + ([self.blender.pid] if self.blender is not None else [])

    def _stop_extra(self):
        if self.blender is not None and self.blender.poll() is None:
            self.blender.kill()  # user-launched by design; the benchmark closes it at teardown
            self.blender.wait(30)


class OfficialCli(_Official):
    name = "official_cli"

    def _launch(self):
        self.port = free_port()  # nothing listens: the add-on probe is refused and the CLI path runs
        # The working file is the copy launched() made before the disk baseline, so the driver's copy never counts
        # as a write by the system.
        self.blend = self.start_blend or self.work / "cli_scene.blend"
        env = {"BLENDER_USER_RESOURCES": str(ISO), "BLENDER_PATH": str(BLENDER),
               "BLENDER_MCP_HOST": "127.0.0.1", "BLENDER_MCP_PORT": str(self.port), **self.env_extra}
        self.env = env
        self.session = Session([str(OFFICIAL_PY), str(SHIM)], env, self.job).open()


CLASSES = {"plumb": Plumb, "official_warm": OfficialWarm, "official_cli": OfficialCli}


def make(name, work, start_blend=None, env_extra=None):
    return CLASSES[name](work, start_blend, env_extra)
