"""Spawn, talk to, and respawn the warm Blender worker (PLAN 3.4).

- Always the real `blender` binary (never blender-launcher.exe, so the PID we hold is the real process).
- stdin=DEVNULL: a child that inherits the stdio MCP server's stdin blocks at startup on Windows (Phase 0).
- The auth token travels in PLUMB_WORKER_TOKEN, never argv. BLENDER_USER_RESOURCES is Plumb-owned.
- The process goes into a Job right after spawn (procs.py): kill-on-close everywhere, plus a commit cap
  (PLUMB_WORKER_MEM_MB) on Windows.
- One reader thread per pipe drains into a ring buffer for the whole process life (a full pipe would deadlock
  Blender); the stdout reader also spots the READY line.
- JSON lines over 127.0.0.1. A per-call timeout kills the worker; the next call respawns it and the
  `on_spawn` hook (the engine) reloads HEAD. An idle thread shuts the worker down after PLUMB_IDLE_S.
"""
import collections
import json
import os
import platform
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .manifest import PlumbError
from .paths import default_blender_path, default_user_resources
from .procs import Job, spawn

PKG_DIR = Path(__file__).resolve().parent
WORKER_MAIN = PKG_DIR / "worker" / "main.py"
SPAWNED_PIDS = []  # every worker PID this process started (tests count orphans against these)


def find_blender(path=None):
    p = Path(path or os.environ.get("PLUMB_BLENDER") or default_blender_path())
    if p.name.lower() == "blender-launcher.exe":
        p = p.with_name("blender.exe")
    if not p.is_file():
        setup, exe = {"win32": ("setup.ps1", "blender.exe"),
                      "darwin": ("setup.sh", "Blender.app/Contents/MacOS/Blender")}.get(sys.platform,
                                                                                       ("setup.sh", "blender"))
        hint = f"run scripts/{setup}, or set PLUMB_BLENDER to the full path of {exe}"
        if (sys.platform, platform.machine()) == ("darwin", "x86_64"):
            hint += " (blender.org has no Blender 5.2 for Intel Macs)"
        raise PlumbError("NOT_FOUND", f"Blender not found at {p}", hint=hint)
    return p


class WorkerClient:
    def __init__(self, blender=None, user_resources=None, mem_mb=None, idle_s=None, call_timeout_s=300.0,
                 ready_timeout_s=60.0, on_spawn=None):
        self.blender = find_blender(blender)
        self.user_resources = Path(user_resources or os.environ.get("PLUMB_USER_RESOURCES")
                                   or default_user_resources())
        # 2048px CPU Cycles + OIDN 2.5.0 peaks at ~4.5 GB commit on Windows (3072 MB OOMs OIDN; 4096 MB crashes it)
        self.mem_mb = int(mem_mb or os.environ.get("PLUMB_WORKER_MEM_MB", 6144))
        self.idle_s = float(idle_s if idle_s is not None else os.environ.get("PLUMB_IDLE_S", 900))
        self.call_timeout_s = call_timeout_s
        self.ready_timeout_s = ready_timeout_s
        self.on_spawn = on_spawn
        self.job = Job(mem_mb=self.mem_mb)
        self.proc = None
        self.sock = self.rfile = None
        self.log = collections.deque(maxlen=200)
        self.latencies = collections.deque(maxlen=20)
        self.method_counts = collections.Counter()  # every call by method (tests assert 0 export calls etc.)
        self.spawns = 0
        self.spawn_ms = None
        self.started_at = None
        self._lock = threading.RLock()
        self._last_call = time.monotonic()
        self._next_id = 0
        self._closed = threading.Event()
        self._idle_thread = None

    # ------------------------------------------------------------------ lifecycle

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None and self.sock is not None

    def _drain(self, pipe, tag, ready, box):
        for raw in iter(pipe.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            self.log.append(f"[{tag}] {line}")
            if ready is not None and not ready.is_set() and line.startswith("PLUMB_WORKER_READY "):
                box.append(json.loads(line.split(" ", 1)[1]))
                ready.set()
        pipe.close()

    def _spawn(self):
        self._kill()
        t0 = time.perf_counter()
        token = secrets.token_hex(16)
        self.user_resources.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "PLUMB_WORKER_TOKEN": token, "PLUMB_PKG_DIR": str(PKG_DIR),
               "BLENDER_USER_RESOURCES": str(self.user_resources)}
        for k in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "VIRTUAL_ENV"):
            env.pop(k, None)
        cmd = [str(self.blender), "--background", "--factory-startup", "--python-exit-code", "1",
               "--python", str(WORKER_MAIN)]
        self.proc = spawn(cmd, env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        SPAWNED_PIDS.append(self.proc.pid)
        self.job.assign(self.proc)
        ready, box = threading.Event(), []
        threading.Thread(target=self._drain, args=(self.proc.stdout, "out", ready, box), daemon=True).start()
        threading.Thread(target=self._drain, args=(self.proc.stderr, "err", None, None), daemon=True).start()
        deadline = time.monotonic() + self.ready_timeout_s
        while not ready.wait(0.05):
            if self.proc.poll() is not None or time.monotonic() > deadline:
                self._kill()
                raise PlumbError("WORKER_CRASHED", "the Blender worker died or never became ready",
                                 log_tail=list(self.log)[-30:])
        info = box[0]
        self.sock = socket.create_connection(("127.0.0.1", info["port"]), timeout=10)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.rfile = self.sock.makefile("rb")
        self.token = token
        self.blender_version = info.get("blender")
        self.spawns += 1
        self.started_at = time.time()
        self.spawn_ms = round((time.perf_counter() - t0) * 1000, 1)
        if self._idle_thread is None:
            self._idle_thread = threading.Thread(target=self._idle_loop, daemon=True)
            self._idle_thread.start()
        if self.on_spawn:
            self.on_spawn()

    def _kill(self):
        for f in (self.rfile, self.sock):
            try:
                f and f.close()
            except OSError:
                pass
        self.sock = self.rfile = None
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                pass

    def stop(self, timeout=5.0):
        """Polite shutdown: close the socket (the worker exits on EOF), then kill if it lingers."""
        with self._lock:
            for f in (self.rfile, self.sock):
                try:
                    f and f.close()
                except OSError:
                    pass
            self.sock = self.rfile = None
            if self.proc is not None:
                try:
                    self.proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    pass
            self._kill()

    def close(self):
        self._closed.set()
        self.stop()
        self.job.close()

    def _idle_loop(self):
        while not self._closed.wait(min(1.0, max(self.idle_s / 4, 0.05))):
            if self.alive() and time.monotonic() - self._last_call > self.idle_s and self._lock.acquire(False):
                try:
                    if time.monotonic() - self._last_call > self.idle_s:
                        self.stop()
                finally:
                    self._lock.release()

    # ------------------------------------------------------------------ calls

    def call(self, method, params=None, timeout=None):
        with self._lock:
            if self._closed.is_set():
                raise PlumbError("WORKER_CRASHED", "the worker client is closed")
            if not self.alive():
                self._spawn()
            self.method_counts[method] += 1
            self._next_id += 1
            req = {"id": self._next_id, "token": self.token, "method": method, "params": params or {}}
            t0 = time.perf_counter()
            try:
                self.sock.settimeout(timeout or self.call_timeout_s)
                self.sock.sendall((json.dumps(req) + "\n").encode())
                line = self.rfile.readline()
            except socket.timeout:
                self._kill()
                raise PlumbError("TIMEOUT", f"worker call '{method}' exceeded {timeout or self.call_timeout_s} s; "
                                 "the worker was killed and restarts at HEAD on the next call")
            except OSError as e:
                self._kill()
                raise PlumbError("WORKER_CRASHED", f"worker connection lost during '{method}': {e}",
                                 log_tail=list(self.log)[-30:])
            finally:
                self._last_call = time.monotonic()
            if not line:
                self._kill()
                raise PlumbError("WORKER_CRASHED", f"the worker exited during '{method}'",
                                 exit_code=self.proc.returncode if self.proc else None, log_tail=list(self.log)[-30:])
            self.latencies.append(round((time.perf_counter() - t0) * 1000, 2))
            resp = json.loads(line)
            if not resp.get("ok"):
                raise PlumbError.from_dict(resp["error"])
            return resp["result"]

    def info(self):
        rss = None
        if self.alive():
            try:
                import psutil
                rss = round(psutil.Process(self.proc.pid).memory_info().rss / 2**20, 1)
            except Exception:
                pass
        return {"pid": self.pid, "alive": self.alive(), "spawns": self.spawns, "restarts": max(0, self.spawns - 1),
                "spawn_ms": self.spawn_ms, "uptime_s": round(time.time() - self.started_at, 1) if self.alive() else None,
                "rss_mb": rss, "last_latencies_ms": list(self.latencies), "blender": str(self.blender),
                "mem_cap_mb": self.mem_mb if sys.platform == "win32" else None,  # only a Job Object enforces it
                "idle_s": self.idle_s, "job": self.job.stats() if self.job.handle else None}
