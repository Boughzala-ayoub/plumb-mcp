"""mesh_process pipeline (PLAN 3.2): repair, decimate, UV, stats, export. Native helper only.

The server drives it in chunks so a worker fallback (Decimate modifier, smart_project) or an xatlas crash never
loses earlier work: every chunk ends with its mesh on disk as an .npz.
"""
import time

import numpy as np
import trimesh
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import breadth_first_order, connected_components

from ..manifest import PlumbError
from . import geom

STEPS = ("weld", "clean", "debris", "fix_normals", "fill_holes", "manifold_check", "decimate", "uv_unwrap")


def load_source(path):
    if str(path).lower().endswith(".npz"):
        return geom.load(path)
    try:
        tm = trimesh.load(path, force="mesh", process=False)
    except Exception as e:
        raise PlumbError("INVALID_ARGS", f"could not read {path}: {type(e).__name__}: {e}")
    V, F = np.asarray(tm.vertices, np.float64), np.asarray(tm.faces, np.int64)
    uv = getattr(tm.visual, "uv", None)
    return V, F, (np.asarray(uv, np.float32)[F] if uv is not None and len(uv) == len(V) else None)


def _sel(UV, keep):
    return None if UV is None else UV[keep]


def _compact(V, F):
    used, inv = np.unique(F, return_inverse=True)
    return V[used], inv.reshape(F.shape)


# --------------------------------------------------------------------------- steps

def weld(V, F, UV):
    """Merge vertices within 1e-5 of the bbox diagonal."""
    V, F = geom.weld(V, F, 1e-5 * geom.diag(V))
    return V, F, UV, {}


def clean(V, F, UV):
    """Drop faces with a repeated vertex, slivers (height under 1e-6 of the bbox diagonal), duplicate faces in
    either winding, then unreferenced vertices."""
    bad = (F[:, 0] == F[:, 1]) | (F[:, 1] == F[:, 2]) | (F[:, 2] == F[:, 0])
    bad |= geom.heights(V, F) < 1e-6 * geom.diag(V)
    keep = ~bad
    _, first = np.unique(np.sort(F[keep], axis=1), axis=0, return_index=True)
    idx = np.flatnonzero(keep)[np.sort(first)]
    removed = {"degenerate": int(bad.sum()), "duplicate": int(keep.sum() - len(idx))}
    V, F = _compact(V, F[idx])
    return V, F, _sel(UV, idx), removed


def debris(V, F, UV):
    """Drop connected components under 1% of the largest component's area."""
    n, lab = geom.components(F, len(V))
    if n < 2:
        return V, F, UV, {"components": n, "dropped": 0}
    area = np.bincount(lab, geom.areas(V, F), minlength=n)
    keep = area[lab] >= 0.01 * area.max()
    V, F2 = _compact(V, F[keep])
    return V, F2, _sel(UV, keep), {"components": n, "dropped": int(n - (area >= 0.01 * area.max()).sum())}


def fix_normals(V, F, UV):
    """Consistent winding across every manifold edge (BFS parity, solved by pointer jumping over the BFS tree),
    then each component turned outward by its signed volume."""
    m, nv = len(F), len(V)
    if not m:
        return V, F, UV, {"flipped": 0}
    he = geom.half_edges(F)
    face = np.tile(np.arange(m), 3)
    und = np.sort(he, 1)
    key = und[:, 0] * np.int64(nv) + und[:, 1]
    order = np.argsort(key, kind="stable")
    ks = key[order]
    starts = np.flatnonzero(np.r_[True, ks[1:] != ks[:-1]])
    two = starts[np.diff(np.r_[starts, len(ks)]) == 2]
    h1, h2 = order[two], order[two + 1]
    f1, f2 = face[h1], face[h2]
    rel = (he[h1, 0] == he[h2, 0]).astype(np.int8)  # same direction on a shared edge: one of them is flipped
    pk = np.minimum(f1, f2) * np.int64(m) + np.maximum(f1, f2)
    _, u = np.unique(pk, return_index=True)
    f1, f2, rel = f1[u], f2[u], rel[u]
    ncomp, lab = connected_components(coo_matrix((np.ones(len(f1)), (f1, f2)), shape=(m, m)), directed=False)
    roots = np.unique(lab, return_index=True)[1]
    # one BFS from a virtual node joined to a root face of every component
    rows = np.r_[f1, f2, np.full(len(roots), m)]
    cols = np.r_[f2, f1, roots]
    g = coo_matrix((np.ones(len(rows)), (rows, cols)), shape=(m + 1, m + 1)).tocsr()
    _, pred = breadth_first_order(g, m, directed=False, return_predecessors=True)
    par = pred[:m].copy()
    top = (par == m) | (par < 0)
    par[top] = np.flatnonzero(top)
    R = coo_matrix((rel + 1.0, (f1, f2)), shape=(m, m)).tocsr()  # +1 keeps rel=0 entries stored
    R = R + R.T
    x = np.zeros(m, np.int8)
    nz = np.flatnonzero(~top)
    if len(nz):
        x[nz] = (np.asarray(R[nz, par[nz]]).ravel() - 1).astype(np.int8)
    while True:  # pointer jumping: parity from each face to its component root
        pp = par[par]
        if np.array_equal(pp, par):
            break
        x = x ^ x[par]
        par = pp
    flip = x.astype(bool)
    vol = np.einsum("ij,ij->i", V[F[:, 0]], np.cross(V[F[:, 1]], V[F[:, 2]])) * np.where(flip, -1.0, 1.0)
    inward = np.bincount(lab, vol, minlength=ncomp) < 0
    flip ^= inward[lab]
    F = F.copy()
    F[flip] = F[flip][:, [0, 2, 1]]
    if UV is not None:
        UV = UV.copy()
        UV[flip] = UV[flip][:, [0, 2, 1]]
    return V, F, UV, {"flipped": int(flip.sum()), "components": int(ncomp), "turned_outward": int(inward.sum())}


def fill_holes(V, F, UV):
    """Directed half-edge filler (SP12). Boundary half-edges have no twin; the next one after a->b is found by
    rotating around b through the faces of that half-edge's own fan, so multi-face holes close. Walks that revisit
    a vertex (two holes touching at one vertex: a figure-8) split into simple cycles, or a fill would make a 4-face
    edge. Each loop gets its minimum-area triangulation on its own vertices (no new vertex, so the fill follows
    creases and rims: S4 hard_surface's worst hole went from 28 mm off the true surface with SP12's centroid fan
    to 0.8 mm). Diagonals that already are mesh edges are barred and zero-area triangles are avoided; a loop with
    no valid triangulation gets the centroid fan. Fill faces use the reversed boundary half-edges, so winding
    stays consistent; their UVs collapse to a point (zero area)."""
    F = np.asarray(F, np.int64)
    src, dst = F.reshape(-1), F[:, [1, 2, 0]].reshape(-1)
    nv = len(V)
    key = src * nv + dst
    order = np.argsort(key)
    skey = key[order]
    tkey = dst * nv + src
    pos = np.minimum(np.searchsorted(skey, tkey), len(skey) - 1)
    twin = np.where(skey[pos] == tkey, order[pos], -1)

    def nxt(h):
        return h - h % 3 + (h % 3 + 1) % 3
    seen = np.zeros(len(src), bool)
    walks, broken = [], 0
    for h0 in np.flatnonzero(twin < 0):
        if seen[h0]:
            continue
        walk, h = [], int(h0)
        while True:
            seen[h] = True
            walk.append(h)
            g = nxt(h)
            guard = 0
            while twin[g] >= 0 and guard < 10000:
                g = nxt(twin[g])
                guard += 1
            h = int(g)
            if h == h0:
                break
            if seen[h] or guard >= 10000:  # a non-manifold fan; leave this walk open
                broken += 1
                walk = None
                break
        if walk:
            walks.append(walk)

    def simple_cycles(walk):
        out, stack, at = [], [], {}
        for h in walk:
            at.setdefault(int(src[h]), len(stack))
            stack.append(h)
            d = int(dst[h])
            if d in at:
                i = at[d]
                cyc = stack[i:]
                del stack[i:]
                for hh in cyc:
                    if at.get(int(src[hh]), -1) >= i:
                        del at[int(src[hh])]
                out.append(cyc)
        return out
    loops = [c for w in walks for c in simple_cycles(w) if len(c) >= 3]
    newV, newF, newUV = [V], [F], []
    flatuv = UV.reshape(-1, 2) if UV is not None else None
    nextv, fans = nv, 0
    keys = np.unique(np.sort(geom.half_edges(F), 1) @ np.array([nv, 1], np.int64))
    used = set()  # diagonals added by earlier loops

    def blocked(a, b):
        k = np.minimum(a, b) * np.int64(nv) + np.maximum(a, b)
        pos = np.minimum(np.searchsorted(keys, k), len(keys) - 1)
        return (keys[pos] == k) | np.isin(k, np.fromiter(used, np.int64, len(used)))
    for loop in loops:
        p = src[loop]  # boundary order a->b; fill faces run the other way
        faces = _min_area_fill(V, p, blocked) if len(p) > 3 else p[::-1][None, :]
        if faces is None:
            fans += 1
            newV.append(V[p].mean(axis=0, keepdims=True))
            faces = np.column_stack([np.roll(p, -1), p, np.full(len(p), nextv)])
            nextv += 1
        else:
            e = np.sort(np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), 1)
            used.update((e[:, 0] * np.int64(nv) + e[:, 1]).tolist())
        newF.append(faces)
        if flatuv is not None:
            newUV.append(np.repeat(flatuv[np.asarray(loop[:1])][:, None, :], len(faces), 0).repeat(3, 1))
    F2 = np.vstack(newF)
    UV2 = None if UV is None else np.concatenate([UV] + [x.reshape(-1, 3, 2) for x in newUV]).astype(np.float32)
    return np.vstack(newV), F2, UV2, {"holes": len(loops), "walks": len(walks), "broken_walks": broken,
                                       "centroid_fans": fans, "faces_added": int(len(F2) - len(F))}


def _min_area_fill(V, p, blocked, max_n=300):
    """Minimum-area triangulation of the boundary polygon p (O(n^3) DP, inner loop in numpy). Weight = area, plus
    a large penalty per near-zero-area triangle so collinear boundary runs don't get slivers. Returns faces in
    fill orientation, or None when n > max_n or every triangulation needs a barred diagonal."""
    n = len(p)
    if n > max_n:
        return None
    P = V[p]
    size = float(np.linalg.norm(P.max(0) - P.min(0))) or 1.0
    i_, j_ = np.triu_indices(n, 2)
    bar = np.zeros((n, n), bool)
    bar[i_, j_] = blocked(p[i_], p[j_])
    bar[0, n - 1] = False  # that is the closing boundary edge, not a diagonal
    W = np.full((n, n), np.inf)
    K = np.zeros((n, n), int)
    W[np.arange(n - 1), np.arange(1, n)] = 0.0
    for gap in range(2, n):
        for i in range(n - gap):
            j = i + gap
            if bar[i, j]:
                continue
            ks = np.arange(i + 1, j)
            c = np.cross(P[ks] - P[i], P[j] - P[i])
            area = 0.5 * np.linalg.norm(c, axis=1)
            longest = np.maximum.reduce([np.linalg.norm(P[ks] - P[i], axis=1), np.linalg.norm(P[j] - P[ks], axis=1),
                                         np.full(len(ks), np.linalg.norm(P[j] - P[i]))])
            sliver = 2 * area / np.maximum(longest, 1e-300) < 1e-3 * longest
            w = W[i, ks] + W[ks, j] + area + sliver * size * size
            k = int(np.argmin(w))
            if np.isfinite(w[k]):
                W[i, j], K[i, j] = w[k], ks[k]
    if not np.isfinite(W[0, n - 1]):
        return None
    out, stack = [], [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        if j - i < 2:
            continue
        k = K[i, j]
        out.append((p[j], p[k], p[i]))
        stack += [(i, k), (k, j)]
    return np.array(out, np.int64)


def manifold_check(V, F, UV):
    st, _, _ = geom.certify(V, F)
    return V, F, UV, st


def decimate(V, F, UV, target):
    """Quadric decimation (fast-simplification) to target tris. A watertight input first gets manifold3d's
    simplify at 1e-6 of the bbox diagonal, which merges coplanar and collinear detail without moving the
    surface: CSG output (long slivers on flat faces) otherwise stalls quadric decimation far above target."""
    import fast_simplification
    if len(F) <= target:
        return V, F, UV, {"skipped": f"{len(F)} tris already at or under {target}"}
    info = {"uv": "dropped" if UV is not None else None}
    man = geom.to_manifold(V, F)
    if man is not None:
        s = man.simplify(1e-6 * geom.diag(V))
        if s.num_tri() < len(F):
            mesh = s.to_mesh()
            info["coplanar_merge"] = [int(len(F)), int(s.num_tri())]
            V, F = np.asarray(mesh.vert_properties, np.float64)[:, :3], np.asarray(mesh.tri_verts, np.int64)
    if len(F) <= target:
        return V, F, None, info
    for agg in (3, 7):  # gentler first: agg 7 is coarser (4.3 vs 0.8 mm on the S4 torus) and can end on duplicate faces
        t = int(target)
        Vd, Fd = fast_simplification.simplify(np.asarray(V, np.float64), np.asarray(F, np.int32), target_count=t,
                                              agg=agg)
        if target < len(Fd) < 1.02 * target:  # landed a little over: one tighter try
            Vd, Fd = fast_simplification.simplify(np.asarray(V, np.float64), np.asarray(F, np.int32),
                                                  target_count=max(4, 2 * t - len(Fd) - 2), agg=agg)
        st, _ = geom.edge_stats(np.asarray(Fd))
        if not any(st.values()):
            break
    info["agg"] = agg
    if len(Fd) > target:
        info["over_target"] = int(len(Fd))
    return np.asarray(Vd, np.float64), np.asarray(Fd, np.int64), None, info


def uv_unwrap(V, F, UV):
    """xatlas. The mesh keeps its welded vertices; UVs come back per corner (xatlas keeps face order)."""
    import xatlas
    vmap, idx, uvs = xatlas.parametrize(np.ascontiguousarray(V, np.float32), np.ascontiguousarray(F, np.uint32))
    idx = np.asarray(idx, np.int64)
    if idx.shape != F.shape or not np.array_equal(np.asarray(vmap, np.int64)[idx], F):
        raise PlumbError("EXEC_ERROR", "xatlas changed the face order; cannot carry its UVs back")
    return V, F, np.asarray(uvs, np.float32)[idx], {"charts_px": None}


# --------------------------------------------------------------------------- runner

def _basic(V, F):
    return {"tris": int(len(F)), "verts": int(len(V))}


def run(p):
    """{source, steps, target_tris, out, ref_out?} -> runs steps until done or until one needs the worker.
    Returns {out, steps: [...], ref?, fallback?: {op, in, ratio?, remaining}}."""
    t0 = time.perf_counter()
    V, F, UV = load_source(p["source"])
    load_ms = round((time.perf_counter() - t0) * 1000, 1)
    steps = list(p.get("steps") or [])
    bad = [s for s in steps if s not in STEPS]
    if bad:
        raise PlumbError("INVALID_ARGS", f"unknown mesh_process step {bad[0]!r}", did_you_mean=[s for s in STEPS
                         if s[:3] == bad[0][:3]])
    target = int(p.get("target_tris") or 20000)
    out = {"load_ms": load_ms, "input": _basic(V, F), "steps": []}
    ref_after = max((i for i, s in enumerate(steps) if s in ("weld", "clean", "debris")), default=-1)
    if p.get("ref_out") and ref_after < 0:
        geom.save(p["ref_out"], V, F)
        out["ref"] = p["ref_out"]
    prev = None
    for i, step in enumerate(steps):
        t = time.perf_counter()
        before = _basic(V, F)
        if step == "decimate":
            pre = p["out"].replace(".npz", f"_predecimate{i}.npz")
            geom.save(pre, V, F, UV)
            V, F, UV, info = decimate(V, F, UV, target)
            info["pre_decimate"] = pre
        elif step == "manifold_check" and prev == "decimate":
            V, F, UV, info = manifold_check(V, F, UV)
            if not info["watertight"]:  # one repair retry, then the worker's Decimate modifier
                for fn in (weld, clean, fill_holes):
                    V, F, UV, _ = fn(V, F, UV)
                V, F, UV, info = manifold_check(V, F, UV)
                info["retried"] = True
                if not info["watertight"]:
                    pre = out["steps"][-1]["pre_decimate"]
                    n = len(geom.load(pre)[1])
                    out["steps"].append({"step": step, "ms": round((time.perf_counter() - t) * 1000, 1),
                                         "before": before, **_basic(V, F), **info})
                    out["fallback"] = {"op": "decimate", "in": pre, "ratio": target / max(n, 1),
                                       "remaining": steps[i:]}
                    out["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    return out
        else:
            fn = {"weld": weld, "clean": clean, "debris": debris, "fix_normals": fix_normals,
                  "fill_holes": fill_holes, "manifold_check": manifold_check, "uv_unwrap": uv_unwrap}[step]
            V, F, UV, info = fn(V, F, UV)
        out["steps"].append({"step": step, "ms": round((time.perf_counter() - t) * 1000, 1), "before": before,
                             **_basic(V, F), **info})
        if i == ref_after and p.get("ref_out"):
            geom.save(p["ref_out"], V, F)
            out["ref"] = p["ref_out"]
        prev = step
    geom.save(p["out"], V, F, UV)
    out["out"] = p["out"]
    out["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out


# --------------------------------------------------------------------------- stats and export

def hausdorff(Va, Fa, Vb, Fb, n=10000):
    """Symmetric: area-weighted samples of each mesh against the other's surface (exact closest point). Matching
    samples to samples instead adds the sample spacing: 12 mm on S4's 2.5 m2 statue, more than its real error."""
    pa, _ = geom.sample(Va, Fa, n, seed=11)
    pb, _ = geom.sample(Vb, Fb, n, seed=12)
    if not len(pa) or not len(pb):
        return None
    da = trimesh.Trimesh(Vb, Fb, process=False).nearest.on_surface(pa)[1]
    db = trimesh.Trimesh(Va, Fa, process=False).nearest.on_surface(pb)[1]
    return float(max(da.max(), db.max()))


def export(path, V, F, UV):
    """GLB/glTF/PLY/OBJ/STL by extension. UVs need per-vertex storage, so vertices split along UV seams."""
    if UV is not None:
        cv, cuv = F.reshape(-1), UV.reshape(-1, 2).astype(np.float64)
        uniq, inv = np.unique(np.column_stack([cv, cuv]), axis=0, return_inverse=True)
        tm = trimesh.Trimesh(V[uniq[:, 0].astype(np.int64)], inv.reshape(-1, 3), process=False,
                             visual=trimesh.visual.TextureVisuals(uv=uniq[:, 1:]))
    else:
        tm = trimesh.Trimesh(V, F, process=False)
    tm.export(path)
    return path


def finalize(p):
    """{npz, ref?, export?} -> output stats (+ export). Stats: tris, verts, components, boundary/nonmanifold edges,
    watertight (combined certificate), volume, bbox, Hausdorff to the repaired input, UV overlap."""
    from .verify import uv_overlap
    t = time.perf_counter()
    V, F, UV = geom.load(p["npz"])
    st, man, _ = geom.certify(V, F)
    n, _ = geom.components(F, len(V))
    out = {**_basic(V, F), "components": n, "boundary_edges": st["boundary_edges"],
           "nonmanifold_edges": st["nonmanifold_edges"], "watertight": st["watertight"],
           "volume": round(float(man.volume()), 9) if man is not None else round(geom.signed_volume(V, F), 9),
           "bbox": [[round(float(x), 6) for x in V.min(0)], [round(float(x), 6) for x in V.max(0)]] if len(V) else None}
    if p.get("ref"):
        Vr, Fr, _ = geom.load(p["ref"])
        h = hausdorff(V, F, Vr, Fr)
        out["hausdorff"] = None if h is None else round(h, 6)
        out["hausdorff_ratio"] = None if h is None else round(h / max(geom.diag(Vr), 1e-12), 6)
        out["hausdorff_ref"] = "the input after weld/clean/debris: dropped debris is excluded, filled holes count"
    if UV is not None:
        ov, outside, _ = uv_overlap(UV)
        out["uv_overlap_ratio"], out["uv_out_of_unit_ratio"] = round(ov, 6), round(outside, 6)
    else:
        out["uv_overlap_ratio"] = None
    if p.get("export"):
        out["export"] = export(p["export"], V, F, UV)
    out["ms"] = round((time.perf_counter() - t) * 1000, 1)
    return out
