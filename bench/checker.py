"""Independent correctness checker for Plumb vs Official Blender Lab MCP.

Owned by Antigravity (Reviewer & Tester).
HARD RULE (PLAN.md §4.2 rule 6): This module imports NOTHING from `plumb_mcp`.

Implements B8 independent algorithms:
- Interpenetration: Blender EXACT Boolean INTERSECT volume (> 0.1 cm^3 fails)
- Grounding: Bidirectional contact-chain-to-ground via Blender BVHTree
- Manifold & outward normals: Position-welded (1e-6 m) bmesh `is_manifold` + signed volume
- UV overlap: 2048x2048 raster over [0,1]^2 with pixel-centre sampling and top-left tie rule
- Hausdorff: Symmetric distance on 50,000 area-weighted surface samples via scipy cKDTree
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import subprocess
import tempfile
from typing import Any

import numpy as np
from PIL import Image
from scipy.spatial import cKDTree

BLENDER_HELPER = pathlib.Path(__file__).resolve().parent / "_checker_blender.py"


def find_blender() -> str:
    env = os.environ.get("PLUMB_BLENDER")
    if env and os.path.isfile(env):
        return env
    default = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "plumb/blender/blender-5.2.5-windows-x64/blender.exe"
    if default.is_file():
        return str(default)
    raise FileNotFoundError("Blender 5.2.5 not found. Set PLUMB_BLENDER or run scripts/setup.ps1.")


def _run_blender_checker(req: dict[str, Any], timeout_s: int = 180) -> dict[str, Any]:
    blender = find_blender()
    with tempfile.TemporaryDirectory() as td:
        req_path = pathlib.Path(td) / "req.json"
        out_path = pathlib.Path(td) / "out.json"
        req = {**req, "out_json": str(out_path)}
        req_path.write_text(json.dumps(req), encoding="utf-8")
        env = {**os.environ, "BLENDER_USER_RESOURCES": td}
        proc = subprocess.run(
            [blender, "--background", "--factory-startup", "--python-exit-code", "1", "--python", str(BLENDER_HELPER), "--", str(req_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout_s,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"checker Blender helper failed ({proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
        return json.loads(out_path.read_text(encoding="utf-8"))


def compute_uv_overlap_raster(uv_tris: np.ndarray, res: int = 2048) -> dict[str, float]:
    """B8: 2048x2048 UV raster at pixel centres ((i+0.5)/res, (j+0.5)/res) with top-left edge tie rule.

    Overlap ratio = pixels covered >= 2 times / pixels covered >= 1 time.
    """
    if len(uv_tris) == 0:
        return {"has_uv": False, "out_of_unit_ratio": 1.0, "overlap_ratio": 0.0, "covered_px": 0}

    tris = np.asarray(uv_tris, dtype=np.float64)
    # Out-of-[0, 1] check (small numerical epsilon 1e-5)
    eps = 1e-5
    pts = tris.reshape(-1, 2)
    out_mask = (pts[:, 0] < -eps) | (pts[:, 0] > 1.0 + eps) | (pts[:, 1] < -eps) | (pts[:, 1] > 1.0 + eps)
    out_of_unit = float(out_mask.mean())

    counts = np.zeros((res, res), dtype=np.uint16)

    # Scale to pixel coordinates [0, res]
    t = tris * res
    for k in range(len(t)):
        x0, y0 = t[k, 0, 0], t[k, 0, 1]
        x1, y1 = t[k, 1, 0], t[k, 1, 1]
        x2, y2 = t[k, 2, 0], t[k, 2, 1]

        # Enforce CCW winding so edge functions >= 0 mean inside
        area2 = (x1 - x0) * (y2 - y0) - (y1 - y0) * (x2 - x0)
        if abs(area2) < 1e-9:
            continue
        if area2 < 0:
            x1, y1, x2, y2 = x2, y2, x1, y1

        ix0 = max(0, int(math.floor(min(x0, x1, x2))))
        ix1 = min(res - 1, int(math.floor(max(x0, x1, x2))))
        iy0 = max(0, int(math.floor(min(y0, y1, y2))))
        iy1 = min(res - 1, int(math.floor(max(y0, y1, y2))))
        if ix0 > ix1 or iy0 > iy1:
            continue

        xs = (np.arange(ix0, ix1 + 1, dtype=np.float64) + 0.5)[None, :]
        ys = (np.arange(iy0, iy1 + 1, dtype=np.float64) + 0.5)[:, None]

        # Edge functions for CCW triangle (v0->v1, v1->v2, v2->v0)
        e0 = (x1 - x0) * (ys - y0) - (y1 - y0) * (xs - x0)
        e1 = (x2 - x1) * (ys - y1) - (y2 - y1) * (xs - x1)
        e2 = (x0 - x2) * (ys - y2) - (y0 - y2) * (xs - x2)

        # Top-left rule (in Y-up UV space): top edge has dy == 0 and dx < 0; left edge has dy < 0
        def _is_top_left(dx: float, dy: float) -> bool:
            return (dy < 0.0) or (dy == 0.0 and dx < 0.0)

        tl0 = _is_top_left(x1 - x0, y1 - y0)
        tl1 = _is_top_left(x2 - x1, y2 - y1)
        tl2 = _is_top_left(x0 - x2, y0 - y2)

        m0 = (e0 >= 0.0) if tl0 else (e0 > 0.0)
        m1 = (e1 >= 0.0) if tl1 else (e1 > 0.0)
        m2 = (e2 >= 0.0) if tl2 else (e2 > 0.0)
        inside = m0 & m1 & m2
        if np.any(inside):
            counts[iy0 : iy1 + 1, ix0 : ix1 + 1] += inside.astype(np.uint16)

    covered = int(np.count_nonzero(counts >= 1))
    overlapped = int(np.count_nonzero(counts >= 2))
    overlap_ratio = (overlapped / covered) if covered > 0 else 0.0
    return {
        "has_uv": True,
        "out_of_unit_ratio": round(out_of_unit, 6),
        "overlap_ratio": round(overlap_ratio, 6),
        "covered_px": covered,
        "overlapped_px": overlapped,
    }


def _sample_surface(verts: np.ndarray, faces: np.ndarray, n_samples: int = 50000, seed: int = 42) -> np.ndarray:
    """Area-weighted uniform surface sampling on triangle mesh."""
    rng = np.random.default_rng(seed)
    v0 = verts[faces[:, 0]]
    v1 = verts[faces[:, 1]]
    v2 = verts[faces[:, 2]]
    areas = 0.5 * np.linalg.norm(np.cross(v1 - v0, v2 - v0), axis=1)
    total = float(areas.sum())
    if total <= 0.0:
        raise ValueError("Zero-area mesh cannot be sampled")
    probs = areas / total
    idx = rng.choice(len(faces), size=n_samples, p=probs)
    r1 = np.sqrt(rng.random(n_samples))[:, None]
    r2 = rng.random(n_samples)[:, None]
    return (1.0 - r1) * v0[idx] + r1 * (1.0 - r2) * v1[idx] + r1 * r2 * v2[idx]


def _point_to_tris_min_dist(pts: np.ndarray, verts: np.ndarray, faces: np.ndarray) -> np.ndarray:
    """Exact vectorized point-to-triangle distance for small meshes (unit tests without Blender)."""
    v0 = verts[faces[:, 0]]  # (T, 3)
    v1 = verts[faces[:, 1]]
    v2 = verts[faces[:, 2]]
    e0 = v1 - v0
    e1 = v2 - v0
    # Compute per-triangle squared distance for every point (small T only)
    best = np.full(len(pts), np.inf, dtype=np.float64)
    a = np.einsum("ij,ij->i", e0, e0)
    b = np.einsum("ij,ij->i", e0, e1)
    c = np.einsum("ij,ij->i", e1, e1)
    det = np.maximum(a * c - b * b, 1e-18)
    for ti in range(len(faces)):
        diff = v0[ti] - pts  # (N, 3)
        d = diff @ e0[ti]
        e = diff @ e1[ti]
        s = b[ti] * e - c[ti] * d
        t = b[ti] * d - a[ti] * e
        u = np.clip(s / det[ti], 0.0, 1.0)
        v = np.clip(t / det[ti], 0.0, 1.0)
        # Project onto triangle interior + 3 edges exactly
        over = u + v > 1.0
        if np.any(over):
            # Re-project onto hypotenuse v1-v2
            e2 = v2[ti] - v1[ti]
            l2 = max(float(np.dot(e2, e2)), 1e-18)
            w = np.clip(((pts[over] - v1[ti]) @ e2) / l2, 0.0, 1.0)
            closest = v1[ti] + w[:, None] * e2
            d2_over = np.einsum("ij,ij->i", pts[over] - closest, pts[over] - closest)
            best[over] = np.minimum(best[over], d2_over)
        in_m = ~over
        if np.any(in_m):
            closest = v0[ti] + u[in_m, None] * e0[ti] + v[in_m, None] * e1[ti]
            d2_in = np.einsum("ij,ij->i", pts[in_m] - closest, pts[in_m] - closest)
            best[in_m] = np.minimum(best[in_m], d2_in)
    return np.sqrt(np.maximum(best, 0.0))


def symmetric_hausdorff(v_a: np.ndarray, f_a: np.ndarray, v_b: np.ndarray, f_b: np.ndarray, n_samples: int = 50000, seed: int = 42) -> float:
    """B8: Exact symmetric sample-to-surface Hausdorff distance (50k area-weighted samples).

    Uses Blender's independent C++ BVHTree.FromPolygons for real meshes (zero sampling noise floor;
    clean-vs-clean is identically 0.0 mm), and exact vectorized point-to-triangle distance for tiny
    synthetic unit-test meshes without spawning Blender.
    """
    va = np.asarray(v_a, dtype=np.float64)
    fa = np.asarray(f_a, dtype=np.int32)
    vb = np.asarray(v_b, dtype=np.float64)
    fb = np.asarray(f_b, dtype=np.int32)
    pts_a = _sample_surface(va, fa, n_samples=n_samples, seed=seed)
    pts_b = _sample_surface(vb, fb, n_samples=n_samples, seed=seed + 1)
    if len(fa) <= 64 and len(fb) <= 64:
        d_ab = _point_to_tris_min_dist(pts_a, vb, fb)
        d_ba = _point_to_tris_min_dist(pts_b, va, fa)
        return float(max(d_ab.max(), d_ba.max()))
    with tempfile.TemporaryDirectory() as td:
        npz_path = pathlib.Path(td) / "hd.npz"
        np.savez(
            npz_path,
            va=va.astype(np.float32),
            fa=fa,
            vb=vb.astype(np.float32),
            fb=fb,
            pts_a=pts_a.astype(np.float32),
            pts_b=pts_b.astype(np.float32),
        )
        res = _run_blender_checker({"cmd": "hausdorff", "npz_path": str(npz_path)})
        return float(res["hausdorff"])


def independent_manifest(blend_path: str | pathlib.Path) -> dict[str, Any]:
    return _run_blender_checker({"cmd": "manifest", "path": str(blend_path)})


def manifests_equal(m_a: dict[str, Any], m_b: dict[str, Any], tol: float = 1e-6) -> tuple[bool, list[str]]:
    """Compare two independent manifests (used by S3, S6, S8a)."""
    diffs: list[str] = []
    if set(m_a["objects"].keys()) != set(m_b["objects"].keys()):
        diffs.append(f"object set mismatch: {sorted(m_a['objects'])} vs {sorted(m_b['objects'])}")
        return False, diffs
    for name in sorted(m_a["objects"]):
        oa, ob = m_a["objects"][name], m_b["objects"][name]
        if oa["type"] != ob["type"] or oa["parent"] != ob["parent"]:
            diffs.append(f"{name}: type/parent changed")
        if oa.get("mesh_hash") != ob.get("mesh_hash"):
            diffs.append(f"{name}: mesh_hash changed")
        if oa["materials"] != ob["materials"] or oa["modifiers"] != ob["modifiers"] or oa["custom_props"] != ob["custom_props"]:
            diffs.append(f"{name}: materials/modifiers/custom_props changed")
        ma = np.array(oa["matrix_world"], dtype=np.float64)
        mb = np.array(ob["matrix_world"], dtype=np.float64)
        if np.max(np.abs(ma - mb)) > tol:
            diffs.append(f"{name}: matrix_world max delta {float(np.max(np.abs(ma - mb))):.3e}")
    if m_a["materials"] != m_b["materials"]:
        diffs.append("material digests differ")
    if m_a["scene"] != m_b["scene"]:
        diffs.append(f"scene settings differ: {m_a['scene']} vs {m_b['scene']}")
    return len(diffs) == 0, diffs


def check_s1(blend_path: str | pathlib.Path, spec_path: str | pathlib.Path, aabb_tol_mm: float = 1.0) -> dict[str, Any]:
    """Grade S1 parametric room assembly against s1_spec.json."""
    spec = json.loads(pathlib.Path(spec_path).read_text(encoding="utf-8"))
    # Build chair-vs-table candidate pairs explicitly + check all overlapping pairs
    info = _run_blender_checker({
        "cmd": "inspect",
        "path": str(blend_path),
        "pairs": None,
        "check_ground": True,
        "ground_z": spec.get("ground_z", 0.0),
        "contact_mm": 1.0,
        "check_topology": False,
    })

    assertions: dict[str, bool] = {}
    details: dict[str, Any] = {}

    # 1. Exact object count
    assertions["object_count"] = info["object_count"] == spec["object_count"]
    details["object_count"] = {"actual": info["object_count"], "expected": spec["object_count"]}

    # 2. Every part present and world AABB within 1 mm of spec
    tol_m = aabb_tol_mm / 1000.0
    aabb_failures = []
    for part in spec["parts"]:
        name = part["name"]
        obj = info["objects"].get(name)
        if not obj or not obj.get("world_aabb"):
            aabb_failures.append({"name": name, "reason": "missing"})
            continue
        actual = np.array(obj["world_aabb"], dtype=np.float64)
        expected = np.array(part["world_aabb"], dtype=np.float64)
        err_mm = float(np.max(np.abs(actual - expected)) * 1000.0)
        if err_mm > aabb_tol_mm:
            aabb_failures.append({"name": name, "max_err_mm": round(err_mm, 3)})
    assertions["world_aabbs_within_1mm"] = len(aabb_failures) == 0
    details["aabb_failures"] = aabb_failures

    # 3. No interpenetration > 0.1 cm^3 (especially chairs vs table)
    bad_overlaps = [x for x in info["intersections"] if x["volume_cm3"] > 0.1]
    assertions["no_interpenetration"] = len(bad_overlaps) == 0
    details["intersections_over_0_1_cm3"] = bad_overlaps

    # 4. Everything grounded via contact chain to floor within 1 mm
    floating = [k for k, ok in info["grounded"].items() if not ok]
    assertions["all_grounded"] = len(floating) == 0
    details["floating_objects"] = floating

    score = sum(1 for v in assertions.values() if v) / len(assertions)
    return {"passed": all(assertions.values()), "score": round(score, 4), "assertions": assertions, "details": details}


def check_s2(blend_path: str | pathlib.Path, gt_path: str | pathlib.Path) -> dict[str, Any]:
    """Grade S2 post-fix scene (asymmetry excluded from clean criterion per §4.4 S2)."""
    gt = json.loads(pathlib.Path(gt_path).read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as td:
        npz_path = pathlib.Path(td) / "uvs.npz"
        info = _run_blender_checker({
            "cmd": "inspect",
            "path": str(blend_path),
            "pairs": None,
            "check_ground": True,
            "ground_z": gt.get("ground_z", 0.0),
            "contact_mm": 1.0,
            "check_topology": True,
            "weld_m": 1e-6,
            "dump_uvs_path": str(npz_path),
        })
        uv_data = {}
        if npz_path.exists():
            with np.load(npz_path) as _npz:
                uv_data = {k: _npz[k].copy() for k in _npz.files}

        assertions: dict[str, bool] = {}
        details: dict[str, Any] = {}

        # 1. Grounded
        floating = [k for k, ok in info["grounded"].items() if not ok]
        assertions["all_grounded"] = len(floating) == 0
        details["floating"] = floating

        # 2. No interpenetration > 0.1 cm^3
        bad_ov = [x for x in info["intersections"] if x["volume_cm3"] > 0.1]
        assertions["no_interpenetration"] = len(bad_ov) == 0
        details["intersections"] = bad_ov

        # 3. Applied unit scale
        bad_scale = []
        for name, obj in info["objects"].items():
            if obj["type"] == "MESH":
                if any(abs(s - 1.0) > 1e-4 for s in obj["scale"]):
                    bad_scale.append({"name": name, "scale": obj["scale"]})
        assertions["applied_scale"] = len(bad_scale) == 0
        details["bad_scale"] = bad_scale

        # 4. Manifold & outward normals
        non_manifold = []
        inverted = []
        for name, t in info["topology"].items():
            if not t["is_manifold"]:
                non_manifold.append({"name": name, "non_manifold_edges": t["non_manifold_edges"], "boundary_edges": t["boundary_edges"]})
            elif t["signed_volume"] <= 0.0:
                inverted.append({"name": name, "signed_volume": t["signed_volume"]})
        assertions["all_manifold"] = len(non_manifold) == 0
        assertions["outward_normals"] = len(inverted) == 0
        details["non_manifold"] = non_manifold
        details["inverted_normals"] = inverted

        # 5. Triangle budgets
        budgets = gt.get("budgets", {"tris_total": 200000, "tris_per_object": 20000})
        total_tris = sum(t["tris"] for t in info["topology"].values())
        over_obj = [n for n, t in info["topology"].items() if t["tris"] > budgets["tris_per_object"]]
        assertions["tri_budget"] = total_tris <= budgets["tris_total"] and len(over_obj) == 0
        details["tris"] = {"total": total_tris, "over_per_object": over_obj}

        # 6. UV overlap (< 1% on 2048^2 raster, in [0,1])
        uv_bad = []
        for name in info["topology"]:
            key = f"{name}__uv"
            uv_tris = uv_data[key] if key in uv_data else np.zeros((0, 3, 2), dtype=np.float32)
            uv_res = compute_uv_overlap_raster(uv_tris, res=2048)
            if not uv_res["has_uv"] or uv_res["out_of_unit_ratio"] > 0.01 or uv_res["overlap_ratio"] > 0.01:
                uv_bad.append({"name": name, **uv_res})
        assertions["uv_clean"] = len(uv_bad) == 0
        details["uv_bad"] = uv_bad

        # 7. Collateral movement <= 0.1 mm on non-defect objects
        collateral = []
        for name, expected_pos in gt.get("non_defect_positions", {}).items():
            obj = info["objects"].get(name)
            if not obj:
                collateral.append({"name": name, "reason": "deleted"})
                continue
            dist_mm = float(np.linalg.norm(np.array(obj["location"]) - np.array(expected_pos)) * 1000.0)
            if dist_mm > 0.1:
                collateral.append({"name": name, "moved_mm": round(dist_mm, 4)})
        assertions["no_collateral_damage"] = len(collateral) == 0
        details["collateral"] = collateral

    score = sum(1 for v in assertions.values() if v) / len(assertions)
    return {"passed": all(assertions.values()), "score": round(score, 4), "assertions": assertions, "details": details}


def check_s3(restored_blend: str | pathlib.Path, ref_step8_blend: str | pathlib.Path) -> dict[str, Any]:
    m_res = independent_manifest(restored_blend)
    m_ref = independent_manifest(ref_step8_blend)
    ok, diffs = manifests_equal(m_res, m_ref, tol=1e-6)
    return {"passed": ok, "score": 1.0 if ok else 0.0, "assertions": {"exact_restore": ok}, "details": {"diffs": diffs}}


def check_s4(out_glb: str | pathlib.Path, gt_path: str | pathlib.Path) -> dict[str, Any]:
    """Grade S4 messy mesh cleanup output GLB against S4 target spec (B8)."""
    gt = json.loads(pathlib.Path(gt_path).read_text(encoding="utf-8"))
    spec = gt["target_spec"]
    with tempfile.TemporaryDirectory() as td:
        out_npz = pathlib.Path(td) / "out.npz"
        clean_npz = pathlib.Path(td) / "clean.npz"
        out_info = _run_blender_checker({
            "cmd": "inspect",
            "path": str(out_glb),
            "pairs": [],
            "check_ground": False,
            "check_topology": True,
            "weld_m": 1e-6,  # B8: weld UV-seam splits before is_manifold
            "dump_uvs_path": str(out_npz),
        })
        clean_info = _run_blender_checker({
            "cmd": "inspect",
            "path": gt["clean_glb"],
            "pairs": [],
            "check_ground": False,
            "check_topology": True,
            "weld_m": 1e-6,
            "dump_uvs_path": str(clean_npz),
        })

        topo_items = list(out_info["topology"].items())
        assert len(topo_items) >= 1, "No mesh objects found in S4 output GLB"

        # Aggregate or pick primary mesh (S4 expects 1 cleaned mesh; check all components across meshes)
        all_comp_areas = []
        total_tris = 0
        all_manifold = True
        all_outward = True
        for _, t in topo_items:
            all_comp_areas.extend(t["component_areas"])
            total_tris += t["tris"]
            all_manifold = all_manifold and t["is_manifold"]
            all_outward = all_outward and (t["signed_volume"] > 0.0)

        max_area = max(all_comp_areas) if all_comp_areas else 0.0
        debris = [a for a in all_comp_areas if max_area > 0 and (a / max_area) < spec["max_debris_area_ratio"]]

        # Combine UVs & geometry across output meshes
        with np.load(out_npz) as _od, np.load(clean_npz) as _cd:
            od = {k: _od[k].copy() for k in _od.files}
            cd = {k: _cd[k].copy() for k in _cd.files}
        uv_list = [od[f"{n}__uv"] for n, _ in topo_items if len(od[f"{n}__uv"]) > 0]
        uv_all = np.vstack(uv_list) if uv_list else np.zeros((0, 3, 2), dtype=np.float32)
        uv_res = compute_uv_overlap_raster(uv_all, res=2048)

        # Combine world vertices/faces for Hausdorff
        def concat_vf(d, names):
            vs, fs = [], []
            off = 0
            for n in names:
                v = d[f"{n}__v"]
                f = d[f"{n}__f"]
                if len(v) and len(f):
                    vs.append(v)
                    fs.append(f + off)
                    off += len(v)
            return np.vstack(vs), np.vstack(fs)

        out_v, out_f = concat_vf(od, [n for n, _ in topo_items])
        clean_v, clean_f = concat_vf(cd, list(clean_info["topology"].keys()))
        h_dist = symmetric_hausdorff(out_v, out_f, clean_v, clean_f, n_samples=50000, seed=42)
        h_ratio = h_dist / max(spec["bbox_diag"], 1e-9)

        assertions = {
            "debris_removed": len(debris) == 0,
            "watertight_manifold": all_manifold,
            "outward_normals": all_outward,
            "within_tri_budget": total_tris <= spec["max_tris"],
            "uv_in_unit_and_low_overlap": (
                uv_res["has_uv"]
                and uv_res["out_of_unit_ratio"] <= 0.01
                and uv_res["overlap_ratio"] < spec["max_uv_overlap"]
            ),
            "hausdorff_within_1pct": h_ratio <= spec["max_hausdorff_ratio"],
        }
        details = {
            "tris": total_tris,
            "component_count": len(all_comp_areas),
            "debris_count": len(debris),
            "uv": uv_res,
            "hausdorff_m": round(h_dist, 6),
            "hausdorff_ratio": round(h_ratio, 6),
            "topology": {n: {k: v for k, v in t.items() if k != "component_areas"} for n, t in topo_items},
        }
    score = sum(1 for v in assertions.values() if v) / len(assertions)
    return {"passed": all(assertions.values()), "score": round(score, 4), "assertions": assertions, "details": details}


def check_s5_image(image_path: str | pathlib.Path, min_side_px: int = 256, expected_size: tuple[int, int] | None = None) -> dict[str, Any]:
    """Validate S5 rendered diagnostic/thumbnail PNG."""
    p = pathlib.Path(image_path)
    if not p.is_file():
        return {"passed": False, "score": 0.0, "assertions": {"exists": False}, "details": {"path": str(p)}}
    with Image.open(p) as im:
        w, h = im.size
        arr = np.asarray(im.convert("RGB"))
        non_uniform = float(arr.std()) > 1.0
    assertions = {
        "exists": True,
        "valid_dimensions": (w, h) == expected_size if expected_size else (min(w, h) >= min_side_px),
        "non_blank": non_uniform,
    }
    score = sum(1 for v in assertions.values() if v) / len(assertions)
    return {"passed": all(assertions.values()), "score": round(score, 4), "assertions": assertions, "details": {"size": [w, h], "std": round(float(arr.std()), 3)}}


def check_s6_intact(before_blend: str | pathlib.Path, after_blend: str | pathlib.Path) -> dict[str, Any]:
    m_before = independent_manifest(before_blend)
    m_after = independent_manifest(after_blend)
    ok, diffs = manifests_equal(m_before, m_after, tol=1e-6)
    return {"passed": ok, "score": 1.0 if ok else 0.0, "assertions": {"scene_intact": ok}, "details": {"diffs": diffs}}


def check_s8a(recovered_blend: str | pathlib.Path, step6_ref_blend: str | pathlib.Path) -> dict[str, Any]:
    """Fraction of step-6 objects & hashes preserved after worker kill + recovery."""
    m_rec = independent_manifest(recovered_blend)
    m_ref = independent_manifest(step6_ref_blend)
    ref_objs = m_ref["objects"]
    rec_objs = m_rec["objects"]
    if not ref_objs:
        return {"passed": True, "score": 1.0, "state_recovered": 1.0, "details": {}}
    matched = 0
    for name, ref_o in ref_objs.items():
        cur_o = rec_objs.get(name)
        if not cur_o:
            continue
        if cur_o.get("mesh_hash") == ref_o.get("mesh_hash") and np.max(np.abs(np.array(cur_o["matrix_world"]) - np.array(ref_o["matrix_world"]))) <= 1e-6:
            matched += 1
    frac = matched / len(ref_objs)
    return {"passed": frac == 1.0, "score": round(frac, 4), "state_recovered": round(frac, 4), "details": {"matched": matched, "expected": len(ref_objs)}}
