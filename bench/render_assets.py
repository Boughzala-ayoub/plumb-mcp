"""Post-run 3D visuals for the demo video (PLAN 5), rendered with Plumb's own engines after the benchmark.

    .venv\\Scripts\\python bench\\render_assets.py --results bench\\results\\bench_v1

Writes <results>/turntables/: one 48-frame Cycles turntable per system of its S4 statue output, plus a clay / wire /
normal preview of the damaged input from the Embree contact sheet. Both systems' meshes get the same scene_edit batch
(material, flat shading, three suns), camera and samples, so neither gets a better picture. meta.json ties every
frame to the BLAKE2b of the mesh it shows.

`verify_run` is the integrity gate; demo/build_demo_video.py uses the same one.
"""
import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.report import blake2b  # noqa: E402

FRAMES, SAMPLES, SIZE, ELEV = 48, 32, 960, 12.0
MESHES = {"plumb": "artifacts/meshes/S4_statue_glb_plumb_r0.glb",
          "official_warm": "artifacts/meshes/S4_statue_glb_official_warm_r0.glb"}
MESSY = "fixtures/s4/statue_messy.glb"
# The damaged input: the whole statue with its debris, then one spot up close where holes and flipped faces show.
MESSY_VIEWS = {"full": {"azimuth_deg": -50.0, "elevation_deg": 18.0},
               "close": {"azimuth_deg": -90.0, "elevation_deg": 30.0, "distance": 0.75}}
WORLD = """import bpy
w = bpy.data.worlds.new("Studio")
if w.node_tree is None:
    w.use_nodes = True
bg = next(n for n in w.node_tree.nodes if n.type == "BACKGROUND")
bg.inputs[0].default_value = (0.010, 0.016, 0.030, 1.0)
bg.inputs[1].default_value = 1.0
bpy.context.scene.world = w
"""


class GateError(Exception):
    """The run can't be shown: checker didn't pass, or a file isn't the one the benchmark hashed."""


def check_hash(root, rel, want):
    p = Path(root) / rel
    if not p.is_file():
        raise GateError(f"artifact missing: {rel}")
    if blake2b(p) != want:
        raise GateError(f"artifact hash mismatch: {rel}")


def verify_run(results):
    """-> benchmark_results.json, or GateError unless the checker passed and all listed artifacts match their hash."""
    results = Path(results)
    path = results / "benchmark_results.json"
    if not path.is_file():
        raise GateError(f"no benchmark_results.json in {results}")
    res = json.loads(path.read_text(encoding="utf-8"))
    if res.get("provenance", {}).get("checker_passed") is not True:
        raise GateError("provenance.checker_passed is not true")
    listed = [a for group in res.get("artifacts", {}).values() for a in group]
    if not listed:
        raise GateError("benchmark_results.json lists no artifacts")
    for a in listed:
        check_hash(results, a["path"], a["blake2b"])
    return res


def _ok(env):
    if not env["ok"]:
        raise RuntimeError(json.dumps(env["error"])[:2000])
    return env


def _open(engine, glb):
    """Import one statue and dress it. The batch is the same for every mesh."""
    _ok(engine.scene_open(**{"import": str(glb)}))
    objs = _ok(engine.scene_query("objects"))["result"]["objects"]
    names = [o["name"] for o in objs if o["type"] == "MESH"]
    look = [{"op": "material", "names": names, "material": "Studio_Clay", "base_color": [0.60, 0.50, 0.40],
             "metallic": 0.0, "roughness": 0.42},
            {"op": "shade", "names": names, "mode": "flat"}]
    look += [{"op": "add", "kind": "light", "light_type": "SUN", "name": f"Studio_{n}", "energy": e,
              "rotation_deg": [tilt, 0.0, az]}
             for n, e, tilt, az in (("key", 3.8, 50, -35), ("fill", 1.0, 70, 80), ("rim", 2.6, 60, 200))]
    _ok(engine.scene_edit(look))
    _ok(engine.run_python(WORLD))
    return look


def _turntable(engine, out, frames):
    env = _ok(engine.render_views(kind="turntable", size=SIZE, samples=SAMPLES, frames=frames, elevation_deg=ELEV,
                                  out_dir=str(out)))
    return env["result"], env["warnings"]


def render(results, engine):
    results = Path(results).resolve()
    res = verify_run(results)
    hashes = {a["path"]: a["blake2b"] for a in res["artifacts"]["meshes"]}
    out = results / "turntables"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    meta = {"run_id": res["run_id"], "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "engine": "Cycles",
            "denoiser": "OpenImageDenoise", "samples": SAMPLES, "size": [SIZE, SIZE], "frames": FRAMES,
            "elevation_deg": ELEV, "turntables": {}}

    for sysn, rel in MESHES.items():
        look = _open(engine, results / rel)
        if "warmup" not in meta:  # the first frame loads the OptiX kernels (SP5); it is thrown away
            tmp = out / "_warmup"
            r, _ = _turntable(engine, tmp, 1)
            meta["warmup"] = {"device": r["device"], "ms": r["ms"]}
            meta["scene_edit_ops_after_import"] = [{k: v for k, v in op.items() if k != "names"} for op in look]
            meta["world_code"] = WORLD
            shutil.rmtree(tmp)
        r, warnings = _turntable(engine, out, FRAMES)
        final = out / sysn
        Path(r["dir"]).rename(final)
        meta["turntables"][sysn] = {
            "mesh": {"path": rel, "blake2b": hashes[rel]}, "device": r["device"], "ms": r["ms"],
            "frame_ms_mean": r["frame_ms_mean"], "size": r["size"], "free_vram_mb": r["free_vram_mb"],
            "warnings": warnings,
            "frames": [{"path": f"turntables/{sysn}/{p.name}", "blake2b": blake2b(p)}
                       for p in sorted(final.glob("frame_*.png"))]}
        print(f"{sysn}: {FRAMES} frames on {r['device']}, {r['ms'] / 1000:.1f} s, "
              f"{r['frame_ms_mean']:.0f} ms/frame {warnings or ''}", flush=True)

    # The damaged input: diagnostic passes on the CPU. No findings overlay, that would run verify on 406k tris.
    _ok(engine.scene_open(**{"import": str(results / MESSY)}))
    meta["messy_preview"] = {
        "mesh": {"path": MESSY, "blake2b": blake2b(results / MESSY),
                 "note": "benchmark_results.json lists no hash for fixtures; this one was computed at render time"},
        "images": {}}
    for name, view in MESSY_VIEWS.items():
        r = _ok(engine.render_views(kind="contact_sheet", views=[view], passes=["clay", "wire", "normal"], size=SIZE,
                                    overlay_findings=False))["result"]
        dst = out / f"messy_{name}.png"
        shutil.copyfile(r["path"], dst)
        meta["messy_preview"]["images"][name] = {"path": f"turntables/{dst.name}", "blake2b": blake2b(dst),
                                                 "passes": r["passes"], "device": r["device"], "tris": r["tris"],
                                                 "ms": r["ms"], "view": view}
        print(f"messy {name}: {r['tris']} tris on {r['device']}, {r['ms']:.0f} ms", flush=True)

    (out / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--results", required=True)
    args = ap.parse_args()
    try:
        verify_run(args.results)
    except GateError as e:
        sys.exit(f"refusing to render: {e}")
    from plumb_mcp.engine import Engine
    with tempfile.TemporaryDirectory(prefix="plumb_turntable_", ignore_cleanup_errors=True) as scratch, \
            Engine(scratch_dir=scratch) as engine:
        render(args.results, engine)


if __name__ == "__main__":
    main()
