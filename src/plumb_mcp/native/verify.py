"""Tier 1 checks on cached local-space geometry (PLAN 3.2 `verify`). Native helper only.

Input objects carry {name, npz, matrix_world}; world space is matrix_world @ local, applied here, so a pure
transform never needs a new export. Findings come back without ids; the server numbers them per revision.
"""
import numpy as np
import trimesh

from . import geom

CHECKS = ("ground_contact", "interpenetration", "clearance", "manifold", "normals", "degenerate", "loose_parts",
          "symmetry", "uv")
TOL = {"contact_mm": 1.0, "clearance_mm": 0.0, "penetration_mm": 0.5, "symmetry_mm": 1.0, "uv_overlap": 0.005}
AXES = "xyz"


def scene_edit(*ops):
    return {"tool": "scene_edit", "args": {"ops": list(ops)}}


def mesh_fix(name, steps, **kw):
    return {"tool": "mesh_process", "args": {"source": {"object": name}, "steps": steps, **kw}}


def finding(check, objects, message, measure, world_point, fix=None, safety=None, severity="error", threshold=None):
    return {"check": check, "severity": severity, "objects": sorted(objects), "measure": measure,
            "threshold": threshold or {}, "message": message,
            "where": {"world_point": [round(float(v), 6) for v in world_point]},
            "fix": fix, "fix_safety": safety if fix else "none"}


def mm(x):
    return round(float(x) * 1000, 3)


class Obj:
    def __init__(self, name, mesh, mw):
        self.name, self.m, self.mw = name, mesh, np.asarray(mw, np.float64)
        self.Vw = geom.to_world(mesh.V, self.mw)
        self.F = mesh.F
        self.lo, self.hi = self.Vw.min(0), self.Vw.max(0)
        self._wman = self._tm = None

    @property
    def wman(self):
        """World-space Manifold, only for objects with the combined certificate."""
        if self._wman is None and self.m.manifold is not None:
            self._wman = geom.transform_manifold(self.m.manifold, self.mw)
        return self._wman

    @property
    def tm(self):
        if self._tm is None:
            self._tm = trimesh.Trimesh(self.Vw, self.F, process=False)
        return self._tm

    @property
    def center(self):
        return (self.lo + self.hi) / 2

    @property
    def box_volume(self):
        return float(np.prod(self.hi - self.lo))


def _pairs(objs, margin):
    """AABB broadphase: index pairs whose boxes overlap once grown by margin. Sort-and-sweep on x."""
    order = sorted(range(len(objs)), key=lambda i: objs[i].lo[0])
    out = []
    for k, i in enumerate(order):
        a = objs[i]
        for j in order[k + 1:]:
            b = objs[j]
            if b.lo[0] > a.hi[0] + margin:
                break
            if np.all(a.lo <= b.hi + margin) and np.all(b.lo <= a.hi + margin):
                out.append((i, j) if objs[i].name < objs[j].name else (j, i))
    return out


def _proximity(a, b, limit):
    """Bidirectional vertex/centroid/edge-midpoint to surface distance: misses edge-to-edge closest pairs, so
    it is an upper bound on the true gap."""
    best = np.inf
    for p, q in ((a, b), (b, a)):
        pts = geom.probe_points(p.Vw, p.F)
        pts = pts[np.all((pts >= q.lo - limit) & (pts <= q.hi + limit), axis=1)]
        if len(pts):
            best = min(best, float(q.tm.nearest.on_surface(pts)[1].min()))
    return best


def _gap(a, b, limit):
    """(gap, exact). manifold3d min_gap is exact on certified pairs and returns 0 when they overlap."""
    if a.wman is not None and b.wman is not None:
        return float(a.wman.min_gap(b.wman, limit)), True
    return _proximity(a, b, limit), False


# --------------------------------------------------------------------------- ground_contact (B2, Fable R2)

def _cast(origins, direction, target):
    """Distances along direction from origins to the first hit on target (trimesh, over Embree if installed)."""
    if not len(origins):
        return np.zeros(0), np.zeros(0, int), np.zeros(0, int)
    d = np.tile(np.asarray(direction, np.float64), (len(origins), 1))
    loc, ray, tri = target.ray.intersects_location(origins, d, multiple_hits=False)
    return np.einsum("ij,ij->i", loc - origins[ray], d[ray]), ray, tri


def _concat(objs):
    V = np.concatenate([o.Vw for o in objs])
    offs = np.cumsum([0] + [len(o.Vw) for o in objs])[:-1]
    F = np.concatenate([o.F + k for o, k in zip(objs, offs)])
    owner = np.repeat(np.arange(len(objs)), [len(o.F) for o in objs])
    return trimesh.Trimesh(V, F, process=False), owner


def _drop(group, supported, g):
    """Smallest vertical drop that lands the group on a supported object or the ground: down rays from the
    group's vertices, centroids, edge midpoints and surface samples, plus up rays from the supports' points
    under the group (a tabletop on inset legs lands on the leg tops). Returns (gap, world_point, support)."""
    lo = np.min([o.lo for o in group], 0)
    hi = np.max([o.hi for o in group], 0)
    origins = np.concatenate([geom.probe_points(o.Vw, o.F, 2000, seed=i) for i, o in enumerate(group)])
    k = int(np.argmin(origins[:, 2]))
    best = (float(origins[k, 2] - g), origins[k], "ground")
    under = [o for o in supported if np.all(o.lo[:2] <= hi[:2]) and np.all(o.hi[:2] >= lo[:2]) and o.lo[2] < hi[2]]
    if under:
        T, owner = _concat(under)
        dist, ray, tri = _cast(origins, (0, 0, -1), T)
        ok = dist >= -1e-9
        if ok.any():
            i = int(np.argmin(np.where(ok, dist, np.inf)))
            if dist[i] < best[0]:
                best = (float(dist[i]), origins[ray[i]], under[owner[tri[i]]].name)
        G, _ = _concat(group)
        up = np.concatenate([geom.probe_points(o.Vw, o.F, 2000, seed=7 + i) for i, o in enumerate(under)])
        up = up[np.all((up[:, :2] >= lo[:2]) & (up[:, :2] <= hi[:2]), axis=1)]
        dist, ray, tri = _cast(up, (0, 0, 1), G)
        ok = dist >= -1e-9
        if ok.any():
            i = int(np.argmin(np.where(ok, dist, np.inf)))
            if dist[i] < best[0]:
                support = next(o.name for o in under if np.all(o.lo - 1e-9 <= up[ray[i]]) and
                               np.all(up[ray[i]] <= o.hi + 1e-9))
                best = (float(dist[i]), up[ray[i]] + (0, 0, dist[i]), support)
    return best


def ground_contact(objs, tol, g, out):
    c, pen = tol["contact_mm"] / 1000, tol["penetration_mm"] / 1000
    names = [o.name for o in objs]
    adj = {n: set() for n in names}
    exact = {}
    for i, j in _pairs(objs, c):
        gap, ex = _gap(objs[i], objs[j], 2 * c)
        exact[(i, j)] = ex
        if gap <= c:
            adj[names[i]].add(names[j])
            adj[names[j]].add(names[i])
    seen = {o.name for o in objs if o.lo[2] <= g + c}  # touching or crossing the ground plane
    queue = list(seen)
    while queue:
        for n in adj[queue.pop()]:
            if n not in seen:
                seen.add(n)
                queue.append(n)
    by = {o.name: o for o in objs}
    supported = [o for o in objs if o.name in seen]
    left = [o for o in objs if o.name not in seen]
    done = set()
    for o in left:
        if o.name in done:
            continue
        grp, stack = [], [o.name]  # the unsupported object's contact component: it moves as one piece
        done.add(o.name)
        while stack:
            n = stack.pop()
            grp.append(by[n])
            for m in adj[n]:
                if m not in done and m not in seen:
                    done.add(m)
                    stack.append(m)
        gap, point, support = _drop(grp, supported, g)
        if gap <= c:
            continue
        gnames = sorted(x.name for x in grp)
        who = gnames[0] if len(gnames) == 1 else f"group {gnames}"
        out.append(finding("ground_contact", gnames,
                           f"{who} floats {mm(gap):.1f} mm above {support}",
                           {"kind": "floating", "gap_mm": mm(gap), "support": support, "group_size": len(gnames)},
                           point, scene_edit({"op": "transform", "names": gnames, "translate": [0, 0, -round(gap, 7)]}),
                           "safe", threshold={"contact_mm": tol["contact_mm"]}))
    for o in objs:
        crossing = o.lo[2] < g - pen and o.hi[2] > g + c
        if crossing or o.hi[2] < g - c:
            depth = g - o.lo[2]
            out.append(finding("ground_contact", [o.name], f"{o.name} sinks {mm(depth):.1f} mm below the ground",
                               {"kind": "sinking", "depth_mm": mm(depth)}, o.Vw[int(np.argmin(o.Vw[:, 2]))],
                               scene_edit({"op": "transform", "names": [o.name], "translate": [0, 0, round(depth, 7)]}),
                               "safe", threshold={"penetration_mm": tol["penetration_mm"]}))


# --------------------------------------------------------------------------- pairs

def interpenetration(objs, tol, out, sinking):
    pen = tol["penetration_mm"] / 1000
    for i, j in _pairs(objs, 0.0):
        a, b = objs[i], objs[j]
        ext = np.minimum(a.hi, b.hi) - np.maximum(a.lo, b.lo)
        if np.any(ext <= pen) or ({a.name, b.name} & sinking):  # the sinking fix already lifts it out
            continue
        if a.wman is not None and b.wman is not None:
            inter = a.wman ^ b.wman
            vol = float(inter.volume())
            if vol <= 1e-9:
                continue
            bb = np.asarray(inter.bounding_box(), np.float64)
            lo, hi, exact = bb[:3], bb[3:], True
        else:  # inside test (ray parity) of one mesh's points against the more closed one
            cont, other = (b, a) if b.m.cert()["boundary_edges"] <= a.m.cert()["boundary_edges"] else (a, b)
            pts = geom.probe_points(other.Vw, other.F, 4000)
            pts = pts[np.all((pts >= cont.lo) & (pts <= cont.hi), axis=1)]
            # Nudged to the overlap's centre: rounding would decide on faces the two share, and those carry the depth
            mid = (np.maximum(a.lo, b.lo) + np.minimum(a.hi, b.hi)) / 2
            inside = geom.contains(cont.tm, pts + (mid - pts) * 1e-4) if len(pts) else np.zeros(0, bool)
            if not inside.any():
                continue
            P = pts[inside]
            lo, hi, vol, exact = P.min(0), P.max(0), None, False
        e = hi - lo
        axis = int(np.argmin(e))
        depth = float(e[axis])
        if depth <= pen:
            continue
        # the smaller box moves; on a tie the later name moves and the first-named object stays put
        mover, other = (a, b) if a.box_volume < b.box_volume * (1 - 1e-9) else (b, a)
        s = 1.0 if mover.center[axis] >= other.center[axis] else -1.0
        shift = [0.0, 0.0, 0.0]
        shift[axis] = round(s * (depth + 0.0005), 7)
        sign = "+" if s > 0 else "-"
        out.append(finding(
            "interpenetration", [a.name, b.name],
            f"{a.name} and {b.name} overlap by {mm(depth):.1f} mm along {AXES[axis].upper()}; moving {mover.name} "
            f"{sign}{AXES[axis].upper()} by {mm(depth + 0.0005):.1f} mm separates them",
            {"volume_cm3": None if vol is None else round(vol * 1e6, 4), "depth_mm": mm(depth),
             "axis": sign + AXES[axis], "exact": exact, "mover": mover.name},
            (lo + hi) / 2, scene_edit({"op": "transform", "names": [mover.name], "translate": shift}), "review",
            threshold={"penetration_mm": tol["penetration_mm"]}))


def clearance(objs, tol, out):
    need, c = tol["clearance_mm"] / 1000, tol["contact_mm"] / 1000
    if need <= c:
        return  # touching is contact, not a clearance problem; with the default 0 this check is off
    for i, j in _pairs(objs, need):
        a, b = objs[i], objs[j]
        gap, exact = _gap(a, b, need)
        if not c < gap < need:
            continue
        mover, other = (a, b) if (a.box_volume, a.name) < (b.box_volume, b.name) else (b, a)
        d = mover.center - other.center
        axis = int(np.argmax(np.abs(d)))
        shift = [0.0, 0.0, 0.0]
        shift[axis] = round(float(np.sign(d[axis]) or 1.0) * (need - gap), 7)
        out.append(finding("clearance", [a.name, b.name],
                           f"{a.name} and {b.name} are {mm(gap):.1f} mm apart (need {tol['clearance_mm']} mm)"
                           + ("" if exact else "; vertex-to-surface distance, an upper bound on the true gap"),
                           {"gap_mm": mm(gap), "exact": exact, "is_upper_bound": not exact},
                           (mover.center + other.center) / 2,
                           scene_edit({"op": "transform", "names": [mover.name], "translate": shift}), "review",
                           threshold={"clearance_mm": tol["clearance_mm"]}))


# --------------------------------------------------------------------------- per object

def manifold(o, out):
    st = o.m.cert()
    if st["watertight"] or (st["duplicate_half_edges"] and not st["boundary_edges"] and not st["nonmanifold_edges"]):
        return  # winding conflicts alone are the normals check's
    Vw, Fw = o.m.welded
    b = o.m.boundary
    p = geom.to_world(Vw[b].mean((0, 1)), o.mw) if len(b) else o.center
    out.append(finding("manifold", [o.name],
                       f"{o.name} is not watertight: {st['boundary_edges']} boundary and {st['nonmanifold_edges']} "
                       f"non-manifold edges (manifold3d: {st['manifold3d']})",
                       {k: st[k] for k in ("boundary_edges", "nonmanifold_edges", "manifold3d")}, p,
                       mesh_fix(o.name, ["weld", "clean", "fill_holes", "manifold_check"]), "review"))


def normals(o, out):
    st = o.m.cert()
    fix = scene_edit({"op": "recalc_normals", "names": [o.name], "outside": True})
    if st["duplicate_half_edges"]:
        out.append(finding("normals", [o.name], f"{o.name} has inconsistent winding "
                           f"({st['duplicate_half_edges']} half-edges used twice in one direction)",
                           {"kind": "inconsistent", "duplicate_half_edges": st["duplicate_half_edges"]}, o.center,
                           fix, "safe"))
    elif st["watertight"]:
        Vw, Fw = o.m.welded
        vol = geom.signed_volume(Vw, Fw)
        if vol < 0:
            out.append(finding("normals", [o.name], f"{o.name} is inside out (signed volume {vol:.4g} m3, local)",
                               {"kind": "inverted", "signed_volume_m3": round(vol, 9)}, o.center, fix, "safe"))


def degenerate(o, out):
    Vw, Fw = o.m.welded
    rep = (Fw[:, 0] == Fw[:, 1]) | (Fw[:, 1] == Fw[:, 2]) | (Fw[:, 2] == Fw[:, 0])
    thin = geom.heights(Vw, Fw) < 1e-6 * max(geom.diag(Vw), 1e-12)
    n = int((rep | thin).sum())
    if n:
        k = int(np.flatnonzero(rep | thin)[0])
        out.append(finding("degenerate", [o.name], f"{o.name} has {n} zero-area triangles",
                           {"faces": n}, geom.to_world(Vw[Fw[k]].mean(0), o.mw),
                           scene_edit({"op": "merge_by_distance", "names": [o.name],
                                       "distance": round(1e-6 * max(geom.diag(Vw), 1e-3), 9)}),
                           "review", severity="warning"))


def loose_parts(o, out):
    Vw, Fw = o.m.welded
    n, lab = geom.components(Fw, len(Vw))
    if n < 2:
        return
    area = np.bincount(lab, geom.areas(Vw, Fw), minlength=n)
    small = np.flatnonzero(area < 0.01 * area.max())
    if len(small):
        p = geom.to_world(Vw[Fw[lab == small[0]]].reshape(-1, 3).mean(0), o.mw)
        out.append(finding("loose_parts", [o.name], f"{o.name} has {len(small)} debris parts under 1% of its "
                           f"largest part's area ({n} parts in all)", {"parts": n, "debris": len(small)}, p,
                           mesh_fix(o.name, ["debris"]), "review", severity="warning"))


def symmetry(o, axis, tol, out):
    k = AXES.index(axis)
    P, _ = geom.sample(o.m.V, o.F, 4000, seed=3)
    M = P.copy()
    M[:, k] *= -1  # mirror across the object's local axis plane, as scene_edit symmetrize does
    closest = trimesh.Trimesh(o.m.V, o.F, process=False).nearest.on_surface(M)[0]
    d = np.linalg.norm(geom.to_world(M, o.mw) - geom.to_world(closest, o.mw), axis=1)
    mean, worst = float(d.mean()), int(np.argmax(d))
    # ponytail: gates on the mean deviation. Faceting alone breaks mirror symmetry by a few mm on coarse meshes
    # (Blender's 320-tri icosphere: 4 mm max, 0.7 mm mean about X), so a max gate can't use a 1 mm tolerance; a
    # small localized asymmetry slips under the mean. Upgrade: per-region max against a tessellation tolerance.
    if mean <= tol["symmetry_mm"] / 1000:
        return
    A = axis.upper()
    out.append(finding("symmetry", [o.name],
                       f"{o.name} deviates from {A} symmetry by up to {mm(d.max()):.1f} mm (mean {mm(mean):.1f} mm). "
                       f"Detect-only: scene_edit symmetrize axis='{axis}' direction='+to-' keeps the +{A} side, "
                       f"direction='-to+' keeps the -{A} side",
                       {"max_mm": mm(d.max()), "mean_mm": mm(mean), "p95_mm": mm(np.percentile(d, 95)), "axis": axis},
                       geom.to_world(P[worst], o.mw), None, threshold={"symmetry_mm": tol["symmetry_mm"]}))


def uv_overlap(UV):
    """(overlap ratio, out-of-[0,1] ratio, triangles used). Zero-area UV triangles are ignored (as the checker's
    raster does); overlap = (sum of areas - union area) / sum, union by manifold3d CrossSection on CCW tris."""
    t = np.asarray(UV, np.float64)
    a2 = (t[:, 1, 0] - t[:, 0, 0]) * (t[:, 2, 1] - t[:, 0, 1]) - (t[:, 2, 0] - t[:, 0, 0]) * (t[:, 1, 1] - t[:, 0, 1])
    keep = np.abs(a2) > 1e-12
    if not keep.any():
        return 0.0, 0.0, 0
    t, a2 = t[keep], a2[keep]
    t[a2 < 0] = t[a2 < 0][:, ::-1]  # SP8: the positive fill rule drops clockwise contours
    total = 0.5 * np.abs(a2).sum()
    union = geom.m3.CrossSection(list(t)).area()
    out = float(((t < -1e-5) | (t > 1 + 1e-5)).any(axis=2).mean())
    return max(0.0, float((total - union) / total)), out, int(keep.sum())


def uv(o, tol, out):
    fix = mesh_fix(o.name, ["uv_unwrap"])
    if o.m.UV is None:
        out.append(finding("uv", [o.name], f"{o.name} has no UV map", {"kind": "missing"}, o.center, fix, "review",
                           severity="warning"))
        return
    ov, outside, n = uv_overlap(o.m.UV)
    if ov > tol["uv_overlap"] or outside > 0.01:
        out.append(finding("uv", [o.name], f"{o.name}: UV overlap {ov:.1%}, {outside:.1%} of UV corners outside [0,1]",
                           {"overlap_ratio": round(ov, 6), "out_of_unit_ratio": round(outside, 6), "uv_tris": n},
                           o.center, fix, "review", threshold={"uv_overlap": tol["uv_overlap"]}))


# --------------------------------------------------------------------------- entry

def run(p, cache):
    tol = {**TOL, **(p.get("tolerances") or {})}
    want = set(CHECKS) if "all" in p.get("checks", ["all"]) else set(p["checks"]) & set(CHECKS)
    g = float(p.get("ground_z", 0.0))
    sym = p.get("symmetry") or {}
    objs = []
    for o in p["objects"]:
        mesh = cache.get(o["npz"])
        if len(mesh.F) and np.isfinite(np.asarray(o["matrix_world"], float)).all():
            objs.append(Obj(o["name"], mesh, o["matrix_world"]))
    only = set(p["only"]) if p.get("only") else None  # checks run on these objects (pairs: either member)
    scope = [o for o in objs if only is None or o.name in only]
    out = []
    if "ground_contact" in want:
        ground_contact(objs, tol, g, out)
    sinking = {n for f in out if f["measure"].get("kind") == "sinking" for n in f["objects"]}
    if "interpenetration" in want:
        interpenetration(objs, tol, out, sinking)
    if "clearance" in want:
        clearance(objs, tol, out)
    if only is not None:
        out = [f for f in out if set(f["objects"]) & only]
    for o in scope:
        if "manifold" in want:
            manifold(o, out)
        if "normals" in want:
            normals(o, out)
        if "degenerate" in want:
            degenerate(o, out)
        if "loose_parts" in want:
            loose_parts(o, out)
        if "symmetry" in want and o.name in sym:
            symmetry(o, sym[o.name], tol, out)
        if "uv" in want:
            uv(o, tol, out)
    return {"findings": out, "objects": len(objs),
            "certified": {o.name: o.m.cert()["watertight"] for o in objs}}
