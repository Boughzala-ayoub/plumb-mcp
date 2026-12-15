"""Phase 2 native path with a real engine: crash isolation, the S4 cleanup gate graded by bench/checker.py with
no Blender spawned, contact sheets, mesh_process on a scene object, and the server's import footprint."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from conftest import ROOT, TIMINGS2, ok, record_timing
from test_phase2_verify import gt_verify, open_fixture

sys.path.insert(0, str(ROOT / "bench"))
import checker  # noqa: E402

pytestmark = pytest.mark.blender


def test_native_crash_mid_call_keeps_session_and_worker(engine, tmp_path, s4_fixtures):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 0.5]}]))
    ok(engine.verify(tier=1))
    worker_pid, native_pid = engine.client.pid, engine.native.pid
    killer = threading.Timer(1.0, lambda: psutil.Process(native_pid).kill())
    killer.start()
    r = engine.mesh_process(str(s4_fixtures / "statue_messy.glb"), export=str(tmp_path / "x.glb"))
    killer.join()
    assert not r["ok"] and r["error"]["code"] == "NATIVE_CRASHED", r
    assert "stderr_tail" in r["error"] and r["error"]["exit_code"] is not None
    v = ok(engine.verify(tier=1))  # the next native call respawns the helper
    assert v["ran_on"] == "native" and engine.native.pid not in (None, native_pid)
    assert engine.client.pid == worker_pid  # the Blender worker never noticed
    st = ok(engine.status())["result"]
    assert st["native"]["restarts"] == 1 and st["native"]["crashes"] == 1 and st["native"]["embree"] is True
    assert st["worker"]["restarts"] == 0 and st["head"] == engine.store.head_rev()


S4_CASES = [("statue", "glb"), ("torus_knot", "glb"), ("hard_surface", "glb"), ("statue", "ply")]


@pytest.mark.parametrize("name,fmt", S4_CASES)
def test_s4_native_cleanup_passes_checker_without_blender(fresh_engine, s4_fixtures, name, fmt, tmp_path):
    e = fresh_engine()
    gt_path = s4_fixtures / f"{name}.json"
    src = s4_fixtures / f"{name}_messy.{fmt}"
    out = tmp_path / f"{name}_{fmt}_clean.glb"
    before = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "blender.exe"}
    t = time.perf_counter()
    r = ok(e.mesh_process(str(src), export={"path": str(out)}))
    wall = round((time.perf_counter() - t) * 1000, 1)
    after = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "blender.exe"}
    assert e.client.spawns == 0 and e.client.pid is None and not (after - before), "mesh_process started Blender"
    res, st = r["result"], r["result"]["stats"]
    assert r["ran_on"] == "native" and res["worker_calls"] == 0 and not res["worker_fallback"]
    assert st["watertight"] and st["tris"] <= 20000 and st["components"] == 1
    assert st["uv_overlap_ratio"] < 0.01 and st["uv_out_of_unit_ratio"] <= 0.01
    true = _true_hausdorff(out, gt_path)  # exact point-to-surface, both ways, against the clean source
    assert true["ratio"] <= 0.01, true
    c = checker.check_s4(out, gt_path)
    record_timing(f"s4_{name}_{fmt}", {"wall_ms": wall, "steps_ms": {s["step"]: s["ms"] for s in res["steps"]},
                                       "stats": {k: st[k] for k in ("tris", "watertight", "hausdorff_ratio",
                                                                    "uv_overlap_ratio")},
                                       "true_hausdorff_vs_clean": true, "checker": c["assertions"],
                                       "checker_details": {k: c["details"][k] for k in ("tris", "hausdorff_ratio",
                                                                                        "uv")}}, TIMINGS2)
    assert c["passed"], json.dumps(c, indent=1)


def _true_hausdorff(out_glb, gt_path):
    import numpy as np
    import trimesh
    gt = json.loads(Path(gt_path).read_text())
    a = trimesh.load(str(out_glb), force="mesh", process=False)
    b = trimesh.load(gt["clean_glb"], force="mesh", process=False)
    d = max(b.nearest.on_surface(a.sample(20000))[1].max(), a.nearest.on_surface(b.sample(20000))[1].max())
    return {"mm": round(float(d) * 1000, 3), "ratio": round(float(d) / gt["target_spec"]["bbox_diag"], 6)}


def _checker_noise_floor(gt_path):
    import numpy as np
    import trimesh
    gt = json.loads(Path(gt_path).read_text())
    m = trimesh.load(gt["clean_glb"], force="mesh", process=False)
    v, f = np.asarray(m.vertices), np.asarray(m.faces)
    return {"clean_vs_clean_mm": round(checker.symmetric_hausdorff(v, f, v, f) * 1000, 2),
            "limit_mm": round(gt["target_spec"]["bbox_diag"] * gt["target_spec"]["max_hausdorff_ratio"] * 1000, 2)}


def test_contact_sheet_five_passes_with_findings(engine, s2_fixtures, tmp_path):
    gt = open_fixture(engine, s2_fixtures, "defect_combined", tmp_path)
    v = gt_verify(engine, gt)
    t = time.perf_counter()
    r = ok(engine.render_views(kind="contact_sheet", views=["front", "right", "top", "iso"],
                               passes=["clay", "wire", "normal", "depth", "id"], size=512, overlay_findings=True,
                               inline=True, max_inline_px=768))
    ms = round((time.perf_counter() - t) * 1000, 1)
    res = r["result"]
    assert r["ran_on"] == "native" and res["device"] == "cpu_embree" and res["vram_delta_mb"] == 0
    assert res["grid"] == [4, 5] and res["findings_overlaid"] == len(v["findings"]) and res["markers"] > 0
    p = Path(res["path"])
    assert p.parent == engine.store.root / "tmp" and p.suffix == ".png"
    c = checker.check_s5_image(p, expected_size=(5 * 512, 4 * 512))
    assert c["passed"], c
    assert max(res["inline_image"]["size"]) <= 768
    from PIL import Image
    import numpy as np
    im = np.asarray(Image.open(p).convert("RGB")).reshape(4, 512, 5, 512, 3)
    for row in range(4):
        cells = [im[row, :, col].astype(int) for col in range(5)]
        assert all(c.std() > 5 for c in cells)  # every pass has content
        assert all(np.abs(cells[i] - cells[j]).mean() > 3 for i in range(5) for j in range(i + 1, 5))  # and differs
    record_timing("contact_sheet_defect_combined", {"ms": ms, "native_ms": res["ms"], "size": 512, "views": 4,
                                                    "passes": 5, "tris": res["tris"], "markers": res["markers"]},
                  TIMINGS2)


def test_contact_sheet_honors_out_dir(engine, tmp_path):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 0.5]}]))
    out_dir = tmp_path / "custom_sheets" / "nested"
    r = ok(engine.render_views(kind="contact_sheet", views=["iso"], passes=["clay"], size=128,
                               overlay_findings=False, out_dir=str(out_dir)))
    p = Path(r["result"]["path"])
    assert p.parent == out_dir.resolve() and p.is_file() and p.suffix == ".png"


def test_mesh_process_object_writes_back_one_revision(engine, tmp_path):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "uv_sphere", "name": "Ball", "segments": 128, "rings": 64,
                           "location": [0, 0, 0.5]},
                          {"op": "modifier", "names": ["Ball"], "action": "add", "type": "SUBSURF",
                           "props": {"levels": 1}},
                          {"op": "material", "names": ["Ball"], "material": "Red", "base_color": [1, 0, 0]}]))
    head = engine.store.head_rev()
    tris0 = engine.store.manifest(head)["objects"]["Ball"]["tris"]
    r = ok(engine.mesh_process({"object": "Ball"}, steps=["decimate", "manifold_check", "uv_unwrap"],
                               target_tris=5000))
    res = r["result"]
    o = engine.store.manifest(r["rev"])["objects"]["Ball"]
    assert res["committed"] == r["rev"] != head and r["diff"]["changed"]["Ball"]
    assert tris0 > 5000 >= o["tris"] and o["modifiers"] == [] and o["materials"] == ["Red"]
    assert res["stats"]["watertight"] and res["stats"]["uv_overlap_ratio"] < 0.01
    assert any("baked" in w for w in r["warnings"])
    v = ok(engine.verify(tier=1))
    assert not [f for f in v["findings"] if f["objects"] == ["Ball"] and f["check"] in ("manifold", "uv", "normals")]


def test_server_process_never_loads_native_wheels(blender_exe, s4_fixtures, tmp_path):
    """Real use in a fresh server process: a native mesh_process on a file, then verify on a scene."""
    code = f"""
import json, sys
from plumb_mcp.engine import Engine
e = Engine(blender={str(blender_exe)!r}, scratch_dir={str(tmp_path / 'scr')!r})
try:
    r = e.mesh_process({str(s4_fixtures / 'torus_knot_messy.ply')!r}, steps=["weld", "clean", "manifold_check"])
    assert r["ok"], r
    assert e.scene_open(new=True)["ok"] and e.scene_edit([{{"op": "add", "kind": "cube"}}])["ok"]
    assert e.verify(tier=1)["ok"] and e.render_views(size=64)["ok"]
finally:
    e.close()
banned = {("numpy", "scipy", "trimesh", "manifold3d", "fast_simplification", "xatlas", "embreex", "rtree", "PIL")!r}
print(json.dumps(sorted(m for m in sys.modules if m.split(".")[0] in banned)))
"""
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-2000:]
    assert json.loads(p.stdout.strip().splitlines()[-1]) == []


def _icosphere_glb(path, subdivisions):
    import trimesh
    trimesh.creation.icosphere(subdivisions=subdivisions).export(str(path))
    return path


def test_xatlas_crash_recovers_with_worker_smart_project(fresh_engine, tmp_path, monkeypatch):
    """xatlas 0.0.11 segfaults on the regular 81,920-tri icosphere (Phase 0, still true). The pre-UV mesh is on
    disk before xatlas runs, so the server falls back to smart_project in the worker and loses no step."""
    import plumb_mcp.engine as E
    monkeypatch.setattr(E, "XATLAS_MAX_TRIS", 200000)  # let xatlas try the crashing input
    e = fresh_engine()
    src = _icosphere_glb(tmp_path / "ico6.glb", 6)
    r = ok(e.mesh_process(str(src), steps=["weld", "manifold_check", "uv_unwrap"], export=str(tmp_path / "o.glb")))
    res = r["result"]
    assert res["fallbacks"] and res["fallbacks"][0]["path"] == "worker_smart_project"
    assert "xatlas crashed" in res["fallbacks"][0]["why"], res["fallbacks"]
    assert [s["step"] for s in res["steps"]] == ["load", "weld", "manifold_check", "uv_unwrap"]
    st = res["stats"]
    assert st["tris"] == 81920 and st["watertight"] and st["uv_overlap_ratio"] < 0.01
    assert e.native.info()["crashes"] == 1 and r["ran_on"] == "worker"
    record_timing("xatlas_crash_fallback_ico6", {"ms": r["ms"], "smart_project_ms": res["steps"][-1]["ms"]},
                  TIMINGS2)


def test_uv_above_xatlas_cap_goes_to_worker(fresh_engine, tmp_path, monkeypatch):
    import plumb_mcp.engine as E
    monkeypatch.setattr(E, "XATLAS_MAX_TRIS", 1000)
    e = fresh_engine()
    r = ok(e.mesh_process(str(_icosphere_glb(tmp_path / "ico4.glb", 4)), steps=["weld", "uv_unwrap"]))
    fb = r["result"]["fallbacks"]
    assert fb and "PLUMB_XATLAS_MAX_TRIS=1000" in fb[0]["why"] and e.native.info()["crashes"] == 0
    assert r["result"]["stats"]["uv_overlap_ratio"] < 0.01


def test_mesh_process_file_add_to_scene(engine, tmp_path):
    ok(engine.scene_open(new=True))
    head = engine.store.head_rev()
    src = _icosphere_glb(tmp_path / "ico3.glb", 3)
    r = ok(engine.mesh_process(str(src), steps=["weld", "manifold_check", "uv_unwrap"],
                               add_to_scene={"name": "Ico", "location": [0, 0, 1]}))
    assert r["rev"] != head and r["diff"]["added"] == ["Ico"]
    o = engine.store.manifest(r["rev"])["objects"]["Ico"]
    assert o["tris"] == 1280 and o["location"] == [0, 0, 1]
    v = ok(engine.verify(tier=1, checks=["manifold", "normals", "uv"]))
    assert v["findings"] == []
