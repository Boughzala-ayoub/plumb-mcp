"""B3: apply_transform matches bpy.ops.object.transform_apply on the same fixture: a linked duplicate, a parent
with a child, an object whose parent is scaled, and a negative-scale object.

What must match: the applied object's world matrix, its mesh (local vertices and face normals), whether its data
became single-user, every other user of the old data untouched, and every child's world matrix.
Known, intended divergence (reported, not asserted equal): the operator keeps children in place by rebaking
their loc/rot/scale channels; Plumb (PLAN B3 rule 2) premultiplies their matrix_parent_inverse instead, so the
child's channels don't change and a non-uniformly scaled parent can't shear them.
"""
import json

import numpy as np
import pytest

from conftest import ok, record_timing

pytestmark = pytest.mark.blender

FIXTURE = """
import bpy, math
def link(ob):
    bpy.context.scene.collection.objects.link(ob); return ob
lin_a = bpy.data.objects['LinA']
lin_a.location = (1, 2, 0.5); lin_a.rotation_euler = [math.radians(v) for v in (10, 20, 30)]; lin_a.scale = (2, 1, 0.5)
par = bpy.data.objects['Par']
par.location = (0, -2, 1); par.rotation_euler = (0, 0, 0.5); par.scale = (2, 1, 1.5)
kid = bpy.data.objects['Kid']
kid.parent = par; kid.matrix_parent_inverse = par.matrix_world.inverted()
kid.location = (1, 3, 0); kid.rotation_euler = (0.3, 0, 0.2); kid.scale = (1, 3, 1)
neg = bpy.data.objects['Neg']
neg.location = (-3, 0, 1); neg.rotation_euler = (0.2, 0.4, 0); neg.scale = (-1, 2, 1)
"""

COLLECT = """
import bpy, numpy as np
def info(ob):
    me = ob.data
    co = np.empty(len(me.vertices) * 3, 'f'); me.vertices.foreach_get('co', co)
    nr = np.empty(len(me.polygons) * 3, 'f'); me.polygons.foreach_get('normal', nr)
    ce = np.empty(len(me.polygons) * 3, 'f'); me.polygons.foreach_get('center', ce)
    M = np.array(ob.matrix_world)
    wc = ce.reshape(-1, 3) @ M[:3, :3].T + M[:3, 3]
    wn = nr.reshape(-1, 3) @ np.linalg.inv(M[:3, :3])
    wn /= np.linalg.norm(wn, axis=1)[:, None]
    centroid = (co.reshape(-1, 3) @ M[:3, :3].T + M[:3, 3]).mean(axis=0)
    return {'mw': M.tolist(), 'co': co.tolist(), 'n': nr.tolist(), 'data': me.name, 'users': me.users,
            'basis': [list(r) for r in ob.matrix_basis], 'outward': float(np.sign(((wc - centroid) * wn).sum(axis=1)).mean())}
result = {n: info(bpy.data.objects[n]) for n in NAMES}
"""

OPERATOR = """
import bpy
ob = bpy.data.objects[TARGET]
with bpy.context.temp_override(selected_editable_objects=[ob], selected_objects=[ob], active_object=ob, object=ob):
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True, isolate_users=True)
"""

NAMES = ["LinA", "LinB", "Par", "Kid", "Neg"]


@pytest.fixture(scope="module")
def fixture_rev(engine):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "LinA", "dims": [1, 0.6, 0.4]},
                          {"op": "duplicate", "names": ["LinA"], "linked": True, "offset": [0, 0, 3]},
                          {"op": "rename", "names": ["LinA.001"], "new_names": ["LinB"]},
                          {"op": "add", "kind": "cylinder", "name": "Par", "size": 0.8},
                          {"op": "add", "kind": "monkey", "name": "Kid", "size": 0.5},
                          {"op": "add", "kind": "ico_sphere", "name": "Neg", "size": 0.7}]))
    ok(engine.exec_python(FIXTURE))
    return engine.store.head_rev()


def collect(e):
    return ok(e.exec_python(f"NAMES = {NAMES!r}\n" + COLLECT))["result"]["result"]


def close(a, b, tol=1e-5):
    return np.allclose(np.array(a, float), np.array(b, float), atol=tol)


@pytest.mark.parametrize("target", ["LinA", "Par", "Kid", "Neg"])
def test_apply_transform_matches_operator(engine, fixture_rev, target):
    e = engine
    ok(e.rev_checkout(fixture_rev, "rollback"))
    before = collect(e)
    r = ok(e.scene_edit([{"op": "apply_transform", "names": [target]}]))
    ours = collect(e)
    ok(e.rev_checkout(fixture_rev, "rollback"))
    ok(e.exec_python(f"TARGET = {target!r}\n" + OPERATOR))
    ref = collect(e)
    ok(e.rev_checkout(fixture_rev, "rollback"))

    a, b = ours[target], ref[target]
    assert close(a["mw"], b["mw"]), (a["mw"], b["mw"])
    assert close(a["co"], b["co"]), "mesh vertices differ from transform_apply"
    assert close(a["n"], b["n"]), "face normals differ from transform_apply"
    assert a["outward"] == b["outward"]
    if target != "Kid":  # the centroid test only proves "outward" on convex meshes (Kid is Suzanne)
        assert a["outward"] == 1.0, "normals must point outward after apply"
    assert (a["users"], a["data"] != before[target]["data"]) == (b["users"], b["data"] != before[target]["data"])
    for other in NAMES:
        if other == target:
            continue
        assert close(ours[other]["mw"], before[other]["mw"]), f"{other} moved"
        if other == "Kid" and target == "Par":
            continue  # the operator moves this child (see below); Plumb keeps it in place
        assert close(ours[other]["mw"], ref[other]["mw"])
        if other != "Kid" or target != "Par":
            assert close(ours[other]["co"], before[other]["co"]) and ours[other]["data"] == before[other]["data"]
    res = r["result"]["results"][0][0]
    if target == "LinA":
        assert res["made_single_user"] and ours["LinB"]["data"] == before["LinB"]["data"]
        assert close(ours["LinB"]["co"], before["LinB"]["co"]), "the other user of the shared mesh changed"
    if target == "Neg":
        assert res["flipped_normals"]
    if target == "Par":
        assert res["children_compensated"] == ["Kid"]
        kid_channels_same = close(ours["Kid"]["basis"], before["Kid"]["basis"])
        op_channels_same = close(ref["Kid"]["basis"], before["Kid"]["basis"])
        assert kid_channels_same, "Plumb keeps the child's channels (parent-inverse compensation)"
        # Par has non-uniform scale and rotation, Kid is rotated: the operator rebakes Kid's channels, which
        # can't hold the resulting shear, so Kid moves. Plumb's parent-inverse rule keeps it exactly in place.
        op_shift = float(np.abs(np.array(ref["Kid"]["mw"]) - np.array(before["Kid"]["mw"])).max())
        record_timing("apply_transform_child_divergence", {
            "plumb_child_world_unchanged": close(ours["Kid"]["mw"], before["Kid"]["mw"]),
            "plumb_child_channels_unchanged": kid_channels_same,
            "operator_child_channels_unchanged": op_channels_same,
            "operator_child_world_max_abs_change": round(op_shift, 4)})


def test_shared_data_error_mode(engine, fixture_rev):
    ok(engine.rev_checkout(fixture_rev, "rollback"))
    r = engine.scene_edit([{"op": "apply_transform", "names": ["LinA"], "single_user": "error"}])
    assert not r["ok"] and r["error"]["code"] == "SHARED_DATA" and r["error"]["users"] == ["LinB"]
    assert r["rolled_back_to"] == fixture_rev and engine.store.head_rev() == fixture_rev
    assert engine.worker_call("manifest")["manifest"] == engine.store.manifest(fixture_rev)
    print(json.dumps(r["error"]))
