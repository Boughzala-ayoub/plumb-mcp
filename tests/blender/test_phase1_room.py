"""The 70-object parametric room in one scene_edit batch, its manifest cost, and the revision round trip.

test_room_builds_in_one_batch checks the builder's room directly (exact bounds, triangle counts, supports);
test_room_passes_independent_checker grades it and Antigravity's S1 room with bench/checker.py.
"""
import statistics
import time

import pytest

from conftest import ok, record_timing
from plumb_mcp import manifest as M

pytestmark = pytest.mark.blender

CUBE_TRIS, CYL_TRIS, CONE_TRIS = 12, 124, 62  # 32 segments: n-gon caps triangulate to 30 tris each


def box(name, dims, center, mat):
    return [{"op": "add", "kind": "cube", "name": name, "dims": dims, "location": center},
            {"op": "material", "names": [name], "material": mat}]


def room_ops():
    """Returns (ops, expected {name: (aabb_min, aabb_max, tris)}). Every piece rests exactly on its support."""
    ops, exp = [], {}

    def add(name, dims, center, mat, kind="cube", tris=CUBE_TRIS):
        if kind == "cube":
            ops.extend(box(name, dims, center, mat))
        else:
            ops.append({"op": "add", "kind": kind, "name": name, "dims": dims, "location": center})
            ops.append({"op": "material", "names": [name], "material": mat})
        exp[name] = ([c - d / 2 for c, d in zip(center, dims)], [c + d / 2 for c, d in zip(center, dims)], tris)

    mats = [{"op": "material", "material": n, "base_color": c, "roughness": r} for n, c, r in (
        ("Floor", [0.35, 0.25, 0.18], 0.6), ("Wall", [0.9, 0.9, 0.85], 0.9), ("Wood", [0.55, 0.36, 0.2], 0.5),
        ("Fabric", [0.2, 0.3, 0.6], 0.95), ("Metal", [0.8, 0.8, 0.82], 0.25))]
    ops.extend(mats)
    add("Floor", [10, 8, 0.1], [0, 0, -0.05], "Floor")
    for name, dims, c in (("Wall.N", [10, 0.2, 3], [0, 4.1, 1.5]), ("Wall.S", [10, 0.2, 3], [0, -4.1, 1.5]),
                          ("Wall.E", [0.2, 8, 3], [5.1, 0, 1.5]), ("Wall.W", [0.2, 8, 3], [-5.1, 0, 1.5])):
        add(name, dims, c, "Wall")
    leg_h, top_t = 0.72, 0.04
    for t, (tx, ty) in enumerate(((-2.5, 1.5), (0.0, 1.5), (2.5, 1.5))):
        add(f"Table{t}.Top", [1.6, 0.9, top_t], [tx, ty, leg_h + top_t / 2], "Wood")
        for k, (sx, sy) in enumerate(((-1, -1), (-1, 1), (1, -1), (1, 1))):
            add(f"Table{t}.Leg{k}", [0.06, 0.06, leg_h], [tx + sx * 0.7, ty + sy * 0.35, leg_h / 2], "Wood")
    seat_h, seat_t = 0.45, 0.05
    for c, (cx, cy) in enumerate(((-3.0, 0.6), (-2.0, 0.6), (-0.5, 0.6), (0.5, 0.6), (2.0, 0.6), (3.0, 0.6))):
        add(f"Chair{c}.Seat", [0.45, 0.45, seat_t], [cx, cy, seat_h + seat_t / 2], "Fabric")
        add(f"Chair{c}.Back", [0.45, 0.05, 0.5], [cx, cy - 0.2, seat_h + seat_t + 0.25], "Fabric")
        for k, (sx, sy) in enumerate(((-1, -1), (-1, 1), (1, -1), (1, 1))):
            add(f"Chair{c}.Leg{k}", [0.04, 0.04, seat_h], [cx + sx * 0.2, cy + sy * 0.2, seat_h / 2], "Metal")
    for s, sx in enumerate((-4.0, 4.0)):
        add(f"Shelf{s}", [0.9, 0.35, 1.8], [sx, -3.5, 0.9], "Wood")
        for b in range(3):
            add(f"Shelf{s}.Book{b}", [0.06, 0.25, 0.3], [sx - 0.3 + b * 0.2, -3.5, 1.8 + 0.15], "Fabric")
    for lamp, lx in enumerate((-2.0, 2.0)):  # on Table0 and Table2
        add(f"Lamp{lamp}.Base", [0.15, 0.15, 0.4], [lx, 1.5, leg_h + top_t + 0.2], "Metal", "cylinder", CYL_TRIS)
        add(f"Lamp{lamp}.Shade", [0.3, 0.3, 0.25], [lx, 1.5, leg_h + top_t + 0.4 + 0.125], "Fabric", "cone",
            CONE_TRIS)
    ops.append({"op": "add", "kind": "camera", "name": "Cam", "location": [0, -7.5, 1.6],
                "rotation_deg": [80, 0, 0], "lens": 28})
    ops.append({"op": "add", "kind": "light", "name": "Sun", "light_type": "SUN", "location": [0, 0, 5],
                "energy": 3.0})
    return ops, exp


def test_room_builds_in_one_batch(engine):
    ok(engine.scene_open(new=True))
    ops, exp = room_ops()
    t = time.perf_counter()
    r = ok(engine.scene_edit(ops))
    batch_ms = (time.perf_counter() - t) * 1000
    assert r["rev"] == "r0002" and len(engine.store.entries) == 2, "one batch, one revision"
    objs = engine.store.manifest("r0002")["objects"]
    assert len(objs) == 70 and len(exp) == 68
    assert sorted(r["diff"]["added"]) == sorted(objs)
    for name, (lo, hi, tris) in exp.items():
        o = objs[name]
        assert o["scale"] == [1.0, 1.0, 1.0] and o["rotation_deg"] == [0.0, 0.0, 0.0], name
        assert o["tris"] == tris, (name, o["tris"])
        for a, b in zip(o["aabb"][0] + o["aabb"][1], lo + hi):
            assert abs(a - b) < 1e-6, (name, o["aabb"], lo, hi)
        assert o["materials"] and o["data_users"] == 1
    assert objs["Cam"]["type"] == "CAMERA" and objs["Sun"]["type"] == "LIGHT"
    # supports: every leg stands on the floor, tops sit on legs, books on shelves, lamps on a table
    bottom = lambda n: objs[n]["aabb"][0][2]  # noqa: E731
    top = lambda n: objs[n]["aabb"][1][2]  # noqa: E731
    assert abs(top("Floor")) < 1e-9
    grounded = [n for n in objs if ".Leg" in n or n.startswith("Wall.") or n in ("Shelf0", "Shelf1")]
    assert len(grounded) == 12 + 24 + 4 + 2
    assert all(abs(bottom(n)) < 1e-6 for n in grounded)
    for t in range(3):
        assert all(abs(bottom(f"Table{t}.Top") - top(f"Table{t}.Leg{k}")) < 1e-6 for k in range(4))
    for c in range(6):
        assert abs(bottom(f"Chair{c}.Seat") - top(f"Chair{c}.Leg0")) < 1e-6
        assert abs(bottom(f"Chair{c}.Back") - top(f"Chair{c}.Seat")) < 1e-6
    for s in range(2):
        assert all(abs(bottom(f"Shelf{s}.Book{b}") - top(f"Shelf{s}")) < 1e-6 for b in range(3))
    for lamp, t in ((0, 0), (1, 2)):
        base, table = objs[f"Lamp{lamp}.Base"]["aabb"], objs[f"Table{t}.Top"]["aabb"]
        assert all(table[0][i] <= base[0][i] and base[1][i] <= table[1][i] for i in (0, 1)), "inside the top"
        assert abs(bottom(f"Lamp{lamp}.Base") - top(f"Table{t}.Top")) < 1e-6
        assert abs(bottom(f"Lamp{lamp}.Shade") - top(f"Lamp{lamp}.Base")) < 1e-6
    q = ok(engine.scene_query("objects", names=["Table1.Top"], fields=["aabb", "tris"]))
    assert q["ran_on"] == "server" and q["result"]["objects"][0]["tris"] == 12
    assert set(engine.store.manifest("r0002")["datablocks"]["materials"]) == {"Floor", "Wall", "Wood", "Fabric",
                                                                              "Metal"}
    # manifest cost on the 70-object room: warm repeats of the full B1 manifest
    timings = [engine.worker_call("manifest")["timing"] for _ in range(20)]
    med = {k: round(statistics.median(t[k] for t in timings), 3) for k in timings[0]}
    snaps = [engine.worker_call("snapshot", {"path": str(engine.store.root / "tmp" / f"s{i}.blend")})["ms"]
             for i in range(10)]
    record_timing("room70", {"batch_ops": len(ops), "scene_edit_ms": round(batch_ms, 1),
                             "commit_manifest_timing_ms": r["result"]["timing"], "manifest_median_ms": med,
                             "snapshot_median_ms": round(statistics.median(snaps), 2),
                             "tris": M.counts(engine.store.manifest("r0002"))["tris"]})


def _by_path(name, rel):
    import importlib.util
    from conftest import ROOT
    s = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(s)
    s.loader.exec_module(mod)
    return mod


def s1_ops(spec):
    """Antigravity's S1 room (tests/fixtures, seed 1) rebuilt from its spec alone, as one scene_edit batch."""
    ops = [{"op": "material", "material": m} for m in sorted({p["material"] for p in spec["parts"]})]
    for p in spec["parts"]:
        if p["kind"] == "box":
            ops.append({"op": "add", "kind": "cube", "name": p["name"], "dims": p["dims"], "location": p["location"]})
        else:
            ops.append({"op": "add", "kind": "cylinder", "name": p["name"], "radius": p["dims"][0],
                        "depth": p["dims"][1], "segments": 24, "location": p["location"]})
        ops.append({"op": "material", "names": [p["name"]], "material": p["material"]})
    for n in spec["non_mesh"]:
        op = {"op": "add", "kind": n["type"].lower(), "name": n["name"], "location": n["location"]}
        op.update({k: n[k] for k in ("rotation_deg", "light_type", "energy") if k in n})
        ops.append(op)
    return ops


@pytest.mark.parametrize("room", ["antigravity_s1", "builder_room"])
def test_room_passes_independent_checker(engine, tmp_path, room):
    """PLAN Phase 1 gate: the room builds in one scene_edit batch and passes bench/checker.py check_s1 (imports
    nothing from plumb_mcp) in a fresh Blender. antigravity_s1 is graded against Antigravity's own spec. For
    builder_room the spec comes from room_ops(), so only interpenetration and grounding are independent there."""
    import json
    if room == "antigravity_s1":
        _by_path("gen_fixtures", "tests/fixtures/gen_fixtures.py").generate_all(tmp_path / "fx", 1, {"s1"})
        spec_path = tmp_path / "fx" / "s1_spec.json"
        ops = s1_ops(json.loads(spec_path.read_text()))
    else:
        ops, exp = room_ops()
        spec_path = tmp_path / "room_spec.json"
        spec_path.write_text(json.dumps({"object_count": 70, "ground_z": 0.0, "parts": [
            {"name": n, "world_aabb": [lo, hi]} for n, (lo, hi, _) in exp.items()]}))
    ok(engine.scene_open(new=True))
    r = ok(engine.scene_edit(ops))
    assert r["rev"] == "r0002" and len(engine.store.manifest("r0002")["objects"]) == 70
    out = tmp_path / "room.blend"
    ok(engine.scene_save(str(out)))
    t = time.perf_counter()
    res = _by_path("bench_checker", "bench/checker.py").check_s1(out, spec_path)
    record_timing(f"checker_s1_{room}", {"passed": res["passed"], "assertions": res["assertions"], "batch_ops": len(ops),
                                         "checker_ms": round((time.perf_counter() - t) * 1000)})
    assert res["passed"], json.dumps(res, indent=1)


def test_revision_round_trip_restores_manifest_exactly(engine):
    """Edit the room, roll back, and the reloaded scene's manifest (every hash and digest) equals the stored one;
    the same holds after a worker respawn."""
    if engine.store is None or len(engine.store.manifest(engine.store.head_rev())["objects"]) != 70:
        ok(engine.scene_open(new=True))
        ok(engine.scene_edit(room_ops()[0]))
    room = engine.store.head_rev()
    before = engine.store.manifest(room)
    ok(engine.scene_edit([
        {"op": "transform", "names": ["Chair0.Seat"], "translate": [0, 0.1, 0]},
        {"op": "material", "material": "Wood", "base_color": [1, 0, 0]},
        {"op": "delete", "names": ["Shelf1.Book2"]},
        {"op": "shade", "names": ["Lamp0.Shade"], "mode": "auto", "angle_deg": 40},
        {"op": "rename", "names": ["Sun"], "new_names": ["Key"]}]))
    edited = engine.store.head_rev()
    d = M.diff(before, engine.store.manifest(edited))
    assert d["removed"] == ["Shelf1.Book2", "Sun"] and d["added"] == ["Key"]
    assert d["datablocks"]["materials"]["changed"] == ["Wood"] and "Lamp0.Shade" in d["changed"]
    ok(engine.rev_checkout(room, "rollback"))
    live = engine.worker_call("manifest")["manifest"]
    assert M.diff(before, live) == {} and live == before
    ok(engine.rev_checkout(edited, "switch"))
    assert engine.worker_call("manifest")["manifest"] == engine.store.manifest(edited)
    engine.client.stop()  # respawn path: the next call reloads HEAD
    assert engine.worker_call("manifest")["manifest"] == engine.store.manifest(edited)
