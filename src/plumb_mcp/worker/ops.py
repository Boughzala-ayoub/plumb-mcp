"""scene_edit ops (PLAN 3.2). Runs inside Blender.

Data API and bmesh only, so no op depends on selection, the active object or the mode. A batch is checked
end to end before anything changes: unknown fields, and every object name (with a simulated name set, so an op
may name an object an earlier op adds, duplicates or renames). Each op validates its own arguments before it
mutates. A failure after mutation is reported with mutated=True and the engine reloads HEAD.
"""
import math
import os
import re

import bmesh
import bpy
import numpy as np
from bl_operators.add_mesh_torus import add_torus, add_uvs
from mathutils import Matrix, Quaternion, Vector
from mathutils.bvhtree import BVHTree

from _plumb_shared.manifest import PlumbError, did_you_mean, not_found

from . import introspect


def _capture():
    """Plumb's own operator callables, captured at worker start before any patching (Phase 3 guard)."""
    o = bpy.ops
    return {"save_as_mainfile": o.wm.save_as_mainfile, "open_mainfile": o.wm.open_mainfile,
            "read_homefile": o.wm.read_homefile, "modifier_apply": o.object.modifier_apply,
            "import_gltf": o.import_scene.gltf, "import_obj": o.wm.obj_import, "import_fbx": o.import_scene.fbx,
            "import_usd": o.wm.usd_import, "import_stl": o.wm.stl_import, "import_ply": o.wm.ply_import,
            "export_gltf": o.export_scene.gltf, "export_obj": o.wm.obj_export, "export_fbx": o.export_scene.fbx,
            "export_usd": o.wm.usd_export, "export_stl": o.wm.stl_export, "export_ply": o.wm.ply_export,
            "mode_set": o.object.mode_set, "select_all": o.mesh.select_all, "smart_project": o.uv.smart_project}


OPS = _capture()

_N = {"names"}
SPEC = {
    "add": {"kind", "name", "size", "dims", "location", "rotation_deg", "scale", "collection", "segments", "rings",
            "subdivisions", "radius", "depth", "major_radius", "minor_radius", "major_segments", "minor_segments",
            "x_segments", "y_segments", "light_type", "energy", "color", "lens", "empty_display_type"},
    "import": {"path", "name", "location", "scale_to_m"},
    "transform": _N | {"location", "rotation_deg", "scale", "translate", "rotate_deg", "scale_by", "space"},
    "apply_transform": _N | {"location", "rotation", "scale", "single_user"},
    "delete": _N, "duplicate": _N | {"count", "offset", "linked"}, "rename": _N | {"new_names"},
    "parent": _N | {"child", "parent", "keep_transform"},
    "material": _N | {"material", "base_color", "metallic", "roughness", "emission_color", "emission_strength",
                      "alpha", "slot"},
    "modifier": _N | {"action", "type", "name", "props", "single_user"},
    "shade": _N | {"mode", "angle_deg"}, "recalc_normals": _N | {"outside"},
    "merge_by_distance": _N | {"distance"}, "symmetrize": _N | {"axis", "direction"},
    "set_origin": _N | {"to", "single_user"}, "snap": _N | {"onto", "gap_mm", "ground_z"},
    "align": _N | {"axis", "mode", "value"}, "distribute": _N | {"axis", "spacing"},
}
MESH_KINDS = ("cube", "uv_sphere", "ico_sphere", "cylinder", "cone", "plane", "grid", "torus", "monkey")
KINDS = MESH_KINDS + ("empty", "camera", "light")
DEFAULT_NAME = {"cube": "Cube", "uv_sphere": "Sphere", "ico_sphere": "Icosphere", "cylinder": "Cylinder",
                "cone": "Cone", "plane": "Plane", "grid": "Grid", "torus": "Torus", "monkey": "Suzanne",
                "empty": "Empty", "camera": "Camera", "light": "Light"}
IMPORTERS = {".glb": "import_gltf", ".gltf": "import_gltf", ".obj": "import_obj", ".fbx": "import_fbx",
             ".usd": "import_usd", ".usda": "import_usd", ".usdc": "import_usd", ".usdz": "import_usd",
             ".stl": "import_stl", ".ply": "import_ply"}
AXES = {"x": 0, "y": 1, "z": 2}


# --------------------------------------------------------------------------- argument helpers

def _bad(msg, **kw):
    return PlumbError("INVALID_ARGS", msg, **kw)


def _choice(v, field, options):
    if v not in options:
        raise _bad(f"{field} must be one of {list(options)}, got {v!r}", did_you_mean=did_you_mean(v, options))
    return v


def _num(op, field, default, lo=None, hi=None):
    v = op.get(field, default)
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise _bad(f"{field} must be a number, got {v!r}")
    if not math.isfinite(v) or (lo is not None and v < lo) or (hi is not None and v > hi):
        raise _bad(f"{field}={v} is out of range [{lo}, {hi}]")
    return v


def _int(op, field, default, lo=1, hi=100000):
    v = op.get(field, default)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise _bad(f"{field} must be an integer in [{lo}, {hi}], got {v!r}")
    return v


def _vec(v, field, n=3):
    if v is None:
        return None
    try:
        vals = [float(x) for x in v]
    except (TypeError, ValueError):
        raise _bad(f"{field} must be a list of {n} numbers, got {v!r}")
    if len(vals) != n or not all(math.isfinite(x) for x in vals):
        raise _bad(f"{field} must be a list of {n} finite numbers, got {v!r}")
    return Vector(vals)


def _color(v, field):
    if v is None:
        return None
    c = _vec(v, field, len(v) if isinstance(v, (list, tuple)) and len(v) in (3, 4) else 3)
    return (*c, 1.0) if len(c) == 3 else tuple(c)


def _names(op, key="names"):
    v = op.get(key)
    if v is None:
        return []
    names = [v] if isinstance(v, str) else v
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        raise _bad(f"{key} must be a list of object names, got {v!r}")
    return names


def _objs(op, key="names", required=True):
    names = _names(op, key)
    if required and not names:
        raise _bad(f"'{key}' is required")
    out = []
    for n in names:
        ob = bpy.data.objects.get(n)
        if ob is None:
            raise not_found("object", n, bpy.data.objects.keys())
        out.append(ob)
    return out


def _meshes(obs, op_name):
    for ob in obs:
        if ob.type != "MESH":
            raise _bad(f"{op_name} needs mesh objects; '{ob.name}' is {ob.type}")
    return obs


def unique_name(base, taken):
    """Blender's rule: Name, Name.001, Name.002 ... (an existing .NNN suffix is stripped first)."""
    if base not in taken:
        return base
    stem = base.rsplit(".", 1)[0] if re.match(r".*\.\d{3,}$", base) else base
    i = 1
    while f"{stem}.{i:03d}" in taken:
        i += 1
    return f"{stem}.{i:03d}"


# --------------------------------------------------------------------------- transform helpers

def _rot_q(ob):
    m = ob.rotation_mode
    if m == "QUATERNION":
        return ob.rotation_quaternion.normalized()
    if m == "AXIS_ANGLE":
        a = ob.rotation_axis_angle
        return Quaternion(Vector(a[1:4]), a[0])
    return ob.rotation_euler.to_quaternion()


def _set_rot(ob, q):
    m = ob.rotation_mode
    if m == "QUATERNION":
        ob.rotation_quaternion = q
    elif m == "AXIS_ANGLE":
        axis, angle = q.to_axis_angle()
        ob.rotation_axis_angle = (angle, *axis)
    else:
        ob.rotation_euler = q.to_euler(m, ob.rotation_euler)


def _euler_q(deg):
    from mathutils import Euler
    return Euler([math.radians(v) for v in deg], "XYZ").to_quaternion()


def _parent_frame(ob):
    """The 4x4 that maps the object's channels (matrix_basis) to world space."""
    return ob.parent.matrix_world @ ob.matrix_parent_inverse if ob.parent else Matrix.Identity(4)


def _translate_world(ob, d):
    """Move by a world-space vector through the location channel, with no matrix decomposition."""
    if ob.parent:
        d = _parent_frame(ob).to_3x3().inverted() @ d
    ob.location = ob.location + d


def _make_single_user(ob, mode):
    """B3: data edits change every user of the datablock. make: give ob its own copy. error: SHARED_DATA."""
    others = [o.name for o in bpy.data.objects if o.data is not None and o.data == ob.data and o != ob]
    if not others:
        return False
    if mode == "error":
        raise PlumbError("SHARED_DATA", f"'{ob.name}' shares its {ob.type.lower()} data '{ob.data.name}' with "
                         f"{others}", hint="single_user='make' gives it its own copy first", users=others)
    ob.data = ob.data.copy()
    return True


def _check_shared(obs, mode):
    if mode == "error":
        for ob in obs:
            others = [o.name for o in bpy.data.objects if o.data == ob.data and o != ob]
            if others:
                raise PlumbError("SHARED_DATA", f"'{ob.name}' shares data '{ob.data.name}' with {others}",
                                 hint="single_user='make' gives it its own copy first", users=others)


def _bm_edit(me, fn):
    bm = bmesh.new()
    try:
        bm.from_mesh(me)
        res = fn(bm)
        bm.to_mesh(me)
    finally:
        bm.free()
    me.update()
    return res


def _collection(name):
    sc = bpy.context.scene
    if not name:
        return sc.collection
    c = bpy.data.collections.get(name)
    if c is None:
        c = bpy.data.collections.new(name)
    if c != sc.collection and c not in sc.collection.children_recursive:
        sc.collection.children.link(c)
    return c


# --------------------------------------------------------------------------- ops

def _build_mesh(kind, op, name):
    size = _num(op, "size", 1.0, lo=1e-9)
    radius = _num(op, "radius", size / 2, lo=1e-9)
    me = bpy.data.meshes.new(name)
    if kind == "torus":
        maj, mnr = _int(op, "major_segments", 48, 3, 1024), _int(op, "minor_segments", 12, 3, 1024)
        verts, faces = add_torus(_num(op, "major_radius", 0.4 * size, lo=1e-9),
                                 _num(op, "minor_radius", 0.1 * size, lo=1e-9), maj, mnr)
        me.from_pydata([verts[i:i + 3] for i in range(0, len(verts), 3)], [],
                       [faces[i:i + 4] for i in range(0, len(faces), 4)])
        add_uvs(me, mnr, maj)
        me.shade_flat()
        return me
    bm = bmesh.new()
    bm.loops.layers.uv.new("UVMap")
    seg = _int(op, "segments", 32, 3, 1024)
    if kind == "cube":
        bmesh.ops.create_cube(bm, size=size, calc_uvs=True)
    elif kind in ("plane", "grid"):
        n = 1 if kind == "plane" else 10
        bmesh.ops.create_grid(bm, x_segments=_int(op, "x_segments", n), y_segments=_int(op, "y_segments", n),
                              size=size / 2, calc_uvs=True)
    elif kind == "uv_sphere":
        bmesh.ops.create_uvsphere(bm, u_segments=seg, v_segments=_int(op, "rings", 16, 3, 1024), radius=radius,
                                  calc_uvs=True)
    elif kind == "ico_sphere":
        bmesh.ops.create_icosphere(bm, subdivisions=_int(op, "subdivisions", 2, 1, 8), radius=radius, calc_uvs=True)
    elif kind in ("cylinder", "cone"):
        bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False, segments=seg, radius1=radius,
                              radius2=radius if kind == "cylinder" else 0.0,
                              depth=_num(op, "depth", size, lo=1e-9), calc_uvs=True)
    elif kind == "monkey":
        bmesh.ops.create_monkey(bm, calc_uvs=True)
        bmesh.ops.scale(bm, vec=(size / 2,) * 3, verts=bm.verts)
    bm.to_mesh(me)
    bm.free()
    return me


def op_add(op, warnings):
    kind = _choice(op.get("kind"), "kind", KINDS)
    name = op.get("name") or unique_name(DEFAULT_NAME[kind], set(bpy.data.objects.keys()))
    dims = _vec(op.get("dims"), "dims")
    loc, rot, sca = (_vec(op.get(k), k) for k in ("location", "rotation_deg", "scale"))
    if kind == "light":
        _choice(op.get("light_type", "POINT"), "light_type", ("POINT", "SUN", "SPOT", "AREA"))
    if kind in MESH_KINDS:
        data = _build_mesh(kind, op, name)
        if dims is not None:
            co = introspect._coords(data)
            ext = co.max(axis=0) - co.min(axis=0)
            f = [dims[i] / ext[i] if ext[i] > 1e-9 else 1.0 for i in range(3)]
            data.transform(Matrix.Diagonal((*f, 1.0)))
    elif kind == "camera":
        data = bpy.data.cameras.new(name)
        data.lens = _num(op, "lens", 50.0, lo=1.0)
    elif kind == "light":
        data = bpy.data.lights.new(name, type=op.get("light_type", "POINT"))
        data.energy = _num(op, "energy", 1000.0 if data.type != "SUN" else 3.0, lo=0.0)
        if op.get("color") is not None:
            data.color = _vec(op["color"], "color")
    else:
        data = None
    ob = bpy.data.objects.new(name, data)
    if kind == "empty":
        ob.empty_display_type = _choice(op.get("empty_display_type", "PLAIN_AXES"), "empty_display_type",
                                        ("PLAIN_AXES", "ARROWS", "SINGLE_ARROW", "CIRCLE", "CUBE", "SPHERE", "CONE"))
        ob.empty_display_size = _num(op, "size", 1.0, lo=1e-9) / 2
    _collection(op.get("collection")).objects.link(ob)
    if ob.name != name:
        warnings.append(f"Blender stored the name as '{ob.name}' (requested '{name}')")
    if loc is not None:
        ob.location = loc
    if rot is not None:
        ob.rotation_euler = [math.radians(v) for v in rot]
    if sca is not None:
        ob.scale = sca
    return {"name": ob.name, "kind": kind}


def op_import(op, warnings):
    path = op.get("path")
    if not path or not os.path.isfile(path):
        raise PlumbError("NOT_FOUND", f"file not found: {path!r}")
    ext = os.path.splitext(path)[1].lower()
    fn = OPS[IMPORTERS[_choice(ext, "file extension", list(IMPORTERS))]]
    name = op.get("name")
    loc, s = _vec(op.get("location"), "location"), _num(op, "scale_to_m", None, lo=1e-9)
    if not fn.poll():
        raise PlumbError("POLL_FAILED", f"the {ext} importer's poll() failed in this context")
    before = set(bpy.data.objects.keys())
    fn(filepath=path)
    new = [o for o in bpy.data.objects if o.name not in before]
    if not new:
        raise PlumbError("EXEC_ERROR", f"importing {path} created no objects", mutated=True)
    roots = [o for o in new if o.parent is None or o.parent not in new]
    if name:
        if len(roots) == 1:
            roots[0].name = name
        else:
            e = bpy.data.objects.new(name, None)
            bpy.context.scene.collection.objects.link(e)
            for r in roots:
                mw = r.matrix_world.copy()
                r.parent = e
                r.matrix_world = mw
            new.append(e)
            roots = [e]
    for r in roots:
        if loc is not None:
            r.location = loc
        if s is not None:
            r.scale = r.scale * s
    return {"objects": sorted(o.name for o in new), "roots": [r.name for r in roots]}


def op_transform(op, warnings):
    obs = _objs(op)
    world = _choice(op.get("space", "world"), "space", ("world", "local")) == "world"
    loc, rot, sca = (_vec(op.get(k), k) for k in ("location", "rotation_deg", "scale"))
    tr, rd, sb = (_vec(op.get(k), k) for k in ("translate", "rotate_deg", "scale_by"))
    for a, b, n in ((loc, tr, "location and translate"), (rot, rd, "rotation_deg and rotate_deg"),
                    (sca, sb, "scale and scale_by")):
        if a is not None and b is not None:
            raise _bad(f"give {n.replace(' and ', ' or ')}, not both")
    if all(v is None for v in (loc, rot, sca, tr, rd, sb)):
        raise _bad("transform needs at least one of location, rotation_deg, scale, translate, rotate_deg, scale_by")
    for ob in obs:
        if rot is not None or rd is not None:
            pq = _parent_frame(ob).to_3x3().normalized().to_quaternion()
            if rot is not None:
                q = _euler_q(rot)
                qb = pq.inverted() @ q if world else q
            else:
                d = _euler_q(rd)
                qb = pq.inverted() @ d @ pq @ _rot_q(ob) if world else _rot_q(ob) @ d
            _set_rot(ob, qb)
        if sca is not None:
            ob.scale = sca
        if sb is not None:
            ob.scale = Vector([a * b for a, b in zip(ob.scale, sb)])
        if loc is not None:
            if world:
                bpy.context.view_layer.update()
                _translate_world(ob, loc - ob.matrix_world.translation)
            else:
                ob.location = loc
        if tr is not None:
            if not world:
                bpy.context.view_layer.update()
            _translate_world(ob, tr if world else ob.matrix_world.to_3x3().normalized() @ tr)
        bpy.context.view_layer.update()
    return {"names": [o.name for o in obs]}


def op_apply_transform(op, warnings):
    obs = _meshes(_objs(op), "apply_transform")
    do_loc, do_rot, do_sca = (bool(op.get(k, True)) for k in ("location", "rotation", "scale"))
    mode = _choice(op.get("single_user", "make"), "single_user", ("make", "error"))
    _check_shared(obs, mode)
    out = []
    for ob in obs:
        copied = _make_single_user(ob, mode)
        basis = ob.matrix_basis.copy()
        if do_loc:
            ob.location = ob.delta_location = (0.0, 0.0, 0.0)
        if do_rot:
            ob.rotation_euler = ob.delta_rotation_euler = (0.0, 0.0, 0.0)
            ob.rotation_quaternion = ob.delta_rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
            ob.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
        if do_sca:
            ob.scale = ob.delta_scale = (1.0, 1.0, 1.0)
        m = ob.matrix_basis.inverted() @ basis  # what moves into the mesh: new_basis @ m == old basis
        ob.data.transform(m, shape_keys=True)
        flipped = m.determinant() < 0
        if flipped:  # Mesh.transform does not correct winding (probed on 5.2.5); transform_apply does
            ob.data.flip_normals()
        ob.data.update()
        for c in ob.children:  # B3 rule 2: children keep their world transform and their own channels
            c.matrix_parent_inverse = m @ c.matrix_parent_inverse
        out.append({"name": ob.name, "made_single_user": copied, "flipped_normals": flipped,
                    "children_compensated": [c.name for c in ob.children]})
        bpy.context.view_layer.update()
    return out


def op_delete(op, warnings):
    obs = _objs(op)
    doomed = set(o.name for o in obs)
    for ob in obs:
        for c in ob.children:
            if c.name not in doomed:
                mw = c.matrix_world.copy()
                c.parent = None
                c.matrix_world = mw
    names = [o.name for o in obs]
    for ob in obs:
        bpy.data.objects.remove(ob, do_unlink=True)
    return {"deleted": names}


def op_duplicate(op, warnings):
    obs = _objs(op)
    count = _int(op, "count", 1, 1, 10000)
    offset = _vec(op.get("offset"), "offset") or Vector()
    linked = bool(op.get("linked", False))
    taken, created = set(bpy.data.objects.keys()), []
    for ob in obs:
        for i in range(count):
            new = ob.copy()
            if ob.data is not None and not linked:
                new.data = ob.data.copy()
            new.name = unique_name(ob.name, taken)
            taken.add(new.name)
            for c in ob.users_collection:
                c.objects.link(new)
            new.location = ob.location + offset * (i + 1)
            created.append(new.name)
    return {"created": created}


def op_rename(op, warnings):
    obs, new = _objs(op), _names(op, "new_names")
    for ob, n in zip(obs, new):
        ob.name = n
        if ob.name != n:
            raise PlumbError("EXEC_ERROR", f"Blender stored '{n}' as '{ob.name}'", mutated=True)
    return {"renamed": dict(zip([o for o in _names(op)], new))}


def op_parent(op, warnings):
    kids = _objs(op, required=False) + _objs(op, "child", required=False)
    if not kids:
        raise _bad("parent needs 'names' (or 'child')")
    par = bpy.data.objects.get(op["parent"]) if op.get("parent") else None
    if op.get("parent") and par is None:
        raise not_found("object", op["parent"], bpy.data.objects.keys())
    keep = bool(op.get("keep_transform", True))
    p = par
    while p is not None:
        if p in kids:
            raise _bad(f"parenting would create a cycle through '{p.name}'")
        p = p.parent
    for c in kids:
        mw, had_parent = c.matrix_world.copy(), c.parent is not None
        c.parent = par
        c.matrix_parent_inverse = par.matrix_world.inverted() if par is not None and keep else Matrix.Identity(4)
        if keep and had_parent:
            c.matrix_basis = mw  # parent frame is identity now (P @ P^-1), so the basis is the world matrix
        bpy.context.view_layer.update()
    return {"children": [c.name for c in kids], "parent": par.name if par else None}


SOCKETS = {"base_color": ("Base Color",), "metallic": ("Metallic",), "roughness": ("Roughness",),
           "emission_color": ("Emission Color", "Emission"), "emission_strength": ("Emission Strength",),
           "alpha": ("Alpha",)}


def op_material(op, warnings):
    obs = _objs(op, required=False)
    name = op.get("material")
    if not isinstance(name, str) or not name:
        raise _bad("'material' (a material name) is required")
    vals = {}
    for k in SOCKETS:
        if op.get(k) is not None:
            vals[k] = _color(op[k], k) if k.endswith("color") else _num(op, k, None, lo=0.0)
    slot = _int(op, "slot", 0, 0, 255)
    for ob in obs:
        if not hasattr(ob.data, "materials"):
            raise _bad(f"'{ob.name}' ({ob.type}) cannot hold materials")
        if slot > len(ob.data.materials):
            raise _bad(f"'{ob.name}' has {len(ob.data.materials)} material slots; slot {slot} would leave a gap")
    mat = bpy.data.materials.get(name)

    def principled(m):
        return next((n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None) if m.node_tree else None
    if mat is not None and vals and principled(mat) is None:
        raise _bad(f"material '{name}' has no Principled BSDF node to set {sorted(vals)} on")
    if mat is None:
        mat = bpy.data.materials.new(name)
        if mat.node_tree is None:
            mat.use_nodes = True
    bsdf = principled(mat)
    for k, v in vals.items():
        sock = next((bsdf.inputs[s] for s in SOCKETS[k] if s in bsdf.inputs), None)
        if sock is None:
            raise PlumbError("STALE_API", f"Principled BSDF has none of the inputs {SOCKETS[k]} in Blender "
                             f"{bpy.app.version_string}", mutated=True)
        sock.default_value = v
        if k == "base_color":
            mat.diffuse_color = v
    for ob in obs:
        if slot < len(ob.data.materials):
            ob.data.materials[slot] = mat
        else:
            ob.data.materials.append(mat)
    return {"material": mat.name, "set": sorted(vals), "assigned_to": [o.name for o in obs]}


_POINTER_COLLECTIONS = {"Object": "objects", "Collection": "collections", "Material": "materials",
                        "Texture": "textures", "Image": "images", "NodeTree": "node_groups", "Mesh": "meshes",
                        "Curve": "curves", "VectorFont": "fonts"}


def _set_props(mod, props_):
    rna = mod.bl_rna.properties
    for k, v in props_.items():
        if k not in rna or k == "rna_type":
            raise _bad(f"{mod.type} modifier has no property '{k}'", mutated=True,
                       did_you_mean=did_you_mean(k, [p.identifier for p in rna if p.identifier != "rna_type"]))
        p = rna[k]
        if p.is_readonly:
            raise _bad(f"'{k}' is read-only", mutated=True)
        if p.type == "POINTER":
            coll = _POINTER_COLLECTIONS.get(p.fixed_type.identifier)
            if v is not None:
                if coll is None:
                    raise _bad(f"'{k}' points to a {p.fixed_type.identifier}, which ops can't set", mutated=True)
                idb = getattr(bpy.data, coll).get(v)
                if idb is None:
                    raise not_found(p.fixed_type.identifier.lower(), v, getattr(bpy.data, coll).keys(), mutated=True)
                v = idb
        try:
            setattr(mod, k, v)
        except (TypeError, ValueError, AttributeError) as e:
            raise _bad(f"{mod.type}.{k}: {e}", mutated=True)


def _find_mod(ob, op):
    if op.get("name"):
        mod = ob.modifiers.get(op["name"])
        if mod is None:
            raise not_found(f"modifier on '{ob.name}'", op["name"], ob.modifiers.keys())
        return mod
    if op.get("type"):
        mod = next((m for m in ob.modifiers if m.type == op["type"]), None)
        if mod is None:
            raise not_found(f"{op['type']} modifier on '{ob.name}'", op["type"], [m.type for m in ob.modifiers])
        return mod
    raise _bad("modifier apply/remove needs 'name' (or 'type')")


def _apply_evaluated(ob, mod, warnings):
    """Shape-key meshes: Blender refuses modifier_apply (SP14). Bake this one modifier's evaluated result
    into a new mesh; the shape keys are dropped, as the operator would have to."""
    name = mod.name  # Python references to modifiers go stale across the evaluation below; use names
    saved = {m.name: m.show_viewport for m in ob.modifiers}
    for m in ob.modifiers:
        m.show_viewport = m.name == name
    try:
        bpy.context.view_layer.update()
        dg = bpy.context.evaluated_depsgraph_get()
        new = bpy.data.meshes.new_from_object(ob.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
    finally:
        for m in ob.modifiers:
            m.show_viewport = saved[m.name]
    old = ob.data
    ob.data = new
    new.name = old.name
    ob.modifiers.remove(ob.modifiers[name])
    warnings.append(f"'{ob.name}' had shape keys; applied '{name}' via its evaluated mesh, shape keys dropped")


def op_modifier(op, warnings):
    obs = _objs(op)
    action = _choice(op.get("action"), "action", ("add", "apply", "remove"))
    out = []
    if action == "add":
        types = [e.identifier for e in bpy.types.Modifier.bl_rna.properties["type"].enum_items]
        mtype = _choice(op.get("type"), "type", types)
        props_ = op.get("props") or {}
        if not isinstance(props_, dict):
            raise _bad("props must be an object of modifier property values")
        for ob in obs:
            mod = ob.modifiers.new(op.get("name") or mtype.title().replace("_", " "), mtype)
            if mod is None:
                raise _bad(f"a {mtype} modifier can't go on '{ob.name}' ({ob.type})", mutated=len(out) > 0)
            _set_props(mod, props_)
            out.append({"object": ob.name, "modifier": mod.name})
        return out
    mods = [(ob, _find_mod(ob, op)) for ob in obs]
    if action == "remove":
        for ob, mod in mods:
            out.append({"object": ob.name, "removed": mod.name})
            ob.modifiers.remove(mod)
        return out
    mode = _choice(op.get("single_user", "make"), "single_user", ("make", "error"))
    _check_shared(obs, mode)
    for ob, mod in mods:
        name = mod.name
        copied = _make_single_user(ob, mode)
        mod = ob.modifiers[name]
        if ob.type == "MESH" and ob.data.shape_keys:
            _apply_evaluated(ob, mod, warnings)
            path = "evaluated_mesh"
        else:
            with bpy.context.temp_override(object=ob, active_object=ob, selected_objects=[ob]):
                res = OPS["modifier_apply"](modifier=name)
            if "FINISHED" not in res:
                raise PlumbError("EXEC_ERROR", f"modifier_apply on '{ob.name}' returned {sorted(res)}", mutated=True)
            path = "operator"
        out.append({"object": ob.name, "applied": name, "path": path, "made_single_user": copied})
    return out


def op_shade(op, warnings):
    obs = _meshes(_objs(op), "shade")
    mode = _choice(op.get("mode"), "mode", ("flat", "smooth", "auto"))
    angle = _num(op, "angle_deg", 30.0, lo=0.0, hi=180.0)
    for ob in obs:
        me = ob.data
        if mode == "flat":
            me.shade_flat()
            continue
        me.shade_smooth()
        if mode == "auto":
            me.set_sharp_from_angle(angle=math.radians(angle))
        elif me.attributes.get("sharp_edge") is not None:
            me.attributes.remove(me.attributes["sharp_edge"])
    return {"names": [o.name for o in obs], "mode": mode}


def op_recalc_normals(op, warnings):
    obs = _meshes(_objs(op), "recalc_normals")
    outside = bool(op.get("outside", True))

    def fix(bm):
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
        if not outside:
            bmesh.ops.reverse_faces(bm, faces=bm.faces)
    for ob in obs:
        _bm_edit(ob.data, fix)
    return {"names": [o.name for o in obs]}


def op_merge_by_distance(op, warnings):
    obs = _meshes(_objs(op), "merge_by_distance")
    dist = _num(op, "distance", 1e-4, lo=0.0)
    out = {}
    for ob in obs:
        n0 = len(ob.data.vertices)
        _bm_edit(ob.data, lambda bm: bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dist))
        out[ob.name] = n0 - len(ob.data.vertices)
    return {"removed_verts": out}


def op_symmetrize(op, warnings):
    obs = _meshes(_objs(op), "symmetrize")
    axis = _choice(op.get("axis", "x"), "axis", tuple(AXES))
    direction = _choice(op.get("direction", "+to-"), "direction", ("+to-", "-to+"))
    d = axis.upper() if direction == "+to-" else "-" + axis.upper()  # bmesh 'X' mirrors +X onto -X (probed)
    for ob in obs:
        _bm_edit(ob.data, lambda bm: bmesh.ops.symmetrize(bm, input=bm.verts[:] + bm.edges[:] + bm.faces[:],
                                                          direction=d, dist=1e-4))
    return {"names": [o.name for o in obs], "direction": d}


def op_set_origin(op, warnings):
    obs = _meshes(_objs(op), "set_origin")
    to = _choice(op.get("to"), "to", ("geometry_center", "bounds_bottom", "world_origin"))
    mode = _choice(op.get("single_user", "make"), "single_user", ("make", "error"))
    _check_shared(obs, mode)
    out = {}
    for ob in obs:
        co = introspect._coords(ob.data)
        if to == "world_origin":
            p = ob.matrix_world.inverted() @ Vector()
        elif not len(co):
            raise _bad(f"'{ob.name}' has no vertices", mutated=bool(out))
        elif to == "geometry_center":
            p = Vector(co.mean(axis=0))
        else:
            mn, mx = co.min(axis=0), co.max(axis=0)
            p = Vector(((mn[0] + mx[0]) / 2, (mn[1] + mx[1]) / 2, mn[2]))
        _make_single_user(ob, mode)
        t = Matrix.Translation(-p)
        ob.data.transform(t, shape_keys=True)
        ob.data.update()
        _translate_world(ob, ob.matrix_world.to_3x3() @ p)
        for c in ob.children:
            c.matrix_parent_inverse = t @ c.matrix_parent_inverse
        bpy.context.view_layer.update()
        out[ob.name] = [round(v, 6) for v in ob.matrix_world.translation]
    return {"origins": out}


_EPS = 1e-5


def _cast_gap(points, bvh, d, best):
    """Shortest move of the moving object along -Z (down) that brings `points` into contact with `bvh` along
    direction d. A front-face hit is a gap; a back-face hit means the point is inside, and the gap is minus
    the distance to exit along -d. Returns the running minimum."""
    # ponytail: one Python ray per vertex; batch the rays or prefilter by AABB if dense meshes get slow
    for p in points:
        p = Vector(p)
        loc, n, _, dist = bvh.ray_cast(p - d * _EPS, d)
        if loc is None:
            continue
        if n.dot(d) < 0:
            g = dist - _EPS
        else:
            loc2, _, _, dist2 = bvh.ray_cast(p + d * _EPS, -d)
            if loc2 is None:
                continue
            g = -(dist2 - _EPS)
        best = g if best is None else min(best, g)
    return best


def _world_bvh(obs, dg):
    co_all, polys_all, off = [], [], 0
    for ob in obs:
        co, polys = introspect.world_mesh(ob, dg)
        if co is None or not len(co):
            raise _bad(f"'{ob.name}' has no geometry to snap with")
        co_all.append(co)
        polys_all += [[i + off for i in p] for p in polys]
        off += len(co)
    co = np.concatenate(co_all)
    return co, BVHTree.FromPolygons(co.tolist(), polys_all)


def op_snap(op, warnings):
    """Bidirectional support rule (B2): rays down from the moving object's vertices onto the target AND rays up
    from the target's vertices onto the moving object; the smallest gap wins. A tabletop resting on inset legs
    therefore lands on the leg tops, which down-rays alone would miss."""
    obs = _meshes(_objs(op), "snap")
    onto = op.get("onto", "ground")
    gap = _num(op, "gap_mm", 0.0) / 1000.0
    ground_z = _num(op, "ground_z", 0.0)
    dg = bpy.context.evaluated_depsgraph_get()
    down, up = Vector((0.0, 0.0, -1.0)), Vector((0.0, 0.0, 1.0))
    gaps = []
    if onto == "ground":
        for ob in obs:
            co, _ = introspect.world_mesh(ob, dg)
            if co is None or not len(co):
                raise _bad(f"'{ob.name}' has no geometry to snap with")
            gaps.append(float(co[:, 2].min()) - ground_z)
    else:
        targets = _objs({"names": onto})
        if set(targets) & set(obs):
            raise _bad("an object can't snap onto itself")
        tco, tbvh = _world_bvh(targets, dg)
        for ob in obs:
            co, bvh = _world_bvh([ob], dg)
            g = _cast_gap(co, tbvh, down, None)
            g = _cast_gap(tco, bvh, up, g)
            if g is None:
                raise _bad(f"'{ob.name}' has no vertical overlap with {onto}: nothing below it to land on")
            gaps.append(g)
    out = []
    for ob, g in zip(obs, gaps):
        dz = -(g - gap)
        _translate_world(ob, Vector((0.0, 0.0, dz)))
        bpy.context.view_layer.update()
        out.append({"name": ob.name, "gap_before_mm": round(g * 1000, 4), "moved_z": round(dz, 6)})
    return out


def _boxes(obs):
    dg = bpy.context.evaluated_depsgraph_get()
    return {ob.name: introspect.world_aabb(ob, dg) for ob in obs}


def op_align(op, warnings):
    obs = _objs(op)
    i = AXES[_choice(op.get("axis"), "axis", tuple(AXES))]
    mode = _choice(op.get("mode", "min"), "mode", ("min", "center", "max"))
    value = _num(op, "value", None)
    boxes = _boxes(obs)
    metric = {"min": lambda b: b[0][i], "max": lambda b: b[1][i], "center": lambda b: (b[0][i] + b[1][i]) / 2}[mode]
    if value is None:
        lo, hi = min(b[0][i] for b in boxes.values()), max(b[1][i] for b in boxes.values())
        value = {"min": lo, "max": hi, "center": (lo + hi) / 2}[mode]
    out = {}
    for ob in obs:
        d = Vector((0.0, 0.0, 0.0))
        d[i] = value - float(metric(boxes[ob.name]))
        _translate_world(ob, d)
        out[ob.name] = round(d[i], 6)
    return {"moved": out, "value": value}


def op_distribute(op, warnings):
    obs = _objs(op)
    i = AXES[_choice(op.get("axis"), "axis", tuple(AXES))]
    spacing = _num(op, "spacing", None)
    boxes = _boxes(obs)
    order = sorted(obs, key=lambda o: boxes[o.name][0][i])
    if spacing is None:
        if len(order) < 3:
            raise _bad("distribute without spacing needs at least 3 objects (the ends stay fixed)")
        span = boxes[order[-1].name][1][i] - boxes[order[0].name][0][i]
        spacing = (span - sum(boxes[o.name][1][i] - boxes[o.name][0][i] for o in order)) / (len(order) - 1)
    cursor = boxes[order[0].name][1][i]
    out = {}
    for ob in order[1:]:
        d = Vector((0.0, 0.0, 0.0))
        d[i] = cursor + spacing - boxes[ob.name][0][i]
        _translate_world(ob, d)
        cursor = boxes[ob.name][1][i] + d[i]
        out[ob.name] = round(d[i], 6)
    return {"moved": out, "spacing": spacing}


HANDLERS = {"add": op_add, "import": op_import, "transform": op_transform, "apply_transform": op_apply_transform,
            "delete": op_delete, "duplicate": op_duplicate, "rename": op_rename, "parent": op_parent,
            "material": op_material, "modifier": op_modifier, "shade": op_shade,
            "recalc_normals": op_recalc_normals, "merge_by_distance": op_merge_by_distance,
            "symmetrize": op_symmetrize, "set_origin": op_set_origin, "snap": op_snap, "align": op_align,
            "distribute": op_distribute}


# --------------------------------------------------------------------------- native geometry in and out

def import_geometry(it, warnings):
    """Write an .npz (V, F, UV from the native helper) over an object's mesh data, or into a new object.
    {path, object} | {path, new: {name, location, collection}}, bake_modifiers, single_user."""
    V, F, UV = introspect.load_npz(it["path"])
    if it.get("object"):
        ob = _meshes(_objs({"names": [it["object"]]}), "mesh_process")[0]
        has_uv_out = bool(UV is not None and len(UV) == len(F) and len(F))
        fd = introspect.capture_face_data(ob, has_uv_out=has_uv_out, check_eval=bool(it.get("bake_modifiers")))
        refuse, warn_attrs = fd["refuse"], fd["warn"]
        if refuse and not it.get("allow_lossy", False):
            if it.get("from_autofix"):
                fids = ", ".join(it.get("finding_ids") or [])
                hint = (f"pass allow_lossy=True to overwrite anyway, or omit finding id(s) [{fids}] from "
                        "autofix_ids so other fixes can run")
            else:
                hint = ("pass allow_lossy=True to overwrite anyway, or use export={path} / write_back=False to keep "
                        "the scene object untouched")
            raise PlumbError(
                "INVALID_ARGS",
                f"refusing lossy mesh write-back on '{ob.name}': would drop {', '.join(refuse)}",
                mutated=False,
                lossy_data=refuse,
                hint=hint,
            )
        copied = _make_single_user(ob, _choice(it.get("single_user", "make"), "single_user", ("make", "error")))
        if ob.data.shape_keys:
            ob.shape_key_clear()
        if refuse:
            warnings.append(f"'{ob.name}': dropped {', '.join(refuse)} (allow_lossy=True)")
        if warn_attrs:
            extra = "; re-run scene_edit shade(mode='auto') to restore hard edges" if (
                "sharp_edge" in warn_attrs or "custom_normal" in warn_attrs) else ""
            warnings.append(f"'{ob.name}': write-back dropped {', '.join(warn_attrs)}{extra}")
        introspect.fill_mesh(ob.data, V, F, UV, uv_name=fd["uv_name"])
        transferred_mats = introspect.apply_face_data(ob, V, F, fd)
        if transferred_mats > 1:
            warnings.append(f"'{ob.name}': transferred {transferred_mats} per-face materials via nearest-surface mapping")
        baked = [m.name for m in ob.modifiers] if it.get("bake_modifiers") else []
        for n in baked:  # the geometry was the evaluated stack; keeping the modifiers would apply them twice
            ob.modifiers.remove(ob.modifiers[n])
        if baked:
            warnings.append(f"'{ob.name}': modifiers {baked} are baked into the new mesh and were removed")
        return {"object": ob.name, "verts": len(V), "tris": len(F), "made_single_user": copied, "baked": baked,
                "transferred_materials": transferred_mats}
    new = it.get("new") or {}
    name = new.get("name") or "Mesh"
    if name in bpy.data.objects:
        raise _bad(f"an object named '{name}' already exists", mutated=False)
    me = bpy.data.meshes.new(name)
    introspect.fill_mesh(me, V, F, UV)
    ob = bpy.data.objects.new(name, me)
    _collection(new.get("collection")).objects.link(ob)
    if new.get("location") is not None:
        ob.location = _vec(new["location"], "location")
    return {"object": ob.name, "verts": len(V), "tris": len(F), "added": True}


def npz_op(p):
    """Worker fallbacks for the native pipeline on a throwaway object that never stays in the scene:
    op=decimate (Decimate modifier, `ratio`) or op=smart_project (UVs). Reads p['in'], writes p['out']."""
    V, F, UV = introspect.load_npz(p["in"])
    me = bpy.data.meshes.new("__plumb_tmp")
    introspect.fill_mesh(me, V, F, UV)
    ob = bpy.data.objects.new("__plumb_tmp", me)
    bpy.context.scene.collection.objects.link(ob)
    vl = bpy.context.view_layer
    prev = vl.objects.active
    try:
        if p["op"] == "decimate":
            mod = ob.modifiers.new("Decimate", "DECIMATE")
            mod.ratio = min(1.0, max(1e-4, float(p["ratio"])))
            vl.update()
            V2, F2, UV2 = introspect._tri_arrays(ob.evaluated_get(bpy.context.evaluated_depsgraph_get()).data)
        elif p["op"] == "smart_project":
            vl.objects.active = ob
            with bpy.context.temp_override(object=ob, active_object=ob, selected_objects=[ob],
                                           selected_editable_objects=[ob]):
                OPS["mode_set"](mode="EDIT")
                OPS["select_all"](action="SELECT")
                OPS["smart_project"](island_margin=float(p.get("margin", 0.02)))
                OPS["mode_set"](mode="OBJECT")
            V2, F2, UV2 = introspect._tri_arrays(ob.data)
        else:
            raise _bad(f"unknown npz op {p['op']!r}")
    finally:
        vl.objects.active = prev
        bpy.data.objects.remove(ob, do_unlink=True)
        bpy.data.meshes.remove(me, do_unlink=True)
    np.savez(p["out"], V=V2, F=F2, UV=UV2)
    return {"out": p["out"], "verts": len(V2), "tris": len(F2), "uv": bool(len(UV2))}


# --------------------------------------------------------------------------- batch

def _refs(op):
    refs = _names(op) + (_names(op, "child") if op["op"] == "parent" else [])
    if op["op"] == "parent" and op.get("parent"):
        refs.append(op["parent"])
    if op["op"] == "snap" and op.get("onto", "ground") != "ground":
        refs += _names(op, "onto")
    return refs


def _precheck(ops):
    """Validate the whole batch before anything changes; simulate the names each op creates or removes."""
    if not isinstance(ops, list) or not ops:
        raise _bad("ops must be a non-empty list", mutated=False)
    known, open_world = set(bpy.data.objects.keys()), False
    for i, op in enumerate(ops):
        try:
            if not isinstance(op, dict) or op.get("op") not in SPEC:
                raise _bad(f"unknown op {op.get('op') if isinstance(op, dict) else op!r}",
                           did_you_mean=did_you_mean(op.get("op") if isinstance(op, dict) else op, SPEC))
            kind = op["op"]
            extra = set(op) - SPEC[kind] - {"op"}
            if extra:
                f = sorted(extra)[0]
                raise _bad(f"op '{kind}' has no field '{f}'", did_you_mean=did_you_mean(f, SPEC[kind]))
            missing = [n for n in _refs(op) if n not in known]
            if missing and not open_world:
                raise not_found("object", missing[0], known)
            names = _names(op)
            if kind == "add":
                if op.get("name") is not None and (not isinstance(op["name"], str) or not op["name"]):
                    raise _bad("name must be a non-empty string")
                name = op.get("name") or unique_name(DEFAULT_NAME.get(op.get("kind"), "Object"), known)
                if name in known:
                    raise _bad(f"an object named '{name}' already exists",
                               hint="pick another name, or delete/rename the existing object first")
                known.add(name)
            elif kind == "duplicate":
                for n in names:
                    for _ in range(op.get("count", 1) if isinstance(op.get("count", 1), int) else 1):
                        known.add(unique_name(n, known))
            elif kind == "rename":
                new = _names(op, "new_names")
                if len(new) != len(names) or len(set(new)) != len(new):
                    raise _bad("rename needs names and new_names of equal length, new names unique")
                known -= set(names)
                clash = [n for n in new if n in known]
                if clash:
                    raise _bad(f"an object named '{clash[0]}' already exists")
                known |= set(new)
            elif kind == "delete":
                known -= set(names)
            elif kind == "import":
                if op.get("name"):
                    if op["name"] in known:
                        raise _bad(f"an object named '{op['name']}' already exists")
                    known.add(op["name"])
                open_world = True  # imported files bring names we can't predict; later ops check at run time
        except PlumbError as e:
            e.extra.update(op_index=i, mutated=False)
            raise


def run_batch(ops):
    _precheck(ops)
    results, warnings = [], []
    for i, op in enumerate(ops):
        try:
            results.append(HANDLERS[op["op"]](op, warnings))
        except PlumbError as e:
            e.extra.setdefault("mutated", i > 0)
            e.extra.setdefault("op_index", i)
            raise
        except Exception as e:
            raise PlumbError("EXEC_ERROR", f"op {i} ({op['op']}) failed: {type(e).__name__}: {e}",
                             op_index=i, mutated=True)
        bpy.context.view_layer.update()
    return results, warnings
