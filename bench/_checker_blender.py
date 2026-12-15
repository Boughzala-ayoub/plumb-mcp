"""Independent Blender-side geometry & manifest inspector for bench/checker.py.

Owned by Antigravity (Reviewer & Tester). Imports NOTHING from plumb_mcp.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys

import bmesh
import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree


def _load_file(path: str) -> None:
    ext = os.path.splitext(path)[1].lower()
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if ext == ".blend":
        bpy.ops.wm.open_mainfile(filepath=path)
    elif ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".ply":
        bpy.ops.wm.ply_import(filepath=path)
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    else:
        raise ValueError(f"Unsupported file type: {ext}")
    bpy.context.view_layer.update()


def _eval_mesh_copy(obj, depsgraph):
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    return eval_obj, mesh


def _world_aabb(obj, depsgraph) -> list[list[float]]:
    eval_obj = obj.evaluated_get(depsgraph)
    mw = eval_obj.matrix_world
    if eval_obj.type == "MESH":
        mesh = eval_obj.to_mesh()
        try:
            n = len(mesh.vertices)
            if n > 0:
                co = np.empty(n * 3, dtype=np.float64)
                mesh.vertices.foreach_get("co", co)
                pts = co.reshape(n, 3)
                mat = np.array(mw, dtype=np.float64)
                wpts = pts @ mat[:3, :3].T + mat[:3, 3]
                return [wpts.min(axis=0).tolist(), wpts.max(axis=0).tolist()]
        finally:
            eval_obj.to_mesh_clear()
    corners = [mw @ Vector(c) for c in eval_obj.bound_box]
    mn = [min(p[i] for p in corners) for i in range(3)]
    mx = [max(p[i] for p in corners) for i in range(3)]
    return [mn, mx]


def _aabb_overlap(a, b, margin: float = 1e-4) -> bool:
    for i in range(3):
        if a[1][i] + margin < b[0][i] or b[1][i] + margin < a[0][i]:
            return False
    return True


def _aabb_intersection_volume_cm3(a, b) -> float:
    """Exact mathematical upper bound on Vol(A ∩ B) in cm^3."""
    vol_m3 = 1.0
    for i in range(3):
        d = min(a[1][i], b[1][i]) - max(a[0][i], b[0][i])
        if d <= 0.0:
            return 0.0
        vol_m3 *= d
    return vol_m3 * 1e6


def _exact_intersection_volume_m3(obj_a, obj_b) -> float:
    """B8: Exact boolean INTERSECT volume using Blender's EXACT solver on temporary copies."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    # Create clean world-space mesh copies so modifiers/transforms don't interfere
    def make_world_copy(src, tag):
        eo = src.evaluated_get(depsgraph)
        me = eo.to_mesh()
        try:
            new_me = bpy.data.meshes.new(f"__chk_{tag}_me")
            bm = bmesh.new()
            bm.from_mesh(me)
            bmesh.ops.transform(bm, matrix=eo.matrix_world, verts=bm.verts)
            bmesh.ops.triangulate(bm, faces=bm.faces)
            bm.to_mesh(new_me)
            bm.free()
        finally:
            eo.to_mesh_clear()
        o = bpy.data.objects.new(f"__chk_{tag}", new_me)
        bpy.context.scene.collection.objects.link(o)
        return o

    ca = make_world_copy(obj_a, "a")
    cb = make_world_copy(obj_b, "b")
    vol = 0.0
    try:
        mod = ca.modifiers.new(name="__chk_bool", type="BOOLEAN")
        mod.operation = "INTERSECT"
        mod.solver = "EXACT"
        mod.object = cb
        bpy.context.view_layer.update()
        dg2 = bpy.context.evaluated_depsgraph_get()
        ea = ca.evaluated_get(dg2)
        res_me = ea.to_mesh()
        try:
            if len(res_me.polygons) > 0:
                bm = bmesh.new()
                bm.from_mesh(res_me)
                vol = abs(float(bm.calc_volume(signed=False)))
                bm.free()
        finally:
            ea.to_mesh_clear()
    finally:
        me_a, me_b = ca.data, cb.data
        bpy.data.objects.remove(ca, do_unlink=True)
        bpy.data.objects.remove(cb, do_unlink=True)
        bpy.data.meshes.remove(me_a, do_unlink=True)
        bpy.data.meshes.remove(me_b, do_unlink=True)
        bpy.context.view_layer.update()
    return vol


def _objects_touch_within(obj_a, obj_b, depsgraph, tol_m: float) -> bool:
    """Bidirectional surface proximity check via Blender BVHTree (catches inset supports cleanly)."""
    def world_bvh_and_pts(obj):
        eo = obj.evaluated_get(depsgraph)
        me = eo.to_mesh()
        try:
            bm = bmesh.new()
            bm.from_mesh(me)
            bmesh.ops.transform(bm, matrix=eo.matrix_world, verts=bm.verts)
            bmesh.ops.triangulate(bm, faces=bm.faces)
            verts = [v.co.copy() for v in bm.verts]
            # Include face centers + edge midpoints for coarse 8-vert boxes
            for f in bm.faces:
                verts.append(f.calc_center_median().copy())
            bvh = BVHTree.FromBMesh(bm)
            bm.free()
            return bvh, verts
        finally:
            eo.to_mesh_clear()

    bvh_a, pts_a = world_bvh_and_pts(obj_a)
    bvh_b, pts_b = world_bvh_and_pts(obj_b)
    if bvh_a.overlap(bvh_b):
        return True
    for p in pts_a:
        _, _, _, d = bvh_b.find_nearest(p, tol_m)
        if d is not None and d <= tol_m:
            return True
    for p in pts_b:
        _, _, _, d = bvh_a.find_nearest(p, tol_m)
        if d is not None and d <= tol_m:
            return True
    return False


def _mesh_topology_and_uvs(obj, depsgraph, weld_m: float = 0.0) -> dict:
    """Independent topology check (with optional position weld for GLB/xatlas seams) + UV extraction."""
    eo = obj.evaluated_get(depsgraph)
    me = eo.to_mesh()
    try:
        bm = bmesh.new()
        bm.from_mesh(me)
        bmesh.ops.transform(bm, matrix=eo.matrix_world, verts=bm.verts)
        raw_tris = sum(max(0, len(f.loops) - 2) for f in bm.faces)

        # Extract UV triangles BEFORE welding (welding can merge UV seams)
        uv_layer = bm.loops.layers.uv.active
        uv_tris = []
        has_uv = uv_layer is not None and len(bm.faces) > 0
        if has_uv:
            bm_tri = bm.copy()
            bmesh.ops.triangulate(bm_tri, faces=bm_tri.faces)
            uv_l = bm_tri.loops.layers.uv.active
            for f in bm_tri.faces:
                if len(f.loops) == 3:
                    uv_tris.append([[float(l[uv_l].uv.x), float(l[uv_l].uv.y)] for l in f.loops])
            bm_tri.free()

        # Weld copy for manifold + component check (B8 rule)
        if weld_m > 0.0:
            bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=weld_m)
            # Remove degenerate edges/faces produced by weld
            bmesh.ops.dissolve_degenerate(bm, dist=1e-7, edges=bm.edges)

        # Connected components by face area
        bm.faces.ensure_lookup_table()
        visited = set()
        comp_areas = []
        for f in bm.faces:
            if f.index in visited:
                continue
            stack = [f]
            visited.add(f.index)
            area = 0.0
            while stack:
                cur = stack.pop()
                area += cur.calc_area()
                for e in cur.edges:
                    for lf in e.link_faces:
                        if lf.index not in visited:
                            visited.add(lf.index)
                            stack.append(lf)
            comp_areas.append(area)

        non_manifold_edges = sum(1 for e in bm.edges if not e.is_manifold)
        boundary_edges = sum(1 for e in bm.edges if len(e.link_faces) == 1)
        is_manifold = len(bm.edges) > 0 and non_manifold_edges == 0
        signed_vol = float(bm.calc_volume(signed=True)) if is_manifold else 0.0

        # Export triangulated world vertices & faces for Hausdorff if requested
        bmesh.ops.triangulate(bm, faces=bm.faces)
        bm.verts.ensure_lookup_table()
        verts = [[v.co.x, v.co.y, v.co.z] for v in bm.verts]
        faces = [[v.index for v in f.verts] for f in bm.faces if len(f.verts) == 3]
        bm.free()

        return {
            "tris": int(raw_tris),
            "verts": len(verts),
            "is_manifold": bool(is_manifold),
            "non_manifold_edges": int(non_manifold_edges),
            "boundary_edges": int(boundary_edges),
            "signed_volume": signed_vol,
            "component_areas": sorted(comp_areas, reverse=True),
            "has_uv": bool(has_uv),
            "uv_tris": uv_tris,
            "world_verts": verts,
            "world_faces": faces,
        }
    finally:
        eo.to_mesh_clear()


def _independent_manifest() -> dict:
    """Compute a completely independent scene fingerprint (objects, transforms, mesh attrs, materials)."""
    bpy.context.view_layer.update()
    dg = bpy.context.evaluated_depsgraph_get()
    objs = {}
    for o in sorted(bpy.data.objects, key=lambda x: x.name):
        rec = {
            "type": o.type,
            "parent": o.parent.name if o.parent else None,
            "matrix_world": [[round(v, 7) for v in row] for row in o.matrix_world],
            "scale": [round(v, 7) for v in o.scale],
            "materials": [s.material.name if s.material else None for s in o.material_slots],
            "modifiers": [(m.name, m.type) for m in o.modifiers],
            "custom_props": {k: repr(o[k]) for k in sorted(o.keys())},
        }
        if o.type == "MESH" and o.data is not None:
            h = hashlib.blake2b(digest_size=16)
            me = o.data
            h.update(f"{len(me.vertices)}:{len(me.edges)}:{len(me.polygons)}".encode())
            if len(me.vertices) > 0:
                buf = np.empty(len(me.vertices) * 3, dtype=np.float32)
                me.vertices.foreach_get("co", buf)
                h.update(buf.tobytes())
            if len(me.loops) > 0:
                lbuf = np.empty(len(me.loops), dtype=np.int32)
                me.loops.foreach_get("vertex_index", lbuf)
                h.update(lbuf.tobytes())
            for attr in me.attributes:
                if attr.name.startswith(".") and attr.name not in (".sharp_edge", ".sharp_face"):
                    continue
                h.update(f"{attr.name}:{attr.domain}:{attr.data_type}".encode())
                try:
                    n = len(attr.data)
                    if attr.data_type in ("FLOAT", "INT", "BOOLEAN"):
                        arr = np.empty(n, dtype=np.float32 if attr.data_type == "FLOAT" else np.int32)
                        attr.data.foreach_get("value", arr)
                        h.update(arr.tobytes())
                    elif attr.data_type == "FLOAT2":
                        arr = np.empty(n * 2, dtype=np.float32)
                        attr.data.foreach_get("vector", arr)
                        h.update(arr.tobytes())
                    elif attr.data_type == "FLOAT_VECTOR":
                        arr = np.empty(n * 3, dtype=np.float32)
                        attr.data.foreach_get("vector", arr)
                        h.update(arr.tobytes())
                except Exception:
                    pass
            rec["mesh_hash"] = h.hexdigest()
            rec["world_aabb"] = _world_aabb(o, dg)
        objs[o.name] = rec

    mats = {}
    for m in sorted(bpy.data.materials, key=lambda x: x.name):
        mh = hashlib.blake2b(digest_size=16)
        mh.update(f"{m.use_nodes}:{tuple(round(v, 5) for v in m.diffuse_color)}".encode())
        if m.use_nodes and m.node_tree:
            for n in sorted(m.node_tree.nodes, key=lambda x: x.name):
                mh.update(f"{n.name}:{n.type}".encode())
                for inp in n.inputs:
                    if hasattr(inp, "default_value"):
                        dv = inp.default_value
                        try:
                            val = tuple(round(float(x), 5) for x in dv)
                        except TypeError:
                            val = repr(dv)
                        mh.update(f"{inp.name}={val}".encode())
            for lk in m.node_tree.links:
                mh.update(f"{lk.from_node.name}.{lk.from_socket.name}->{lk.to_node.name}.{lk.to_socket.name}".encode())
        mats[m.name] = mh.hexdigest()

    scene = bpy.context.scene
    scene_sig = {
        "frame_start": scene.frame_start,
        "frame_end": scene.frame_end,
        "render_engine": scene.render.engine,
        "cycles_samples": getattr(scene.cycles, "samples", None),
        "world_color": tuple(round(v, 5) for v in scene.world.color) if scene.world else None,
        "custom_props": {k: repr(scene[k]) for k in sorted(scene.keys())},
    }
    return {"objects": objs, "materials": mats, "scene": scene_sig}


def cmd_inspect_scene(path: str, pairs: list[list[str]] | None, check_ground: bool, ground_z: float, contact_mm: float, check_topology: bool, weld_m: float, dump_uvs_path: str | None) -> dict:
    _load_file(path)
    dg = bpy.context.evaluated_depsgraph_get()
    mesh_objs = [o for o in sorted(bpy.data.objects, key=lambda x: x.name) if o.type == "MESH"]
    aabbs = {o.name: _world_aabb(o, dg) for o in mesh_objs}
    tol_m = contact_mm / 1000.0

    # Pairwise EXACT boolean intersection volume (Vol(A ∩ B) <= Vol(AABB_A ∩ AABB_B))
    if pairs is None:
        cand_pairs = []
        for i in range(len(mesh_objs)):
            for j in range(i + 1, len(mesh_objs)):
                oa, ob = mesh_objs[i], mesh_objs[j]
                if _aabb_intersection_volume_cm3(aabbs[oa.name], aabbs[ob.name]) > 0.05:
                    cand_pairs.append((oa, ob))
    else:
        by_name = {o.name: o for o in mesh_objs}
        cand_pairs = [
            (by_name[a], by_name[b])
            for a, b in pairs
            if a in by_name and b in by_name
            and _aabb_intersection_volume_cm3(aabbs[a], aabbs[b]) > 0.05
        ]

    intersections = []
    for oa, ob in cand_pairs:
        aabb_cap = _aabb_intersection_volume_cm3(aabbs[oa.name], aabbs[ob.name])
        vol_m3 = _exact_intersection_volume_m3(oa, ob)
        vol_cm3 = min(vol_m3 * 1e6, aabb_cap)
        if vol_cm3 > 1e-4:
            intersections.append({"a": oa.name, "b": ob.name, "volume_cm3": round(vol_cm3, 6)})

    # Grounding via contact-chain-to-ground (Fable R2)
    grounded = {}
    if check_ground:
        adj: dict[str, set[str]] = {o.name: set() for o in mesh_objs}
        direct_ground = set()
        for o in mesh_objs:
            mn_z, mx_z = aabbs[o.name][0][2], aabbs[o.name][1][2]
            # Floor slab itself (spans ground_z) or resting on ground_z within tol
            if (mn_z <= ground_z + tol_m and mx_z >= ground_z - tol_m) or abs(mn_z - ground_z) <= tol_m:
                direct_ground.add(o.name)
        for i in range(len(mesh_objs)):
            for j in range(i + 1, len(mesh_objs)):
                oa, ob = mesh_objs[i], mesh_objs[j]
                if _aabb_overlap(aabbs[oa.name], aabbs[ob.name], margin=tol_m + 1e-4):
                    if _objects_touch_within(oa, ob, dg, tol_m):
                        adj[oa.name].add(ob.name)
                        adj[ob.name].add(oa.name)
        # BFS from direct_ground
        reached = set(direct_ground)
        queue = list(direct_ground)
        while queue:
            cur = queue.pop(0)
            for nb in adj[cur]:
                if nb not in reached:
                    reached.add(nb)
                    queue.append(nb)
        for o in mesh_objs:
            grounded[o.name] = o.name in reached

    topo = {}
    uv_dump = {}
    if check_topology:
        for o in mesh_objs:
            info = _mesh_topology_and_uvs(o, dg, weld_m=weld_m)
            uv_dump[o.name] = {
                "uv_tris": info.pop("uv_tris"),
                "world_verts": info.pop("world_verts"),
                "world_faces": info.pop("world_faces"),
            }
            topo[o.name] = info

    if dump_uvs_path and uv_dump:
        np_dict = {}
        for name, d in uv_dump.items():
            np_dict[f"{name}__uv"] = np.array(d["uv_tris"], dtype=np.float32) if d["uv_tris"] else np.zeros((0, 3, 2), dtype=np.float32)
            np_dict[f"{name}__v"] = np.array(d["world_verts"], dtype=np.float32) if d["world_verts"] else np.zeros((0, 3), dtype=np.float32)
            np_dict[f"{name}__f"] = np.array(d["world_faces"], dtype=np.int32) if d["world_faces"] else np.zeros((0, 3), dtype=np.int32)
        np.savez(dump_uvs_path, **np_dict)

    return {
        "object_count": len(bpy.data.objects),
        "mesh_count": len(mesh_objs),
        "objects": {
            o.name: {
                "type": o.type,
                "location": [round(v, 6) for v in o.matrix_world.translation],
                "scale": [round(v, 6) for v in o.scale],
                "world_aabb": aabbs.get(o.name),
            }
            for o in sorted(bpy.data.objects, key=lambda x: x.name)
        },
        "intersections": intersections,
        "grounded": grounded,
        "topology": topo,
    }


def cmd_hausdorff(npz_path: str) -> dict:
    """Exact sample-to-triangle-surface symmetric Hausdorff via Blender C++ BVHTree."""
    with np.load(npz_path) as d:
        va = d["va"]
        fa = d["fa"]
        vb = d["vb"]
        fb = d["fb"]
        pts_a = d["pts_a"]
        pts_b = d["pts_b"]
    bvh_a = BVHTree.FromPolygons(va.tolist(), fa.tolist())
    bvh_b = BVHTree.FromPolygons(vb.tolist(), fb.tolist())
    max_ab = 0.0
    for p in pts_a.tolist():
        _, _, _, dist = bvh_b.find_nearest(Vector(p))
        if dist is not None and dist > max_ab:
            max_ab = dist
    max_ba = 0.0
    for p in pts_b.tolist():
        _, _, _, dist = bvh_a.find_nearest(Vector(p))
        if dist is not None and dist > max_ba:
            max_ba = dist
    return {"max_ab": float(max_ab), "max_ba": float(max_ba), "hausdorff": float(max(max_ab, max_ba))}


def main() -> None:
    argv = sys.argv
    req_path = argv[argv.index("--") + 1]
    with open(req_path, "r", encoding="utf-8") as f:
        req = json.load(f)

    cmd = req["cmd"]
    if cmd == "manifest":
        _load_file(req["path"])
        out = _independent_manifest()
    elif cmd == "inspect":
        out = cmd_inspect_scene(
            path=req["path"],
            pairs=req.get("pairs"),
            check_ground=bool(req.get("check_ground", True)),
            ground_z=float(req.get("ground_z", 0.0)),
            contact_mm=float(req.get("contact_mm", 1.0)),
            check_topology=bool(req.get("check_topology", False)),
            weld_m=float(req.get("weld_m", 0.0)),
            dump_uvs_path=req.get("dump_uvs_path"),
        )
    elif cmd == "hausdorff":
        out = cmd_hausdorff(req["npz_path"])
    else:
        raise ValueError(f"Unknown cmd: {cmd}")

    with open(req["out_json"], "w", encoding="utf-8") as f:
        json.dump(out, f)


if __name__ == "__main__":
    main()
