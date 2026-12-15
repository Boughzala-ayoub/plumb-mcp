"""Job Object: kill-on-close, commit cap, accounting, and nesting (outer accounting job > capped job > child).

The nested test mirrors Phase 5: the bench driver (this test) holds an outer accounting job, a stand-in
server runs inside it and creates Plumb's capped job, and the grandchild (the Blender stand-in) runs in that.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from plumb_mcp.winjob import Job

pytestmark = [pytest.mark.unit, pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects; the POSIX "
                                                   "Job is in test_crossplatform.py")]

SRC = str(Path(__file__).resolve().parents[2] / "src")

GRANDCHILD = r"""
import sys
sys.stdin.readline()                      # wait until the server has put us in its capped job
out = {}
for mb in (400, 64):
    try:
        b = bytearray(mb * 2**20); b[::4096] = b"\x01" * len(b[::4096]); del b
        out[mb] = "ok"
    except MemoryError:
        out[mb] = "MemoryError"
print(__import__("json").dumps(out), flush=True)
sys.stdin.readline()                      # block until killed
"""

SERVER = r"""
import json, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from plumb_mcp.winjob import Job
sys.stdin.readline()                      # wait until the driver has put us in the outer job
inner = Job(mem_mb=256)
g = subprocess.Popen([sys.executable, "-c", sys.argv[2]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
inner.assign(g)
g.stdin.write("\n"); g.stdin.flush()
print(json.dumps({"grand_pid": g.pid, "grand": json.loads(g.stdout.readline())}), flush=True)
if sys.stdin.readline().strip() == "close_inner":
    inner.close()
    print("inner_closed", flush=True)
sys.stdin.readline()
"""


def gone_within(pid, s=5.0):
    t = time.time()
    while time.time() - t < s:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


def test_cap_and_kill_on_close():
    job = Job(mem_mb=256)
    p = subprocess.Popen([sys.executable, "-c", GRANDCHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    job.assign(p)
    p.stdin.write("\n")
    p.stdin.flush()
    assert json.loads(p.stdout.readline()) == {"400": "MemoryError", "64": "ok"}
    st = job.stats()
    # a venv python.exe is a launcher that starts the base interpreter, so one Popen can be 2 processes
    assert st["processes_active"] >= 1 and st["peak_process_commit_mb"] < 300
    t = time.perf_counter()
    job.close()
    p.wait(5)
    assert (time.perf_counter() - t) < 5


@pytest.mark.parametrize("close", ["inner_then_outer", "outer"])
def test_nested_jobs(close):
    outer = Job()  # the driver's accounting job: no cap
    srv = subprocess.Popen([sys.executable, "-c", SERVER, SRC, GRANDCHILD], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, text=True)
    try:
        outer.assign(srv)
        srv.stdin.write("\n")
        srv.stdin.flush()
        info = json.loads(srv.stdout.readline())
        gpid = info["grand_pid"]
        assert info["grand"] == {"400": "MemoryError", "64": "ok"}, "the nested job's cap must still bite"
        # inner.assign() succeeding on a process already in the outer job is the nesting itself (pre-Win8 it
        # failed with ACCESS_DENIED); the cap biting above shows the nested job's limits apply
        tree = [srv.pid] + [c.pid for c in psutil.Process(srv.pid).children(recursive=True)]
        grand = [gpid] + [c.pid for c in psutil.Process(gpid).children(recursive=True)]
        st = outer.stats()
        assert st["processes_active"] == len(tree), f"outer accounting covers the whole tree {tree}: {st}"
        assert st["cpu_user_s"] + st["cpu_kernel_s"] > 0 and st["peak_job_commit_mb"] > 0
        if close == "inner_then_outer":
            srv.stdin.write("close_inner\n")
            srv.stdin.flush()
            assert srv.stdout.readline().strip() == "inner_closed"
            assert all(gone_within(p) for p in grand), "closing the capped job kills its processes"
            assert srv.poll() is None, "closing the inner job must not touch the server"
            assert outer.stats()["processes_active"] == len(tree) - len(grand)
        t = time.perf_counter()
        outer.close()
        assert gone_within(srv.pid) and gone_within(gpid), "closing the outer job kills everything below it"
        assert time.perf_counter() - t < 5
    finally:
        if srv.poll() is None:
            srv.kill()
        outer.close()
