"""Worker protocol, import isolation, crash/timeout/idle recovery, teardown, captured operators."""
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from conftest import BLENDER_ROOT, ROOT, ok, record_timing
from plumb_mcp.manifest import PlumbError

pytestmark = pytest.mark.blender


def _under(path, root):
    try:
        return Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


def _gone(pid, timeout=5.0):
    t = time.perf_counter()
    while time.perf_counter() - t < timeout:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return time.perf_counter() - t
        except psutil.NoSuchProcess:
            return time.perf_counter() - t
        time.sleep(0.02)
    return None


def _at_head(e):
    live = e.worker_call("manifest")["manifest"]
    return live == e.store.manifest(e.store.head_rev())


def test_ping_p50_and_protocol(engine):
    ok(engine.scene_open(new=True))
    engine.worker_call("ping")
    rtts = []
    for _ in range(300):
        t = time.perf_counter()
        engine.worker_call("ping")
        rtts.append((time.perf_counter() - t) * 1000)
    p50, p95 = statistics.median(rtts), sorted(rtts)[int(len(rtts) * 0.95)]
    record_timing("ping_ms", {"p50": round(p50, 3), "p95": round(p95, 3), "n": len(rtts)})
    assert p50 < 15, f"warm ping p50 {p50:.2f} ms (target < 15 ms, not a gate)"
    with pytest.raises(PlumbError) as e:
        engine.worker_call("nope")
    assert e.value.code == "INVALID_ARGS"
    st = ok(engine.status())["result"]
    assert st["worker"]["alive"] and st["head"] == "r0001" and st["worker"]["job"]["processes_active"] >= 1


def test_no_venv_modules_in_worker(engine):
    ok(engine.scene_open(new=True))
    info = engine.worker_call("worker_info")
    mods = info["modules"]
    venvs = [ROOT / ".venv", ROOT / ".venv-official"]
    bad = {n: f for n, f in mods.items() if f and any(_under(f, v) for v in venvs)}
    assert not bad, f"venv modules loaded inside Blender: {bad}"
    assert not [n for n in mods if n == "plumb_mcp" or n.startswith("plumb_mcp.")], "the real package must not load"
    assert not [p for p in info["sys_path"] if any(_under(p, v) for v in venvs) or _under(p, ROOT / "src")]
    assert _under(info["numpy_file"], BLENDER_ROOT), info["numpy_file"]
    src = ROOT / "src" / "plumb_mcp"
    assert Path(mods["_plumb_shared.manifest"]).resolve() == (src / "manifest.py").resolve()
    assert Path(mods["_plumb_worker.ops"]).resolve() == (src / "worker" / "ops.py").resolve()
    assert Path(mods["_plumb_worker.introspect"]).resolve() == (src / "worker" / "introspect.py").resolve()
    assert info["python"].startswith("3.13") and info["blender"].startswith("5.2.5")
    assert "PLUMB_WORKER_TOKEN" not in engine.exec_python("import os\nresult = sorted(os.environ)")["result"]["result"]


def test_worker_profile_and_gpu(engine):
    ok(engine.scene_open(new=True))
    info = engine.worker_call("worker_info")
    assert "plumb" in info["user_resources"].lower(), info["user_resources"]
    if not info["cycles_gpu"]:
        pytest.skip(f"no Cycles GPU on this machine: {info['gpu_error']}")
    # prefs survive read_homefile/open_mainfile: the GPU stays enabled after scene loads
    assert info["cycles_gpu"] == ("metal" if sys.platform == "darwin" else "optix") and info["cycles_devices_used"]
    record_timing("optix_enable_ms", info["gpu_ms"])


def test_manifest_module_runs_on_blenders_python():
    res = BLENDER_ROOT / "Contents" / "Resources" if sys.platform == "darwin" else BLENDER_ROOT
    py = res / "5.2" / "python" / "bin" / ("python.exe" if sys.platform == "win32" else "python3.13")
    code = ("import importlib.util,sys; s=importlib.util.spec_from_file_location('m', sys.argv[1]); "
            "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "a={'objects':{'A':{'location':[0,0,0]}},'datablocks':{}}; "
            "b={'objects':{'A':{'location':[1,0,0]}},'datablocks':{}}; print(sys.version_info[:2], m.diff(a,b)['changed'])")
    out = subprocess.run([str(py), "-I", "-c", code, str(ROOT / "src" / "plumb_mcp" / "manifest.py")],
                         capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert out.returncode == 0, out.stderr
    assert "(3, 13)" in out.stdout and "'location': [[0, 0, 0], [1, 0, 0]]" in out.stdout


def test_bad_token_makes_worker_exit(fresh_engine):
    e = fresh_engine()
    ok(e.scene_open(new=True))
    pid = e.client.pid
    good = e.client.token
    e.client.token = "0" * 32
    with pytest.raises(PlumbError) as err:
        e.worker_call("ping")
    assert err.value.code == "WORKER_CRASHED"
    assert _gone(pid) is not None
    e.client.token = good
    assert e.worker_call("ping")["pong"] and e.client.pid != pid and _at_head(e)


def test_killed_worker_recovers_at_head(fresh_engine):
    e = fresh_engine()
    ok(e.scene_open(new=True))
    ok(e.scene_edit([{"op": "add", "kind": "cube", "name": "Keep", "location": [1, 2, 3]}]))
    head = e.store.head_rev()
    pid = e.client.pid
    psutil.Process(pid).kill()
    e.client.proc.wait(5)  # not _gone(): on Linux a multithreaded process shows as a zombie before it can be reaped
    t = time.perf_counter()
    q = ok(e.scene_query("cameras_lights"))  # any worker call
    recovery_ms = (time.perf_counter() - t) * 1000
    assert q["rev"] == head and e.client.pid != pid and e.client.info()["restarts"] == 1
    assert _at_head(e)
    record_timing("crash_recovery_ms", round(recovery_ms, 1))
    assert recovery_ms < 5000


def test_worker_killed_mid_call(fresh_engine):
    e = fresh_engine()
    ok(e.scene_open(new=True))
    head = e.store.head_rev()
    pid = e.client.pid
    threading.Timer(1.0, lambda: psutil.Process(pid).kill()).start()
    r = e.exec_python("import bpy, time\nbpy.data.objects.new('Ghost', None)\ntime.sleep(20)")
    assert not r["ok"] and r["error"]["code"] == "WORKER_CRASHED" and r["rolled_back_to"] == head
    names = ok(e.scene_query("datablocks"))["result"]["datablocks"].get("objects", {}).get("names", [])
    assert "Ghost" not in names and _at_head(e)


def test_timeout_kills_and_restores_head(fresh_engine):
    e = fresh_engine()
    ok(e.scene_open(new=True))
    head = e.store.head_rev()
    pid = e.client.pid
    t = time.perf_counter()
    r = e.exec_python("import bpy, time\nbpy.data.objects.new('Half', None)\ntime.sleep(60)", timeout_s=2)
    assert not r["ok"] and r["error"]["code"] == "TIMEOUT" and r["rolled_back_to"] == head
    assert time.perf_counter() - t < 10 and _gone(pid) is not None
    assert ok(e.scene_query("objects"))["rev"] == head
    assert e.worker_call("manifest")["manifest"]["objects"] == {} and _at_head(e)


def test_idle_shutdown_and_respawn(fresh_engine):
    e = fresh_engine(idle_s=1.5)
    ok(e.scene_open(new=True))
    ok(e.scene_edit([{"op": "add", "kind": "cube", "name": "Idle"}]))
    pid = e.client.pid
    assert _gone(pid, timeout=8) is not None, "the worker should exit after PLUMB_IDLE_S"
    assert not e.client.alive()
    ok(e.scene_query("datablocks"))
    assert e.client.pid != pid and _at_head(e)


STANDIN = r"""
import sys, threading, time
from plumb_mcp.engine import Engine
e = Engine(scratch_dir=sys.argv[1])
def start():  # like an MCP tool call: a worker thread starts both children and then goes away
    r = e.scene_open(new=True)
    assert r["ok"], r
    assert e.native.call("ping")["pong"]
t = threading.Thread(target=start); t.start(); t.join()
if sys.argv[2] == "busy":  # neither child is reading, so neither sees the EOF of a dead server
    threading.Thread(target=lambda: e.run_python("while True: pass", timeout_s=600), daemon=True).start()
    threading.Thread(target=lambda: e.native.call("sleep", {"s": 600}), daemon=True).start()
time.sleep(2)
print(e.client.proc.poll(), e.native.proc.poll(), e.client.pid, e.native.pid, flush=True)
time.sleep(600)
"""


@pytest.mark.parametrize("state", ["idle", "busy"])
def test_hard_killed_server_leaves_no_blender(tmp_path, state):
    """Kill the server process (TerminateProcess / SIGKILL, no cleanup code runs): the worker and the native helper
    are gone within 5 s, through the Job Object on Windows and procs.watch_parent elsewhere."""
    srv = subprocess.Popen([sys.executable, "-c", STANDIN, str(tmp_path), state], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = srv.stdout.readline().split()
        if line[:2] != ["None", "None"]:
            srv.kill()  # or reading its stderr would wait for it to finish
            pytest.fail(f"the server or a child died on its own: {line} {srv.stderr.read()[-2000:]}")
        bpid, npid = map(int, line[2:])
        assert psutil.Process(bpid).name().lower().startswith("blender")
        if sys.platform == "win32":  # the venv's python.exe is a launcher; the server is its child
            for p in psutil.Process(srv.pid).children():
                p.kill()
        srv.kill()
        took = _gone(bpid)
        assert took is not None, f"Blender {bpid} outlived its server"
        assert _gone(npid) is not None, f"native helper {npid} outlived its server"
        if state == "idle":
            record_timing("orphan_teardown_ms", round(took * 1000, 1))
    finally:
        if srv.poll() is None:
            srv.kill()


def test_captured_operators_survive_op_patching(fresh_engine, tmp_path):
    """Phase 3 will patch bpy.ops._op_create_function for snippet code. Plumb's own persistence uses the
    callables captured at worker start, so it keeps working even when every fresh bpy.ops lookup is blocked."""
    e = fresh_engine()
    ok(e.scene_open(new=True))
    ok(e.scene_edit([{"op": "add", "kind": "cube", "name": "A"}]))
    patch = ("import bpy.ops as o\n"
             "def _blocked(module, func):\n    raise RuntimeError(f'blocked {module}.{func}')\n"
             "o._op_create_function = _blocked")
    ok(e.exec_python(patch))
    r = e.exec_python("import bpy\nbpy.ops.wm.save_as_mainfile(filepath='x.blend')")
    assert not r["ok"] and "blocked wm.save_as_mainfile" in r["error"]["message"]
    ok(e.scene_edit([{"op": "add", "kind": "cube", "name": "B"},
                     {"op": "modifier", "names": ["B"], "action": "add", "type": "BEVEL"},
                     {"op": "modifier", "names": ["B"], "action": "apply", "name": "Bevel"}]))  # snapshot + apply
    ok(e.rev_checkout("r0002", "switch"))  # load
    ok(e.scene_save(str(tmp_path / "out.blend")))  # save_as
    assert (tmp_path / "out.blend").stat().st_size > 0
