"""Tier 0 checks on HEAD's manifest (PLAN 3.2 `verify`). Server side, stdlib only, no geometry needed."""
import math

CHECKS = ("unapplied_scale", "negative_scale", "nan_transform", "empty_mesh", "missing_material", "tri_budget",
          "aabb_ground")
BUDGETS = {"tris_total": 200000, "tris_per_object": 50000}


def _f(check, objects, message, measure, point, fix=None, safety=None, severity="error", threshold=None):
    return {"check": check, "severity": severity, "objects": sorted(objects), "measure": measure,
            "threshold": threshold or {}, "message": message,
            "where": {"world_point": [round(float(v), 6) for v in point]}, "fix": fix,
            "fix_safety": safety if fix else "none"}


def _center(o):
    lo, hi = o["aabb"]
    return [(a + b) / 2 for a, b in zip(lo, hi)]


def children(objs):
    out = {}
    for n, o in objs.items():
        if o.get("parent"):
            out.setdefault(o["parent"], []).append(n)
    return out


def run(manifest, want, budgets=None, ground_z=0.0, tolerances=None, tier=1):
    objs = manifest["objects"]
    kids = children(objs)
    b = {**BUDGETS, **(budgets or {})}
    tol = {"contact_mm": 1.0, "penetration_mm": 0.5, **(tolerances or {})}
    out = []
    for n in sorted(objs):
        o = objs[n]
        mw = o["matrix_world"]
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for row in mw for v in row):
            if "nan_transform" in want:
                out.append(_f("nan_transform", [n], f"{n} has a non-finite transform", {"matrix_world": mw},
                              [0, 0, 0]))
            continue
        if o["type"] != "MESH":
            continue
        s = o.get("local_scale") or o["scale"]
        shared, has_kids = o.get("data_users", 1) > 1, bool(kids.get(n))
        neg = any(v < 0 for v in s)
        if (neg and "negative_scale" in want) or (not neg and "unapplied_scale" in want and
                                                    any(abs(v - 1) > 1e-4 for v in s)):
            why = [w for w, c in ((f"its mesh data has {o['data_users']} users", shared),
                                  (f"it has children {kids.get(n)}", has_kids)) if c]
            out.append(_f("negative_scale" if neg else "unapplied_scale", [n],
                          f"{n} has {'negative' if neg else 'unapplied'} scale {s}"
                          + (f"; review: {' and '.join(why)}" if why else ""),
                          {"scale": s, "data_users": o.get("data_users", 1), "children": kids.get(n, [])},
                          o["location"],
                          {"tool": "scene_edit", "args": {"ops": [{"op": "apply_transform", "names": [n],
                                                                   "location": False, "rotation": False,
                                                                   "scale": True}]}},
                          "review" if (shared or has_kids) else "safe"))
        if "empty_mesh" in want and not o.get("verts"):
            out.append(_f("empty_mesh", [n], f"{n} is a mesh with no vertices", {"verts": 0}, o["location"],
                          severity="warning"))
        if "missing_material" in want and not any(o.get("materials") or []):
            out.append(_f("missing_material", [n], f"{n} has no material", {"slots": len(o.get("materials") or [])},
                          _center(o), severity="warning"))
        if "tri_budget" in want and o.get("tris", 0) > b["tris_per_object"]:
            target = int(b["tris_per_object"] * 0.95)
            out.append(_f("tri_budget", [n], f"{n} has {o['tris']} triangles, over the per-object budget of "
                          f"{b['tris_per_object']}", {"tris": o["tris"], "target_tris": target}, _center(o),
                          {"tool": "mesh_process", "args": {"source": {"object": n},
                                                            "steps": ["decimate", "manifold_check", "uv_unwrap"],
                                                            "target_tris": target}},
                          "review", threshold={"tris_per_object": b["tris_per_object"]}))
    total = sum(o.get("tris", 0) for o in objs.values() if o["type"] == "MESH")
    if "tri_budget" in want and total > b["tris_total"]:
        big = sorted((n for n, o in objs.items() if o["type"] == "MESH"), key=lambda n: -objs[n].get("tris", 0))[:5]
        out.append(_f("tri_budget", big, f"the scene has {total} triangles, over the budget of {b['tris_total']}",
                      {"tris": total, "largest": big}, [0, 0, 0], severity="warning",
                      threshold={"tris_total": b["tris_total"]}))
    if "aabb_ground" in want and tier == 0:  # Tier 1's ground_contact supersedes it
        out += aabb_ground(objs, ground_z, tol)
    return out


def aabb_ground(objs, g, tol):
    """Cheap floating/sinking hint from world AABBs: contact chains over touching boxes, BFS from the ground.
    Boxes over-approximate contact, so this never flags a supported object; Tier 1 measures the real gap."""
    c, pen = tol["contact_mm"] / 1000, tol["penetration_mm"] / 1000
    m = {n: o for n, o in objs.items() if o["type"] == "MESH" and o.get("verts")}
    near = {n: [k for k in m if k != n and all(m[n]["aabb"][0][i] <= m[k]["aabb"][1][i] + c and
                                               m[k]["aabb"][0][i] <= m[n]["aabb"][1][i] + c for i in range(3))]
            for n in m}
    seen = {n for n in m if m[n]["aabb"][0][2] <= g + c}
    queue = list(seen)
    while queue:
        for k in near[queue.pop()]:
            if k not in seen:
                seen.add(k)
                queue.append(k)
    out = []
    for n in sorted(m):
        lo, hi = m[n]["aabb"]
        if n not in seen:
            out.append(_f("aabb_ground", [n], f"{n}'s bounding box touches nothing that reaches the ground "
                          f"(lowest point {lo[2] - g:.4f} m above it); run tier 1 for the real gap",
                          {"kind": "floating", "aabb_gap_mm": round((lo[2] - g) * 1000, 3)}, _center(m[n]),
                          severity="warning"))
        elif lo[2] < g - pen and hi[2] > g + c:
            out.append(_f("aabb_ground", [n], f"{n} reaches {(g - lo[2]) * 1000:.1f} mm below the ground",
                          {"kind": "sinking", "depth_mm": round((g - lo[2]) * 1000, 3)}, _center(m[n]),
                          severity="warning"))
    return out
