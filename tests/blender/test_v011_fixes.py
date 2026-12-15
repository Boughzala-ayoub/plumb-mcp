"""Regression tests for v0.1.1 fixes found during real-world dogfooding & review:
1. Content-addressed finding IDs (immune to filtered vs full verify collisions).
2. scene_edit(verify=1) running Tier 1 verification and validating verify arg.
3. mesh_process / verify(autofix) preserving per-face materials & smooth shading via BVH
   and refusing lossy write-backs (custom attributes, vertex groups, shape keys, dropped UVs)
   unless allow_lossy=True.
"""
import pytest

pytestmark = pytest.mark.blender


def ok(r):
    assert r["ok"], r
    return r


def err(r, code):
    assert not r["ok"] and r["error"]["code"] == code, r
    return r["error"]


# --------------------------------------------------------------------------- 1. stable finding IDs

def test_finding_id_stable_across_filtered_and_full_verify(engine):
    """Reproduces the Moonkeeper collision: filtered verify on 'Zeta' must never hit 'Alpha' on full autofix."""
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "uv_sphere", "name": "Alpha", "segments": 64, "rings": 32, "location": [-3, 0, 1]},
        {"op": "add", "kind": "uv_sphere", "name": "Zeta", "segments": 64, "rings": 32, "location": [3, 0, 1]},
    ]))
    head = engine.store.head_rev()
    m0 = engine.store.manifest(head)["objects"]
    alpha_tris0, zeta_tris0 = m0["Alpha"]["tris"], m0["Zeta"]["tris"]
    assert alpha_tris0 > 1000 and zeta_tris0 > 1000

    budgets = {"tris_per_object": 1000}
    filtered = ok(engine.verify(tier=0, checks=["tri_budget"], objects=["Zeta"], budgets=budgets))
    assert len(filtered["findings"]) == 1
    zeta_fid = filtered["findings"][0]["id"]
    assert filtered["findings"][0]["objects"] == ["Zeta"]

    full = ok(engine.verify(tier=0, checks=["tri_budget"], budgets=budgets))
    by_obj = {f["objects"][0]: f["id"] for f in full["findings"]}
    assert set(by_obj) == {"Alpha", "Zeta"}
    assert by_obj["Zeta"] == zeta_fid and by_obj["Alpha"] != zeta_fid

    # Autofix ONLY Zeta's id in a full-scene verify call — Alpha must remain untouched.
    fix = ok(engine.verify(tier=0, checks=["tri_budget"], budgets=budgets, autofix=True, autofix_ids=[zeta_fid]))
    assert fix["result"]["applied"] == [zeta_fid]
    m1 = engine.store.manifest(engine.store.head_rev())["objects"]
    assert m1["Alpha"]["tris"] == alpha_tris0
    assert m1["Zeta"]["tris"] <= 1000


def test_finding_id_rejects_mismatched_budget_target(engine):
    """Changing budgets changes fix.args.target_tris, so old finding id must be rejected instead of misapplied."""
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "uv_sphere", "name": "Sphere", "segments": 64, "rings": 32, "location": [0, 0, 1]},
    ]))
    v1 = ok(engine.verify(tier=0, checks=["tri_budget"], budgets={"tris_per_object": 1000}))
    fid = v1["findings"][0]["id"]
    err(engine.verify(tier=0, checks=["tri_budget"], budgets={"tris_per_object": 500},
                      autofix=True, autofix_ids=[fid]), "NOT_FOUND")


# --------------------------------------------------------------------------- 2. scene_edit(verify=1)

def test_scene_edit_verify_1_runs_tier1_and_validates_arg(engine):
    ok(engine.scene_open(new=True))
    head0 = engine.store.head_rev()

    # Invalid verify args fail before mutating
    err(engine.scene_edit([{"op": "add", "kind": "cube", "name": "Bad"}], verify=2), "INVALID_ARGS")
    err(engine.scene_edit([{"op": "add", "kind": "cube", "name": "Bad"}], verify=True), "INVALID_ARGS")
    assert engine.store.head_rev() == head0

    # verify=0 skips Tier 1
    r0 = ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "FloatA", "location": [0, 0, 2.0]}], verify=0))
    assert r0["findings"] == [] and "verify" not in r0["result"]

    # verify=1 runs Tier 1 on the committed revision and surfaces floating ground_contact error
    r1 = ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "FloatB", "location": [3, 0, 2.5]}], verify=1))
    assert r1["result"]["verify"]["tier"] == 1
    assert r1["result"]["verify"]["verified_rev"] == r1["rev"]
    assert any(f["check"] == "ground_contact" and "FloatB" in f["objects"] for f in r1["findings"])


# --------------------------------------------------------------------------- 3. mesh_process preserve & lossy guard

def test_mesh_process_preserves_multimaterial_and_shading_via_bvh(engine):
    ok(engine.scene_open(new=True))
    ok(engine.run_python("""
import bpy, bmesh
me = bpy.data.meshes.new('Multi')
ob = bpy.data.objects.new('Multi', me)
bpy.context.scene.collection.objects.link(ob)
bm = bmesh.new()
bmesh.ops.create_uvsphere(bm, u_segments=48, v_segments=24, radius=1.0)
bm.to_mesh(me)
bm.free()
uv = me.uv_layers.new(name='CustomUV')
me.uv_layers.active = uv
for nm in ('MatBot', 'MatMid', 'MatTop'):
    me.materials.append(bpy.data.materials.new(nm))
for p in me.polygons:
    z = p.center.z
    p.material_index = 0 if z < -0.3 else (1 if z < 0.3 else 2)
    p.use_smooth = z >= 0.0
me.update()
"""))
    r = ok(engine.mesh_process({"object": "Multi"}, steps=["weld", "clean", "decimate", "manifold_check", "uv_unwrap"],
                               target_tris=600))
    assert any("per-face materials" in w for w in r["warnings"]), r["warnings"]

    chk = ok(engine.run_python("""
import bpy
me = bpy.data.objects['Multi'].data
mat_by_band = {0: [], 1: [], 2: []}
smooth_top, flat_bot = [], []
for p in me.polygons:
    z = p.center.z
    if z < -0.45:
        mat_by_band[0].append(p.material_index)
        flat_bot.append(p.use_smooth)
    elif -0.15 < z < 0.15:
        mat_by_band[1].append(p.material_index)
    elif z > 0.45:
        mat_by_band[2].append(p.material_index)
        smooth_top.append(p.use_smooth)
result = {
    'slots': [m.name for m in me.materials],
    'uvs': [u.name for u in me.uv_layers],
    'bot_ok': sum(m == 0 for m in mat_by_band[0]) / max(1, len(mat_by_band[0])),
    'mid_ok': sum(m == 1 for m in mat_by_band[1]) / max(1, len(mat_by_band[1])),
    'top_ok': sum(m == 2 for m in mat_by_band[2]) / max(1, len(mat_by_band[2])),
    'smooth_top': sum(smooth_top) / max(1, len(smooth_top)),
    'flat_bot': sum(not s for s in flat_bot) / max(1, len(flat_bot)),
}
"""))["result"]["result"]
    assert chk["slots"] == ["MatBot", "MatMid", "MatTop"]
    assert chk["uvs"] == ["CustomUV"]
    assert chk["bot_ok"] > 0.95 and chk["mid_ok"] > 0.95 and chk["top_ok"] > 0.95, chk
    assert chk["smooth_top"] > 0.95 and chk["flat_bot"] > 0.95, chk


def test_mesh_process_guards_lossy_attributes_and_allows_opt_in(engine, tmp_path):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "uv_sphere", "name": "Hero", "segments": 32, "rings": 16, "location": [0, 0, 1]},
        {"op": "duplicate", "names": ["Hero"], "offset": [3, 0, 0], "linked": True},
    ]))
    ok(engine.run_python("""
import bpy
ob = bpy.data.objects['Hero']
me = ob.data
me.color_attributes.new('Paint', 'BYTE_COLOR', 'CORNER')
ob.vertex_groups.new(name='Spine').add([0, 1], 1.0, 'REPLACE')
me.uv_layers.new(name='LightmapUV')
"""))
    head_before = engine.store.head_rev()
    users_before = engine.store.manifest(head_before)["objects"]["Hero"]["data_users"]
    assert users_before == 2

    # Default allow_lossy=False refuses without mutating or duplicating shared datablock
    e = err(engine.mesh_process({"object": "Hero"}, steps=["decimate", "manifold_check", "uv_unwrap"],
                                target_tris=300), "INVALID_ARGS")
    assert "lossy" in e["message"] and e.get("lossy_data")
    assert any("attributes(Paint)" in x for x in e["lossy_data"])
    assert any("vertex_groups(1)" in x for x in e["lossy_data"])
    assert any("extra_uv_layers(LightmapUV)" in x for x in e["lossy_data"])
    assert engine.store.head_rev() == head_before
    # Verify live Blender didn't even make single-user copy on refusal
    q = ok(engine.scene_query("object", names=["Hero"]))
    assert q["result"]["object"][0]["data_users"] == 2

    # Exporting to disk (write_back=False) still succeeds cleanly without allow_lossy
    exp = tmp_path / "hero_export.glb"
    r_exp = ok(engine.mesh_process({"object": "Hero"}, steps=["decimate", "manifold_check", "uv_unwrap"],
                                   target_tris=300, export={"path": str(exp)}))
    assert exp.is_file() and engine.store.head_rev() == head_before and "committed" not in r_exp["result"]

    # Explicit allow_lossy=True commits and warns what was dropped
    r_ok = ok(engine.mesh_process({"object": "Hero"}, steps=["decimate", "manifold_check", "uv_unwrap"],
                                  target_tris=300, allow_lossy=True))
    assert r_ok["rev"] != head_before
    assert any("dropped" in w and "Paint" in w for w in r_ok["warnings"]), r_ok["warnings"]


def test_mesh_process_guards_dropped_uv_and_verify_autofix_opt_in(engine):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "uv_sphere", "name": "Art", "segments": 64, "rings": 32, "location": [0, 0, 1]},
    ]))
    # Decimating without uv_unwrap drops active UVMap -> refused unless allow_lossy=True
    e_uv = err(engine.mesh_process({"object": "Art"}, steps=["decimate", "manifold_check"], target_tris=400),
               "INVALID_ARGS")
    assert any("uv_layer(" in x for x in e_uv["lossy_data"]), e_uv

    # Add a custom vertex color attribute, then run verify(autofix=True) on tri_budget
    ok(engine.run_python("bpy.data.objects['Art'].data.color_attributes.new('Col', 'BYTE_COLOR', 'CORNER')"))
    v = ok(engine.verify(tier=0, checks=["tri_budget"], budgets={"tris_per_object": 1000}))
    fid = v["findings"][0]["id"]
    head = engine.store.head_rev()

    e_auto = err(engine.verify(tier=0, checks=["tri_budget"], budgets={"tris_per_object": 1000},
                               autofix=True, autofix_ids=[fid]), "INVALID_ARGS")
    assert "lossy" in e_auto["message"] and engine.store.head_rev() == head

    r_auto = ok(engine.verify(tier=0, checks=["tri_budget"], budgets={"tris_per_object": 1000},
                              autofix=True, autofix_ids=[fid], allow_lossy=True))
    assert r_auto["rev"] != head
    assert engine.store.manifest(r_auto["rev"])["objects"]["Art"]["tris"] <= 1000


# --------------------------------------------------------------------------- 4. Opus review regression coverage

def test_scene_edit_verify_1_and_autofix_commit_survive_verify_crash(engine, monkeypatch):
    from plumb_mcp.manifest import PlumbError

    ok(engine.scene_open(new=True))
    head0 = engine.store.head_rev()

    orig_native_call = engine.native.call

    def boom(method, params, *a, **kw):
        if method == "verify":
            raise PlumbError("NATIVE_CRASHED", "simulated helper crash")
        return orig_native_call(method, params, *a, **kw)

    monkeypatch.setattr(engine.native, "call", boom)
    r = ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "C1", "location": [0, 0, 2.0]}], verify=1))
    assert r["rev"] != head0 and engine.store.head_rev() == r["rev"]
    assert r["result"]["verify"]["error"]["code"] == "NATIVE_CRASHED"
    assert any("do not repeat" in w for w in r["warnings"]), r["warnings"]

    # Also test verify(autofix=True) when the post-commit re-verify crashes
    calls = {"n": 0}

    def boom_second(method, params, *a, **kw):
        if method == "verify":
            calls["n"] += 1
            if calls["n"] >= 2:
                raise PlumbError("NATIVE_CRASHED", "simulated re-verify crash")
        return orig_native_call(method, params, *a, **kw)

    monkeypatch.setattr(engine.native, "call", boom_second)
    head1 = engine.store.head_rev()
    r2 = ok(engine.verify(tier=1, checks=["ground_contact"], autofix=True))
    assert r2["rev"] != head1 and r2["result"]["applied"]
    assert r2["result"]["verify_after_error"]["code"] == "NATIVE_CRASHED"
    assert any("do not repeat autofix" in w for w in r2["warnings"]), r2["warnings"]


def test_finding_id_40bit_forced_collision_and_no_fuzzy_hash_hint(engine, monkeypatch):
    import plumb_mcp.engine as eng_mod

    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "uv_sphere", "name": "Alpha", "segments": 64, "rings": 32, "location": [-3, 0, 1]},
        {"op": "add", "kind": "uv_sphere", "name": "Beta", "segments": 64, "rings": 32, "location": [3, 0, 1]},
    ]))
    budgets = {"tris_per_object": 1000}
    v = ok(engine.verify(tier=0, checks=["tri_budget"], budgets=budgets))
    fids = [f["id"] for f in v["findings"]]
    assert len(fids) == 2
    for fid in fids:
        tag = fid.split(":")[1]
        assert tag.startswith("F") and len(tag) == 11, fid  # F + 10 hex chars (40 bits)

    # Unknown id must NOT fuzzy-suggest another object's hash
    head = engine.store.head_rev()
    e = err(engine.verify(tier=0, checks=["tri_budget"], budgets=budgets,
                          autofix=True, autofix_ids=[f"{head}:F0000000000"]), "NOT_FOUND")
    assert "did_you_mean" not in e and "same checks, budgets" in e.get("hint", ""), e

    # Forced hash collision still yields unique ids via -2 tie-break
    monkeypatch.setattr(eng_mod, "_finding_id", lambda rev, f: f"{rev}:Fdeadbeef00")
    vc = ok(engine.verify(tier=0, checks=["tri_budget"], budgets=budgets))
    assert [f["id"] for f in vc["findings"]] == [f"{head}:Fdeadbeef00", f"{head}:Fdeadbeef00-2"]


def test_mesh_process_warns_on_sharp_edge_uv_seam_and_allows_imported_glb(engine, tmp_path):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "cylinder", "name": "Cyl", "segments": 32, "location": [0, 0, 1]},
        {"op": "shade", "names": ["Cyl"], "mode": "auto", "angle_deg": 30.0},
    ]))
    ok(engine.run_python("""
import bpy
me = bpy.data.objects['Cyl'].data
for e in me.edges[:4]:
    e.use_seam = True
me.update()
"""))
    r = ok(engine.mesh_process({"object": "Cyl"}, steps=["weld", "clean", "fix_normals", "uv_unwrap"]))
    assert any("sharp_edge" in w and "uv_seam" in w and "shade(mode='auto')" in w for w in r["warnings"]), r["warnings"]

    # Export to GLB, re-import (Blender 5.2 adds custom_normal), and verify autofix succeeds by default with warning
    glb = tmp_path / "dense_sphere.glb"
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "uv_sphere", "name": "Imp", "segments": 64, "rings": 32, "location": [0, 0, 1]},
    ]))
    ok(engine.scene_save(str(glb)))
    ok(engine.scene_open(**{"import": str(glb)}))
    v = ok(engine.verify(tier=0, checks=["tri_budget"], budgets={"tris_per_object": 1000}))
    assert len(v["findings"]) == 1
    fid = v["findings"][0]["id"]
    r_fix = ok(engine.verify(tier=0, checks=["tri_budget"], budgets={"tris_per_object": 1000},
                             autofix=True, autofix_ids=[fid]))
    assert r_fix["result"]["applied"] == [fid]
    assert any("custom_normal" in w for w in r_fix["warnings"]), r_fix["warnings"]


def test_mesh_process_preserves_modifier_materials_and_guards_geonodes_attribute(engine):
    # 1. Boolean with material_mode='TRANSFER' adds Blue material from cutter
    ok(engine.scene_open(new=True))
    ok(engine.run_python("""
import bpy
bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0, 0, 1.0))
a = bpy.context.active_object
a.name = 'Main'
m_red = bpy.data.materials.new('Red')
a.data.materials.append(m_red)

bpy.ops.mesh.primitive_cube_add(size=1.2, location=(0.8, 0, 1.0))
b = bpy.context.active_object
b.name = 'Cutter'
m_blue = bpy.data.materials.new('Blue')
b.data.materials.append(m_blue)
b.hide_viewport = True

mod = a.modifiers.new('Bool', 'BOOLEAN')
mod.operation = 'DIFFERENCE'
mod.object = b
mod.material_mode = 'TRANSFER'
"""))
    r = ok(engine.mesh_process({"object": "Main"}, steps=["weld", "clean", "fix_normals", "uv_unwrap"]))
    assert any("transferred 2 per-face materials" in w for w in r["warnings"]), r["warnings"]
    mats = ok(engine.run_python("""
import bpy
me = bpy.data.objects['Main'].data
used = {me.materials[p.material_index].name for p in me.polygons if p.material_index < len(me.materials)}
result = {'slots': [m.name for m in me.materials], 'used': sorted(used)}
"""))["result"]["result"]
    assert mats["used"] == ["Blue", "Red"], mats

    # 2. Geometry Nodes Set Material + Store Named Attribute ('baked_ao')
    ok(engine.scene_open(new=True))
    ok(engine.run_python("""
import bpy
bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0, 0, 1.0))
ob = bpy.context.active_object
ob.name = 'GN'
m_red = bpy.data.materials.new('Red')
m_blue = bpy.data.materials.new('Blue')
ob.data.materials.append(m_red)

ng = bpy.data.node_groups.new('TestGN', 'GeometryNodeTree')
ng.interface.new_socket(name='Geometry', in_out='INPUT', socket_type='NodeSocketGeometry')
ng.interface.new_socket(name='Geometry', in_out='OUTPUT', socket_type='NodeSocketGeometry')
gi = ng.nodes.new('NodeGroupInput')
go = ng.nodes.new('NodeGroupOutput')
sm = ng.nodes.new('GeometryNodeSetMaterial')
sm.inputs['Material'].default_value = m_blue
sa = ng.nodes.new('GeometryNodeStoreNamedAttribute')
sa.data_type = 'FLOAT'
sa.domain = 'POINT'
sa.inputs['Name'].default_value = 'baked_ao'
sa.inputs['Value'].default_value = 0.75
ng.links.new(gi.outputs[0], sm.inputs['Geometry'])
ng.links.new(sm.outputs['Geometry'], sa.inputs['Geometry'])
ng.links.new(sa.outputs['Geometry'], go.inputs[0])

mod = ob.modifiers.new('Nodes', 'NODES')
mod.node_group = ng
"""))
    # Refuses because evaluated mesh has custom attribute 'baked_ao'
    e = err(engine.mesh_process({"object": "GN"}, steps=["weld", "clean", "uv_unwrap"]), "INVALID_ARGS")
    assert any("baked_ao" in x for x in e.get("lossy_data", [])), e

    # With allow_lossy=True, succeeds AND preserves Blue from Set Material
    r_gn = ok(engine.mesh_process({"object": "GN"}, steps=["weld", "clean", "uv_unwrap"], allow_lossy=True))
    assert any("baked_ao" in w for w in r_gn["warnings"]), r_gn["warnings"]
    used_gn = ok(engine.run_python("""
import bpy
me = bpy.data.objects['GN'].data
result = sorted({me.materials[p.material_index].name for p in me.polygons if p.material_index < len(me.materials)})
"""))["result"]["result"]
    assert used_gn == ["Blue"], used_gn


def test_verify_autofix_mixed_batch_rolls_back_safe_fixes_on_lossy_refusal(engine):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([
        {"op": "add", "kind": "cube", "name": "Floater", "location": [-3, 0, 2.0]},
        {"op": "add", "kind": "uv_sphere", "name": "Painted", "segments": 64, "rings": 32, "location": [3, 0, 1.0]},
    ]))
    ok(engine.run_python("bpy.data.objects['Painted'].data.color_attributes.new('Col', 'BYTE_COLOR', 'CORNER')"))
    budgets = {"tris_per_object": 1000}
    v = ok(engine.verify(tier=1, checks=["ground_contact", "tri_budget"], budgets=budgets))
    tri_fid = next(f["id"] for f in v["findings"] if f["check"] == "tri_budget")
    assert any(f["check"] == "ground_contact" and "Floater" in f["objects"] for f in v["findings"])
    head = engine.store.head_rev()
    floater_z0 = engine.store.manifest(head)["objects"]["Floater"]["location"][2]

    e = err(engine.verify(tier=1, checks=["ground_contact", "tri_budget"], budgets=budgets,
                          autofix=True, autofix_ids=[tri_fid]), "INVALID_ARGS")
    assert tri_fid in e.get("hint", "") and "export" not in e.get("hint", ""), e
    assert engine.store.head_rev() == head
    q = ok(engine.scene_query("object", names=["Floater"]))
    assert q["result"]["object"][0]["location"][2] == pytest.approx(floater_z0, abs=1e-4)


def test_mesh_process_inverted_thin_box_preserves_six_materials(engine):
    """Inverted (1, 1, 0.01) panel with 6 distinct materials: fix_normals must not swap opposite faces."""
    ok(engine.scene_open(new=True))
    ok(engine.run_python("""
import bpy, bmesh
me = bpy.data.meshes.new('ThinInv')
ob = bpy.data.objects.new('ThinInv', me)
bpy.context.scene.collection.objects.link(ob)
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=1.0)
for v in bm.verts:
    v.co.z *= 0.01
bmesh.ops.reverse_faces(bm, faces=bm.faces)  # intentionally inverted normals
bm.to_mesh(me)
bm.free()
me.uv_layers.new(name='UVMap')
names = ('NegX', 'PosX', 'NegY', 'PosY', 'BotZ', 'TopZ')
for nm in names:
    me.materials.append(bpy.data.materials.new(nm))
for p in me.polygons:
    c = p.center
    if abs(c.x) > 0.4:
        p.material_index = 0 if c.x < 0 else 1
    elif abs(c.y) > 0.4:
        p.material_index = 2 if c.y < 0 else 3
    else:
        p.material_index = 4 if c.z < 0 else 5
me.update()
"""))
    ok(engine.mesh_process({"object": "ThinInv"}, steps=["weld", "clean", "fix_normals", "uv_unwrap"]))
    chk = ok(engine.run_python("""
import bpy
me = bpy.data.objects['ThinInv'].data
got = {}
for p in me.polygons:
    c = p.center
    if abs(c.x) > 0.4:
        side = 'NegX' if c.x < 0 else 'PosX'
    elif abs(c.y) > 0.4:
        side = 'NegY' if c.y < 0 else 'PosY'
    else:
        side = 'BotZ' if c.z < 0 else 'TopZ'
    got.setdefault(side, set()).add(me.materials[p.material_index].name)
result = {k: sorted(v) for k, v in got.items()}
"""))["result"]["result"]
    for side in ("NegX", "PosX", "NegY", "PosY", "BotZ", "TopZ"):
        assert chk.get(side) == [side], chk


def test_mesh_process_object_linked_slot_not_hijacked_by_modifier(engine):
    """OBJECT-linked Gold over data Red at slot 0 must not hijack a modifier-added Red slot."""
    ok(engine.scene_open(new=True))
    ok(engine.run_python("""
import bpy
bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 0, 0.5))
ob = bpy.context.active_object
ob.name = 'ObjSlot'
m_red = bpy.data.materials.new('Red')
m_gold = bpy.data.materials.new('Gold')
ob.data.materials.append(m_red)
ob.material_slots[0].link = 'OBJECT'
ob.material_slots[0].material = m_gold

# Geometry Nodes outputs two cubes: original (slot 0 -> OBJECT-linked Gold) + a new cube with Red (slot 1)
ng = bpy.data.node_groups.new('JoinRedGN', 'GeometryNodeTree')
ng.interface.new_socket(name='Geometry', in_out='INPUT', socket_type='NodeSocketGeometry')
ng.interface.new_socket(name='Geometry', in_out='OUTPUT', socket_type='NodeSocketGeometry')
gi = ng.nodes.new('NodeGroupInput')
go = ng.nodes.new('NodeGroupOutput')
mc = ng.nodes.new('GeometryNodeMeshCube')
tr = ng.nodes.new('GeometryNodeTransform')
tr.inputs['Translation'].default_value = (2.5, 0.0, 0.0)
sm = ng.nodes.new('GeometryNodeSetMaterial')
sm.inputs['Material'].default_value = m_red
jn = ng.nodes.new('GeometryNodeJoinGeometry')
ng.links.new(mc.outputs['Mesh'], tr.inputs['Geometry'])
ng.links.new(tr.outputs['Geometry'], sm.inputs['Geometry'])
ng.links.new(gi.outputs[0], jn.inputs['Geometry'])
ng.links.new(sm.outputs['Geometry'], jn.inputs['Geometry'])
ng.links.new(jn.outputs['Geometry'], go.inputs[0])
mod = ob.modifiers.new('Nodes', 'NODES')
mod.node_group = ng
"""))
    vis_before = ok(engine.run_python("""
import bpy
ev = bpy.data.objects['ObjSlot'].evaluated_get(bpy.context.evaluated_depsgraph_get())
me = ev.to_mesh()
result = sorted({ev.material_slots[p.material_index].material.name for p in me.polygons})
ev.to_mesh_clear()
"""))["result"]["result"]
    assert vis_before == ["Red"], vis_before

    ok(engine.mesh_process({"object": "ObjSlot"}, steps=["weld", "clean", "uv_unwrap"]))
    vis_after = ok(engine.run_python("""
import bpy
ob = bpy.data.objects['ObjSlot']
me = ob.data
result = sorted({ob.material_slots[p.material_index].material.name for p in me.polygons})
"""))["result"]["result"]
    assert vis_after == vis_before == ["Red"], (vis_before, vis_after)


@pytest.mark.parametrize("target_tris", [8000, 15000, 20000])
def test_mesh_process_hollow_solidify_shell_preserves_outer_material(engine, target_tris):
    """Hollow Solidify shell (Outer + Inner cavity) with default steps must keep Outer on the outside."""
    ok(engine.scene_open(new=True))
    ok(engine.run_python("""
import bpy
bpy.ops.mesh.primitive_uv_sphere_add(segments=96, ring_count=48, radius=1.0, location=(0, 0, 1.0))
ob = bpy.context.active_object
ob.name = 'Shell'
ob.data.materials.append(bpy.data.materials.new('Outer'))
ob.data.materials.append(bpy.data.materials.new('Inner'))
mod = ob.modifiers.new('Solidify', 'SOLIDIFY')
mod.thickness = 0.03
mod.offset = -1.0
mod.material_offset = 1
"""))
    ok(engine.mesh_process({"object": "Shell"}, target_tris=target_tris))
    outer_ratio = ok(engine.run_python("""
import bpy, math
from mathutils import Vector
from mathutils.bvhtree import BVHTree
ob = bpy.data.objects['Shell']
me = ob.data
bvh = BVHTree.FromObject(ob, bpy.context.evaluated_depsgraph_get())
hits = outer = 0
for i in range(200):
    z = 1.0 - 2.0 * (i + 0.5) / 200.0
    r = math.sqrt(max(0.0, 1.0 - z * z))
    phi = i * 2.39996323
    d = Vector((r * math.cos(phi), r * math.sin(phi), z))
    loc, n, idx, dist = bvh.ray_cast(d * 3.0, -d)
    if idx is not None:
        hits += 1
        if me.materials[me.polygons[idx].material_index].name == 'Outer':
            outer += 1
result = outer / max(1, hits)
"""))["result"]["result"]
    assert outer_ratio > 0.99, (target_tris, outer_ratio)



