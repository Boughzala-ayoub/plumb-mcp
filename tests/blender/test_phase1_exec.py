"""B1 commit rule through the bare worker exec (Phase 3's run_python wraps it): each of SP13's 10 edit types
commits; read-only code commits nothing, including right after an edit or a snapshot load (tweak 3)."""
import pytest

from conftest import ok, record_timing

pytestmark = pytest.mark.blender

SETUP = """
import bpy
ob = bpy.data.objects['Box']
ob.vertex_groups.new(name='G').add([0, 1, 2], 1.0, 'REPLACE')
w = bpy.data.worlds.new('W')
bpy.context.scene.world = w
w.use_nodes = True
"""

EDITS = {
    "transform": "bpy.data.objects['Box'].location.x += 1",
    "mesh_vertex_co": "bpy.data.objects['Box'].data.vertices[0].co = (5, 5, 5)",
    "material_node_value": "next(n for n in bpy.data.materials['M'].node_tree.nodes "
                           "if n.type == 'BSDF_PRINCIPLED').inputs['Roughness'].default_value = 0.123",
    "light_energy": "bpy.data.objects['L'].data.energy += 10",
    "world_color": "bpy.context.scene.world.node_tree.nodes['Background'].inputs[0].default_value = (1, 0, 0, 1)",
    "scene_frame_end": "bpy.context.scene.frame_end += 1",
    "render_samples": "bpy.context.scene.cycles.samples = 77",
    "vertex_group_weight": "bpy.data.objects['Box'].vertex_groups['G'].add([3], 0.5, 'REPLACE')",
    "sharp_edge_attr": ("me = bpy.data.objects['Box'].data\n"
                        "a = me.attributes.get('sharp_edge') or me.attributes.new('sharp_edge', 'BOOLEAN', 'EDGE')\n"
                        "a.data[0].value = not a.data[0].value"),
    "custom_property": "bpy.data.objects['Box']['note'] = 'x'",
}
READ_ONLY = "import bpy\nresult = {'n': len(bpy.data.objects), 'names': sorted(o.name for o in bpy.data.objects)}"


@pytest.fixture(scope="module")
def sp13(engine):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "Box"},
                          {"op": "material", "names": ["Box"], "material": "M"},
                          {"op": "add", "kind": "light", "name": "L"}]))
    r = ok(engine.exec_python(SETUP))
    assert r["result"]["committed"]
    return engine


def test_each_sp13_edit_type_commits(sp13):
    e = sp13
    matrix = {}
    for name, code in EDITS.items():
        head = e.store.head_rev()
        r = ok(e.exec_python("import bpy\n" + code))
        res = r["result"]
        matrix[name] = {"digest": bool(r["diff"]), "depsgraph": bool(res["updated_ids"])}
        assert res["committed"] and r["rev"] != head, f"{name} did not commit"
        assert r["diff"], f"{name}: the B1 manifest digests must see it"
        assert e.worker_call("manifest")["manifest"] == e.store.manifest(r["rev"])
    record_timing("sp13_signals_via_exec", matrix)
    # SP13: the depsgraph misses these two; the manifest digests are what catch them
    assert not matrix["render_samples"]["depsgraph"] and not matrix["custom_property"]["depsgraph"]
    assert all(v["depsgraph"] for k, v in matrix.items() if k not in ("render_samples", "custom_property"))


def test_read_only_exec_never_commits(sp13):
    e = sp13
    for prep in ("nothing", "after_edit", "after_load", "after_respawn"):
        if prep == "after_edit":
            ok(e.scene_edit([{"op": "transform", "names": ["Box"], "translate": [0, 0, 1]}]))
        elif prep == "after_load":
            ok(e.rev_checkout(e.store.head_rev(), "rollback"))  # no-op target, then force a real load
            e.worker_call("load_snapshot", {"path": str(e.store.snapshot_path(e.store.head_rev()))})
        elif prep == "after_respawn":
            e.client.stop()
        head, n = e.store.head_rev(), len(e.store.entries)
        r = ok(e.exec_python(READ_ONLY))
        assert r["result"]["committed"] is False and r["rev"] == head and len(e.store.entries) == n, prep
        assert r["result"]["updated_ids"] == [] and r["diff"] == {}, (prep, r["result"]["updated_ids"])
        assert r["result"]["result"]["n"] == 2


def test_exec_error_rolls_back(sp13):
    e = sp13
    head = e.store.head_rev()
    r = e.exec_python("import bpy\nbpy.data.objects['Box'].location.x = 99\nraise ValueError('boom')")
    assert not r["ok"] and r["error"]["code"] == "EXEC_ERROR" and r["error"]["line"] == 3
    assert r["rolled_back_to"] == head
    assert e.worker_call("manifest")["manifest"] == e.store.manifest(head)
    r = e.exec_python("x = (")
    assert not r["ok"] and r["error"]["code"] == "SYNTAX" and r["error"]["line"] == 1
    out = ok(e.exec_python("print('hello')\nresult = {'v': 1}"))["result"]
    assert out["stdout"].strip() == "hello" and out["result"] == {"v": 1}


ID_TARGETS = {"object": "bpy.data.objects['Box']", "material": "bpy.data.materials['M']",
              "light": "bpy.data.objects['L'].data", "camera": "bpy.data.objects['Cam'].data",
              "world": "bpy.context.scene.world", "scene": "bpy.context.scene"}


@pytest.mark.parametrize("kind", list(ID_TARGETS))
def test_custom_property_commits_on_every_digested_id(sp13, kind):
    """Fable tweak 2: the depsgraph misses custom-property edits (SP13), so the ID digests are the only signal.
    Setting, changing and deleting a key must each commit with a non-empty diff on all six ID types."""
    e = sp13
    if kind == "camera" and "Cam" not in e.store.manifest(e.store.head_rev())["objects"]:
        ok(e.scene_edit([{"op": "add", "kind": "camera", "name": "Cam"}]))
    t = ID_TARGETS[kind]
    for code in (f"{t}['k'] = 1", f"{t}['k'] = 2", f"del {t}['k']"):
        head = e.store.head_rev()
        r = ok(e.exec_python("import bpy\n" + code))
        assert r["result"]["committed"] and r["rev"] != head and r["diff"], (kind, code, r["warnings"])
        assert r["result"]["updated_ids"] == [], (kind, code, "SP13 says the depsgraph is silent here")
