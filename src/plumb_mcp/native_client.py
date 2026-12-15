"""Spawn, talk to and respawn the native helper `python -m plumb_mcp.native` (PLAN 3.4). Stdlib only: the
server never imports numpy, trimesh, manifold3d, xatlas or embreex itself (H9 footprint, crash isolation).

- Lazy: spawned on the first native call. New stdin/stdout/stderr pipes, never the server's own stdin.
- The process joins the server's Job Object (kill-on-close, commit cap) right after spawn.
- JSON lines: a READY line, then one request and one response per line. A reader thread queues stdout lines,
  so a call can time out; another drains stderr into a ring buffer.
- If the helper dies mid-call (a segfaulting wheel, a kill), the call fails with NATIVE_CRASHED and the last
  50 stderr lines; the next call respawns it. PLUMB_IDLE_S without calls closes its stdin and it exits.
"""
import collections
import json
import os
import queue
import subprocess
import sys
import threading
import time

from .manifest import PlumbError

SPAWNED_NATIVE_PIDS = []  # every helper PID this process started (tests count orphans against these)


class NativeClient:
    def __init__(self, job=None, idle_s=None, call_timeout_s=900.0, ready_timeout_s=60.0):
        self.job = job
        self.idle_s = float(idle_s if idle_s is not None else os.environ.get("PLUMB_IDLE_S", 900))
        self.call_timeout_s = call_timeout_s
        self.ready_timeout_s = ready_timeout_s
        self.proc = None
        self.ready = {}
        self.err = collections.deque(maxlen=200)
        self.method_counts = collections.Counter()
        self.spawns = 0
        self.crashes = 0
        self._q = None
        self._lock = threading.RLock()
        self._last_call = time.monotonic()
        self._closed = threading.Event()
        self._idle_thread = None
        self._next_id = 0

    @property
    def pid(self):
        """The helper interpreter's own PID. On Windows a venv's python.exe is a launcher that runs the base
        interpreter as a child (and takes it down when killed), so proc.pid is the launcher's."""
        return self.ready.get("pid") if self.proc else None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    # ------------------------------------------------------------------ lifecycle

    def _read(self, pipe, q):
        for raw in iter(pipe.readline, b""):
            q.put(raw)
        q.put(None)  # EOF: the helper exited

    def _drain(self, pipe):
        for raw in iter(pipe.readline, b""):
            self.err.append(raw.decode("utf-8", "replace").rstrip())

    def _spawn(self):
        self._kill()
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        self.proc = subprocess.Popen([sys.executable, "-m", "plumb_mcp.native"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        SPAWNED_NATIVE_PIDS.append(self.proc.pid)
        if self.job is not None:
            self.job.assign(self.proc)
        self._q = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc.stdout, self._q), daemon=True).start()
        threading.Thread(target=self._drain, args=(self.proc.stderr,), daemon=True).start()
        try:
            line = self._q.get(timeout=self.ready_timeout_s)
        except queue.Empty:
            line = None
        if not line:
            self._kill()
            raise PlumbError("NATIVE_CRASHED", "the native helper died or never became ready",
                             stderr_tail=list(self.err)[-50:])
        self.ready = json.loads(line)
        if self.ready.get("pid") != self.proc.pid:
            SPAWNED_NATIVE_PIDS.append(self.ready["pid"])
        self.spawns += 1
        self.started_at = time.time()
        if self._idle_thread is None:
            self._idle_thread = threading.Thread(target=self._idle_loop, daemon=True)
            self._idle_thread.start()

    def _kill(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                pass

    def stop(self, timeout=5.0):
        """Polite shutdown: close stdin (the helper exits on EOF), then kill if it lingers."""
        with self._lock:
            if self.proc is not None:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
                try:
                    self.proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    pass
            self._kill()

    def close(self):
        self._closed.set()
        self.stop()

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
                raise PlumbError("NATIVE_CRASHED", "the native client is closed")
            if not self.alive():
                self._spawn()
            self.method_counts[method] += 1
            self._next_id += 1
            req = json.dumps({"id": self._next_id, "method": method, "params": params or {}}) + "\n"
            try:
                self.proc.stdin.write(req.encode())
                self.proc.stdin.flush()
                line = self._q.get(timeout=timeout or self.call_timeout_s)
            except queue.Empty:
                self._kill()
                raise PlumbError("TIMEOUT", f"native call '{method}' exceeded {timeout or self.call_timeout_s} s; "
                                 "the helper was killed and restarts on the next call")
            except OSError:
                line = None
            finally:
                self._last_call = time.monotonic()
            if not line:
                try:
                    code = self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self._kill()
                    code = self.proc.returncode
                time.sleep(0.05)  # let the stderr drain thread catch the last lines
                self.crashes += 1
                raise PlumbError("NATIVE_CRASHED", f"the native helper exited during '{method}' (exit code "
                                 f"{code}); the next native call starts a new one",
                                 exit_code=code, stderr_tail=list(self.err)[-50:])
            resp = json.loads(line)
            if not resp.get("ok"):
                raise PlumbError.from_dict(resp["error"])
            return resp["result"]

    def info(self):
        rss = None
        if self.alive():
            try:
                import psutil
                rss = round(psutil.Process(self.pid).memory_info().rss / 2**20, 1)
            except Exception:
                pass
        return {"pid": self.pid, "launcher_pid": self.proc.pid if self.proc else None, "alive": self.alive(),
                "rss_mb": rss, "embree": self.ready.get("embree"),
                "ray_engine": self.ready.get("ray_engine"), "spawns": self.spawns,
                "restarts": max(0, self.spawns - 1), "crashes": self.crashes, "idle_s": self.idle_s,
                "calls": dict(self.method_counts)}
