"""Array geometry shared by verify, meshproc and views. Native helper only (numpy, scipy, trimesh, manifold3d).

Meshes are (V float64 (n,3), F int64 (m,3), UV float32 (m,3,2) per corner or None). UVs ride on faces, so
welding and face edits keep them without bookkeeping.
"""
import os
from collections import OrderedDict

import manifold3d as m3
import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

EMPTY_UV = np.zeros((0, 3, 2), np.float32)


def embree(tm):
    """Is this mesh ray cast by Embree? trimesh drops to its own r-tree caster when embreex can't be imported."""
    return type(tm.ray).__module__.endswith("ray_pyembree")


def contains(tm, pts):
    """Inside test by ray parity. Without Embree, trimesh tests nearly every triangle against each (slanted) ray and
    holds them all in one array, so it gets bounded batches.
    ponytail: O(points x tris), minutes on 100k+ tris; a rotated r-tree would fix that if embreex ever goes away."""
    step = len(pts) if embree(tm) else max(1, 1_000_000 // len(tm.faces))
    return np.concatenate([tm.ray.contains_points(pts[i:i + step]) for i in range(0, len(pts), step)])


def load(path):
    with np.load(path) as d:
        uv = d["UV"] if "UV" in d.files else EMPTY_UV
        return d["V"].astype(np.float64), d["F"].astype(np.int64), (uv if len(uv) else None)


def save(path, V, F, UV=None):
    tmp = str(path) + ".tmp.npz"
    np.savez(tmp, V=np.asarray(V, np.float32), F=np.asarray(F, np.int32),
             UV=EMPTY_UV if UV is None else np.asarray(UV, np.float32))
    os.replace(tmp, path)


class Cache:
    """Per-path memo of derived data (welded topology, certificates, Manifold objects). A cache .npz never
    changes once written (its name is its content key); tmp exports get fresh names. Keyed by path + mtime."""

    def __init__(self, cap=64):
        self.cap, self.d = cap, OrderedDict()

    def get(self, path):
        key = (str(path), os.stat(path).st_mtime_ns)
        if key in self.d:
            self.d.move_to_end(key)
            return self.d[key]
        V, F, UV = load(path)
        rec = Mesh(V, F, UV)
        self.d[key] = rec
        if len(self.d) > self.cap:
            self.d.popitem(last=False)
        return rec


def to_world(V, mw):
    M = np.asarray(mw, np.float64)
    return V @ M[:3, :3].T + M[:3, 3]


def diag(V):
    return float(np.linalg.norm(V.max(0) - V.min(0))) if len(V) else 0.0


def weld_exact(V, F):
    u, inv = np.unique(V, axis=0, return_inverse=True)
    return u, inv.reshape(-1)[F]


def weld(V, F, tol):
    """Merge vertices closer than tol: exact duplicates first, then cKDTree pairs + connected components."""
    V, F = weld_exact(V, F)
    if tol > 0 and len(V) > 1:
        pairs = cKDTree(V).query_pairs(tol, output_type="ndarray")
        if len(pairs):
            g = coo_matrix((np.ones(len(pairs)), (pairs[:, 0], pairs[:, 1])), shape=(len(V), len(V)))
            _, lab = connected_components(g, directed=False)
            first = np.full(lab.max() + 1, len(V))
            np.minimum.at(first, lab, np.arange(len(V)))
            V, remap = V[first], lab
            F = remap[F]
    return V, F


def half_edges(F):
    return np.concatenate([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])


def edge_stats(F):
    """boundary (1 face), nonmanifold (>2 faces) undirected edges and duplicate directed half-edges (winding
    conflicts), plus the boundary edges themselves for locating holes."""
    if not len(F):
        return {"boundary_edges": 0, "nonmanifold_edges": 0, "duplicate_half_edges": 0}, np.zeros((0, 2), int)
    d = half_edges(F)
    und, cnt = np.unique(np.sort(d, axis=1), axis=0, return_counts=True)
    _, dcnt = np.unique(d, axis=0, return_counts=True)
    return ({"boundary_edges": int((cnt == 1).sum()), "nonmanifold_edges": int((cnt > 2).sum()),
             "duplicate_half_edges": int((dcnt > 1).sum())}, und[cnt == 1])


def to_manifold(V, F):
    """manifold3d 4.0 raises ManifoldError on non-manifold input instead of returning a status (SP8)."""
    try:
        return m3.Manifold(m3.Mesh(vert_properties=np.ascontiguousarray(V, np.float32),
                                   tri_verts=np.ascontiguousarray(F, np.uint32)))
    except Exception:  # ManifoldError, or bad input
        return None


def certify(V, F):
    """Combined certificate (SP12, risk 21): numpy says every undirected edge has exactly 2 faces and every
    directed half-edge is unique, AND manifold3d accepts the mesh. manifold3d alone passes a 4-face edge."""
    st, bnd = edge_stats(F)
    numpy_ok = len(F) > 0 and not (st["boundary_edges"] or st["nonmanifold_edges"] or st["duplicate_half_edges"])
    man = to_manifold(V, F)  # tried even when numpy rejects, so its own verdict is reported
    st["manifold3d"] = "ok" if man is not None else "rejected"
    st["watertight"] = bool(numpy_ok and man is not None)
    if man is not None:
        st["genus"] = int(man.genus())
    return st, (man if st["watertight"] else None), bnd


def areas(V, F):
    return 0.5 * np.linalg.norm(np.cross(V[F[:, 1]] - V[F[:, 0]], V[F[:, 2]] - V[F[:, 0]]), axis=1)


def heights(V, F):
    """Smallest triangle height (2A / longest edge): scale-free sliver test."""
    e = np.stack([np.linalg.norm(V[F[:, i]] - V[F[:, (i + 1) % 3]], axis=1) for i in range(3)], 1)
    return 2 * areas(V, F) / np.maximum(e.max(1), 1e-300)


def signed_volume(V, F):
    return float(np.einsum("ij,ij->i", V[F[:, 0]], np.cross(V[F[:, 1]], V[F[:, 2]])).sum() / 6.0)


def components(F, nv):
    """Connected components by shared vertices. Returns (count, label per face)."""
    if not len(F):
        return 0, np.zeros(0, int)
    e = np.concatenate([F[:, [0, 1]], F[:, [1, 2]]])
    g = coo_matrix((np.ones(len(e)), (e[:, 0], e[:, 1])), shape=(nv, nv))
    n, lab = connected_components(g, directed=False)
    face_lab = lab[F[:, 0]]
    used = np.unique(face_lab)
    remap = np.zeros(n, int)
    remap[used] = np.arange(len(used))
    return len(used), remap[face_lab]


def sample(V, F, n, seed=0, weights=None):
    """Area-weighted surface samples. Returns points (k,3) and their face ids."""
    a = areas(V, F) if weights is None else weights
    tot = a.sum()
    if not len(F) or tot <= 0:
        return np.zeros((0, 3)), np.zeros(0, int)
    rng = np.random.default_rng(seed)
    fi = rng.choice(len(F), size=n, p=a / tot)
    r1, r2 = np.sqrt(rng.random(n))[:, None], rng.random(n)[:, None]
    t = V[F[fi]]
    return (1 - r1) * t[:, 0] + r1 * (1 - r2) * t[:, 1] + r1 * r2 * t[:, 2], fi


def probe_points(V, F, n=0, seed=0):
    """Vertices, face centroids, edge midpoints, plus n area-weighted samples: contact and ray origins."""
    pts = [V, V[F].mean(1), 0.5 * (V[F[:, 0]] + V[F[:, 1]]), 0.5 * (V[F[:, 1]] + V[F[:, 2]]),
           0.5 * (V[F[:, 2]] + V[F[:, 0]])]
    if n:
        pts.append(sample(V, F, n, seed)[0])
    return np.concatenate(pts)


class Mesh:
    """One object's local geometry with lazily derived facts."""

    def __init__(self, V, F, UV):
        self.V, self.F, self.UV = V, F, UV
        self._cert = self._man = self._weld = None

    @property
    def welded(self):
        if self._weld is None:
            self._weld = weld_exact(self.V, self.F)
        return self._weld

    def cert(self):
        if self._cert is None:
            Vw, Fw = self.welded
            deg = (Fw[:, 0] == Fw[:, 1]) | (Fw[:, 1] == Fw[:, 2]) | (Fw[:, 2] == Fw[:, 0])
            st, man, bnd = certify(Vw, Fw[~deg])
            self._cert, self._man, self._bnd = st, man, bnd
        return self._cert

    @property
    def manifold(self):
        self.cert()
        return self._man

    @property
    def boundary(self):
        self.cert()
        return self._bnd


def transform_manifold(man, mw):
    """World-space copy of a local Manifold (manifold3d flips orientation itself for mirroring matrices)."""
    return man.transform(np.asarray(mw, np.float64)[:3, :4])
