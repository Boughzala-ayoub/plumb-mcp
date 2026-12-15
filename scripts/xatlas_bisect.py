"""Bisect the xatlas 0.0.11 crash size on S4's real repaired meshes (PLAN Phase 2 open item).

Phase 0 saw xatlas kill the process with an access violation on an 81,920-tri sphere. Here each S4 fixture
(gen_fixtures.py dev seed 1) is repaired by Plumb's pipeline (weld, clean, debris, fix_normals, fill_holes), then
decimated with quadric decimation to a ladder of sizes; every xatlas run happens in its own process, so a crash
is just a nonzero exit code. Between the largest size that unwrapped and the smallest that crashed, it bisects.

    .venv\\Scripts\\python scripts\\xatlas_bisect.py [--fixtures DIR] [--out bench\\results\\phase2_xatlas_bisect.json]

A control series runs the regular trimesh icosphere (the Phase 0 crash input) at its natural sizes, plus that
81,920-tri sphere decimated to smaller counts. --control-only adds just that series to an existing report.
"""
import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LADDER = [20000, 40000, 60000, 81920, 100000, 140000]
TRIAL = r"""
import json, sys, time
import numpy as np, fast_simplification, xatlas
from plumb_mcp.native import geom
V, F, _ = geom.load(sys.argv[1])
n = int(sys.argv[2])
if n < len(F):
    V, F = fast_simplification.simplify(V, F.astype(np.int32), target_count=n, agg=3)
st, _, _ = geom.certify(np.asarray(V, float), np.asarray(F, np.int64))
print(json.dumps({"tris": int(len(F)), "watertight": st["watertight"]}), flush=True)
t = time.perf_counter()
xatlas.parametrize(np.ascontiguousarray(V, np.float32), np.ascontiguousarray(F, np.uint32))
print(json.dumps({"ok": True, "xatlas_ms": round((time.perf_counter() - t) * 1000, 1)}), flush=True)
"""


def trial(npz, n, timeout):
    t = time.perf_counter()
    try:
        p = subprocess.run([sys.executable, "-c", TRIAL, str(npz), str(n)], capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"target": n, "result": "timeout", "wall_s": timeout}
    lines = [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")]
    out = {"target": n, **(lines[0] if lines else {}), "wall_s": round(time.perf_counter() - t, 1)}
    if p.returncode == 0 and len(lines) == 2:
        out.update(result="ok", xatlas_ms=lines[1]["xatlas_ms"])
    else:
        out.update(result="crash", exit_code=p.returncode, stderr_tail=p.stderr[-300:])
    return out


def control(work, timeout):
    import trimesh
    from plumb_mcp.native import geom
    out = []
    for sub in (4, 5, 6):
        s = trimesh.creation.icosphere(subdivisions=sub)
        npz = work / f"ico{sub}.npz"
        geom.save(npz, s.vertices, s.faces)
        out.append({"input": f"icosphere({sub})", **trial(npz, len(s.faces), timeout)})
        print(out[-1], flush=True)
    for n in (20480, 40000, 60000):
        out.append({"input": "icosphere(6) decimated", **trial(work / "ico6.npz", n, timeout)})
        print(out[-1], flush=True)
    return out


def pipeline_outputs(fx, work, timeout):
    """xatlas on exactly what mesh_process hands it: each S4 mesh repaired and decimated to 20k by Plumb's
    pipeline (hard_surface's coplanar merge lands far below 20k)."""
    from plumb_mcp.native import geom, meshproc
    out = {}
    for name in ("statue", "torus_knot", "hard_surface"):
        npz = work / f"{name}_pipeline.npz"
        meshproc.run({"source": str(fx / "s4" / f"{name}_messy.glb"), "out": str(npz), "target_tris": 20000,
                      "steps": ["weld", "clean", "debris", "fix_normals", "fill_holes", "manifold_check",
                                "decimate", "manifold_check"]})
        out[name] = trial(npz, len(geom.load(npz)[1]), timeout)
        print(name, "pipeline output", out[name], flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", type=Path, help="an existing gen_fixtures output dir (with s4/)")
    ap.add_argument("--out", type=Path, default=ROOT / "bench" / "results" / "phase2_xatlas_bisect.json")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--steps", type=int, default=3, help="bisect steps between the last ok and first crash")
    ap.add_argument("--control-only", action="store_true", help="add the icosphere control to an existing report")
    ap.add_argument("--outputs-only", action="store_true", help="add the pipeline-output rows to an existing report")
    a = ap.parse_args()
    sys.path.insert(0, str(ROOT / "src"))
    import xatlas  # noqa: F401  (version for provenance)
    from importlib.metadata import version
    from plumb_mcp.native import meshproc
    work = Path(tempfile.mkdtemp(prefix="xatlas_bisect_"))
    if a.control_only:
        report = json.loads(a.out.read_text())
        report["control_icosphere"] = control(work, a.timeout)
        a.out.write_text(json.dumps(report, indent=1))
        return
    fx = a.fixtures
    if a.outputs_only:
        report = json.loads(a.out.read_text())
        report["pipeline_outputs"] = pipeline_outputs(fx, work, a.timeout)
        a.out.write_text(json.dumps(report, indent=1))
        return
    if fx is None:
        fx = work / "fx"
        subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "gen_fixtures.py"), "--seed", "1",
                        "--only", "s4", "--out", str(fx)], check=True, stdin=subprocess.DEVNULL)
    report = {"xatlas": version("xatlas"), "seed": 1, "ladder": LADDER, "phase0_crash_tris": 81920, "meshes": {}}
    for name in ("statue", "torus_knot", "hard_surface"):
        rep = work / f"{name}_repaired.npz"
        r = meshproc.run({"source": str(fx / "s4" / f"{name}_messy.glb"), "out": str(rep),
                          "steps": ["weld", "clean", "debris", "fix_normals", "fill_holes"]})
        trials, ok, bad = [], 0, None
        for n in LADDER:
            t = trial(rep, n, a.timeout)
            trials.append(t)
            print(name, t, flush=True)
            if t["result"] == "ok":
                ok = max(ok, t["tris"])
            elif t["result"] == "crash":
                bad = t.get("tris", n)
                break
            if t.get("tris", n) < n:  # decimation stalled above / input smaller than the target: no larger sizes
                break
        lo, hi = ok, bad
        for _ in range(a.steps if bad else 0):
            mid = (lo + hi) // 2
            t = trial(rep, mid, a.timeout)
            trials.append(t)
            print(name, "bisect", t, flush=True)
            if t["result"] == "ok":
                lo = t["tris"]
            else:
                hi = t.get("tris", mid)
        report["meshes"][name] = {"repaired_tris": r["steps"][-1]["tris"], "largest_ok_tris": lo,
                                  "smallest_crash_tris": hi, "trials": trials}
    oks = [m["largest_ok_tris"] for m in report["meshes"].values()]
    report["all_unwrapped_up_to_tris"] = min(oks)
    report["any_crash"] = any(m["smallest_crash_tris"] for m in report["meshes"].values())
    report["control_icosphere"] = control(work, a.timeout)
    report["pipeline_outputs"] = pipeline_outputs(fx, work, a.timeout)
    report["when"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "meshes"}, indent=1))


if __name__ == "__main__":
    main()
