"""Phase 2 native math and the helper process, without Blender."""
import importlib.util
import json
import subprocess
import sys
import threading
import time

import manifold3d as m3
import numpy as np
import psutil
import pytest
import trimesh

from plumb_mcp.manifest import PlumbError
from plumb_mcp.native import geom, meshproc, verify
from plumb_mcp.native_client import NativeClient

pytestmark = pytest.mark.unit

BANNED = ("numpy", "scipy", "trimesh", "manifold3d", "fast_simplification", "xatlas", "embreex", "rtree", "PIL")


def tet(a, b, c, d):
    return [[a, c, b], [a, b, d], [a, d, c], [b, c, d]]


def test_combined_certificate_rejects_manifold3d_four_face_edge_bypass():
    """Fable: two tetrahedra sharing one edge. manifold3d accepts the mesh; the edge has 4 faces."""
    V = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1], [0, -1, 0], [0, 0, -1]], float)
    F = np.array(tet(0, 1, 2, 3) + tet(0, 1, 4, 5))
    man = m3.Manifold(m3.Mesh(vert_properties=V.astype(np.float32), tri_verts=F.astype(np.uint32)))
    assert str(man.status()).endswith("NoError") or "No error" in str(man.status())  # the bypass is real
    st, cert, _ = geom.certify(V, F)
    assert st["manifold3d"] == "ok" and st["nonmanifold_edges"] == 1
    assert st["watertight"] is False and cert is None
    # each tetrahedron alone is certified
    assert geom.certify(V, np.array(tet(0, 1, 2, 3)))[0]["watertight"]


def test_fill_holes_splits_figure_eight_and_certifies():
    """SP12: two holes touching at one vertex must come out as two loops, never a 4-face edge."""
    s = trimesh.creation.icosphere(subdivisions=4)
    V, F = s.vertices.copy(), s.faces.copy()
    v = int(F[0, 0])
    fan = np.flatnonzero((F == v).any(axis=1))
    a = fan[0]
    b = next(f for f in fan[1:] if len(set(F[a]) & set(F[f])) == 1)  # shares only the vertex
    patch = set(s.face_neighborhood[np.isin(s.face_neighborhood[:, 0], [100])].ravel()) | {100}
    keep = np.ones(len(F), bool)
    keep[[a, b, *patch]] = False
    V2, F2, _, info = meshproc.fill_holes(V, F[keep], None)
    assert info["holes"] == 3 and info["broken_walks"] == 0
    st, cert, _ = geom.certify(V2, F2)
    assert st["watertight"], st


def test_fix_normals_makes_winding_consistent_and_outward():
    s = trimesh.creation.icosphere(subdivisions=3)
    F = s.faces[:, ::-1].copy()  # inside out
    rng = np.random.default_rng(1)
    flip = rng.choice(len(F), len(F) // 5, replace=False)
    F[flip] = F[flip][:, ::-1]
    V2, F2, _, info = meshproc.fix_normals(s.vertices, F, None)
    st, _, _ = geom.certify(V2, F2)
    assert st["watertight"] and geom.signed_volume(V2, F2) > 0


def test_weld_clean_debris_on_soup():
    s = trimesh.creation.box()
    soup = s.vertices[s.faces].reshape(-1, 3)
    F = np.arange(len(soup)).reshape(-1, 3)
    debris = trimesh.creation.box(extents=[0.01] * 3).apply_translation([5, 0, 0])
    V = np.vstack([soup, debris.vertices])
    F = np.vstack([F, F[:2], debris.faces + len(soup)])  # 2 duplicate faces
    V, F, _, _ = meshproc.weld(V, F, None)
    V, F, _, info = meshproc.clean(V, F, None)
    assert info["duplicate"] == 2
    V, F, _, info = meshproc.debris(V, F, None)
    assert info["dropped"] == 1 and len(F) == 12 and geom.certify(V, F)[0]["watertight"]


def test_uv_overlap_ratio_and_zero_area_ignored():
    g = np.linspace(0, 1, 11)
    P = np.stack(np.meshgrid(g, g), -1).reshape(-1, 2)
    k = (np.arange(10)[:, None] * 11 + np.arange(10)[None, :]).ravel()
    T = P[np.concatenate([np.stack([k, k + 1, k + 12], 1), np.stack([k, k + 12, k + 11], 1)])]
    assert verify.uv_overlap(T)[0] == pytest.approx(0.0, abs=1e-9)
    assert verify.uv_overlap(np.concatenate([T, T]))[0] == pytest.approx(0.5, abs=1e-6)
    assert verify.uv_overlap(np.zeros((50, 3, 2)))[:2] == (0.0, 0.0)  # collapsed UVs: ignored, as in the checker


def test_server_modules_import_no_native_wheels():
    code = ("import sys, json; import plumb_mcp.engine, plumb_mcp.native_client, plumb_mcp.tier0, "
            "plumb_mcp.worker_client, plumb_mcp.revstore; "
            f"print(json.dumps(sorted(m for m in {BANNED!r} if m in sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == []


def test_native_helper_crash_and_kill_mid_call_then_respawn():
    c = NativeClient(idle_s=600)
    try:
        st = c.call("ping")
        pid1 = st["pid"]
        assert c.ready["embree"] is (importlib.util.find_spec("embreex") is not None), c.ready
        with pytest.raises(PlumbError) as e:  # an access violation inside the helper, like xatlas's
            c.call("crash")
        assert e.value.code == "NATIVE_CRASHED" and e.value.extra["exit_code"] != 0
        assert "stderr_tail" in e.value.extra
        pid2 = c.call("ping")["pid"]
        assert pid2 != pid1
        box = {}
        th = threading.Thread(target=lambda: box.setdefault("r", _try(c.call, "sleep", {"s": 30})))
        th.start()
        time.sleep(0.5)
        psutil.Process(pid2).kill()
        th.join(10)
        assert isinstance(box["r"], PlumbError) and box["r"].code == "NATIVE_CRASHED"
        assert c.call("ping")["pid"] not in (pid1, pid2)
        assert c.info()["restarts"] == 2 and c.info()["crashes"] == 2
    finally:
        c.close()


def _try(fn, *a):
    try:
        return fn(*a)
    except PlumbError as e:
        return e


def test_native_helper_idle_shutdown_and_respawn():
    c = NativeClient(idle_s=0.5)
    try:
        pid = c.call("ping")["pid"]
        deadline = time.time() + 10
        while c.alive() and time.time() < deadline:
            time.sleep(0.1)
        assert not c.alive()  # stdin closed after PLUMB_IDLE_S, the helper exited on EOF
        assert c.call("ping")["pid"] != pid and c.info()["crashes"] == 0
    finally:
        c.close()


def test_tier0_scale_fix_drops_to_review_for_shared_data_or_children():
    """B3: apply_transform is safe on a lone object, review when the mesh has other users or the object has
    children; a negative channel is its own check."""
    from plumb_mcp import tier0

    def obj(scale, users=1, parent=None, **kw):
        return {"type": "MESH", "scale": scale, "local_scale": scale, "data_users": users, "parent": parent,
                "matrix_world": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]], "location": [0, 0, 0],
                "aabb": [[0, 0, 0], [1, 1, 1]], "verts": 8, "tris": 12, "materials": ["M"], **kw}
    m = {"objects": {"Lone": obj([2, 2, 0.5]), "Shared": obj([2, 1, 1], users=2), "Parent": obj([3, 3, 3]),
                     "Kid": obj([1, 1, 1], parent="Parent"), "Mirror": obj([-1, 1, 1]), "Fine": obj([1, 1, 1]),
                     "Cam": {**obj([5, 5, 5]), "type": "CAMERA"}}}
    out = {f["objects"][0]: f for f in tier0.run(m, set(tier0.CHECKS))}
    assert set(out) == {"Lone", "Shared", "Parent", "Mirror"}
    assert out["Lone"]["fix_safety"] == "safe" and out["Lone"]["check"] == "unapplied_scale"
    assert out["Shared"]["fix_safety"] == "review" and "2 users" in out["Shared"]["message"]
    assert out["Parent"]["fix_safety"] == "review" and out["Parent"]["measure"]["children"] == ["Kid"]
    assert out["Mirror"]["check"] == "negative_scale"
    op = out["Lone"]["fix"]["args"]["ops"][0]
    assert op == {"op": "apply_transform", "names": ["Lone"], "location": False, "rotation": False, "scale": True}
