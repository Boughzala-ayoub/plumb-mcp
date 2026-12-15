"""Child processes that never outlive the server, on every OS (PLAN 3.4).

Windows: winjob.Job, a kernel Job Object with kill-on-close and a commit cap. The kernel does all the work.

POSIX has no such object, so three pieces cover the same ground:
- `spawn` gives each child its own session, so `Job.close` can kill the whole process group.
- `watch_parent` runs in the child. On Linux it asks the kernel for SIGKILL when the server dies. Everywhere it also
  polls getppid() from a daemon thread, which covers macOS and a server that died before the child was ready.
- There is no memory cap: RLIMIT_AS limits address space, which Cycles and Embree reserve far beyond what they use.

The worker loads this file inside Blender as `_plumb_shared.procs`, so it imports nothing else from plumb_mcp on POSIX.
"""
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

PARENT_ENV = "PLUMB_PARENT_PID"

# PR_SET_PDEATHSIG fires when the *thread* that forked the child exits, not the process. Tool calls run on anyio
# worker threads that retire after 10 s idle, which would take a healthy Blender down with them. So every POSIX
# child is forked from this one thread, which lives until the interpreter exits.
_SPAWNER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="plumb-spawn")


def spawn(cmd, env, **kw):
    """subprocess.Popen for a child to hand to Job.assign."""
    if sys.platform == "win32":
        return subprocess.Popen(cmd, env=env, creationflags=subprocess.CREATE_NO_WINDOW, **kw)
    env = {**env, PARENT_ENV: str(os.getpid())}
    return _SPAWNER.submit(subprocess.Popen, cmd, env=env, start_new_session=True, **kw).result()


def watch_parent(poll_s=0.5):
    """Call first thing in a spawned child: exit as soon as the server is gone. No-op on Windows (the Job Object
    does it) and in a process that `spawn` did not start."""
    parent = int(os.environ.get(PARENT_ENV) or 0)
    if sys.platform == "win32" or not parent:
        return
    if sys.platform == "linux":
        import ctypes
        prctl = ctypes.CDLL(None).prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl(1, signal.SIGKILL, 0, 0, 0)  # 1 = PR_SET_PDEATHSIG

    # Bound now: run_python's guard replaces os._exit with a function that raises for as long as a snippet runs.
    getppid, sleep, leave = os.getppid, time.sleep, os._exit

    def watch():  # the first check also catches a server that died before the prctl
        while getppid() == parent:
            sleep(poll_s)
        leave(0)
    # ponytail: on macOS a call that holds the GIL delays this exit until it returns; kqueue NOTE_EXIT in a native
    # helper is the way out if that ever matters
    threading.Thread(target=watch, name="plumb-watch-parent", daemon=True).start()


class PosixJob:
    """winjob.Job's interface over process groups. `mem_mb` is accepted and not enforced (see the module docstring)."""

    def __init__(self, mem_mb=None):
        self.mem_mb = mem_mb
        self.handle = True  # truthy while open, like winjob's handle
        self._procs = []

    def assign(self, popen):
        """Track a Popen from `spawn` (a session leader, so its pid is its group's id)."""
        self._procs = [p for p in self._procs if self._signal(p, 0)] + [popen]

    @staticmethod
    def _signal(p, sig):
        """killpg on p's group -> False when the group is gone. A reaped leader's pid can be recycled, but never while
        its old group still has members: a live process with that pid means the group is now somebody else's."""
        try:
            if p.poll() is not None:
                try:
                    os.kill(p.pid, 0)
                    return False
                except ProcessLookupError:
                    pass
            os.killpg(p.pid, sig)
            return True
        except (ProcessLookupError, PermissionError):  # macOS answers EPERM for a group of zombies
            return False

    def stats(self):
        """Best effort: POSIX keeps no accounting for a process group, so only what is alive is reported."""
        return {"supported": False, "processes_active": sum(self._signal(p, 0) for p in self._procs)}

    def terminate(self, grace_s=2.0):
        """SIGTERM every group, then SIGKILL whatever is left after grace_s."""
        live = [p for p in self._procs if self._signal(p, signal.SIGTERM)]
        deadline = time.monotonic() + grace_s
        while live and time.monotonic() < deadline:
            time.sleep(0.02)
            live = [p for p in live if self._signal(p, 0)]
        for p in live:
            self._signal(p, signal.SIGKILL)
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                pass
        self._procs = []

    def close(self):
        if self.handle:
            self.terminate()
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


if sys.platform == "win32":
    from .winjob import Job
else:
    Job = PosixJob
