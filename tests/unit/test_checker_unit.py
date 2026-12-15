"""Unit tests verifying bench/checker.py independence and algorithmic invariants.

Owned by Antigravity (Reviewer & Tester).
"""
from __future__ import annotations

import ast
import pathlib

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _imported_roots(py_path: pathlib.Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_checker_imports_nothing_from_plumb_mcp():
    for rel in ("bench/checker.py", "bench/_checker_blender.py", "tests/fixtures/gen_fixtures.py", "tests/fixtures/_build_blend_fixtures.py"):
        roots = _imported_roots(ROOT / rel)
        assert "plumb_mcp" not in roots, f"{rel} must never import plumb_mcp (found {roots})"


def test_uv_raster_top_left_tie_rule_zero_overlap_on_shared_edge():
    from bench.checker import compute_uv_overlap_raster

    # Full unit quad split along diagonal into 2 adjacent triangles sharing the diagonal edge
    tris = np.array([
        [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9]],
        [[0.1, 0.1], [0.9, 0.9], [0.1, 0.9]],
    ], dtype=np.float64)
    res = compute_uv_overlap_raster(tris, res=512)
    assert res["has_uv"] is True
    assert res["out_of_unit_ratio"] == 0.0
    assert res["overlap_ratio"] == 0.0, f"Shared diagonal edge double-counted: {res}"
    assert res["covered_px"] > 100000


def test_uv_raster_detects_stacked_overlap():
    from bench.checker import compute_uv_overlap_raster

    tris = np.array([
        [[0.1, 0.1], [0.7, 0.1], [0.7, 0.7]],
        [[0.1, 0.1], [0.7, 0.1], [0.7, 0.7]],  # exact duplicate -> 100% overlap
    ], dtype=np.float64)
    res = compute_uv_overlap_raster(tris, res=512)
    assert res["overlap_ratio"] == 1.0


def test_symmetric_hausdorff_exact_offset():
    from bench.checker import symmetric_hausdorff

    # Two identical unit squares offset by exactly 0.05 along Z
    v_a = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], dtype=np.float64)
    f_a = np.array([[0, 1, 2], [0, 2, 3]], dtype=np.int64)
    v_b = v_a + np.array([0, 0, 0.05])
    # Clean vs clean must have zero noise floor
    assert symmetric_hausdorff(v_a, f_a, v_a, f_a, n_samples=5000, seed=1) < 1e-9
    d = symmetric_hausdorff(v_a, f_a, v_b, f_a, n_samples=5000, seed=1)
    assert abs(d - 0.05) < 1e-6, f"Unexpected Hausdorff {d}"
