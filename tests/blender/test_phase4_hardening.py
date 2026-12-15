"""Phase 4 hardening (PLAN 6.2): every documented error code, Windows teardown edge cases, and a 200-call stability
run over real MCP stdio with bounded RSS and no orphans.

Only bench/results/phase4_timings.json is written here; the Phase 1-3 timing files are never touched.
VRAM_LOW is documented in PLAN 3.1 as an error code, but Plumb raises it as a warning: the render falls back to
CPU and succeeds (worker/render.py). The test asserts that documented behaviour.
"""
import asyncio
import json
import threading
import time

import psutil
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import BLENDER, PLUMB_EXE as EXE, ROOT, ok, record_timing

pytestmark = pytest.mark.blender
TIMINGS4 = ROOT / "bench" / "results" / "phase4_timings.json"


def err(env, code):
    assert not env["ok"], env
    e = env["error"]
    assert e["code"] == code and e["message"] and isinstance(env["ms"], (int, float)), env
    return e


def gone(pid, timeout=10.0):
    deadline = time.time() + timeout
    while True:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.05)


def at_head(e):
    return e.worker_call("manifest")["manifest"] == e.store.manifest(e.store.head_rev())


@pytest.fixture
def scene(fresh_engine):
    e = fresh_engine()
    ok(e.scene_open(new=True))
    ok(e.scene_edit([{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 0.5]},
                     {"op": "add", "kind": "plane", "name": "Ground", "size": 4}]))
    return e


# --------------------------------------------------------------------------- error codes

def test_argument_and_lookup_codes(scene):
    e = err(scene.scene_edit([{"op": "delete", "names": ["Bx"]}]), "NOT_FOUND")
    assert "Box" in e["did_you_mean"]
    err(scene.scene_query("bogus"), "INVALID_ARGS")
    err(scene.scene_edit([{"op": "add", "kind": "cube", "radius_mm": 3}]), "INVALID_ARGS")
    err(scene.rev_checkout("r9999", "rollback"), "NOT_FOUND")


def test_lint_codes_are_pre_exec(scene):
    head = scene.store.head_rev()
    for code, src in (("SYNTAX", "import bpy\ndef (:\n"),
                      ("STALE_API", "import bpy\nbpy.data.objects['Box'].data.use_auto_smooth = True"),
                      ("BLOCKED_OP", "import bpy\nbpy.ops.wm.save_mainfile()")):
        e = err(scene.run_python(src), code)
        assert e["caught_pre_exec"] is True, (code, e)
    assert scene.store.head_rev() == head and at_head(scene)


def test_runtime_codes_roll_back(scene):
    head = scene.store.head_rev()
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].location.z = 3\n"
                         "bpy.context.view_layer.objects.active = bpy.data.objects['Box']\n"
                         "bpy.ops.mesh.subdivide(number_cuts=2)")
    e = err(r, "POLL_FAILED")
    assert e["caught_pre_exec"] is False and r["rolled_back_to"] == head
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].location.x = 9\nraise ValueError('boom')")
    assert "boom" in err(r, "EXEC_ERROR")["message"] and r["rolled_back_to"] == head
    assert scene.store.head_rev() == head and at_head(scene)


def test_shared_data_and_stale_finding(scene):
    ok(scene.scene_edit([{"op": "transform", "names": ["Box"], "scale": [2, 1, 1]},
                         {"op": "duplicate", "names": ["Box"], "linked": True}]))
    dup = [n for n in scene.store.manifest(scene.store.head_rev())["objects"] if n.startswith("Box.")][0]
    err(scene.scene_edit([{"op": "apply_transform", "names": [dup], "scale": True, "single_user": "error"}]),
        "SHARED_DATA")
    old = ok(scene.verify(tier=0))["findings"]
    assert old, "unapplied scale should be a finding"
    ok(scene.scene_edit([{"op": "transform", "names": ["Ground"], "translate": [0, 0, 0]}]))  # HEAD moves on
    err(scene.verify(tier=0, autofix=True, autofix_ids=[old[0]["id"]]), "STALE_FINDING")


def test_timeout_kills_respawns_and_restores(scene):
    head, pid = scene.store.head_rev(), scene.client.pid
    t = time.perf_counter()
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].location.z = 7\nwhile True:\n    pass", timeout_s=2)
    e = err(r, "TIMEOUT")
    assert r["rolled_back_to"] == head and e.get("respawned") is True
    assert time.perf_counter() - t < 30 and gone(pid) and scene.client.pid != pid and at_head(scene)


def test_worker_crashed_mid_exec(scene):
    head, pid = scene.store.head_rev(), scene.client.pid
    threading.Timer(1.0, lambda: psutil.Process(pid).kill()).start()
    r = scene.run_python("import bpy, time\nbpy.data.objects['Box'].location.z = 4\ntime.sleep(20)")
    assert err(r, "WORKER_CRASHED") and r["rolled_back_to"] == head
    assert gone(pid) and at_head(scene)


def test_worker_killed_during_long_render(scene):
    """A Cycles CPU render that would take far longer than the kill delay: the call fails, nothing is left
    behind, and the next call is back at HEAD on a new worker."""
    head, pid = scene.store.head_rev(), scene.client.pid
    threading.Timer(2.0, lambda: psutil.Process(pid).kill()).start()
    t = time.perf_counter()
    r = scene.render_views(kind="final", size=768, samples=4096, views=["iso"], device="cpu")
    assert time.perf_counter() - t < 20, "the render should have been cut short by the kill"
    err(r, "WORKER_CRASHED")
    assert gone(pid)
    q = ok(scene.scene_query("datablocks"))  # respawn + reload HEAD
    assert q["rev"] == head and scene.client.pid != pid and at_head(scene)


def test_vram_low_is_a_warning_with_cpu_fallback(scene, monkeypatch, gpu):
    monkeypatch.setenv("PLUMB_FORCE_FREE_VRAM_MB", "200")
    r = ok(scene.render_views(kind="final", size=64, samples=2, views=["iso"]))
    assert r["result"]["device"] == ("cpu_fallback" if gpu else "cpu")
    assert any(w.startswith("VRAM_LOW" if gpu else "no ") for w in r["warnings"]), r["warnings"]


def test_native_crashed_mid_call(scene, tmp_path):
    ok(scene.scene_edit([{"op": "add", "kind": "uv_sphere", "name": "Dense", "segments": 512, "rings": 256,
                          "location": [3, 0, 1]}]))
    ok(scene.verify(tier=1))  # the helper is up and the geometry cache is warm, so the next call goes native at once
    wpid, npid = scene.client.pid, scene.native.pid
    killer = threading.Timer(1.0, lambda: psutil.Process(npid).kill())
    killer.start()
    # no uv_unwrap: an xatlas-step crash falls back to the worker by design and would not surface the code
    r = scene.mesh_process({"object": "Dense"}, steps=["weld", "clean", "fix_normals", "decimate"],
                           target_tris=40000, export={"path": str(tmp_path / "dense.glb")})
    killer.join()
    e = err(r, "NATIVE_CRASHED")
    assert "stderr_tail" in e and gone(npid)
    assert ok(scene.verify(tier=1))["ran_on"] == "native" and scene.native.pid not in (None, npid)
    assert scene.client.pid == wpid, "a native crash must not touch the Blender worker"


# --------------------------------------------------------------------------- teardown edge cases

def test_polite_stop_falls_back_to_kill_when_worker_ignores_eof(scene):
    """A suspended worker can't see EOF on its socket. stop() waits its timeout, then kills: no orphan."""
    head, pid = scene.store.head_rev(), scene.client.pid
    psutil.Process(pid).suspend()
    t = time.perf_counter()
    scene.client.stop(timeout=2.0)
    took = time.perf_counter() - t
    assert 2.0 <= took < 12, took
    assert gone(pid), "the EOF-ignoring worker outlived stop()"
    assert ok(scene.scene_query("datablocks"))["rev"] == head and scene.client.pid != pid and at_head(scene)
    record_timing("polite_stop_fallback_kill_s", round(took, 2), TIMINGS4)


def test_close_with_both_children_unresponsive(fresh_engine):
    e = fresh_engine()
    ok(e.scene_open(new=True))
    ok(e.scene_edit([{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 0.5]}]))
    ok(e.verify(tier=1))
    wpid, npid = e.client.pid, e.native.pid
    psutil.Process(wpid).suspend()
    psutil.Process(npid).suspend()
    t = time.perf_counter()
    e.close()
    assert gone(wpid) and gone(npid), "close() must take down suspended children"
    record_timing("close_unresponsive_children_s", round(time.perf_counter() - t, 2), TIMINGS4)


# --------------------------------------------------------------------------- stability over stdio

async def _stability(tmp_path):
    params = StdioServerParameters(command=str(EXE), args=[], env={
        "PLUMB_BLENDER": str(BLENDER), "PLUMB_SCRATCH_DIR": str(tmp_path / "scratch"), "PLUMB_IDLE_S": "600"})
    samples, pids, errors, n = [], {}, [], 0

    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        await s.initialize()

        async def call(tool, **args):
            nonlocal n
            r = await s.call_tool(tool, args)
            env = json.loads(r.content[0].text)
            if tool != "status":
                n += 1
                if not env["ok"]:
                    errors.append((tool, env["error"]))
            return env

        await call("scene_open", new=True)
        await call("scene_edit", ops=[{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 0.5]},
                                      {"op": "add", "kind": "uv_sphere", "name": "Ball", "location": [2, 0, 0.5]},
                                      {"op": "add", "kind": "plane", "name": "Ground", "size": 6}])
        for c in range(25):
            start = (await call("rev_log", limit=1))["rev"]
            sign = 1 if c % 2 == 0 else -1
            await call("scene_edit", ops=[{"op": "transform", "names": ["Box"], "translate": [0.01 * sign, 0, 0]}])
            await call("scene_query", section="objects")
            await call("scene_query", section="datablocks")
            await call("verify", tier=1)
            await call("scene_edit", ops=[{"op": "add", "kind": "cube", "name": "Tmp", "location": [0, 3, 0.5]}])
            await call("run_python", code="import bpy\nbpy.data.objects['Tmp'].location.z = 0.6\nresult = 1")
            await call("rev_checkout", target=start, mode="rollback")  # the scene is flat again
            st = (await call("status"))["result"]
            pids = {"server": st["pid"], "worker": st["worker"]["pid"], "native": st["native"]["pid"]}
            rss = {}
            for k, pid in pids.items():
                try:
                    rss[k] = round(psutil.Process(pid).memory_info().rss / 2**20, 1)
                except (psutil.NoSuchProcess, TypeError, ValueError):
                    rss[k] = None
            samples.append({"calls": n, **rss})
    return samples, pids, errors, n


def test_200_mixed_calls_bounded_rss_and_no_orphans(tmp_path):
    assert EXE.is_file(), "pip install -e . first (the plumb-mcp console script)"
    samples, pids, errors, n = asyncio.run(_stability(tmp_path))
    assert not errors, errors[:5]
    assert n >= 200, n
    base, last = samples[2], samples[-1]  # baseline after every call type and both children ran
    growth = {k: round(last[k] / base[k] - 1, 3) for k in ("server", "worker", "native")}
    record_timing("stability_200_calls", {"calls": n, "baseline": base, "final": last, "growth": growth,
                                          "series": samples}, TIMINGS4)
    for k, g in growth.items():
        assert g < 0.25, f"{k} RSS grew {g:.0%} from {base[k]} to {last[k]} MB over {n} calls"
    deadline, alive = time.time() + 15, pids
    while time.time() < deadline:
        alive = {k: p for k, p in pids.items() if p and not gone(p, 0)}
        if not alive:
            break
        time.sleep(0.2)
    assert not alive, f"orphans after the stdio session closed: {alive}"
