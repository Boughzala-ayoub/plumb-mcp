"""Revision semantics through the engine: round trips after ops that orphan data, branch create, detached HEAD,
snapshot retention."""
import pytest

from conftest import ok
from plumb_mcp import manifest as M

pytestmark = pytest.mark.blender


def assert_round_trip(e):
    """Live manifest == stored HEAD manifest, and so is the manifest after reloading HEAD's snapshot."""
    head = e.store.head_rev()
    stored = e.store.manifest(head)
    live = e.worker_call("manifest")["manifest"]
    assert live == stored, M.diff(stored, live)
    e.worker_call("load_snapshot", {"path": str(e.store.snapshot_path(head))})
    reloaded = e.worker_call("manifest")["manifest"]
    assert reloaded == stored, M.diff(stored, reloaded)


SHAPE_KEYS = """
import bpy
ob = bpy.data.objects['SK']
ob.shape_key_add(name='Basis')
k = ob.shape_key_add(name='Up')
k.data[0].co.z += 0.5
k.value = 0.5
"""


@pytest.mark.parametrize("case", ["delete", "single_user_copy", "shape_key_modifier_fallback", "material_swap"])
def test_round_trip_after_orphaning_ops(engine, case):
    """IDs left with no users are not written to a .blend; the commit purges them so live == saved."""
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "A"},
                          {"op": "material", "names": ["A"], "material": "MA", "base_color": [1, 0, 0]},
                          {"op": "duplicate", "names": ["A"], "linked": True, "offset": [2, 0, 0]},
                          {"op": "add", "kind": "ico_sphere", "name": "SK", "location": [0, 3, 0]}]))
    assert_round_trip(engine)
    if case == "delete":
        ops = [{"op": "delete", "names": ["A", "A.001"]}]
    elif case == "single_user_copy":
        ops = [{"op": "transform", "names": ["A"], "scale": [2, 1, 1]}, {"op": "apply_transform", "names": ["A"]}]
    elif case == "shape_key_modifier_fallback":
        ok(engine.exec_python(SHAPE_KEYS))
        ops = [{"op": "modifier", "names": ["SK"], "action": "add", "type": "SUBSURF", "props": {"levels": 1}},
               {"op": "modifier", "names": ["SK"], "action": "apply", "name": "Subsurf"}]
    else:
        ops = [{"op": "material", "names": ["A"], "material": "MB"}]
    r = ok(engine.scene_edit(ops))
    assert_round_trip(engine)
    m = engine.store.manifest(r["rev"])
    if case == "delete":
        assert set(m["objects"]) == {"SK"} and m["datablocks"]["materials"] == {}
    elif case == "single_user_copy":
        assert m["objects"]["A"]["data"] != m["objects"]["A.001"]["data"] and m["objects"]["A.001"]["data_users"] == 1
    elif case == "shape_key_modifier_fallback":
        assert m["objects"]["SK"]["modifiers"] == [] and any("shape keys" in w for w in r["warnings"])
    else:
        assert "MA" not in m["datablocks"]["materials"] and "MB" in m["datablocks"]["materials"]


def repo_files(root):
    return {p.relative_to(root).as_posix(): (p.stat().st_mtime_ns, p.stat().st_size, p.read_bytes())
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_branch_create_touches_only_refs(engine):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "A"}]))
    before = repo_files(engine.store.root)
    pid, spawns = engine.client.pid, engine.client.spawns
    r = ok(engine.rev_checkout("HEAD", "switch", new_branch="dark"))
    assert r["ran_on"] == "server" and r["result"]["loaded_snapshot"] is False
    after = repo_files(engine.store.root)
    assert {k for k in set(before) | set(after) if before.get(k) != after.get(k)} == {"refs.json"}
    assert engine.client.pid == pid and engine.client.spawns == spawns
    r = ok(engine.scene_edit([{"op": "material", "names": ["A"], "material": "Dark", "base_color": [0, 0, 0]}]))
    assert r["branch"] == "dark" and engine.store.refs["branches"]["main"] == "r0002"
    ok(engine.rev_checkout("main", "switch"))
    assert engine.worker_call("manifest")["manifest"] == engine.store.manifest("r0002")
    log = ok(engine.rev_log(all=True))["result"]
    assert log["branches"] == {"main": "r0002", "dark": "r0003"} and log["head"] == "main"
    d = ok(engine.rev_diff("main", "dark"))
    assert d["diff"]["datablocks"]["materials"]["added"] == ["Dark"]


def test_detached_head_refuses_edits(engine):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "A"}]))
    ok(engine.rev_checkout("r0001", "switch"))
    r = engine.scene_edit([{"op": "add", "kind": "cube", "name": "B"}])
    assert not r["ok"] and r["error"]["code"] == "INVALID_ARGS" and "detached" in r["error"]["message"]
    r = engine.exec_python("import bpy\nbpy.data.objects.new('E', None)\nbpy.context.scene.collection.objects.link(bpy.data.objects['E'])")
    assert not r["ok"] and r["rolled_back_to"] == "r0001"
    assert engine.worker_call("manifest")["manifest"] == engine.store.manifest("r0001")
    ok(engine.rev_checkout("HEAD", "switch", new_branch="side"))
    assert ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "B"}]))["branch"] == "side"


def test_snapshot_retention(fresh_engine):
    e = fresh_engine(keep_snapshots=2)
    ok(e.scene_open(new=True))
    for i in range(5):
        ok(e.scene_edit([{"op": "add", "kind": "cube", "name": f"C{i}"}]))
    revs = [x["rev"] for x in ok(e.rev_log(all=True))["result"]["revs"]]
    kept = [r for r in revs if e.store.snapshot_path(r).exists()]
    assert kept == revs[:3]
    r = e.rev_checkout(revs[-1], "rollback")
    assert not r["ok"] and r["error"]["code"] == "NOT_FOUND" and "pruned" in r["error"]["message"]
    assert ok(e.rev_diff(revs[-1], "HEAD"))["result"]["stats"]["added"] == 5
