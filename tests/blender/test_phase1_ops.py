"""Every scene_edit op (PLAN 3.2) against a real worker: results are read back from HEAD's manifest or a read-only
exec, never from the op's own return value alone."""
import pytest
from pytest import approx

from conftest import ok

pytestmark = pytest.mark.blender


def new(e):
    ok(e.scene_open(new=True))


def edit(e, *ops):
    return ok(e.scene_edit(list(ops)))["result"]["results"]


def fail(e, *ops):
    r = e.scene_edit(list(ops))
    assert not r["ok"], r
    return r["error"]


def objs(e):
    return e.store.manifest(e.store.head_rev())["objects"]


def peek(e, code):
    r = ok(e.exec_python("import bpy\n" + code))["result"]
    assert not r["committed"], "a read-only probe must not commit"
    return r["result"]


def cube(name, dims=(1, 1, 1), at=(0, 0, 0), **kw):
    return {"op": "add", "kind": "cube", "name": name, "dims": list(dims), "location": list(at), **kw}


def test_add_every_kind_with_default_names(engine):
    new(engine)
    kinds = ["cube", "uv_sphere", "ico_sphere", "cylinder", "cone", "plane", "grid", "torus", "monkey", "empty",
             "camera", "light"]
    res = edit(engine, *({"op": "add", "kind": k} for k in kinds), {"op": "add", "kind": "cube"},
               {"op": "add", "kind": "camera", "name": "Cam", "lens": 35},
               {"op": "add", "kind": "light", "name": "Key", "light_type": "AREA", "energy": 250})
    names = [r["name"] for r in res]
    assert names == ["Cube", "Sphere", "Icosphere", "Cylinder", "Cone", "Plane", "Grid", "Torus", "Suzanne", "Empty",
                     "Camera", "Light", "Cube.001", "Cam", "Key"]
    m = objs(engine)
    assert {n: m[n]["tris"] for n in ("Cube", "Plane", "Grid", "Torus", "Cylinder")} == \
        {"Cube": 12, "Plane": 2, "Grid": 200, "Torus": 1152, "Cylinder": 124}
    assert m["Suzanne"]["verts"] == 507 and m["Cube"]["aabb"] == [[-0.5] * 3, [0.5] * 3]
    assert (m["Empty"]["type"], m["Camera"]["type"], m["Light"]["type"]) == ("EMPTY", "CAMERA", "LIGHT")
    cl = ok(engine.scene_query("cameras_lights", names=["Cam", "Key"]))["result"]
    assert cl["cameras"][0]["lens_mm"] == 35.0
    got = peek(engine, "l = bpy.data.objects['Key'].data\nresult = [l.type, l.energy]")
    assert got == ["AREA", 250.0]
    err = fail(engine, {"op": "add", "kind": "cub"})
    assert err["code"] == "INVALID_ARGS" and "cube" in err["did_you_mean"] and err["mutated"] is False
    err = fail(engine, cube("Cube"))
    assert err["code"] == "INVALID_ARGS" and "already exists" in err["message"]


def test_dims_bake_into_mesh(engine):
    new(engine)
    edit(engine, cube("Box", (1, 2, 3), (1, 1, 1)), {"op": "add", "kind": "uv_sphere", "name": "S", "dims": [2, 2, 1]})
    m = objs(engine)
    assert m["Box"]["scale"] == [1.0, 1.0, 1.0] and m["Box"]["aabb"] == [[0.5, 0.0, -0.5], [1.5, 2.0, 2.5]]
    assert m["S"]["aabb"] == [[-1.0, -1.0, -0.5], [1.0, 1.0, 0.5]]


def test_transform_world_and_local_under_a_parent(engine):
    new(engine)
    edit(engine, cube("P", at=(1, 0, 0), rotation_deg=[0, 0, 90], scale=[2, 2, 2]), cube("K"),
         {"op": "parent", "names": ["K"], "parent": "P"})
    edit(engine, {"op": "transform", "names": ["K"], "location": [5, 5, 5]},
         {"op": "transform", "names": ["K"], "rotation_deg": [0, 0, 45]},
         {"op": "transform", "names": ["K"], "translate": [0, 0, 1]},
         {"op": "transform", "names": ["K"], "translate": [1, 0, 0], "space": "local"})
    k = objs(engine)["K"]
    assert k["parent"] == "P" and k["scale"] == approx([1, 1, 1], abs=1e-5)
    assert k["location"] == approx([5 + 0.5 ** 0.5, 5 + 0.5 ** 0.5, 6], abs=1e-5)
    assert k["rotation_deg"] == approx([0, 0, 45], abs=1e-4)
    edit(engine, {"op": "transform", "names": ["K"], "rotate_deg": [0, 0, 45]},
         {"op": "transform", "names": ["P"], "scale_by": [1, 1, 0.5]})
    m = objs(engine)
    assert m["K"]["rotation_deg"][2] == approx(90, abs=1e-4) and m["P"]["scale"] == approx([2, 2, 1], abs=1e-6)
    err = fail(engine, {"op": "transform", "names": ["K"], "location": [0, 0, 0], "translate": [1, 0, 0]})
    assert err["code"] == "INVALID_ARGS"
    assert fail(engine, {"op": "transform", "names": ["K"]})["code"] == "INVALID_ARGS"


def test_parent_keep_unparent_and_cycle(engine):
    new(engine)
    edit(engine, cube("A", at=(1, 2, 3), rotation_deg=[0, 0, 30], scale=[2, 2, 2]), cube("B", at=(4, 0, 0)))
    edit(engine, {"op": "parent", "names": ["B"], "parent": "A"})
    assert objs(engine)["B"]["parent"] == "A" and objs(engine)["B"]["location"] == approx([4, 0, 0], abs=1e-5)
    edit(engine, {"op": "parent", "names": ["B"]})
    b = objs(engine)["B"]
    assert b["parent"] is None and b["location"] == approx([4, 0, 0], abs=1e-5) and b["scale"] == approx([1] * 3)
    edit(engine, {"op": "parent", "names": ["B"], "parent": "A", "keep_transform": False})
    b = objs(engine)["B"]  # B's channels now read in A's frame: A @ T(4, 0, 0)
    assert b["location"] == approx([1 + 8 * 3 ** 0.5 / 2, 6, 3], abs=1e-5) and b["scale"] == approx([2] * 3)
    err = fail(engine, {"op": "parent", "names": ["A"], "parent": "B"})
    assert err["code"] == "INVALID_ARGS" and "cycle" in err["message"]
    before = objs(engine)["B"]["matrix_world"]
    edit(engine, {"op": "delete", "names": ["A"]})
    b = objs(engine)["B"]
    assert "A" not in objs(engine) and b["parent"] is None
    assert [x for row in b["matrix_world"] for x in row] == approx([x for row in before for x in row], abs=1e-5)


def test_duplicate_rename_and_name_flow_inside_a_batch(engine):
    new(engine)
    res = edit(engine, cube("Box"), {"op": "duplicate", "names": ["Box"], "count": 3, "offset": [2, 0, 0]},
               {"op": "duplicate", "names": ["Box"], "linked": True},
               {"op": "rename", "names": ["Box.001"], "new_names": ["Crate"]},
               {"op": "transform", "names": ["Crate"], "translate": [0, 0, 1]})
    assert res[1]["created"] == ["Box.001", "Box.002", "Box.003"] and res[2]["created"] == ["Box.004"]
    m = objs(engine)
    assert "Box.001" not in m and m["Crate"]["location"] == approx([2, 0, 1]) and m["Box.003"]["location"] == [6, 0, 0]
    assert m["Crate"]["data_users"] == 1 and m["Box.004"]["data"] == m["Box"]["data"] and m["Box"]["data_users"] == 2
    err = fail(engine, {"op": "rename", "names": ["Crate"], "new_names": ["Box"]})
    assert err["code"] == "INVALID_ARGS" and "already exists" in err["message"]


def test_material_assignment_and_query(engine):
    new(engine)
    edit(engine, cube("Box"), {"op": "add", "kind": "empty", "name": "E"},
         {"op": "material", "names": ["Box"], "material": "Red", "base_color": [1, 0, 0], "metallic": 0.5},
         {"op": "material", "names": ["Box"], "material": "Blue", "base_color": [0, 0, 1, 0.5], "slot": 1})
    assert objs(engine)["Box"]["materials"] == ["Red", "Blue"]
    q = {m["name"]: m for m in ok(engine.scene_query("materials"))["result"]["materials"]}
    assert q["Red"]["principled"]["Base Color"] == [1.0, 0.0, 0.0, 1.0] and q["Red"]["principled"]["Metallic"] == 0.5
    assert q["Red"]["objects"] == ["Box"] and q["Blue"]["principled"]["Base Color"] == [0.0, 0.0, 1.0, 0.5]
    edit(engine, {"op": "material", "material": "Red", "roughness": 0.1})  # edit a material without assigning it
    q = {m["name"]: m for m in ok(engine.scene_query("materials", names=["Red"]))["result"]["materials"]}
    assert q["Red"]["principled"]["Roughness"] == approx(0.1)
    assert "gap" in fail(engine, {"op": "material", "names": ["Box"], "material": "X", "slot": 3})["message"]
    assert fail(engine, {"op": "material", "names": ["E"], "material": "Red"})["code"] == "INVALID_ARGS"


def test_modifier_add_props_apply_and_remove(engine):
    new(engine)
    edit(engine, cube("Box"), {"op": "add", "kind": "empty", "name": "Pivot", "location": [1, 0, 0]},
         {"op": "modifier", "names": ["Box"], "action": "add", "type": "SUBSURF", "props": {"levels": 2}})
    m = objs(engine)["Box"]
    assert m["tris"] == 192 and m["modifiers"][0]["type"] == "SUBSURF"
    head = engine.store.head_rev()
    err = fail(engine, {"op": "modifier", "names": ["Box"], "action": "add", "type": "SUBSURFF"})
    assert err["code"] == "INVALID_ARGS" and "SUBSURF" in err["did_you_mean"]
    r = engine.scene_edit([{"op": "modifier", "names": ["Box"], "action": "add", "type": "BEVEL",
                            "props": {"widht": 0.1}}])
    assert r["error"]["code"] == "INVALID_ARGS" and "width" in r["error"]["did_you_mean"]
    assert r["rolled_back_to"] == head and engine.store.head_rev() == head
    assert len(engine.worker_call("manifest")["manifest"]["objects"]["Box"]["modifiers"]) == 1, "reloaded HEAD"
    edit(engine, {"op": "modifier", "names": ["Box"], "action": "add", "type": "MIRROR",
                  "props": {"mirror_object": "Pivot", "use_axis": [True, False, False]}})
    assert peek(engine, "result = bpy.data.objects['Box'].modifiers['Mirror'].mirror_object.name") == "Pivot"
    err = fail(engine, {"op": "modifier", "names": ["Box"], "action": "add", "type": "MIRROR",
                        "props": {"mirror_object": "Pivto"}})
    assert err["code"] == "NOT_FOUND" and "Pivot" in err["did_you_mean"]
    edit(engine, {"op": "modifier", "names": ["Box"], "action": "remove", "type": "MIRROR"})
    edit(engine, {"op": "duplicate", "names": ["Box"], "linked": True})
    shared_hash = objs(engine)["Box"]["data_hash"]
    err = fail(engine, {"op": "modifier", "names": ["Box"], "action": "apply", "type": "SUBSURF",
                        "single_user": "error"})
    assert err["code"] == "SHARED_DATA" and err["users"] == ["Box.001"] and err["mutated"] is False
    res = edit(engine, {"op": "modifier", "names": ["Box"], "action": "apply", "type": "SUBSURF"})
    assert res[0][0]["path"] == "operator" and res[0][0]["made_single_user"]
    m = objs(engine)
    assert m["Box"]["modifiers"] == [] and m["Box"]["verts"] == 98 and m["Box"]["data_users"] == 1
    assert m["Box.001"]["data"] != m["Box"]["data"] and m["Box.001"]["modifiers"][0]["type"] == "SUBSURF"
    assert m["Box.001"]["data_hash"] == shared_hash, "the other user keeps the unmodified mesh"


SHADING = """ob = bpy.data.objects['S']
e = ob.data.attributes.get('sharp_edge')
result = [sum(p.use_smooth for p in ob.data.polygons), sum(x.value for x in e.data) if e else 0]"""
OUTWARD = "result = [p.normal.dot(p.center) > 0 for p in bpy.data.objects['N'].data.polygons]"


def test_mesh_cleanup_ops(engine):
    new(engine)
    edit(engine, cube("S"), cube("N"), cube("M"), cube("X1"), cube("X2", at=(0, 5, 0)))
    edit(engine, {"op": "shade", "names": ["S"], "mode": "smooth"})
    assert peek(engine, SHADING) == [6, 0]
    edit(engine, {"op": "shade", "names": ["S"], "mode": "auto", "angle_deg": 30})
    assert peek(engine, SHADING) == [6, 12]
    edit(engine, {"op": "shade", "names": ["S"], "mode": "flat"})
    assert peek(engine, SHADING)[0] == 0

    ok(engine.exec_python("import bpy\nbpy.data.objects['N'].data.flip_normals()"))
    assert not any(peek(engine, OUTWARD))
    edit(engine, {"op": "recalc_normals", "names": ["N"]})
    assert all(peek(engine, OUTWARD))
    edit(engine, {"op": "recalc_normals", "names": ["N"], "outside": False})
    assert not any(peek(engine, OUTWARD))

    ok(engine.exec_python("import bpy, bmesh\nme = bpy.data.objects['M'].data\nbm = bmesh.new(); bm.from_mesh(me)\n"
                          "bmesh.ops.split_edges(bm, edges=bm.edges); bm.to_mesh(me); bm.free()"))
    assert objs(engine)["M"]["verts"] == 24
    assert edit(engine, {"op": "merge_by_distance", "names": ["M"]})[0]["removed_verts"] == {"M": 16}
    assert objs(engine)["M"]["verts"] == 8

    ok(engine.exec_python("import bpy\nfor n in ('X1', 'X2'):\n    me = bpy.data.objects[n].data\n"
                          "    for v in me.vertices:\n        v.co.x = 1.0 if v.co.x > 0 else v.co.x\n    me.update()"))
    edit(engine, {"op": "symmetrize", "names": ["X1"], "axis": "x"},
         {"op": "symmetrize", "names": ["X2"], "axis": "x", "direction": "-to+"})
    m = objs(engine)
    assert (m["X1"]["aabb"][0][0], m["X1"]["aabb"][1][0]) == (-1.0, 1.0), "+X side mirrored onto -X"
    assert (m["X2"]["aabb"][0][0], m["X2"]["aabb"][1][0]) == (-0.5, 0.5), "-X side mirrored onto +X"


def test_set_origin_keeps_geometry_and_children_in_place(engine):
    new(engine)
    edit(engine, cube("O", (1, 1, 2), (0, 0, 5)), cube("K", at=(0, 3, 5)), {"op": "parent", "names": ["K"], "parent": "O"})
    aabb, kid = objs(engine)["O"]["aabb"], objs(engine)["K"]["matrix_world"]
    for to, loc in (("bounds_bottom", [0, 0, 4]), ("geometry_center", [0, 0, 5]), ("world_origin", [0, 0, 0])):
        edit(engine, {"op": "set_origin", "names": ["O"], "to": to})
        m = objs(engine)
        assert m["O"]["location"] == approx(loc, abs=1e-6) and m["O"]["aabb"] == aabb, to
        assert [x for r in m["K"]["matrix_world"] for x in r] == approx([x for r in kid for x in r], abs=1e-5), to


def test_snap_is_bidirectional(engine):
    """The tabletop's 8 corner vertices sit at x=+-0.6, y=+-0.4; the legs cover |x|<=0.525, |y|<=0.325. Rays down
    from the top's vertices miss every leg, so only the rays up from the leg tops find the contact."""
    new(engine)
    legs = [f"Leg{i}" for i in range(4)]
    edit(engine, cube("Top", (1.2, 0.8, 0.04), (0, 0, 2)),
         *(cube(n, (0.05, 0.05, 0.7), (sx * 0.5, sy * 0.3, 0.35))
           for n, (sx, sy) in zip(legs, ((-1, -1), (-1, 1), (1, -1), (1, 1)))))
    res = edit(engine, {"op": "snap", "names": ["Top"], "onto": legs})
    assert res[0][0]["gap_before_mm"] == approx(1280, abs=1e-3)
    assert objs(engine)["Top"]["aabb"][0][2] == approx(0.7, abs=1e-6)
    edit(engine, {"op": "snap", "names": ["Top"], "onto": legs, "gap_mm": 5})
    assert objs(engine)["Top"]["aabb"][0][2] == approx(0.705, abs=1e-6)


def test_snap_ground_penetration_and_errors(engine):
    new(engine)
    edit(engine, cube("G", at=(0, 0, 3)), cube("Floor", (4, 4, 0.2), (10, 0, -0.1)), cube("Sunk", at=(10, 0, 0.4)),
         cube("Far", at=(50, 50, 5)))
    edit(engine, {"op": "snap", "names": ["G"]})
    assert objs(engine)["G"]["aabb"][0][2] == 0.0
    edit(engine, {"op": "snap", "names": ["G"], "ground_z": 1})
    assert objs(engine)["G"]["aabb"][0][2] == 1.0
    res = edit(engine, {"op": "snap", "names": ["Sunk"], "onto": "Floor"})
    assert res[0][0]["gap_before_mm"] == approx(-100, abs=1e-3), "a sunk object reports a negative gap"
    assert objs(engine)["Sunk"]["aabb"][0][2] == approx(0.0, abs=1e-6)
    assert "no vertical overlap" in fail(engine, {"op": "snap", "names": ["Far"], "onto": "Floor"})["message"]
    assert "itself" in fail(engine, {"op": "snap", "names": ["Sunk"], "onto": ["Sunk"]})["message"]


def test_align_and_distribute(engine):
    new(engine)
    edit(engine, cube("A0", at=(0, 0, 1)), cube("A1", (1, 1, 2), (2, 0, 3)), cube("A2", at=(4, 0, -1)))
    edit(engine, {"op": "align", "names": ["A0", "A1", "A2"], "axis": "z", "mode": "min"})
    assert {objs(engine)[n]["aabb"][0][2] for n in ("A0", "A1", "A2")} == {-1.5}
    edit(engine, {"op": "align", "names": ["A0", "A1", "A2"], "axis": "x", "mode": "center", "value": 7})
    assert {objs(engine)[n]["location"][0] for n in ("A0", "A1", "A2")} == {7.0}

    edit(engine, cube("D0"), cube("D1", (2, 1, 1), (3, 5, 0)), cube("D2", at=(10, 0, 0)))
    edit(engine, {"op": "distribute", "names": ["D2", "D0", "D1"], "axis": "x"})
    m = objs(engine)
    assert (m["D0"]["location"][0], m["D1"]["location"][0], m["D2"]["location"][0]) == (0.0, 5.0, 10.0)
    assert m["D1"]["location"][1] == 5.0, "distribute moves along its axis only"
    edit(engine, {"op": "distribute", "names": ["D0", "D1", "D2"], "axis": "x", "spacing": 1})
    m = objs(engine)
    assert (m["D1"]["location"][0], m["D2"]["location"][0]) == (2.5, 5.0)
    assert fail(engine, {"op": "distribute", "names": ["D0", "D1"], "axis": "x"})["code"] == "INVALID_ARGS"


def test_batch_validation_and_atomic_rollback(engine):
    new(engine)
    edit(engine, cube("Box"))
    head, n_revs = engine.store.head_rev(), len(engine.store.entries)
    err = fail(engine, cube("New"), {"op": "transform", "names": ["Bx"], "translate": [1, 0, 0]})
    assert (err["code"], err["op_index"], err["mutated"]) == ("NOT_FOUND", 1, False) and "Box" in err["did_you_mean"]
    err = fail(engine, {"op": "transform", "names": ["Box"], "translat": [1, 0, 0]})
    assert err["code"] == "INVALID_ARGS" and "translate" in err["did_you_mean"]
    assert "transform" in fail(engine, {"op": "tranform", "names": ["Box"]})["did_you_mean"]
    assert fail(engine, {"op": "add", "kind": "cube", "dims": [1, 2]})["code"] == "INVALID_ARGS"
    r = engine.scene_edit([{"op": "transform", "names": ["Box"], "translate": [5, 0, 0]}, cube("Mid"),
                           {"op": "material", "names": ["Box"], "material": "M", "metallic": "shiny"}])
    assert r["error"]["mutated"] is True and r["error"]["op_index"] == 2 and r["rolled_back_to"] == head
    live = engine.worker_call("manifest")["manifest"]["objects"]
    assert live == engine.store.manifest(head)["objects"], "the worker is back at HEAD"
    assert engine.store.head_rev() == head and len(engine.store.entries) == n_revs
