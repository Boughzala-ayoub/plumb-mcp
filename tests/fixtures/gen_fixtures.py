"""Deterministic procedural fixture generator for Plumb benchmarks & tests.

Owned independently by Antigravity (Reviewer & Tester). Imports nothing from plumb_mcp.

Usage:
    .venv\\Scripts\\python tests\\fixtures\\gen_fixtures.py --seed 1 --out tests\\fixtures\\generated\\dev1
    .venv\\Scripts\\python tests\\fixtures\\gen_fixtures.py --seed 1 --only s4 --out tmp_s4
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import subprocess
import tempfile
from typing import Iterable

import manifold3d
import numpy as np
import trimesh

ROOT = pathlib.Path(__file__).resolve().parents[2]
BUILDER_SCRIPT = pathlib.Path(__file__).resolve().parent / "_build_blend_fixtures.py"


def find_blender() -> str:
    env = os.environ.get("PLUMB_BLENDER")
    if env and os.path.isfile(env):
        return env
    default = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "plumb/blender/blender-5.2.5-windows-x64/blender.exe"
    if default.is_file():
        return str(default)
    raise FileNotFoundError("Blender 5.2.5 not found. Set PLUMB_BLENDER or run scripts/setup.ps1.")


def _ensure_outward_manifold(verts: np.ndarray, faces: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Certify clean source is closed manifold with positive outward volume."""
    v = np.ascontiguousarray(verts, dtype=np.float32)
    f = np.ascontiguousarray(faces, dtype=np.uint32)
    m = manifold3d.Manifold(manifold3d.Mesh(vert_properties=v, tri_verts=f))
    if m.volume() < 0:
        f = f[:, [0, 2, 1]].copy()
        m = manifold3d.Manifold(manifold3d.Mesh(vert_properties=v, tri_verts=f))
    assert m.volume() > 0, "Clean source mesh has non-positive volume"
    return v, f


def _subdivide_midpoints(verts: np.ndarray, faces: np.ndarray, levels: int = 1) -> tuple[np.ndarray, np.ndarray]:
    """Exact 1-to-4 midpoint subdivision preserving closed manifold topology."""
    v = np.asarray(verts, dtype=np.float64)
    f = np.asarray(faces, dtype=np.int64)
    for _ in range(levels):
        e01 = np.sort(f[:, [0, 1]], axis=1)
        e12 = np.sort(f[:, [1, 2]], axis=1)
        e20 = np.sort(f[:, [2, 0]], axis=1)
        all_edges = np.vstack([e01, e12, e20])
        # Encode edges as single int64 key for fast unique
        n_v = len(v)
        keys = all_edges[:, 0] * n_v + all_edges[:, 1]
        uniq_keys, inv = np.unique(keys, return_inverse=True)
        u0 = uniq_keys // n_v
        u1 = uniq_keys % n_v
        mid_v = 0.5 * (v[u0] + v[u1])
        m_idx = inv + n_v
        m01 = m_idx[0 : len(f)]
        m12 = m_idx[len(f) : 2 * len(f)]
        m20 = m_idx[2 * len(f) : 3 * len(f)]
        v = np.vstack([v, mid_v])
        f = np.vstack([
            np.column_stack([f[:, 0], m01, m20]),
            np.column_stack([m01, f[:, 1], m12]),
            np.column_stack([m20, m12, f[:, 2]]),
            np.column_stack([m01, m12, m20]),
        ])
    return v, f


def _gen_statue_clean(seed: int) -> tuple[np.ndarray, np.ndarray]:
    """~400k-tri (327,680 to 409,600) organic sculpted statue bust (watertight genus 0)."""
    rng = np.random.default_rng(seed + 101)
    # Build UV sphere with 450 x 450 grid -> ~404,100 triangles, exact closed poles
    u_seg = 450
    v_seg = 450
    # Angles: phi in (0, pi) strictly interior rings, plus south and north poles
    thetas = np.linspace(0.0, 2.0 * math.pi, u_seg, endpoint=False)
    phis = np.linspace(0.0, math.pi, v_seg + 1)[1:-1]  # v_seg - 1 interior rings

    tt, pp = np.meshgrid(thetas, phis)
    x = np.sin(pp) * np.cos(tt)
    y = np.sin(pp) * np.sin(tt)
    z = np.cos(pp)
    ring_pts = np.column_stack([x.ravel(), y.ravel(), z.ravel()])
    north = np.array([[0.0, 0.0, 1.0]])
    south = np.array([[0.0, 0.0, -1.0]])
    verts = np.vstack([north, ring_pts, south])

    # Organic harmonic displacement (seeded phases)
    ph1, ph2, ph3 = rng.uniform(0, 2 * math.pi, size=3)
    vx, vy, vz = verts[:, 0], verts[:, 1], verts[:, 2]
    ang = np.arctan2(vy, vx)
    r = (
        0.35
        + 0.055 * np.sin(3.0 * ang + ph1) * np.cos(2.0 * vz + ph2)
        + 0.030 * np.cos(5.0 * ang + ph2) * np.sin(4.0 * vz + ph3)
        + 0.018 * np.sin(7.0 * ang - 3.0 * vz + ph3)
    )
    # Slight bust/statue vertical elongation and base taper
    verts = verts * r[:, None]
    verts[:, 2] *= 1.45
    verts[:, 2] -= verts[:, 2].min()  # rest on z = 0

    # Faces (outward CCW)
    faces = []
    # North cap (index 0 connected to ring 0: indices 1..u_seg)
    j = np.arange(u_seg)
    jn = (j + 1) % u_seg
    north_f = np.column_stack([np.zeros(u_seg, dtype=np.int64), 1 + j, 1 + jn])
    faces.append(north_f)

    # Interior quads -> 2 tris each
    n_rings = v_seg - 1
    r_idx = np.arange(n_rings - 1)[:, None]
    c_idx = np.arange(u_seg)[None, :]
    cn_idx = (c_idx + 1) % u_seg
    a = 1 + r_idx * u_seg + c_idx
    b = 1 + (r_idx + 1) * u_seg + c_idx
    c = 1 + (r_idx + 1) * u_seg + cn_idx
    d = 1 + r_idx * u_seg + cn_idx
    f1 = np.column_stack([a.ravel(), b.ravel(), c.ravel()])
    f2 = np.column_stack([a.ravel(), c.ravel(), d.ravel()])
    faces.extend([f1, f2])

    # South cap
    south_idx = len(verts) - 1
    last_ring = 1 + (n_rings - 1) * u_seg
    south_f = np.column_stack([np.full(u_seg, south_idx, dtype=np.int64), last_ring + jn, last_ring + j])
    faces.append(south_f)

    all_faces = np.vstack(faces)
    return _ensure_outward_manifold(verts, all_faces)


def _gen_torus_knot_clean(seed: int) -> tuple[np.ndarray, np.ndarray]:
    """~250k-tri closed (p=2, q=3) parametric torus knot tube."""
    rng = np.random.default_rng(seed + 202)
    n_u = 1560  # along curve -> 1560 * 80 * 2 = 249,600 tris
    n_v = 80    # around tube
    p, q = 2, 3
    R = 0.45
    r_knot = 0.16 + float(rng.uniform(-0.01, 0.01))
    r_tube = 0.075

    u = np.linspace(0.0, 2.0 * math.pi, n_u, endpoint=False)
    cu, su = np.cos(p * u), np.sin(p * u)
    cq, sq = np.cos(q * u), np.sin(q * u)
    rr = R + r_knot * cq
    center = np.column_stack([rr * cu, rr * su, r_knot * sq])

    # Parallel-transport / Frenet-free Bishop frame along closed curve (twist-compensated!)
    tangents = np.roll(center, -1, axis=0) - np.roll(center, 1, axis=0)
    tangents /= np.linalg.norm(tangents, axis=1, keepdims=True)

    # Initial normal perpendicular to tangents[0]
    ref = np.array([0.0, 0.0, 1.0]) if abs(tangents[0, 2]) < 0.9 else np.array([1.0, 0.0, 0.0])
    n0 = np.cross(tangents[0], ref)
    n0 /= np.linalg.norm(n0)
    normals = np.zeros_like(tangents)
    normals[0] = n0
    for i in range(1, n_u):
        prev_n = normals[i - 1]
        t = tangents[i]
        proj = prev_n - np.dot(prev_n, t) * t
        normals[i] = proj / np.linalg.norm(proj)

    # Measure holonomy twist around closed loop and unwind smoothly so seam aligns cleanly
    t0 = tangents[0]
    n_end = normals[-1] - np.dot(normals[-1], t0) * t0
    n_end /= np.linalg.norm(n_end)
    b0 = np.cross(t0, n0)
    twist = math.atan2(float(np.dot(n_end, b0)), float(np.dot(n_end, n0)))
    binormals = np.cross(tangents, normals)

    v_ang = np.linspace(0.0, 2.0 * math.pi, n_v, endpoint=False)
    # Apply linear unwind along u
    ang = v_ang[None, :] - (twist * np.arange(n_u)[:, None] / n_u)
    ca = np.cos(ang)[:, :, None]
    sa = np.sin(ang)[:, :, None]
    pts = center[:, None, :] + r_tube * (ca * normals[:, None, :] + sa * binormals[:, None, :])
    verts = pts.reshape(-1, 3)
    verts[:, 2] -= verts[:, 2].min()

    ui = np.arange(n_u)[:, None]
    un = (ui + 1) % n_u
    vi = np.arange(n_v)[None, :]
    vn = (vi + 1) % n_v
    a = ui * n_v + vi
    b = un * n_v + vi
    c = un * n_v + vn
    d = ui * n_v + vn
    faces = np.vstack([
        np.column_stack([a.ravel(), b.ravel(), c.ravel()]),
        np.column_stack([a.ravel(), c.ravel(), d.ravel()]),
    ])
    return _ensure_outward_manifold(verts, faces)


def _gen_hard_surface_clean(seed: int) -> tuple[np.ndarray, np.ndarray]:
    """~150k-tri single connected boolean-unioned hard-surface mechanical assembly."""
    rng = np.random.default_rng(seed + 303)
    # Construct mechanical flange/housing via manifold3d exact CSG (guaranteed 1 connected watertight solid)
    base = manifold3d.Manifold.cube([0.80, 0.50, 0.14], center=True).translate([0.0, 0.0, 0.07])
    boss = manifold3d.Manifold.cylinder(0.32, 0.18, 0.16, quality=96).translate([0.0, 0.0, 0.10])
    rib_l = manifold3d.Manifold.cube([0.28, 0.08, 0.24], center=True).translate([-0.24, 0.0, 0.20])
    rib_r = manifold3d.Manifold.cube([0.28, 0.08, 0.24], center=True).translate([0.24, 0.0, 0.20])
    flange = manifold3d.Manifold.cylinder(0.08, 0.22, 0.22, quality=96).translate([0.0, 0.0, 0.34])
    bore = manifold3d.Manifold.cylinder(0.55, 0.085, 0.085, quality=96).translate([0.0, 0.0, -0.05])

    # Four corner mounting bolts/holes with seeded slight radius tweak
    hole_r = 0.032 + float(rng.uniform(-0.003, 0.003))
    holes = []
    for sx in (-0.30, 0.30):
        for sy in (-0.16, 0.16):
            holes.append(manifold3d.Manifold.cylinder(0.25, hole_r, hole_r, quality=48).translate([sx, sy, -0.03]))

    body = (base + boss + rib_l + rib_r + flange) - bore
    for h in holes:
        body = body - h

    # Subdivide/refine to ~150k tris while keeping exact single watertight manifold component
    # First refine via manifold3d.refine to hit target density cleanly
    m_mesh = body.to_mesh()
    verts = np.asarray(m_mesh.vert_properties[:, :3], dtype=np.float64)
    faces = np.asarray(m_mesh.tri_verts, dtype=np.int64)
    # Apply midpoint subdivision until we approach ~150k tris (120k..180k)
    while len(faces) < 95000:
        verts, faces = _subdivide_midpoints(verts, faces, levels=1)
    verts[:, 2] -= verts[:, 2].min()
    return _ensure_outward_manifold(verts, faces)


def _damage_mesh(clean_verts: np.ndarray, clean_faces: np.ndarray, seed: int) -> tuple[np.ndarray, np.ndarray, dict]:
    """Plant exact S4 AI-mesh defects:
    - 0.5% faces deleted as localized multi-face holes (incl. touching-vertex hole pair)
    - 2% faces flipped
    - 1% duplicate faces
    - 200 degenerate slivers
    - 30 tiny floating debris islands (< 1% largest area)
    - Unwelded triangle soup (no shared vertices)
    """
    rng = np.random.default_rng(seed + 777)
    n_faces = len(clean_faces)
    target_delete = max(20, int(round(0.005 * n_faces)))

    # Build vertex -> faces adjacency for growing localized multi-face holes
    v_to_f: list[list[int]] = [[] for _ in range(len(clean_verts))]
    for fi, (a, b, c) in enumerate(clean_faces):
        v_to_f[int(a)].append(fi)
        v_to_f[int(b)].append(fi)
        v_to_f[int(c)].append(fi)

    deleted = np.zeros(n_faces, dtype=bool)
    deleted_count = 0

    # Plant one explicit touching-vertex pair of single-face holes (SP12 adversarial case!)
    for fi in range(n_faces):
        shared_v = int(clean_faces[fi, 0])
        inc = v_to_f[shared_v]
        if len(inc) >= 4:
            # Pick two faces sharing ONLY shared_v (not an edge)
            f_a = inc[0]
            verts_a = set(int(x) for x in clean_faces[f_a])
            for cand in inc[1:]:
                if len(verts_a.intersection(int(x) for x in clean_faces[cand])) == 1:
                    deleted[f_a] = True
                    deleted[cand] = True
                    deleted_count += 2
                    break
            if deleted_count >= 2:
                break

    # Grow localized patches of ~20-40 adjacent faces until ~0.5% deleted
    # Keep patches spaced out so holes remain fillable and don't slice mesh in half
    attempts = 0
    while deleted_count < target_delete and attempts < 5000:
        attempts += 1
        seed_f = int(rng.integers(0, n_faces))
        if deleted[seed_f]:
            continue
        patch_size = int(rng.integers(15, 36))
        patch = [seed_f]
        patch_set = {seed_f}
        frontier = [seed_f]
        while len(patch) < patch_size and frontier and deleted_count + len(patch) < target_delete:
            cur = frontier.pop(0)
            for v_id in clean_faces[cur]:
                for nb in v_to_f[int(v_id)]:
                    if not deleted[nb] and nb not in patch_set:
                        patch.append(nb)
                        patch_set.add(nb)
                        frontier.append(nb)
                        if len(patch) >= patch_size or deleted_count + len(patch) >= target_delete:
                            break
                if len(patch) >= patch_size or deleted_count + len(patch) >= target_delete:
                    break
        for pf in patch:
            deleted[pf] = True
        deleted_count += len(patch)

    surviving_faces = clean_faces[~deleted].copy()
    n_surv = len(surviving_faces)

    # Flip 2% of surviving faces
    n_flip = max(1, int(round(0.02 * n_surv)))
    flip_idx = rng.choice(n_surv, size=n_flip, replace=False)
    surviving_faces[flip_idx] = surviving_faces[flip_idx][:, [0, 2, 1]]

    # Duplicate 1% of surviving faces
    n_dup = max(1, int(round(0.01 * n_surv)))
    dup_idx = rng.choice(n_surv, size=n_dup, replace=False)
    dup_faces = surviving_faces[dup_idx].copy()

    all_faces_idx = np.vstack([surviving_faces, dup_faces])

    # Unweld into triangle soup (no shared vertices)
    soup_tris = clean_verts[all_faces_idx].astype(np.float32)  # (M, 3, 3)

    # Add 200 degenerate slivers (collinear / zero-area triangles anchored on mesh)
    sliver_src = rng.choice(len(soup_tris), size=200, replace=False)
    slivers = np.empty((200, 3, 3), dtype=np.float32)
    for i, si in enumerate(sliver_src):
        p0 = soup_tris[si, 0]
        p1 = soup_tris[si, 1]
        slivers[i, 0] = p0
        slivers[i, 1] = p1
        slivers[i, 2] = p0 + 0.5 * (p1 - p0)  # strictly collinear -> 0 area

    # Add 30 tiny floating debris tetrahedra around bounding box
    bmin = clean_verts.min(axis=0)
    bmax = clean_verts.max(axis=0)
    diag = float(np.linalg.norm(bmax - bmin))
    debris_list = []
    tet_v = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], dtype=np.float32) * (diag * 0.006)
    tet_f = np.array([[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]], dtype=np.int64)
    for _ in range(30):
        offset = rng.uniform(bmin - 0.12 * diag, bmax + 0.12 * diag).astype(np.float32)
        # Keep debris clearly outside main bbox along one random axis
        axis = int(rng.integers(0, 3))
        side = 1.0 if rng.random() > 0.5 else -1.0
        offset[axis] = (bmax[axis] + 0.08 * diag) if side > 0 else (bmin[axis] - 0.08 * diag)
        tv = tet_v + offset
        debris_list.append(tv[tet_f])
    debris_tris = np.vstack(debris_list).astype(np.float32)

    final_tris = np.vstack([soup_tris, slivers, debris_tris])
    m = len(final_tris)
    soup_verts = final_tris.reshape(-1, 3)
    soup_faces = np.arange(m * 3, dtype=np.int64).reshape(m, 3)

    meta = {
        "clean_tris": int(n_faces),
        "deleted_faces": int(deleted_count),
        "flipped_faces": int(n_flip),
        "duplicate_faces": int(n_dup),
        "sliver_faces": 200,
        "debris_islands": 30,
        "messy_tris": int(m),
        "messy_verts": int(len(soup_verts)),
        "bbox_diag": round(diag, 6),
    }
    return soup_verts, soup_faces, meta


def _export_mesh_formats(verts: np.ndarray, faces: np.ndarray, path_no_ext: pathlib.Path, formats: Iterable[str]) -> dict[str, str]:
    mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
    out = {}
    for fmt in formats:
        p = path_no_ext.with_suffix(f".{fmt}")
        if fmt == "glb":
            mesh.export(str(p), file_type="glb")
        elif fmt == "ply":
            mesh.export(str(p), file_type="ply", encoding="binary")
        else:
            raise ValueError(fmt)
        out[fmt] = str(p)
    return out


def build_s4_suite(out_dir: pathlib.Path, seed: int) -> dict:
    s4_dir = out_dir / "s4"
    s4_dir.mkdir(parents=True, exist_ok=True)
    generators = {
        "statue": _gen_statue_clean,
        "torus_knot": _gen_torus_knot_clean,
        "hard_surface": _gen_hard_surface_clean,
    }
    index = {"scenario": "S4", "seed": seed, "meshes": {}}
    for name, fn in generators.items():
        cv, cf = fn(seed)
        clean_paths = _export_mesh_formats(cv, cf, s4_dir / f"{name}_clean", ["glb"])
        mv, mf, meta = _damage_mesh(cv, cf, seed)
        messy_paths = _export_mesh_formats(mv, mf, s4_dir / f"{name}_messy", ["glb", "ply"])
        gt = {
            "id": name,
            "seed": seed,
            "clean_glb": clean_paths["glb"],
            "messy_glb": messy_paths["glb"],
            "messy_ply": messy_paths["ply"],
            "target_spec": {
                "max_tris": 20000,
                "watertight": True,
                "outward_normals": True,
                "max_debris_area_ratio": 0.01,
                "max_uv_overlap": 0.01,
                "max_hausdorff_ratio": 0.01,
                "bbox_diag": meta["bbox_diag"],
            },
            "damage_meta": meta,
        }
        gt_path = s4_dir / f"{name}.json"
        gt_path.write_text(json.dumps(gt, indent=2), encoding="utf-8")
        index["meshes"][name] = gt
    (s4_dir / "s4_index.json").write_text(json.dumps(index, indent=2), encoding="utf-8")
    return index


def generate_all(out_dir: pathlib.Path, seed: int, targets: set[str]) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: dict = {"seed": seed, "out_dir": str(out_dir), "targets": sorted(targets)}

    blender_targets = targets.intersection({"s1", "s2", "s6", "h13"})
    if blender_targets:
        blender = find_blender()
        with tempfile.TemporaryDirectory() as td:
            cfg_path = pathlib.Path(td) / "cfg.json"
            res_path = pathlib.Path(td) / "res.json"
            cfg_path.write_text(
                json.dumps({"out_dir": str(out_dir), "seed": seed, "targets": sorted(blender_targets), "result_json": str(res_path)}),
                encoding="utf-8",
            )
            env = {**os.environ, "BLENDER_USER_RESOURCES": td}
            proc = subprocess.run(
                [blender, "--background", "--factory-startup", "--python-exit-code", "1", "--python", str(BUILDER_SCRIPT), "--", str(cfg_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                timeout=300,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Blender fixture builder failed ({proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
            summary.update(json.loads(res_path.read_text(encoding="utf-8")))

    if "s4" in targets:
        summary["s4"] = build_s4_suite(out_dir, seed)

    (out_dir / "fixtures_manifest.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate deterministic Plumb benchmark fixtures.")
    parser.add_argument("--seed", type=int, default=1, help="Dev seeds 1..9; held-out seeds drawn at bench-v1")
    parser.add_argument("--out", type=pathlib.Path, required=True, help="Output directory")
    parser.add_argument("--only", default="all", help="Comma-separated subset of s1,s2,s4,s6,h13 or 'all'")
    args = parser.parse_args()

    all_t = {"s1", "s2", "s4", "s6", "h13"}
    targets = all_t if args.only == "all" else {t.strip().lower() for t in args.only.split(",") if t.strip()}
    unknown = targets - all_t
    if unknown:
        raise SystemExit(f"Unknown targets: {sorted(unknown)}")

    res = generate_all(args.out.resolve(), args.seed, targets)
    print(json.dumps({"ok": True, "seed": args.seed, "out": str(args.out.resolve()), "built": sorted(targets)}, indent=2))


if __name__ == "__main__":
    main()
