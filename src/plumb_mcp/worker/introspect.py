"""Manifest (B1) and scene_query sections. Runs inside Blender; numpy here is Blender's bundled one.

Everything in the manifest must survive a snapshot save + reload unchanged (the revision round trip): floats
are rounded to 1e-6, file paths are hashed as normalised absolute paths (relative_remap rewrites `//`
strings), ID pointers are recorded by name, and volatile RNA (session_uid, users, tag, selection) is skipped.
"""
import hashlib
import json
import math
import os
import time

import bpy
import numpy as np

from _plumb_shared.manifest import SCHEMA, PlumbError, did_you_mean, not_found

GEOM_TYPES = {"CURVE", "SURFACE", "FONT", "META"}
_SKIP = {"rna_type", "name_full", "id_type", "session_uid", "is_evaluated", "original", "users", "use_extra_user",
         "is_embedded_data", "is_linked_packed", "is_missing", "is_runtime_data", "is_editable", "tag",
         "is_library_indirect", "library_weak_reference", "asset_data", "override_library", "preview", "select"}
_NODE_SKIP = _SKIP | {"location_absolute", "dimensions", "show_options", "show_preview", "show_texture"}
_ATTR_SKIP = (".select_", ".hide_", ".vs.", ".es.")  # UI state, not geometry
SCENE_PTRS = {"render", "cycles", "cycles_curves", "view_settings", "display_settings", "unit_settings", "eevee",
              "display"}


def r(x, nd=6):
    v = round(float(x), nd)
    return 0.0 if v == 0 else v  # no -0.0


def mat(m):
    return [[r(v) for v in row] for row in m]


def _hash(data):
    s = json.dumps(data, sort_keys=True, separators=(",", ":"), default=lambda o: type(o).__name__)
    return hashlib.blake2b(s.encode(), digest_size=12).hexdigest()


# --------------------------------------------------------------------------- RNA digests

def _abspath(v, lib=None):
    return os.path.normcase(os.path.normpath(bpy.path.abspath(v, library=lib)))


def _plain(v, p=None):
    if isinstance(v, float):
        return r(v)
    if isinstance(v, str):
        return _abspath(v) if v and p is not None and p.subtype in ("FILE_PATH", "DIR_PATH") else v
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, set):
        return sorted(v)
    if isinstance(v, bpy.types.ID):
        return "ID:" + v.name
    try:
        return [_plain(x) for x in v]
    except TypeError:
        return type(v).__name__


def _walk(s, depth, seen, skip=_SKIP, only_ptrs=None):
    """Writable scalars, ID pointers by name, nested structs to `depth`. Collections are skipped (node trees
    are walked explicitly). only_ptrs limits which nested structs are followed at this level."""
    out = {}
    for p in s.bl_rna.properties:
        k = p.identifier
        if k in skip or k.startswith("bl_") or p.type == "COLLECTION":
            continue
        if p.type != "POINTER" and p.is_readonly:
            continue
        try:
            v = getattr(s, k)
        except Exception:
            continue
        if p.type != "POINTER":
            out[k] = _plain(v, p)
        elif v is None or isinstance(v, bpy.types.ID):
            out[k] = None if v is None else "ID:" + v.name
        elif isinstance(v, (bpy.types.Node, bpy.types.NodeSocket)):
            out[k] = "node:" + v.name
        elif depth > 0 and (only_ptrs is None or k in only_ptrs):
            ptr = v.as_pointer()
            if ptr not in seen:
                seen.add(ptr)
                out[k] = _walk(v, depth - 1, seen)
    return out


def _idprop(v):
    if hasattr(v, "to_dict"):
        return {k: _idprop(x) for k, x in v.to_dict().items()}
    if hasattr(v, "to_list"):
        return [_idprop(x) for x in v.to_list()]
    if isinstance(v, dict):
        return {str(k): _idprop(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_idprop(x) for x in v]
    if isinstance(v, bpy.types.ID):
        return "ID:" + v.name
    if isinstance(v, float):
        return r(v)
    if v is None or isinstance(v, (bool, int, str)):
        return v
    return type(v).__name__


def props(owner):
    """ID / struct custom properties (`owner.items()`); bl_rna.properties does not list them."""
    try:
        return {k: _idprop(v) for k, v in owner.items()}
    except Exception:
        return {}


def _tree(nt):
    if nt is None:
        return None
    seen, nodes = set(), []
    for n in nt.nodes:
        d = _walk(n, 1, seen, skip=_NODE_SKIP)
        d["bl_idname"] = n.bl_idname
        d["inputs"] = [[s.identifier, _plain(s.default_value)] for s in n.inputs if hasattr(s, "default_value")]
        d["outputs"] = [[s.identifier, _plain(s.default_value)] for s in n.outputs if hasattr(s, "default_value")]
        nodes.append(d)
    nodes.sort(key=lambda d: d["name"])
    links = sorted([l.from_node.name, l.from_socket.identifier, l.to_node.name, l.to_socket.identifier,
                    l.is_muted] for l in nt.links)
    iface = getattr(nt, "interface", None)
    items = [_walk(i, 0, seen) for i in iface.items_tree] if iface is not None else []
    return {"nodes": nodes, "links": links, "interface": items}


def id_digest(idb, depth=1, only_ptrs=None, tree=None):
    data = _walk(idb, depth, set(), only_ptrs=only_ptrs)
    data["_custom_props"] = props(idb)
    if tree is not None:
        data["_tree"] = _tree(tree)
    return _hash(data)


def datablock_digests():
    trees = lambda idb: getattr(idb, "node_tree", None)  # noqa: E731
    return {
        "materials": {m.name: id_digest(m, tree=trees(m)) for m in bpy.data.materials},
        "node_groups": {g.name: _hash({"tree": _tree(g), "_custom_props": props(g)}) for g in bpy.data.node_groups},
        "lights": {l.name: id_digest(l, tree=trees(l)) for l in bpy.data.lights},
        "cameras": {c.name: id_digest(c) for c in bpy.data.cameras},
        "worlds": {w.name: id_digest(w, tree=trees(w)) for w in bpy.data.worlds},
        "scenes": {s.name: id_digest(s, depth=2, only_ptrs=SCENE_PTRS) for s in bpy.data.scenes},
    }


# --------------------------------------------------------------------------- mesh hash (B1)

def _attr_bytes(a):
    n = len(a.data)
    if n == 0:
        return b""
    rna = a.data[0].bl_rna.properties
    prop = next((k for k in ("value", "vector", "color") if k in rna), None)
    if prop is None:
        return b""
    p = rna[prop]
    if p.type == "STRING":
        return "\0".join(d.value for d in a.data).encode()
    dtype = {"FLOAT": np.float32, "INT": np.int32, "BOOLEAN": np.bool_}[p.type]
    buf = np.empty(n * max(1, p.array_length), dtype=dtype)
    try:
        a.data.foreach_get(prop, buf)
    except (RuntimeError, TypeError, ValueError):  # unexpected layout: slow but exact
        return repr([tuple(getattr(d, prop)) if p.array_length else getattr(d, prop) for d in a.data]).encode()
    return buf.tobytes()


def mesh_hash(me, with_groups):
    """BLAKE2b over every attribute layer (positions, topology, UVs, sharp_*, material_index, colors, custom),
    face offsets, vertex-group weights and shape keys."""
    h = hashlib.blake2b(digest_size=16)
    for a in sorted(me.attributes, key=lambda a: a.name):
        if a.name.startswith(_ATTR_SKIP):
            continue
        h.update(f"{a.name}|{a.domain}|{a.data_type}|".encode())
        h.update(_attr_bytes(a))
    starts = np.empty(len(me.polygons), dtype=np.int32)
    me.polygons.foreach_get("loop_start", starts)
    h.update(b"faces|" + starts.tobytes())
    if with_groups:
        h.update(b"groups|")
        for v in me.vertices:
            for g in v.groups:
                h.update(f"{v.index}:{g.group}:{r(g.weight)};".encode())
    if me.shape_keys:
        for kb in me.shape_keys.key_blocks:
            h.update(json.dumps([kb.name, r(kb.value), kb.mute, kb.relative_key.name, kb.vertex_group,
                                 kb.interpolation, r(kb.slider_min), r(kb.slider_max)]).encode())
            co = np.empty(len(kb.data) * 3, dtype=np.float32)
            kb.data.foreach_get("co", co)
            h.update(co.tobytes())
    return h.hexdigest()


# --------------------------------------------------------------------------- evaluated geometry

def _eval_mesh(ob, dg):
    """(mesh, cleanup) for the evaluated geometry of ob, or (None, None)."""
    ob_eval = ob.evaluated_get(dg)
    if ob.type == "MESH":
        return ob_eval.data, None
    if ob.type in GEOM_TYPES:
        try:
            return ob_eval.to_mesh(), ob_eval.to_mesh_clear
        except RuntimeError:
            return None, None
    return None, None


def _coords(me):
    co = np.empty(len(me.vertices) * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    return co.reshape(-1, 3).astype(np.float64)


def to_world(ob, co):
    m = np.array(ob.matrix_world, dtype=np.float64)
    return co @ m[:3, :3].T + m[:3, 3]


def world_mesh(ob, dg):
    """World-space evaluated vertices (n,3) and polygons (list of vertex-index tuples); (None, None) if no geometry."""
    me, cleanup = _eval_mesh(ob, dg)
    if me is None:
        return None, None
    try:
        co = to_world(ob, _coords(me))
        cv = np.empty(len(me.loops), dtype=np.int32)
        me.loops.foreach_get("vertex_index", cv)
        starts = np.empty(len(me.polygons), dtype=np.int32)
        me.polygons.foreach_get("loop_start", starts)
        polys = [tuple(p) for p in np.split(cv, starts[1:])] if len(starts) else []
        return co, polys
    finally:
        if cleanup:
            cleanup()


def world_aabb(ob, dg):
    """((min), (max)) in world space from the evaluated vertices; a point for empties, cameras and lights."""
    me, cleanup = _eval_mesh(ob, dg)
    try:
        if me is not None and len(me.vertices):
            w = to_world(ob, _coords(me))
            return w.min(axis=0), w.max(axis=0)
    finally:
        if cleanup:
            cleanup()
    t = np.array(ob.matrix_world.translation, dtype=np.float64)
    return t, t


# --------------------------------------------------------------------------- manifest

def _in_view_layer(ob):
    try:
        return not ob.hide_get()
    except RuntimeError:  # not in the active view layer at all
        return None


# Modifiers whose result can change without their own RNA or the mesh data changing (time, caches, sims,
# node groups whose content the modifier digest doesn't walk). Any modifier pointing at another ID counts too.
_VOLATILE_MODS = {"NODES", "WAVE", "OCEAN", "MESH_CACHE", "MESH_SEQUENCE_CACHE", "CLOTH", "SOFT_BODY", "FLUID",
                  "DYNAMIC_PAINT", "EXPLODE", "PARTICLE_SYSTEM", "COLLISION", "SURFACE", "PARTICLE_INSTANCE"}


def geom_external(ob):
    """True when the evaluated local geometry can depend on anything outside (mesh data, modifier RNA): the
    geometry cache must not reuse it. Constraints are left out on purpose: they move matrix_world, which the
    manifest records fresh on every commit, and never change local geometry."""
    if ob.type != "MESH":
        return ob.type in GEOM_TYPES  # curve/text data digests skip splines and body text: never cache these
    for m in ob.modifiers:
        if m.type in _VOLATILE_MODS:
            return True
        for p in m.bl_rna.properties:
            if p.type == "POINTER" and p.identifier != "rna_type":
                v = getattr(m, p.identifier, None)
                if isinstance(v, bpy.types.ID) and v != ob:
                    return True
    return False


def object_entry(ob, dg, hashes):
    mw = ob.matrix_world
    loc, rot, sca = mw.decompose()
    e = {"type": ob.type, "data": ob.data.name if ob.data else None, "data_users": ob.data.users if ob.data else 0,
         # the channel apply_transform bakes; Matrix.to_scale() can't return negative components
         "local_scale": [r(a * b) for a, b in zip(ob.scale, ob.delta_scale)],
         "geom_external": geom_external(ob),
         "parent": ob.parent.name if ob.parent else None,
         "parent_inverse": mat(ob.matrix_parent_inverse) if ob.parent else None,
         "collections": sorted(c.name for c in ob.users_collection), "matrix_world": mat(mw),
         "location": [r(v) for v in loc], "rotation_deg": [r(math.degrees(v)) for v in rot.to_euler("XYZ")],
         "scale": [r(v) for v in sca],
         "materials": [s.material.name if s.material else None for s in ob.material_slots],
         "visible": {"viewport": not ob.hide_viewport, "render": not ob.hide_render,
                     "view_layer": _in_view_layer(ob)},
         "props": props(ob), "vertex_groups": [g.name for g in ob.vertex_groups],
         "modifiers": [{"type": m.type, "name": m.name,
                        "digest": _hash([_walk(m, 1, set()), props(m)])} for m in ob.modifiers],
         "constraints": [{"type": c.type, "name": c.name, "digest": _hash(_walk(c, 1, set()))}
                         for c in ob.constraints]}
    me, cleanup = _eval_mesh(ob, dg)
    try:
        if me is not None:
            totals = np.empty(len(me.polygons), dtype=np.int32)
            me.polygons.foreach_get("loop_total", totals)
            e.update(verts=len(me.vertices), faces=len(me.polygons), tris=int((totals - 2).sum()))
            if len(me.vertices):
                w = to_world(ob, _coords(me))
                e["aabb"] = [[r(v) for v in w.min(axis=0)], [r(v) for v in w.max(axis=0)]]
    finally:
        if cleanup:
            cleanup()
    if "aabb" not in e:
        e.update(verts=e.get("verts", 0), faces=e.get("faces", 0), tris=e.get("tris", 0),
                 aabb=[e["location"], e["location"]])
    t = time.perf_counter()
    if ob.type == "MESH":
        key = (ob.data.name_full, bool(ob.vertex_groups))  # name_full: a linked mesh may share a local name
        if key not in hashes:
            hashes[key] = mesh_hash(ob.data, key[1])
        e["data_hash"] = hashes[key]
    elif ob.data is not None:
        e["data_hash"] = id_digest(ob.data)
    else:
        e["data_hash"] = None
    hashes["_ms"] = hashes.get("_ms", 0.0) + (time.perf_counter() - t) * 1000
    return e


def manifest():
    """(manifest, timing_ms). The caller has run view_layer.update()."""
    t0 = time.perf_counter()
    dg = bpy.context.evaluated_depsgraph_get()
    hashes = {}
    # ponytail: rehashes every mesh on each commit (11 ms at 70 objects); cache on the depsgraph updated set if
    # scenes get large. Keyed by ob.name, so a linked object that shares a local object's name collides.
    objects = {ob.name: object_entry(ob, dg, hashes) for ob in bpy.data.objects}
    t1 = time.perf_counter()
    blocks = datablock_digests()
    t2 = time.perf_counter()
    hash_ms = hashes.get("_ms", 0.0)
    timing = {"objects_ms": round((t1 - t0) * 1000 - hash_ms, 2), "mesh_hash_ms": round(hash_ms, 2),
              "rna_digest_ms": round((t2 - t1) * 1000, 2), "total_ms": round((t2 - t0) * 1000, 2)}
    return {"schema": SCHEMA, "blender": bpy.app.version_string, "objects": objects, "datablocks": blocks}, timing


# --------------------------------------------------------------------------- geometry export / import (3.3)

def _tri_arrays(me):
    """Local-space V float32 (n,3), triangles F int32 (m,3), per-corner UV float32 (m,3,2) (empty: no UV map)."""
    co = np.empty(len(me.vertices) * 3, dtype=np.float32)
    me.vertices.foreach_get("co", co)
    lt = me.loop_triangles
    tv = np.empty(len(lt) * 3, dtype=np.int32)
    lt.foreach_get("vertices", tv)
    uv = np.zeros((0, 3, 2), dtype=np.float32)
    layer = me.uv_layers.active
    if layer is not None and len(lt):
        tl = np.empty(len(lt) * 3, dtype=np.int32)
        lt.foreach_get("loops", tl)
        allv = np.empty(len(me.loops) * 2, dtype=np.float32)
        me.attributes[layer.name].data.foreach_get("vector", allv)
        uv = allv.reshape(-1, 2)[tl].reshape(-1, 3, 2)
    return co.reshape(-1, 3), tv.reshape(-1, 3), uv


def export_geometry(items):
    """items [{object, path}]: evaluated object-local geometry of each object to an .npz (V, F, UV)."""
    t0 = time.perf_counter()
    dg = bpy.context.evaluated_depsgraph_get()
    out = {}
    for it in items:
        ob = bpy.data.objects.get(it["object"])
        if ob is None:
            raise not_found("object", it["object"], bpy.data.objects.keys())
        me, cleanup = _eval_mesh(ob, dg)
        if me is None:
            raise PlumbError("INVALID_ARGS", f"'{ob.name}' ({ob.type}) has no geometry to export")
        try:
            V, F, UV = _tri_arrays(me)
        finally:
            if cleanup:
                cleanup()
        os.makedirs(os.path.dirname(it["path"]), exist_ok=True)
        tmp = it["path"] + ".tmp.npz"  # np.savez appends .npz to names without it
        np.savez(tmp, V=V, F=F, UV=UV)
        os.replace(tmp, it["path"])  # a reader never sees half a cache file
        out[ob.name] = {"path": it["path"], "verts": len(V), "tris": len(F), "uv": bool(len(UV))}
    return {"objects": out, "ms": round((time.perf_counter() - t0) * 1000, 2)}


def fill_mesh(me, V, F, UV):
    """Replace me's geometry with triangles; materials stay, other attributes are dropped."""
    V = np.ascontiguousarray(V, dtype=np.float32).reshape(-1, 3)
    F = np.ascontiguousarray(F, dtype=np.int32).reshape(-1, 3)
    if len(F) and (F.min() < 0 or F.max() >= len(V)):
        raise PlumbError("INVALID_ARGS", "geometry has face indices outside the vertex array")
    me.clear_geometry()
    me.vertices.add(len(V))
    me.vertices.foreach_set("co", V.ravel())
    me.loops.add(len(F) * 3)
    me.loops.foreach_set("vertex_index", F.ravel())
    me.polygons.add(len(F))
    me.polygons.foreach_set("loop_start", np.arange(0, 3 * len(F), 3, dtype=np.int32))
    me.update(calc_edges=True)
    if UV is not None and len(UV) == len(F) and len(F):
        layer = me.uv_layers.new(name="UVMap")
        me.attributes[layer.name].data.foreach_set("vector", np.ascontiguousarray(UV, dtype=np.float32).ravel())
    me.update()


def load_npz(path):
    with np.load(path) as d:
        return d["V"], d["F"], d["UV"] if "UV" in d.files else None


# --------------------------------------------------------------------------- scene_query sections

def _rel(p):
    return [r(v, 4) for v in p]


def _pick(names, coll, kind):
    if not names:
        return list(coll)
    missing = [n for n in names if n not in coll]
    if missing:
        raise not_found(kind, missing[0], coll.keys())
    return [coll[n] for n in names]


def _file_ids():
    for kind in ("images", "libraries", "sounds", "fonts", "movieclips", "volumes", "cache_files"):
        for idb in getattr(bpy.data, kind):
            fp = getattr(idb, "filepath", "")
            if not fp or fp == "<builtin>" or getattr(idb, "packed_file", None) is not None:
                continue
            if kind == "images" and idb.source not in ("FILE", "SEQUENCE", "MOVIE", "TILED"):
                continue
            yield kind, idb, fp


def query(section, names, fields, limit, state):
    if section == "datablocks":
        out = {}
        for p in bpy.data.bl_rna.properties:
            if p.type != "COLLECTION" or p.identifier in ("window_managers", "screens", "workspaces"):
                continue
            coll = getattr(bpy.data, p.identifier)
            if len(coll):
                out[p.identifier] = {"count": len(coll), "names": [i.name for i in list(coll)[:limit]]}
        return {"datablocks": out}
    if section in ("missing_files", "path"):
        rows = []
        for kind, idb, fp in _file_ids():
            ab = bpy.path.abspath(fp, library=idb.library)
            rows.append({"kind": kind, "name": idb.name, "filepath": fp, "abspath": os.path.normpath(ab),
                         "exists": os.path.exists(ab), "relative": fp.startswith("//")})
        if section == "missing_files":
            return {"missing": [x for x in rows if not x["exists"]][:limit]}
        lp = state.get("logical_path")
        return {"logical_path": lp, "logical_dir": os.path.dirname(lp) if lp else None,
                "snapshot_path": bpy.data.filepath,
                "note": "bpy.data.filepath is the loaded revision snapshot; `//` paths in it are relative to that "
                        "snapshot. scene_save to the logical path rewrites them relative to the source again.",
                "relative_paths": [x for x in rows if x["relative"]][:limit]}
    if section == "libraries":
        return {"libraries": [{"name": lib.name, "filepath": lib.filepath,
                               "abspath": os.path.normpath(bpy.path.abspath(lib.filepath)),
                               "exists": os.path.exists(bpy.path.abspath(lib.filepath)),
                               "is_missing": bool(getattr(lib, "is_missing", False)),
                               "linked_ids": sum(1 for u in lib.users_id)} for lib in bpy.data.libraries][:limit]}
    if section == "materials":
        users = {}
        for ob in bpy.data.objects:
            for s in ob.material_slots:
                if s.material:
                    users.setdefault(s.material.name, []).append(ob.name)
        out = []
        for m in _pick(names, bpy.data.materials, "material")[:limit]:
            d = {"name": m.name, "users": m.users, "objects": users.get(m.name, []),
                 "diffuse_color": _rel(m.diffuse_color)}
            nt = m.node_tree
            bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None) if nt else None
            if bsdf:
                d["principled"] = {s.name: _plain(s.default_value) for s in bsdf.inputs
                                   if s.name in ("Base Color", "Metallic", "Roughness", "Alpha", "Emission Color",
                                                 "Emission Strength", "IOR") and not s.is_linked}
                d["linked_inputs"] = [s.name for s in bsdf.inputs if s.is_linked]
            out.append(d)
        return {"materials": out}
    if section == "cameras_lights":
        sc = bpy.context.scene
        obs = _pick(names, bpy.data.objects, "object")
        cams, lights = [], []
        for ob in obs:
            base = {"object": ob.name, "data": ob.data.name if ob.data else None,
                    "location": _rel(ob.matrix_world.translation),
                    "rotation_deg": _rel([math.degrees(v) for v in ob.matrix_world.to_euler("XYZ")])}
            if ob.type == "CAMERA":
                c = ob.data
                cams.append({**base, "active": sc.camera == ob, "type": c.type, "lens_mm": r(c.lens, 3),
                             "sensor_width": r(c.sensor_width, 3), "clip": [r(c.clip_start), r(c.clip_end)]})
            elif ob.type == "LIGHT":
                l = ob.data
                lights.append({**base, "type": l.type, "energy": r(l.energy, 4), "color": _rel(l.color),
                               "size": r(getattr(l, "shadow_soft_size", 0.0), 4)})
        return {"cameras": cams[:limit], "lights": lights[:limit], "active_camera": sc.camera.name if sc.camera else None}
    if section in ("objects", "object"):
        m, _ = manifest()
        objs = m["objects"]
        sel = names or sorted(objs)
        missing = [n for n in sel if n not in objs]
        if missing:
            raise not_found("object", missing[0], objs)
        rows = [{"name": n, **objs[n]} for n in sel[:limit]]
        if fields:
            rows = [{k: v for k, v in row.items() if k in fields or k == "name"} for row in rows]
        return {"objects": rows}
    raise PlumbError("INVALID_ARGS", f"unknown section {section!r}", did_you_mean=did_you_mean(section, [
        "objects", "object", "datablocks", "missing_files", "libraries", "path", "materials", "cameras_lights"]))


# --------------------------------------------------------------------------- RNA index and bpy_lookup (Phase 3)

_BUILTIN_ENGINES = ["BLENDER_EEVEE", "BLENDER_WORKBENCH"]  # RenderSettings.engine's static list shows only EEVEE
_ENUM_MAX = 400  # longer enums (icons) are left unchecked
_TREE_FOR = (("ShaderNode", "ShaderNodeTree"), ("GeometryNode", "GeometryNodeTree"),
             ("FunctionNode", "GeometryNodeTree"), ("CompositorNode", "CompositorNodeTree"),
             ("TextureNode", "TextureNodeTree"))
_NODE_CACHE = {}


class _Enums:
    def __init__(self, items=None):
        self.items = items if items is not None else []
        self.seen = {tuple(x): i for i, x in enumerate(self.items)}

    def ref(self, p):
        try:
            ids = [i.identifier for i in p.enum_items] or [i.identifier for i in p.enum_items_static]
        except Exception:
            return -1
        if not ids or len(ids) > _ENUM_MAX:
            return -1
        key = tuple(ids)
        if key not in self.seen:
            self.seen[key] = len(self.items)
            self.items.append(ids)
        return self.seen[key]


def _fixed(p):
    ft = getattr(p, "fixed_type", None)
    return ft.identifier if ft is not None else None


def _prop_entry(p, enums):
    if p.type == "POINTER":
        return ["P", _fixed(p)]
    if p.type == "COLLECTION":
        srna = getattr(p, "srna", None)
        return ["C", _fixed(p), srna.identifier if srna is not None else None]
    if p.type == "ENUM":
        return ["E", enums.ref(p), bool(p.is_enum_flag)]
    return ["V"]


def struct_entry(cls, rna, enums, common):
    """Own members only (the Index walks the base chain): RNA properties, RNA functions with their return struct and
    input parameters, and Python-level attributes from dir(cls) (from_pydata, children_recursive, ...)."""
    base = rna.base
    bprops = base.properties if base is not None else ()
    bfuncs = base.functions if base is not None else ()
    p = {x.identifier: _prop_entry(x, enums) for x in rna.properties if x.identifier not in bprops}
    f = {}
    for fn in rna.functions:
        if fn.identifier in bfuncs:
            continue
        ret, params = None, []
        for prm in fn.parameters:
            if prm.is_output:
                if ret is None and prm.type == "POINTER":
                    ret = _fixed(prm)
            else:
                params.append([prm.identifier, enums.ref(prm) if prm.type == "ENUM" else -1])
        f[fn.identifier] = [ret, params]
    bcls = getattr(bpy.types, base.identifier, None) if base is not None else None
    skip = common | set(p) | set(f) | (set(dir(bcls)) if bcls is not None else set())
    x = sorted(a for a in dir(cls) if not a.startswith("_") and a not in skip)
    return {"b": base.identifier if base is not None else None, "p": p, "f": f, "x": x}


def op_entry(op, enums):
    rt = op.get_rna_type()
    return {"p": {x.identifier: (enums.ref(x) if x.type == "ENUM" else -1) for x in rt.properties
                  if x.identifier != "rna_type"}}


def _engines():
    out, todo = list(_BUILTIN_ENGINES), list(bpy.types.RenderEngine.__subclasses__())
    while todo:
        c = todo.pop()
        todo += c.__subclasses__()
        if getattr(c, "bl_idname", None):
            out.append(c.bl_idname)
    return sorted(set(out))


def build_index(schema):
    t0 = time.perf_counter()
    enums = _Enums()
    common = {a for a in dir(bpy.types.bpy_struct) if not a.startswith("_")}
    structs, extra = {}, []
    for n in dir(bpy.types):
        cls = getattr(bpy.types, n, None)
        rna = getattr(cls, "bl_rna", None)
        if rna is None:
            if not n.startswith("_"):
                extra.append(n)
            continue
        try:
            structs[n] = struct_entry(cls, rna, enums, common)
        except Exception:  # an add-on class with a broken RNA definition: leave it out
            pass
    ops = {}
    for mod in dir(bpy.ops):
        m = getattr(bpy.ops, mod)
        for name in dir(m):
            try:
                ops[f"{mod}.{name}"] = op_entry(getattr(m, name), enums)
            except Exception:
                pass
    data = {"schema": schema, "version": bpy.app.version_string, "build_hash": bpy.app.build_hash.decode()
            if isinstance(bpy.app.build_hash, bytes) else str(bpy.app.build_hash),
            "structs": structs, "enums": enums.items, "ops": ops, "types_extra": extra,
            "struct_common": sorted(common), "coll_common": [a for a in dir(bpy.types.bpy_prop_collection)
                                                             if not a.startswith("_")],
            "context_members": [a for a in dir(bpy.context) if not a.startswith("_")],
            "render_engines": _engines()}
    data["build_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return data


def index_path(schema):
    h = bpy.app.build_hash.decode() if isinstance(bpy.app.build_hash, bytes) else str(bpy.app.build_hash)
    return os.path.join(bpy.utils.resource_path("USER"), "plumb", f"rna_index_{bpy.app.version_string.split()[0]}"
                        f"_{h}_s{schema}.json")


def load_index(schema):
    """(data, info): the disk cache for this build and index schema, else a fresh build that is then cached."""
    path = index_path(schema)
    t0 = time.perf_counter()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("schema") == schema:
            return data, {"source": "disk", "path": path, "ms": round((time.perf_counter() - t0) * 1000, 1)}
    except (OSError, ValueError):
        pass
    data = build_index(schema)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))
    os.replace(tmp, path)
    return data, {"source": "built", "path": path, "ms": round((time.perf_counter() - t0) * 1000, 1),
                  "build_ms": data["build_ms"]}


def _socket(s):
    d = {"name": s.name, "identifier": s.identifier, "type": s.type, "bl_idname": s.bl_idname}
    if hasattr(s, "default_value"):
        d["default"] = _plain(s.default_value)
    return d


# Sockets built from the scene, an image or a script rather than from the node type.
_DYNAMIC_NODES = {"NodeGroupInput", "NodeGroupOutput", "CompositorNodeRLayers", "CompositorNodeImage",
                  "CompositorNodeOutputFile", "ShaderNodeScript", "NodeCustomGroup"}


def _dynamic_sockets(n):
    """Group nodes (node_tree), group in/out, and item-driven nodes (capture, repeat, simulation, bake, menu and
    index switch, bundles, closures, format string: any `*_items` collection) have no fixed socket list."""
    rna = n.bl_rna.properties
    return (n.bl_idname in _DYNAMIC_NODES or "node_tree" in rna
            or any(p.type == "COLLECTION" and p.identifier.endswith("_items") for p in rna))


def node_info(idname):
    """Create the node in a throwaway tree (removed again at once) and read its live sockets. Handles nodes.new
    aliases (ShaderNodeBsdfGlossy makes a ShaderNodeBsdfAnisotropic). None when the type doesn't exist."""
    if idname in _NODE_CACHE:
        return _NODE_CACHE[idname]
    trees = [t for pre, t in _TREE_FOR if idname.startswith(pre)] or ["ShaderNodeTree", "GeometryNodeTree",
                                                                    "CompositorNodeTree"]
    info = None
    for tt in trees:
        tree = bpy.data.node_groups.new(".plumb_probe", tt)
        try:
            n = tree.nodes.new(idname)
            info = {"bl_idname": n.bl_idname, "default_name": n.name, "label": n.bl_label, "tree_type": tt,
                    "dynamic": _dynamic_sockets(n),
                    "inputs": [[s.name, s.identifier] for s in n.inputs],
                    "outputs": [[s.name, s.identifier] for s in n.outputs],
                    "inputs_detail": [_socket(s) for s in n.inputs], "outputs_detail": [_socket(s) for s in n.outputs]}
        except (RuntimeError, TypeError):
            info = None
        finally:
            bpy.data.node_groups.remove(tree)
        if info:
            break
    _NODE_CACHE[idname] = info
    return info


def _prop_doc(p):
    d = {"name": p.identifier, "type": p.type, "description": p.description, "readonly": bool(p.is_readonly)}
    if p.type in ("POINTER", "COLLECTION"):
        d["fixed_type"] = _fixed(p)
    else:
        d["subtype"] = p.subtype
        n = getattr(p, "array_length", 0)
        if n:
            d["array_length"] = n
        try:
            if p.type == "ENUM":
                d["default"] = sorted(p.default_flag) if p.is_enum_flag else p.default
                d["enum_items"] = [{"id": i.identifier, "name": i.name} for i in p.enum_items][:_ENUM_MAX]
                d["flag"] = bool(p.is_enum_flag)
            elif n:
                d["default"] = [_plain(v) for v in p.default_array]
            else:
                d["default"] = _plain(p.default)
        except Exception:
            pass
    return d


def _func_doc(fn):
    return {"name": fn.identifier, "description": fn.description,
            "params": [_prop_doc(p) for p in fn.parameters if not p.is_output],
            "returns": [_prop_doc(p) for p in fn.parameters if p.is_output]}


def _type_doc(cls, rna):
    base = rna.base
    sub = [c.bl_rna.identifier for c in cls.__subclasses__() if hasattr(c, "bl_rna")][:40]
    return {"kind": "type", "name": rna.identifier, "base": base.identifier if base else None,
            "description": rna.description, "properties": [_prop_doc(p) for p in rna.properties
                                                           if p.identifier != "rna_type"],
            "functions": [_func_doc(f) for f in rna.functions],
            "python_attrs": sorted(a for a in dir(cls) if not a.startswith("_") and a not in rna.properties
                                   and a not in rna.functions), "subclasses": sorted(sub)}


_SEARCH = []


def _search_rows():
    if not _SEARCH:
        for n in dir(bpy.types):
            rna = getattr(getattr(bpy.types, n, None), "bl_rna", None)
            if rna is None:
                continue
            _SEARCH.append((f"bpy.types.{n}", "type", rna.description or ""))
            base = rna.base
            for p in rna.properties:
                if base is None or p.identifier not in base.properties:
                    _SEARCH.append((f"bpy.types.{n}.{p.identifier}", "property", p.description or ""))
            for fn in rna.functions:
                if base is None or fn.identifier not in base.functions:
                    _SEARCH.append((f"bpy.types.{n}.{fn.identifier}()", "function", fn.description or ""))
        for mod in dir(bpy.ops):
            m = getattr(bpy.ops, mod)
            for name in dir(m):
                try:
                    desc = getattr(m, name).get_rna_type().description
                except Exception:
                    desc = ""
                _SEARCH.append((f"bpy.ops.{mod}.{name}", "operator", desc or ""))
    return _SEARCH


def search(q, limit):
    """Free text over every type, property, function and operator of the running binary: each query word scores in
    the name (x3) or the description (x1); ties go to the shorter name."""
    words = [w for w in q.lower().replace("_", " ").split() if w]
    scored = []
    for name, kind, desc in _search_rows():
        nl, dl = name.lower().replace("_", " "), desc.lower()
        s = sum(3 if w in nl else 1 if w in dl else 0 for w in words)
        hit = sum(1 for w in words if w in nl or w in dl)
        if hit:
            scored.append((-hit, -s, len(name), name, kind, desc))
    scored.sort()
    return [{"name": n, "kind": k, "description": d[:200]} for _, _, _, n, k, d in scored[:limit]]


def lookup(query, limit, hints):
    """bpy_lookup (PLAN 3.2): `bpy.ops.mod.op`, `bpy.types.Type`, `bpy.types.Type.attr` (or `Type.attr`),
    `node:<bl_idname>`, else free-text search. `hints` is lint.py's tables, used when a name is gone."""
    q = query.strip()
    if q.startswith("node:"):
        idname = q[5:].strip()
        info = node_info(idname)
        if info is None:
            h = hints["nodes"].get(idname)
            raise PlumbError("NOT_FOUND", f"node type '{idname}' does not exist in Blender {bpy.app.version_string}",
                             hint=h["hint"] if h else None, did_you_mean=did_you_mean(
                                 idname, [n for n in dir(bpy.types) if "Node" in n]))
        return {"kind": "node", "query": idname, "bl_idname": info["bl_idname"], "label": info["label"],
                "default_name": info["default_name"], "tree_type": info["tree_type"],
                "inputs": info["inputs_detail"], "outputs": info["outputs_detail"],
                "alias": info["bl_idname"] if info["bl_idname"] != idname else None}
    if q.startswith("bpy.ops."):
        parts = q[len("bpy.ops."):].rstrip("()").split(".")
        if len(parts) != 2:
            raise PlumbError("INVALID_ARGS", "operator lookups look like bpy.ops.<module>.<operator>")
        opid = ".".join(parts)
        try:
            op = getattr(getattr(bpy.ops, parts[0]), parts[1])
            rt = op.get_rna_type()
        except Exception:
            h = hints["ops"].get(opid) or hints["ops"].get(parts[0] + ".*")
            allops = [f"{m}.{o}" for m in dir(bpy.ops) for o in dir(getattr(bpy.ops, m))]
            raise PlumbError("NOT_FOUND", f"bpy.ops.{opid} does not exist in Blender {bpy.app.version_string}",
                             hint=h["hint"] if h else None, did_you_mean=did_you_mean(opid, allops))
        return {"kind": "operator", "name": f"bpy.ops.{opid}", "idname": op.idname(), "label": rt.name,
                "description": rt.description, "blocked_in_run_python": opid in hints["blocked"],
                "params": [_prop_doc(p) for p in rt.properties if p.identifier != "rna_type"]}
    name = q[len("bpy.types."):] if q.startswith("bpy.types.") else q
    tname, _, attr = name.partition(".")
    cls = getattr(bpy.types, tname, None)
    if cls is not None and hasattr(cls, "bl_rna") and tname.isidentifier():
        rna = cls.bl_rna
        if not attr:
            return _type_doc(cls, rna)
        attr = attr.rstrip("()")
        if attr in rna.properties:
            return {"kind": "property", "owner": tname, **_prop_doc(rna.properties[attr])}
        if attr in rna.functions:
            return {"kind": "function", "owner": tname, **_func_doc(rna.functions[attr])}
        if attr in dir(cls):
            return {"kind": "python_attr", "owner": tname, "name": attr,
                    "doc": (getattr(getattr(cls, attr, None), "__doc__", None) or "")[:500]}
        h = hints["attrs"].get(attr)
        raise PlumbError("NOT_FOUND", f"{tname}.{attr} does not exist in Blender {bpy.app.version_string}",
                         hint=h["hint"] if h else None, removed_in=h["removed_in"] if h else None,
                         did_you_mean=did_you_mean(attr, [p.identifier for p in rna.properties] +
                                                   [f.identifier for f in rna.functions]))
    if q.startswith("bpy.types."):
        h = hints["types"].get(tname)
        raise PlumbError("NOT_FOUND", f"bpy.types.{tname} does not exist in Blender {bpy.app.version_string}",
                         hint=h["hint"] if h else None, did_you_mean=did_you_mean(tname, dir(bpy.types)))
    return {"kind": "search", "query": q, "results": search(q, limit)}
