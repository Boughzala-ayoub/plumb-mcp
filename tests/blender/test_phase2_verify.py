"""Phase 2 verifier on Antigravity's S2 fixtures (dev seed 1): recall, false positives, autofix graded by
bench/checker.py, the local-space geometry cache, stale finding ids and the warm Tier 1 timing gate."""
import json
import shutil
import statistics
import sys
import time

import numpy as np
import pytest

from conftest import ROOT, TIMINGS2, ok, record_timing

sys.path.insert(0, str(ROOT / "bench"))
import checker  # noqa: E402  (Antigravity's independent checker; imports nothing from plumb_mcp)

pytestmark = pytest.mark.blender

DEFECTS = ["defect_floating", "defect_interpenetration", "defect_unapplied_scale", "defect_inverted_normals",
           "defect_non_manifold_hole", "defect_asymmetry", "defect_uv_overlap", "defect_tri_budget",
           "defect_combined", "defect_floated_inset_support", "defect_floating_group"]
CLEAN = ["clean_simple", "clean_stacked_mini", "clean_symmetric", "clean_inset_tabletop", "clean_pedestal_box"]


def open_fixture(engine, s2, name, tmp_path):
    """A private copy: scene_open writes <name>.plumb next to the .blend."""
    dst = tmp_path / name
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy(s2 / f"{name}.blend", dst / f"{name}.blend")
    ok(engine.scene_open(path=str(dst / f"{name}.blend")))
    return json.loads((s2 / f"{name}.json").read_text(encoding="utf-8"))


def gt_verify(engine, gt, **kw):
    return ok(engine.verify(tier=1, budgets=gt["budgets"], symmetry=gt["symmetry"], ground_z=gt["ground_z"], **kw))


def matches(f, d):
    return f["check"] == d["check"] and set(d["objects"]) <= set(f["objects"])


@pytest.mark.parametrize("name", DEFECTS + CLEAN)
def test_s2_recall_and_no_false_positives(engine, s2_fixtures, name, tmp_path):
    gt = open_fixture(engine, s2_fixtures, name, tmp_path)
    found = gt_verify(engine, gt)["findings"]
    if gt["is_clean_control"]:
        assert found == [], f"false positives on {name}: {[f['message'] for f in found]}"
        return
    for d in gt["expected_defects"]:
        hit = [f for f in found if matches(f, d)]
        assert hit, f"missed {d} in {name}: {[f['message'] for f in found]}"
        m = hit[0]["measure"]
        if d["check"] == "ground_contact":
            assert m["kind"] == "floating" and m["gap_mm"] == pytest.approx(d["gap_mm"], abs=0.5), m
            if d.get("support_expected") == "legs_not_floor":
                assert m["support"].startswith("InsetTable_Leg"), m  # ~30 mm to the legs, never 750 mm to the floor
        if d["check"] == "interpenetration":
            assert m["depth_mm"] == pytest.approx(d["depth_mm"], abs=0.5) and m["exact"], m
        if d["check"] == "symmetry":
            assert hit[0]["fix"] is None and "+to-" in hit[0]["message"] and "-to+" in hit[0]["message"]
    extra = [f for f in found if not any(matches(f, d) for d in gt["expected_defects"])]
    assert not extra, f"unexpected findings on {name}: {[f['message'] for f in extra]}"


@pytest.mark.parametrize("name", ["defect_combined", "defect_floated_inset_support", "defect_floating_group"])
def test_autofix_passes_independent_checker(engine, s2_fixtures, name, tmp_path):
    gt = open_fixture(engine, s2_fixtures, name, tmp_path)
    v = gt_verify(engine, gt)
    review = [f["id"] for f in v["findings"] if f["fix_safety"] == "review"]
    t = time.perf_counter()
    r = gt_verify(engine, gt, autofix=True, autofix_ids=review)
    ms = round((time.perf_counter() - t) * 1000, 1)
    res = r["result"]
    assert set(res["applied"]) == {f["id"] for f in v["findings"] if f["fix"]}
    assert r["rev"] != v["rev"] and res["autofix"]["rev"] == r["rev"]
    left = [f for f in res["after"] if f["check"] != "symmetry"]  # asymmetry is detect-only (S2)
    assert not left, [f["message"] for f in left]
    out = tmp_path / f"{name}_fixed.blend"
    ok(engine.scene_save(path=str(out)))
    c = checker.check_s2(out, s2_fixtures / f"{name}.json")
    assert c["passed"], json.dumps(c, indent=1)
    if name == "defect_floated_inset_support":  # it landed on the legs, not on the floor
        top = engine.store.manifest(engine.store.head_rev())["objects"]["InsetTable_Top"]
        assert top["aabb"][0][2] == pytest.approx(0.70, abs=1e-5)
    record_timing(f"autofix_{name}", {"autofix_ms": ms, "applied": len(res["applied"]),
                                      "checker_assertions": c["assertions"]}, TIMINGS2)


def test_warm_tier1_verify_on_combined_under_2s(engine, s2_fixtures, tmp_path):
    gt = open_fixture(engine, s2_fixtures, "defect_combined", tmp_path)
    t = time.perf_counter()
    cold = gt_verify(engine, gt)
    cold_ms = (time.perf_counter() - t) * 1000
    assert cold["result"]["geometry"]["exported"] == 14
    warm = []
    for _ in range(5):
        t = time.perf_counter()
        r = gt_verify(engine, gt)
        warm.append((time.perf_counter() - t) * 1000)
        assert r["result"]["geometry"] == {"objects": 14, "exported": 0, "cached": 14, "uncacheable": 0}
    tris = sum(o["tris"] for o in engine.store.manifest(r["rev"])["objects"].values())
    record_timing("verify_tier1_defect_combined", {
        "tris": tris, "cold_ms": round(cold_ms, 1), "cold_native_ms": cold["result"]["native_ms"],
        "warm_ms": [round(x, 1) for x in warm], "warm_p50_ms": round(statistics.median(warm), 1),
        "gate_ms": 2000}, TIMINGS2)
    assert statistics.median(warm) <= 2000


def test_pure_transform_autofix_then_verify_makes_no_worker_call(engine, s2_fixtures, tmp_path):
    gt = open_fixture(engine, s2_fixtures, "defect_floating", tmp_path)
    first = gt_verify(engine, gt)
    assert first["result"]["geometry"]["exported"] == 3
    r = gt_verify(engine, gt, autofix=True)  # the floating fix is safe and a pure transform
    assert r["result"]["applied"] and r["result"]["after"] == []
    assert r["result"]["geometry_after"]["exported"] == 0
    calls = dict(engine.client.method_counts)
    again = gt_verify(engine, gt)
    assert dict(engine.client.method_counts) == calls, "verify after a pure transform called the worker"
    assert again["findings"] == [] and again["ran_on"] == "native"


def test_external_reference_modifier_skips_cache(engine, tmp_path):
    """A Boolean's result depends on its cutter's transform, which no cache key covers: it re-exports."""
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "cube", "name": "Base", "size": 1.0, "location": [0, 0, 0.5]},
        {"op": "add", "kind": "cube", "name": "Cutter", "size": 0.6, "location": [0.5, 0.5, 1.0]},
        {"op": "add", "kind": "cube", "name": "Plain", "size": 0.5, "location": [3, 0, 0.25]},
        {"op": "modifier", "names": ["Base"], "action": "add", "type": "BOOLEAN",
         "props": {"object": "Cutter", "operation": "DIFFERENCE"}}]))
    objs = engine.store.manifest(engine.store.head_rev())["objects"]
    assert objs["Base"]["geom_external"] is True and objs["Plain"]["geom_external"] is False

    def load(items):
        out = {}
        for it in items:
            with np.load(it["npz"]) as d:
                out[it["name"]] = (it["npz"], d["V"].copy())
        return out
    items, geo, _ = engine._geometry()
    a = load(items)
    assert geo["uncacheable"] == 1
    n0 = engine.client.method_counts["export_geometry"]
    ok(engine.scene_edit([{"op": "transform", "names": ["Cutter"], "translate": [-0.3, -0.3, 0]},
                          {"op": "transform", "names": ["Plain"], "translate": [0, 1, 0]}]))
    items, geo, _ = engine._geometry()
    b = load(items)
    assert engine.client.method_counts["export_geometry"] == n0 + 1 and geo["exported"] == 1  # Base only
    assert b["Plain"][0] == a["Plain"][0]  # a pure transform reuses the cached file
    assert b["Base"][0] != a["Base"][0]
    tris = engine.store.manifest(engine.store.head_rev())["objects"]["Base"]["tris"]
    assert not np.array_equal(np.sort(a["Base"][1], 0), np.sort(b["Base"][1], 0))  # fresh cut, not stale
    assert len(b["Base"][1]) > 0 and tris > 12


def test_stale_and_unknown_finding_ids(engine, s2_fixtures, tmp_path):
    gt = open_fixture(engine, s2_fixtures, "defect_interpenetration", tmp_path)
    v = gt_verify(engine, gt)
    fid = v["findings"][0]["id"]
    assert fid.startswith(v["rev"] + ":F")
    ok(engine.scene_edit([{"op": "transform", "names": ["Floor"], "translate": [0, 0, 0]}]))
    r = engine.verify(tier=1, autofix=True, autofix_ids=[fid])
    assert not r["ok"] and r["error"]["code"] == "STALE_FINDING" and "re-run verify" in r["error"]["hint"]
    head = engine.store.head_rev()
    r = engine.verify(tier=1, autofix=True, autofix_ids=[f"{head}:F99"])
    assert not r["ok"] and r["error"]["code"] == "NOT_FOUND"
    r = engine.verify(tier=1, checks=["interpenetrashun"])
    assert not r["ok"] and r["error"]["did_you_mean"] == ["interpenetration"]
    assert engine.store.head_rev() == head  # nothing was committed by any of these


def test_tier0_only_runs_on_the_server(engine, s2_fixtures, tmp_path):
    gt = open_fixture(engine, s2_fixtures, "defect_floating_group", tmp_path)
    calls = sum(engine.native.method_counts.values())
    r = ok(engine.verify(tier=0, budgets=gt["budgets"]))
    assert r["ran_on"] == "server" and sum(engine.native.method_counts.values()) == calls
    assert {f["check"] for f in r["findings"]} == {"aabb_ground"}
    assert set().union(*(f["objects"] for f in r["findings"])) == {
        "FloatChair_Back", "FloatChair_Leg_BL", "FloatChair_Leg_BR", "FloatChair_Leg_FL", "FloatChair_Leg_FR",
        "FloatChair_Seat"}


def test_clearance_sinking_and_non_manifold_inside_test(engine):
    """Paths the S2 fixtures never take: clearance (exact on certified pairs, an upper bound otherwise),
    sinking, and interpenetration of an open mesh through the Embree inside test."""
    ok(engine.scene_open(new=True))
    box = lambda n, x, z=0.25: {"op": "add", "kind": "cube", "name": n, "size": 0.5, "location": [x, 0, z]}  # noqa
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "Sunk", "size": 1.0, "location": [0, 0, 0.3]},
                          box("A", 3.0), box("B", 3.505), box("OpenBox", 6.0), box("C", 6.505),
                          box("OpenPen", 9.0), box("D", 9.45)]))
    ok(engine.exec_python(
        "import bmesh\n"
        "for n in ('OpenBox', 'OpenPen'):\n"
        "    me = bpy.data.objects[n].data\n"
        "    bm = bmesh.new(); bm.from_mesh(me)\n"
        "    top = [f for f in bm.faces if f.normal.z > 0.9]\n"
        "    bmesh.ops.delete(bm, geom=top, context='FACES_ONLY'); bm.to_mesh(me); bm.free()\n"))
    v = ok(engine.verify(tier=1, tolerances={"clearance_mm": 10}))
    by = {}
    for f in v["findings"]:
        by.setdefault(f["check"], []).append(f)
    sink = [f for f in by["ground_contact"] if f["objects"] == ["Sunk"]][0]
    assert sink["measure"]["kind"] == "sinking" and sink["measure"]["depth_mm"] == pytest.approx(200, abs=0.01)
    assert sink["fix_safety"] == "safe" and sink["fix"]["args"]["ops"][0]["translate"][2] == pytest.approx(0.2)
    cl = {tuple(f["objects"]): f["measure"] for f in by["clearance"]}
    assert cl[("A", "B")]["exact"] and cl[("A", "B")]["gap_mm"] == pytest.approx(5.0, abs=0.01)
    assert cl[("C", "OpenBox")]["is_upper_bound"] and cl[("C", "OpenBox")]["gap_mm"] == pytest.approx(5.0, abs=0.1)
    pen = [f for f in by["interpenetration"] if f["objects"] == ["D", "OpenPen"]][0]["measure"]
    assert pen["exact"] is False and pen["volume_cm3"] is None and pen["axis"].endswith("x")
    assert pen["depth_mm"] == pytest.approx(50, abs=2)
    assert {tuple(f["objects"]) for f in by["manifold"]} == {("OpenBox",), ("OpenPen",)}


def test_worker_decimate_fallback_npz_op(engine, tmp_path):
    import trimesh
    s = trimesh.creation.icosphere(subdivisions=4)
    np.savez(tmp_path / "in.npz", V=s.vertices.astype(np.float32), F=s.faces.astype(np.int32),
             UV=np.zeros((0, 3, 2), np.float32))
    ok(engine.scene_open(new=True))
    before = engine.store.manifest(engine.store.head_rev())
    r = engine.worker_call("npz_op", {"op": "decimate", "in": str(tmp_path / "in.npz"),
                                      "out": str(tmp_path / "out.npz"), "ratio": 0.25})
    assert 0.2 * 5120 <= r["tris"] <= 0.3 * 5120
    with np.load(tmp_path / "out.npz") as d:
        assert d["F"].shape == (r["tris"], 3)
    assert engine.worker_call("manifest")["manifest"] == before  # the throwaway object left no trace
