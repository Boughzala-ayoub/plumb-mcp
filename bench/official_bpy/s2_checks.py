"""S2 for the official server: custom bpy that WE wrote, the kind a competent agent would write. NOT an upstream
feature: the official server has no built-in geometry checks, so its S2 detection row is labelled "custom bpy".

It covers 4 of the 8 defect classes (PLAN 4.4 S2) and then fixes what it found with the numbers it measured:
- floating (`ground_contact`): bidirectional contact via BVHTree.find_nearest (A's vertices onto B and B's onto A),
  then contact chains to the ground, so a tabletop on inset legs and a chair resting on its own legs count as
  supported. The gap of an unsupported group is the shortest downward `scene.ray_cast` from any of its vertices
  onto anything outside the group (or the ground plane). Fix: move the group down by that gap.
- interpenetration: candidate pairs from overlapping world AABBs, confirmed with `BVHTree.overlap` (the tool an
  agent reaches for; it also reports touching faces, so a pair needs more than 0.5 mm of AABB-intersection depth
  on its thinnest axis). Fix: move the second object out along that axis by depth + 0.5 mm.
- unapplied scale: scale != 1. Fix: bake the scale into the mesh data (a copy first if the data is shared; normals
  flipped on a negative determinant; objects with children are reported and left alone).
- non-manifold edges (bmesh): boundary or >2-face edges. Fix: `bmesh.ops.holes_fill`, then consistent normals.

Not covered: inverted normals, asymmetry, UV overlap, triangle budgets. Those count as N/A for this row.
After fixing, it detects again and returns `before`, `after` and `fixed`.
"""

TEMPLATE = r'''import bpy, bmesh
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

GROUND_Z = {ground_z!r}
CONTACT = {contact_mm!r} / 1000.0
PEN_MIN = 0.5 / 1000.0
FIX = {fix!r}


def snapshot():
    """World-space BVH, vertices and AABB of every mesh object (evaluated, so modifiers count)."""
    bpy.context.view_layer.update()
    dg = bpy.context.evaluated_depsgraph_get()
    out = {{}}
    for ob in bpy.context.scene.objects:
        if ob.type != "MESH":
            continue
        bm = bmesh.new()
        bm.from_object(ob, dg)
        bm.transform(ob.matrix_world)
        verts = [v.co.copy() for v in bm.verts]
        if not verts:
            bm.free()
            continue
        lo = Vector([min(v[i] for v in verts) for i in range(3)])
        hi = Vector([max(v[i] for v in verts) for i in range(3)])
        out[ob.name] = {{"bvh": BVHTree.FromBMesh(bm), "verts": verts, "lo": lo, "hi": hi}}
        bm.free()
    return out


def aabb_touch(a, b, m):
    return all(a["lo"][i] - m <= b["hi"][i] and b["lo"][i] - m <= a["hi"][i] for i in range(3))


def touching(a, b):
    if not aabb_touch(a, b, CONTACT):
        return False
    for src, dst in ((a, b), (b, a)):
        for v in src["verts"]:
            hit = dst["bvh"].find_nearest(v, CONTACT)
            if hit[0] is not None:
                return True
    return False


def detect(snap):
    found = []
    names = sorted(snap)
    # floating: contact graph, then flood from everything that touches the ground
    edges = {{n: set() for n in names}}
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if touching(snap[a], snap[b]):
                edges[a].add(b)
                edges[b].add(a)
    grounded = [n for n in names if snap[n]["lo"].z <= GROUND_Z + CONTACT]
    seen, stack = set(grounded), list(grounded)
    while stack:
        for m in edges[stack.pop()]:
            if m not in seen:
                seen.add(m)
                stack.append(m)
    floating = [n for n in names if n not in seen]
    done = set()
    for n in floating:
        if n in done:
            continue
        group, stack = {{n}}, [n]
        while stack:
            for m in edges[stack.pop()]:
                if m not in group:
                    group.add(m)
                    stack.append(m)
        done |= group
        gap = min(snap[g]["lo"].z for g in group) - GROUND_Z
        dg = bpy.context.evaluated_depsgraph_get()
        scene = bpy.context.scene
        for g in group:  # down from the group onto anything else
            for v in snap[g]["verts"]:
                hit, loc, _, _, hit_ob, _ = scene.ray_cast(dg, v - Vector((0, 0, 1e-5)), Vector((0, 0, -1)))
                if hit and hit_ob.name not in group:
                    gap = min(gap, v.z - loc.z)
        glo = Vector([min(snap[g]["lo"][i] for g in group) for i in range(3)])
        ghi = Vector([max(snap[g]["hi"][i] for g in group) for i in range(3)])
        for m in names:  # and up from whatever lies underneath (inset legs under a tabletop's corners)
            if m in group or not (snap[m]["lo"].x <= ghi.x and glo.x <= snap[m]["hi"].x
                                  and snap[m]["lo"].y <= ghi.y and glo.y <= snap[m]["hi"].y):
                continue
            for v in snap[m]["verts"]:
                if not (glo.x <= v.x <= ghi.x and glo.y <= v.y <= ghi.y) or v.z > glo.z + 1e-6:
                    continue
                hit, loc, _, _, hit_ob, _ = scene.ray_cast(dg, v + Vector((0, 0, 1e-5)), Vector((0, 0, 1)))
                if hit and hit_ob.name in group:
                    gap = min(gap, loc.z - v.z)
        found.append({{"check": "ground_contact", "objects": sorted(group), "measure": {{"gap_mm": round(gap * 1000, 2)}}}})
    # interpenetration
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            A, B = snap[a], snap[b]
            if not aabb_touch(A, B, 0.0) or not A["bvh"].overlap(B["bvh"]):
                continue
            ext = [min(A["hi"][k], B["hi"][k]) - max(A["lo"][k], B["lo"][k]) for k in range(3)]
            axis = min(range(3), key=lambda k: ext[k])
            if ext[axis] > PEN_MIN:
                sign = 1.0 if (B["lo"][axis] + B["hi"][axis]) >= (A["lo"][axis] + A["hi"][axis]) else -1.0
                found.append({{"check": "interpenetration", "objects": [a, b],
                              "measure": {{"depth_mm": round(ext[axis] * 1000, 2), "axis": "xyz"[axis], "sign": sign}}}})
    # unapplied scale and non-manifold edges
    for n in names:
        ob = bpy.data.objects[n]
        if any(abs(s - 1.0) > 1e-4 for s in ob.scale):
            found.append({{"check": "unapplied_scale", "objects": [n], "measure": {{"scale": [round(s, 6) for s in ob.scale]}}}})
        bm = bmesh.new()
        bm.from_mesh(ob.data)
        bad = sum(1 for e in bm.edges if not e.is_manifold)
        bm.free()
        if bad:
            found.append({{"check": "manifold", "objects": [n], "measure": {{"non_manifold_edges": bad}}}})
    return found


def fix(found):
    fixed = []
    for f in found:
        if f["check"] == "ground_contact":
            for n in f["objects"]:
                bpy.data.objects[n].location.z -= f["measure"]["gap_mm"] / 1000.0
        elif f["check"] == "interpenetration":
            m = f["measure"]
            bpy.data.objects[f["objects"][1]].location["xyz".index(m["axis"])] += m["sign"] * (m["depth_mm"] + 0.5) / 1000.0
        elif f["check"] == "unapplied_scale":
            ob = bpy.data.objects[f["objects"][0]]
            if ob.children:
                continue
            if ob.data.users > 1:
                ob.data = ob.data.copy()
            S = Matrix.Diagonal(ob.scale.to_tuple() + (1.0,))
            ob.data.transform(S)
            if S.determinant() < 0:
                ob.data.flip_normals()
            ob.scale = (1.0, 1.0, 1.0)
        elif f["check"] == "manifold":
            me = bpy.data.objects[f["objects"][0]].data
            bm = bmesh.new()
            bm.from_mesh(me)
            bmesh.ops.holes_fill(bm, edges=[e for e in bm.edges if e.is_boundary], sides=0)
            bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
            bm.to_mesh(me)
            bm.free()
            me.update()
        else:
            continue
        fixed.append(f["check"] + ":" + ",".join(f["objects"]))
    return fixed


before = detect(snapshot())
fixed = fix(before) if FIX else []
after = detect(snapshot()) if FIX else before
{save}result = {{"before": before, "after": after, "fixed": fixed}}
'''

CHECKS = ("ground_contact", "interpenetration", "unapplied_scale", "manifold")


def code(ground_z=0.0, contact_mm=1.0, fix=False, save=None):
    """save: None, "main" (save_mainfile, official_cli) or a path (save_as_mainfile copy=True)."""
    if save == "main":
        s = "bpy.ops.wm.save_mainfile()\n"
    elif save:
        s = f"bpy.ops.wm.save_as_mainfile(filepath={str(save)!r}, copy=True)\n"
    else:
        s = ""
    return TEMPLATE.format(ground_z=float(ground_z), contact_mm=float(contact_mm), fix=bool(fix), save=s)
