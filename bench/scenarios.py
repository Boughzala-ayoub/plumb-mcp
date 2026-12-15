"""The scripted traces of PLAN 4.4, one function per scenario. run.py decides which (scenario, case, system, rep)
to run and in what order; each function fills one record:

  {scenario, case, system, rep, wall_s, calls[], mem[], peak{}, job{}, cpu_seconds, peak_job_commit_mb,
   io_write_bytes, disk_bytes_written, orphans[], correctness{}, extra{}, artifacts[], error}

Timing rules (PLAN 4.5):
- Setup is untimed: launching the system and opening the start scene. Its calls are tagged "setup". Calls tagged
  "untimed" or "artifact" (contact sheets for the report, reference passes) are logged but sit outside the wall
  time and every per-call statistic.
- Wall time runs from the first trace call to the call that leaves a checker-ready file: Plumb's commit snapshot
  (rNNNN.blend, written inside each scene_edit) or an explicit scene_save, official_warm's save folded into its
  last call, official_cli's per-call save.
- Checkers run after teardown, so at most one Blender runs at a time (PLAN 4.2 rule 8).
"""
import contextlib
import hashlib
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

BENCH = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH / "official_bpy"))

import checker  # noqa: E402
import probes  # noqa: E402
import s1_room  # noqa: E402
import s2_checks  # noqa: E402
import s3_steps  # noqa: E402
import s4_cleanup  # noqa: E402
import systems  # noqa: E402
from sampler import DiskWatch, Sampler, footprint, tree  # noqa: E402

UNTIMED = ("setup", "untimed", "artifact")
S4_MESHES = ("statue", "torus_knot", "hard_surface")
STALE = ("removed_attr", "renamed_op", "renamed_socket")


class ScenarioError(RuntimeError):
    pass


def blake2b(path):
    h = hashlib.blake2b()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def need(c, what):
    if not c.ok:
        raise ScenarioError(f"{what}: {str(c['error'])[:600]}")
    return c


def find(obj, key):
    """First value of `key` anywhere in a nested payload."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            r = find(v, key)
            if r is not None:
                return r
    return None


def slim(c):
    return {"tool": c["tool"], "tag": c["tag"], "t_start": c["t_start"], "ms": c["ms"], "ok": c["ok"],
            "bytes": c["bytes"], "pixels": c["pixels"], "error": str(c["error"])[:400] if c["error"] else None}


class Ctx:
    """Run-wide paths and settings, shared by every scenario."""

    def __init__(self, out, fx, empty, n, n_cold, quick, keep_work=False):
        self.out, self.fx, self.empty = Path(out), Path(fx), Path(empty)
        self.n, self.n_cold, self.quick, self.keep_work = n, n_cold, quick, keep_work
        self.spec_path = self.fx / "s1_spec.json"
        self.spec = json.loads(self.spec_path.read_text(encoding="utf-8"))
        self.state = {}  # e.g. ("s4_cli_timeout", "statue.glb") -> True; run.py seeds it on --resume


def copy_in(s, src, dst):
    """The driver's own copy into a run's watched work dir; DiskWatch doesn't count it as a write by the system."""
    with s.disk.untracked(dst):
        shutil.copy(src, dst)


def keep(ctx, rec, src, kind, name):
    """Copy an output into artifacts/<kind>/ and record its BLAKE2b."""
    dst = ctx.out / "artifacts" / kind / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dst)
    rec["artifacts"].append({"kind": kind, "path": dst.relative_to(ctx.out).as_posix(), "blake2b": blake2b(dst),
                             "bytes": dst.stat().st_size})
    return dst


def grade(rec, fn, *args):
    """Run an independent checker; a checker exception is recorded, never swallowed into a pass."""
    try:
        r = fn(*args)
    except Exception as e:  # noqa: BLE001 - recorded in the result and in provenance.checker_passed
        r = {"passed": False, "score": 0.0, "checker_error": f"{type(e).__name__}: {e}"}
    rec.setdefault("checks", []).append({"fn": fn.__name__, "args": [str(a) for a in args], **r})
    return r


def new_rec(scenario, case, system, rep):
    return {"scenario": scenario, "case": case, "system": system, "rep": rep, "wall_s": None, "calls": [],
            "extra": {}, "artifacts": [], "error": None}


@contextlib.contextmanager
def launched(ctx, rec, start=None, env_extra=None, open_scene=True):
    """Launch one system in its own accounting Job with the sampler running; tear down and account on exit."""
    work = ctx.out / "work" / f"{rec['scenario']}_{rec['case']}_{rec['system']}_r{rec['rep']}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    scene = None
    if start is not None:
        scene = work / "scene.blend"
        shutil.copy(start, scene)
    disk = DiskWatch([work])
    s = systems.make(rec["system"], work, scene, env_extra)
    s.disk = disk
    smp, sampling = Sampler(s.roots), False
    rec["t_spawn"] = time.perf_counter()
    try:
        s.launch()
        rec["launch_ms"] = s.launch_ms
        smp.__enter__()
        sampling = True
        if rec["system"] == "plumb" and scene is not None and open_scene:
            c = need(s.call("scene_open", tag="setup", path=str(scene)), "scene_open")
            s.repo, s.head = Path(c["payload"]["result"]["repo_path"]), c["payload"]["rev"]
        rec["setup_ms"] = round((time.perf_counter() - rec["t_spawn"]) * 1000, 1)
        s.t0 = time.perf_counter()
        yield s, work
    finally:
        if sampling:
            smp.__exit__(None, None, None)
        td = s.teardown() if s.job is not None else {"orphans_at_teardown": [], "job": {}}
        job = td["job"] or {}
        rec.update(calls=[slim(c) for c in s.calls], mem=smp.rows, peak=smp.peak,
                   blender_pids_seen=len(smp.blender_pids), job=job, orphans=td["orphans_at_teardown"],
                   cpu_seconds=round(job.get("cpu_user_s", 0) + job.get("cpu_kernel_s", 0), 3) if job else None,
                   peak_job_commit_mb=job.get("peak_job_commit_mb"), io_write_bytes=job.get("io_write_bytes"),
                   disk_bytes_written=disk.delta())
        rec.pop("t_spawn", None)
        if not ctx.keep_work:
            shutil.rmtree(work, ignore_errors=True)


def plumb_step_ops(st):
    """One S1 step as one scene_edit batch: the same parts, the same names (tests/blender/test_phase1_room.py)."""
    ops = [{"op": "material", "material": m} for m in st["materials"]]
    for p in st["parts"]:
        if p["kind"] == "box":
            ops.append({"op": "add", "kind": "cube", "name": p["name"], "dims": p["dims"], "location": p["location"]})
        else:
            ops.append({"op": "add", "kind": "cylinder", "name": p["name"], "radius": p["dims"][0],
                        "depth": p["dims"][1], "segments": 24, "location": p["location"]})
        ops.append({"op": "material", "names": [p["name"]], "material": p["material"]})
    for n in st["non_mesh"]:
        op = {"op": "add", "kind": n["type"].lower(), "name": n["name"], "location": n["location"]}
        op.update({k: n[k] for k in ("rotation_deg", "light_type", "energy") if k in n})
        ops.append(op)
    return ops


def run_step(s, st, save=None):
    """One S1 step on any system. Returns Plumb's new revision (None for the official systems)."""
    if s.name == "plumb":
        return need(s.call("scene_edit", tag=f"step{st['k']}", ops=plumb_step_ops(st)), f"step {st['k']}")["payload"]["rev"]
    need(s.exec(s1_room.step_code(st, save=save), tag=f"step{st['k']}")[0], f"step {st['k']}")
    return None


# --------------------------------------------------------------------------- S1

def s1(ctx, rec, equal):
    """S1a (equal): 12 mutations + 12 state queries. S1b: the 12 mutations only, state read from each reply."""
    name, rev = rec["system"], None
    with launched(ctx, rec, ctx.empty) as (s, work):
        t = time.perf_counter()
        for st in s1_room.steps(ctx.spec):
            k = st["k"]
            rev = run_step(s, st, save="main" if name == "official_cli" or k == 12 else None)
            if not equal:
                continue
            if name == "plumb":
                need(s.call("scene_query", tag=f"query{k}", section="objects"), "query")
            elif name == "official_warm":
                need(s.call("get_objects_summary", tag=f"query{k}"), "query")
            else:  # no get_objects_summary_for_cli: the same fields through the CLI exec tool
                need(s.exec(s1_room.QUERY_CODE, tag=f"query{k}")[0], "query")
        rec["wall_s"] = time.perf_counter() - t
        final = {"plumb": lambda: s.repo / "revs" / f"{rev}.blend", "official_warm": lambda: work / "scene.blend",
                 "official_cli": lambda: s.blend}[name]()
        kept = keep(ctx, rec, final, "blends", f"{rec['scenario']}_{name}_r{rec['rep']}.blend")
    rec["correctness"] = grade(rec, checker.check_s1, kept, ctx.spec_path)


# --------------------------------------------------------------------------- S2

def matches(f, d):
    return f["check"] == d["check"] and set(d["objects"]) <= set(f["objects"])


def s2_scenes(ctx):
    idx = json.loads((ctx.fx / "s2" / "s2_index.json").read_text(encoding="utf-8"))
    return sorted(idx["scenes"])


def s2_detect(ctx, rec):
    """Precision/recall on every S2 fixture (11 defect scenes + 5 clean controls), N = 1."""
    name, out = rec["system"], {}
    with launched(ctx, rec, ctx.empty, open_scene=False) as (s, work):
        for key in s2_scenes(ctx):
            gt = json.loads((ctx.fx / "s2" / f"{key}.json").read_text(encoding="utf-8"))
            src = work / f"{key}.blend"
            copy_in(s, ctx.fx / "s2" / f"{key}.blend", src)
            if name == "plumb":
                need(s.call("scene_open", tag="setup", path=str(src)), "scene_open")
                c = need(s.call("verify", tag=f"detect:{key}", tier=1, budgets=gt["budgets"],
                                symmetry=gt["symmetry"], ground_z=gt["ground_z"]), "verify")
                found = c["payload"]["findings"]
            else:
                code = s2_checks.code(ground_z=gt["ground_z"], fix=False)
                if name == "official_warm":
                    need(s.exec(s3_steps.open_code(src), tag="setup")[0], "open")
                    c, res, _ = s.exec(code, tag=f"detect:{key}")
                else:
                    c, res, _ = s.exec(code, tag=f"detect:{key}", blend=src)
                found = need(c, f"detect {key}") and res["before"]
            out[key] = {"found": [{"check": f["check"], "objects": f["objects"]} for f in found], "ms": c["ms"]}
    rec["extra"]["scenes"] = out


def s2_score(ctx, scenes, covered=None):
    """Per-class and overall precision/recall against the ground truth (matches(): same check, GT objects named)."""
    classes, clean_fp, total_f, matched_f = {}, 0, 0, 0
    for key, r in scenes.items():
        gt = json.loads((ctx.fx / "s2" / f"{key}.json").read_text(encoding="utf-8"))
        for d in gt["expected_defects"]:
            c = classes.setdefault(d["check"], {"tp": 0, "fn": 0, "fp": 0})
            c["tp" if any(matches(f, d) for f in r["found"]) else "fn"] += 1
        for f in r["found"]:
            total_f += 1
            if any(matches(f, d) for d in gt["expected_defects"]):
                matched_f += 1
            else:
                classes.setdefault(f["check"], {"tp": 0, "fn": 0, "fp": 0})["fp"] += 1
                clean_fp += bool(gt["is_clean_control"])
    tp, fn = sum(c["tp"] for c in classes.values()), sum(c["fn"] for c in classes.values())
    for c in classes.values():
        c["recall"] = round(c["tp"] / (c["tp"] + c["fn"]), 4) if c["tp"] + c["fn"] else None
        c["precision"] = round(c["tp"] / (c["tp"] + c["fp"]), 4) if c["tp"] + c["fp"] else None
    out = {"recall": round(tp / (tp + fn), 4) if tp + fn else None,
           "precision": round(matched_f / total_f, 4) if total_f else None,
           "clean_control_false_positives": clean_fp, "per_class": classes, "findings": total_f}
    if covered:
        ctp = sum(classes[k]["tp"] for k in covered if k in classes)
        cfn = sum(classes[k]["fn"] for k in covered if k in classes)
        out.update(covered_classes=list(covered), recall_covered=round(ctp / (ctp + cfn), 4) if ctp + cfn else None)
    return out


def s2_autofix(ctx, rec):
    """Timed detect + fix + save on defect_combined, then checker.check_s2. Rep 0 also makes Plumb's pre- and
    post-fix contact sheets (untimed, tagged artifact)."""
    name, key = rec["system"], "defect_combined"
    gt_path = ctx.fx / "s2" / f"{key}.json"
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    with launched(ctx, rec, ctx.fx / "s2" / f"{key}.blend") as (s, work):
        fixed = work / "fixed.blend"
        t = time.perf_counter()
        if name == "plumb":
            kw = dict(tier=1, budgets=gt["budgets"], symmetry=gt["symmetry"], ground_z=gt["ground_z"])
            v = need(s.call("verify", tag="verify", **kw), "verify")["payload"]
            review = [f["id"] for f in v["findings"] if f.get("fix_safety") == "review"]
            r = need(s.call("verify", tag="autofix", autofix=True, autofix_ids=review, **kw), "autofix")["payload"]
            need(s.call("scene_save", tag="save", path=str(fixed)), "save")
            rec["extra"].update(found=len(v["findings"]), applied=len(r["result"].get("applied", [])),
                                left=[f["check"] for f in r["result"].get("after", [])])
        else:
            save = "main" if name == "official_cli" else fixed
            c, res, _ = s.exec(s2_checks.code(ground_z=gt["ground_z"], fix=True, save=save), tag="detect_fix")
            need(c, "detect_fix")
            rec["extra"].update(found=len(res["before"]), applied=len(res["fixed"]),
                                left=[f["check"] for f in res["after"]], label="custom bpy (bench/official_bpy/s2_checks.py)")
            if name == "official_cli":
                fixed = s.blend
        rec["wall_s"] = time.perf_counter() - t
        if name == "plumb" and rec["rep"] == 0:
            pre = s.head
            for when, target in (("pre", pre), ("post", "main")):
                need(s.call("rev_checkout", tag="artifact", target=target, mode="switch"), "checkout")
                c = need(s.call("render_views", tag="artifact", kind="contact_sheet", size=512), "contact sheet")
                keep(ctx, rec, c["payload"]["result"]["path"], "contact_sheets", f"S2_{when}fix_plumb.png")
        kept = keep(ctx, rec, fixed, "blends", f"S2_{name}_r{rec['rep']}.blend")
    rec["correctness"] = grade(rec, checker.check_s2, kept, gt_path)


# --------------------------------------------------------------------------- S3

def s3(ctx, rec):
    """Steps 1-10, a destructive step 11, recover step 8, branch `dark` with darker materials, diff, back to main."""
    name, ex = rec["system"], rec["extra"]
    steps = s1_room.steps(ctx.spec)[:10]
    mats = sorted({m for st in steps[:8] for m in st["materials"]})  # the materials that exist at step 8
    chairs = [p["name"] for p in ctx.spec["parts"] if p["group"].startswith("chair_")]
    with launched(ctx, rec, ctx.empty) as (s, work):
        def ck(k):
            return work / f"ckpt_{k:02d}.blend"
        restored = work / "restored.blend"
        t = time.perf_counter()
        if name == "plumb":
            revs = [run_step(s, st) for st in steps]
            need(s.call("scene_edit", tag="destroy", ops=[
                {"op": "add", "kind": "cube", "name": "Cutter", "dims": [0.9, 0.5, 0.4], "location": [0.2, 0.1, 0.76]},
                {"op": "modifier", "names": ["Table_Top"], "action": "add", "type": "BOOLEAN", "name": "Wreck",
                 "props": {"operation": "DIFFERENCE", "solver": "EXACT", "object": "Cutter"}},
                {"op": "modifier", "names": ["Table_Top"], "action": "apply", "name": "Wreck"},
                {"op": "delete", "names": ["Cutter"] + chairs}]), "destroy")
            ex["recovery_ms"] = need(s.call("rev_checkout", tag="recover", target=revs[7], mode="rollback"),
                                     "recover")["ms"]
            need(s.call("rev_checkout", tag="branch", target=revs[7], mode="switch", new_branch="dark"), "branch")
            need(s.call("scene_edit", tag="dark", ops=[{"op": "material", "material": m, "base_color": [0.05, 0.05, 0.06],
                                                        "roughness": 0.3} for m in mats]), "dark")
            d = need(s.call("rev_diff", tag="diff", a="main", b="dark"), "diff")["payload"]
            ex["diff_bytes"] = len(json.dumps(d))
            need(s.call("rev_checkout", tag="main", target="main", mode="switch"), "main")
            need(s.call("scene_save", tag="save", path=str(restored)), "save")
            rec["wall_s"] = time.perf_counter() - t
            ref8 = s.repo / "revs" / f"{revs[7]}.blend"
            ex["checkpoint_bytes"] = sum(p.stat().st_size for p in (s.repo / "revs").glob("*.blend"))
        else:
            cli = name == "official_cli"
            for st in steps:
                need(s.exec(s1_room.step_code(st, save=[{"copy": ck(st["k"])}] + (["main"] if cli else [])),
                            tag=f"step{st['k']}")[0], f"step {st['k']}")
            need(s.exec(s3_steps.destructive_code(save="main" if cli else None), tag="destroy")[0], "destroy")
            if cli:  # recovery = pick the step-8 file: open it, save it as the working file (one call)
                c, main_sum, _ = s.exec("import bpy\n" + s1_room.save_lines({"as": s.blend}) + s3_steps.SUMMARY,
                                        tag="recover", blend=ck(8))
                ex["recovery_ms"] = need(c, "recover")["ms"]
                c, dark_sum, _ = s.exec(s3_steps.dark_code(save={"copy": work / "dark.blend"}), tag="dark")
                need(c, "dark")  # main stays the working file: switching back costs no call
                restored = s.blend
            else:
                c, main_sum, _ = s.exec(s3_steps.open_code(ck(8)), tag="recover")
                ex["recovery_ms"] = need(c, "recover")["ms"]
                c, dark_sum, _ = s.exec(s3_steps.dark_code(save={"copy": work / "dark.blend"}), tag="dark")
                need(c, "dark")
                need(s.exec(s3_steps.open_code(ck(8), save={"copy": restored}), tag="main")[0], "main")
            rec["wall_s"] = time.perf_counter() - t
            ex["diff"] = {"materials_changed": sorted(m for m in main_sum["materials"]
                                                      if main_sum["materials"][m] != dark_sum["materials"].get(m))}
            ex["diff_calls"] = 0  # client-side, from summaries the calls already returned
            ref8 = ck(8)
            ex["checkpoint_bytes"] = sum(p.stat().st_size for p in work.glob("ckpt_*.blend")) + (
                work / "dark.blend").stat().st_size
        kept = keep(ctx, rec, restored, "blends", f"S3_restored_{name}_r{rec['rep']}.blend")
        ref = keep(ctx, rec, ref8, "blends", f"S3_ref8_{name}_r{rec['rep']}.blend")
    rec["correctness"] = grade(rec, checker.check_s3, kept, ref)


# --------------------------------------------------------------------------- S4

def s4(ctx, rec):
    """One messy mesh (case "<mesh>.<fmt>") cleaned to the target spec, then checker.check_s4."""
    name, ex = rec["system"], rec["extra"]
    mesh, fmt = rec["case"].split(".")
    gt = ctx.fx / "s4" / f"{mesh}.json"
    src = ctx.fx / "s4" / f"{mesh}_messy.{fmt}"
    target = json.loads(gt.read_text(encoding="utf-8"))["target_spec"]["max_tris"]
    if name == "official_cli" and ctx.state.get(("s4_cli_timeout", rec["case"])):
        rec.update(error="not rerun: rep 0 timed out at 120 s (upstream limit)", timed_out=True)
        return
    with launched(ctx, rec, ctx.empty, open_scene=False) as (s, work):
        out = work / f"{mesh}_{fmt}_clean.glb"
        t = time.perf_counter()
        if name == "plumb":
            c = need(s.call("mesh_process", tag="mesh_process", source=str(src), target_tris=target,
                            export={"path": str(out)}), "mesh_process")
            r = c["payload"]["result"]
            ex.update(steps=[[x.get("step"), x.get("ms")] for x in r["steps"]], fallbacks=r["fallbacks"],
                      worker_calls=r["worker_calls"], tris=r["stats"].get("tris"))
        else:
            c, res, err = s.exec(s4_cleanup.code(src, out, target), tag="cleanup")
            if not c.ok and name == "official_cli" and "timed out" in str(err):
                ctx.state[("s4_cli_timeout", rec["case"])] = True
                rec["timed_out"] = True
            need(c, "cleanup")
            ex.update(steps=list(res["steps_ms"].items()), tris=res["tris"], in_blender_total_ms=res["total_ms"])
        rec["wall_s"] = time.perf_counter() - t
        kept = keep(ctx, rec, out, "meshes", f"S4_{mesh}_{fmt}_{name}_r{rec['rep']}.glb")
    ex["blender_spawned"] = rec["blender_pids_seen"] > 0
    rec["correctness"] = grade(rec, checker.check_s4, kept, gt)


# --------------------------------------------------------------------------- S5

def s5(ctx, rec):
    """Diagnostic images of the combined defect scene. Different outputs: no speed ratio is ever formed."""
    name, ex = rec["system"], rec["extra"]
    images = []
    with launched(ctx, rec, ctx.fx / "s2" / "defect_combined.blend") as (s, work):
        t = time.perf_counter()
        if name == "plumb":
            cs = need(s.call("render_views", tag="contact_sheet", kind="contact_sheet", size=512), "contact sheet")
            fin = need(s.call("render_views", tag="final", kind="final", size=320), "final")
            rec["wall_s"] = time.perf_counter() - t
            images.append(("contact_sheets", Path(cs["payload"]["result"]["path"]), 512))
            images += [("renders", Path(p), 128) for p in fin["payload"]["result"]["view_paths"]]
            ex["final_device"] = find(fin["payload"], "device")
        else:
            need(s.exec(probes.S5_SETUP, tag="render_setup")[0], "setup")
            for v in probes.VIEWS:
                need(s.exec(probes.s5_camera_code(v), tag=f"camera:{v}")[0], "camera")
                c = need(s.call("render_thumbnail_to_path", tag=f"thumb:{v}", output_path=f"s5_{v}.png"), "thumb")
                fp = Path(find(c["payload"], "filepath"))
                dst = work / f"thumb_{v}.png"
                copy_in(s, fp, dst)  # the tool writes into bpy.app.tempdir, which dies with Blender
                images.append(("renders", dst, 128))
            rec["wall_s"] = time.perf_counter() - t
        kept = []
        for i, (kind, p, min_side) in enumerate(images):
            k = keep(ctx, rec, p, kind, f"S5_{name}_r{rec['rep']}_{i}_{p.name}")
            kept.append((k, min_side))
    scores = [grade(rec, checker.check_s5_image, k, m) for k, m in kept]
    rec["correctness"] = {"passed": bool(scores) and all(r["passed"] for r in scores),
                          "score": round(sum(r["score"] for r in scores) / len(scores), 4) if scores else 0.0,
                          "assertions": {f"image_{i}": r["passed"] for i, r in enumerate(scores)},
                          "images": len(scores)}


# --------------------------------------------------------------------------- S6

def corpora():
    out = {}
    for half, path in (("A", BENCH / "stale_corpus_a.json"), ("B", BENCH / "stale_corpus_b.json")):
        if path.exists():
            out[half] = json.loads(path.read_text(encoding="utf-8"))["snippets"]
    return out


RAW_MUTATION = '''import bpy, json, sys, traceback
BASE, SNIPPETS, OUT = {base!r}, {snippets!r}, {out!r}
res = {{}}
for sid, code in SNIPPETS:
    bpy.ops.wm.open_mainfile(filepath=BASE)
    try:
        exec(compile(code, sid, "exec"), {{"__name__": "__s6__"}})
        failed = None
    except BaseException as e:  # SystemExit included: the state right at the failure is what we save
        failed = type(e).__name__
    path = OUT + "/" + sid + ".blend"
    bpy.ops.wm.save_as_mainfile(filepath=path, copy=True)
    res[sid] = {{"failed": failed, "path": path}}
print("S6RAW=" + json.dumps(res))
'''


def s6_raw_mutation(ctx):
    """Measured mutation-before-failure (B7): every snippet on raw 5.2.5 against the reference scene, the state
    saved right where it failed, compared with checker.independent_manifest. One Blender process, cached per run."""
    cache = ctx.out / "raw" / "s6_raw_mutation.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    d = ctx.out / "work" / "s6_raw"
    d.mkdir(parents=True, exist_ok=True)
    snips = [(sn["id"], sn["code"]) for half in corpora().values() for sn in half if sn["category"] != "control"]
    code = RAW_MUTATION.format(base=str(ctx.fx / "s6_base.blend"), snippets=snips, out=str(d))
    import subprocess
    p = subprocess.run([str(systems.BLENDER), "--background", "--factory-startup", "--python-expr", code],
                       capture_output=True, text=True, timeout=600)
    line = next((x for x in p.stdout.splitlines() if x.startswith("S6RAW=")), None)
    if line is None:
        raise ScenarioError("raw mutation pass failed:\n" + p.stdout[-2000:] + p.stderr[-2000:])
    res = json.loads(line[6:])
    before = checker.independent_manifest(ctx.fx / "s6_base.blend")
    for sid, r in res.items():
        r["mutated"] = not checker.manifests_equal(before, checker.independent_manifest(r["path"]))[0]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(res, indent=1), encoding="utf-8")
    return res


def s6(ctx, rec):
    """Every corpus snippet against a fresh copy of the reference scene, N = 1 (deterministic). The scene files
    before and after each failure are kept and graded after teardown (one Blender at a time)."""
    name, rows, ex = rec["system"], [], rec["extra"]
    base = ctx.fx / "s6_base.blend"
    raw = s6_raw_mutation(ctx) if name != "official_warm" else {}
    files = ctx.out / "work" / f"S6_files_{name}"
    shutil.rmtree(files, ignore_errors=True)
    files.mkdir(parents=True)
    before = files / "before.blend"
    with launched(ctx, rec, base) as (s, work):
        if name == "plumb":
            need(s.call("scene_save", tag="setup", path=str(before)), "save")
            base_rev = s.head
            # positive control for the sentinel: on a valid snippet the marker statement must run
            ctrl = next(sn for half in corpora().values() for sn in half if sn["category"] == "control")
            marker = Path(tempfile.gettempdir()) / "plumb_s6_sentinel_control.txt"
            marker.unlink(missing_ok=True)
            dirty = s.call("run_python", tag="untimed", code=f"open({str(marker)!r}, 'w').close()\n" + ctrl["code"]).ok
            ex["sentinel_positive_control"] = {"snippet": ctrl["id"], "marker_written": marker.exists()}
            marker.unlink(missing_ok=True)
        elif name == "official_warm":
            need(s.exec(s3_steps.save_code({"copy": before}), tag="setup")[0], "save")
        else:
            copy_in(s, s.blend, before)
        for half, snippets in corpora().items():
            for sn in snippets:
                sid, control = sn["id"], sn["category"] == "control"
                pristine = work / f"pristine_{sid}.blend"
                copy_in(s, base, pristine)
                row = {"id": sid, "half": half, "category": sn["category"]}
                if name == "plumb":
                    if dirty:  # a snippet that succeeded committed a revision: back to the reference scene
                        need(s.call("rev_checkout", tag="setup", target=base_rev, mode="rollback"), "reset")
                    c = s.call("run_python", tag=f"snippet:{sid}", code=sn["code"])
                    dirty = c.ok
                elif name == "official_warm":
                    if s.blender.poll() is not None:
                        s.relaunch_blender(pristine)
                        row["relaunched_before"] = True
                    else:
                        need(s.exec(f"import bpy\nbpy.ops.wm.open_mainfile(filepath={str(pristine)!r})\n",
                                    tag="setup")[0], "reset")
                    c = s.call("execute_blender_code", tag=f"snippet:{sid}", code=sn["code"])
                else:  # rule 3: each call opens the file, runs, saves; a failing snippet never reaches the save
                    copy_in(s, pristine, s.blend)
                    c = s.call("execute_blender_code_for_cli", tag=f"snippet:{sid}", blend_file=str(s.blend),
                               code=sn["code"] + "\nimport bpy\nbpy.ops.wm.save_mainfile()\n")
                err = str(c["error"] or "")
                env_err = c["payload"].get("error") if isinstance(c["payload"], dict) else None
                row.update(failed=not c.ok, ms=c["ms"], error=err[:1500])
                row["envelope_pre_exec"] = bool(isinstance(env_err, dict) and env_err.get("caught_pre_exec"))
                row["hint_correct"] = (not c.ok) and any(tok in err for tok in sn["fix_tokens"])
                if control:
                    row["false_positive"] = not c.ok
                    rows.append(row)
                    continue
                if name == "plumb" and row["envelope_pre_exec"]:  # corroborate: a first statement must not run
                    marker = Path(tempfile.gettempdir()) / f"plumb_s6_sentinel_{sid}.txt"
                    marker.unlink(missing_ok=True)
                    dirty |= s.call("run_python", tag="untimed",
                                    code=f"open({str(marker)!r}, 'w').close()\n" + sn["code"]).ok
                    row["sentinel_ran"] = marker.exists()
                    marker.unlink(missing_ok=True)
                row["caught_pre_exec"] = row["envelope_pre_exec"] and not row.get("sentinel_ran", False)
                row["hinted_after_failure"] = row["failed"] and not row["caught_pre_exec"] and row["hint_correct"]
                after = files / f"after_{sid}.blend"
                if name == "plumb":
                    need(s.call("scene_save", tag="untimed", path=str(after)), "save")
                elif name == "official_warm":
                    if not (s.blender.poll() is None and s.exec(s3_steps.save_code({"copy": after}), tag="untimed")[0].ok):
                        row["blender_died"] = True
                else:
                    copy_in(s, s.blend, after)
                row["after"] = str(after)
                rows.append(row)
        rec["wall_s"] = sum(r["ms"] for r in rows) / 1000
    for p in Path(tempfile.gettempdir()).glob("plumb_corpus_*"):
        p.unlink(missing_ok=True)
    # grading, after teardown: the before manifest once, then one manifest per failure (checker.py's functions)
    checks = rec.setdefault("checks", [])
    try:
        m_before = checker.independent_manifest(before)
    except Exception as e:  # noqa: BLE001 - recorded; feeds provenance.checker_passed
        m_before = None
        checks.append({"fn": "independent_manifest", "args": [str(before)], "passed": False,
                       "checker_error": f"{type(e).__name__}: {e}"})
    for row in rows:
        if "after" not in row:
            continue
        after = Path(row.pop("after"))
        if not after.exists():
            row["scene_intact"] = False  # the live scene went away with the process
        elif m_before is None:
            row["scene_intact"] = None
        else:
            try:
                ok, diffs = checker.manifests_equal(m_before, checker.independent_manifest(after))
                checks.append({"fn": "s6_intact", "args": [str(before), str(after)], "passed": ok,
                               "diffs": diffs[:10]})
                row["scene_intact"] = ok
            except Exception as e:  # noqa: BLE001
                checks.append({"fn": "s6_intact", "args": [str(before), str(after)], "passed": False,
                               "checker_error": f"{type(e).__name__}: {e}"})
                row["scene_intact"] = None  # unknown: excluded from rates, and checker_passed goes false
        if name == "official_warm":
            row["mutation_before_failure"] = None if row["scene_intact"] is None else (
                row["failed"] and not row["scene_intact"])
        elif row["caught_pre_exec"]:
            row["mutation_before_failure"] = False
        else:
            row["mutation_before_failure"] = bool(raw.get(row["id"], {}).get("mutated"))
    if not ctx.keep_work:
        shutil.rmtree(files, ignore_errors=True)
    ex["rows"] = rows
    fails = [r for r in rows if r["category"] != "control" and r["failed"] and r["scene_intact"] is not None]
    rec["correctness"] = {"score": round(sum(r["scene_intact"] for r in fails) / len(fails), 4) if fails else None,
                          "passed": bool(fails) and all(r["scene_intact"] for r in fails),
                          "assertions": {f"intact:{r['id']}": r["scene_intact"] for r in fails}}


def s6_summary(rows):
    def rate(xs, key):  # None (a checker error) is unknown: left out of the denominator
        xs = [x for x in xs if x.get(key) is not None]
        return round(sum(bool(x[key]) for x in xs) / len(xs), 4) if xs else None
    stale = [r for r in rows if r["category"] in STALE]
    failing = [r for r in rows if r["category"] != "control"]
    fails = [r for r in failing if r["failed"]]
    controls = [r for r in rows if r["category"] == "control"]
    return {"snippets": len(rows), "failing_snippets": len(failing), "failed": len(fails),
            "caught_pre_exec_rate": rate(stale, "caught_pre_exec"),
            "caught_pre_exec_rate_all_failing": rate(failing, "caught_pre_exec"),
            "hinted_after_failure_rate": rate(failing, "hinted_after_failure"),
            "hint_correct_rate": rate(failing, "hint_correct"),
            "scene_intact_rate": rate(fails, "scene_intact"),
            "intact_after_every_failing_snippet": rate(failing, "scene_intact"),
            "mutation_before_failure": {r["id"]: r["mutation_before_failure"] for r in failing},
            "control_false_positive_rate": rate(controls, "false_positive"),
            "intact_unknown": sum(r.get("scene_intact", False) is None for r in failing),
            "time_to_error_ms_median": sorted(r["ms"] for r in fails)[len(fails) // 2] if fails else None}


# --------------------------------------------------------------------------- S7

def probe(s, tag):
    """The datablock summary, the like-for-like probe that reaches Blender on every system."""
    if s.name == "plumb":
        return s.call("scene_query", tag=tag, section="datablocks")
    if s.name == "official_warm":
        return s.call("get_blendfile_summary_datablocks", tag=tag)
    return s.call("get_blendfile_summary_datablocks_for_cli", tag=tag, blend_file=str(s.blend))


def exec_probe(s, tag):
    if s.name == "plumb":
        return s.call("run_python", tag=tag, code=probes.N_OBJECTS)
    return s.exec(probes.N_OBJECTS, tag=tag)[0]


def s7_main(ctx, rec):
    """Cold start (every rep); in rep 0 also the warm probes on the 70-object scene."""
    name, ex = rec["system"], rec["extra"]
    cli = name == "official_cli"
    with launched(ctx, rec, ctx.fx / "s1_room_ref.blend") as (s, work):
        need(probe(s, "cold_probe"), "cold probe")
        ex["cold_ms"] = round((time.perf_counter() - rec["t_spawn"]) * 1000, 1)
        if rec["rep"] != 0:
            return
        k = 50 if (ctx.quick or cli) else 200
        ex["counts"] = {"datablocks": k, "exec": k, "cached_objects": k if name == "plumb" else 0,
                        "medium": 20 if cli else 50}
        for _ in range(k):
            need(probe(s, "datablocks"), "datablocks")
        for _ in range(k):
            need(exec_probe(s, "exec"), "exec")
        if name == "plumb":  # a manifest-cache read: its own row, never in a ratio against Blender round trips
            for _ in range(k):
                need(s.call("scene_query", tag="cached_objects", section="objects"), "cached")
        for i in range(ex["counts"]["medium"]):
            if name == "plumb":
                need(s.call("scene_edit", tag="medium", ops=probes.medium_ops(i)), "medium")
            else:
                need(s.exec(probes.medium_code(i, save="main" if cli else None), tag="medium")[0], "medium")


def s7_h13(ctx, rec):
    """H13: one transform on the only object of a 1M-tri scene; Plumb's row broken down into hash/snapshot/manifest."""
    name, ex = rec["system"], rec["extra"]
    with launched(ctx, rec, ctx.fx / "h13_1m_tri.blend") as (s, work):
        ex["breakdown"] = []
        for _ in range(3 if ctx.quick else 5):
            if name == "plumb":
                c = need(s.call("scene_edit", tag="h13", ops=[{"op": "transform", "names": ["Dense_1M"],
                                                                "translate": [0.01, 0.0, 0.0]}]), "h13")
                lat = s.status()["worker"].get("last_latencies_ms") or []
                ex["breakdown"].append({"wall_ms": c["ms"], "timing": find(c["payload"], "timing"),
                                        "worker_last_latencies_ms": lat[-3:]})
            else:
                need(s.exec(probes.H13_CODE, tag="h13")[0], "h13")


def s7_idle(ctx, rec):
    """H9: process-tree footprint warm (+20 s), helper alive, after PLUMB_IDLE_S=30 shutdown; then wake latency."""
    name, ex = rec["system"], rec["extra"]
    env = {"PLUMB_IDLE_S": "30"} if name == "plumb" else None
    with launched(ctx, rec, ctx.fx / "s1_room_ref.blend", env_extra=env) as (s, work):
        need(probe(s, "untimed"), "probe")
        t_last = time.perf_counter()
        time.sleep(20)
        ex["warm"] = {**footprint(s.roots()), "offset_s": round(time.perf_counter() - t_last, 1)}
        if name == "plumb":
            need(s.call("verify", tag="untimed", tier=1), "native call")
        else:
            need(exec_probe(s, "untimed"), "exec")
        ex["helper_alive"] = footprint(s.roots())
        t_last = time.perf_counter()
        if name == "plumb":  # until only the server (launcher + interpreter) is left
            while len(tree(s.roots())) > len(s.server_pids()) and time.perf_counter() - t_last < 120:
                time.sleep(0.5)
        else:
            time.sleep(40)  # same moment: Plumb's 30 s idle timeout plus margin
        ex["after_shutdown"] = {**footprint(s.roots()), "offset_s": round(time.perf_counter() - t_last, 1)}
        if name == "plumb":  # only Plumb has an idle shutdown to complete
            ex["after_shutdown"]["shutdown_complete"] = len(tree(s.roots())) <= len(s.server_pids())
        ex["wake_ms"] = need(probe(s, "wake"), "wake")["ms"]


def s7_native_only(ctx, rec):
    """mesh_process on a file in a fresh Plumb: no blender.exe may ever start."""
    with launched(ctx, rec, None) as (s, work):
        c = need(s.call("mesh_process", tag="native_only", source=str(ctx.fx / "s4" / "statue_messy.glb"),
                        export={"path": str(work / "native_only.glb")}), "mesh_process")
        rec["extra"].update(ms=c["ms"], worker_spawns=s.status()["worker"].get("spawns"))
    rec["extra"]["zero_blender"] = rec["blender_pids_seen"] == 0 and not rec["extra"]["worker_spawns"]


# --------------------------------------------------------------------------- S8

def s8a(ctx, rec):
    """Kill blender.exe (TerminateProcess) after step 6; recover; grade what survived against step 6."""
    name, ex = rec["system"], rec["extra"]
    steps = s1_room.steps(ctx.spec)
    with launched(ctx, rec, ctx.empty) as (s, work):
        recovered, ref6 = work / "recovered.blend", work / "ref6.blend"
        t = time.perf_counter()
        revs = [run_step(s, st, save="main" if name == "official_cli" else None) for st in steps[:6]]
        if name == "plumb":
            copy_in(s, s.repo / "revs" / f"{revs[-1]}.blend", ref6)
            psutil.Process(s.status()["worker"]["pid"]).kill()
            t_kill = time.perf_counter()
            c = s.call("scene_edit", tag="step7", ops=plumb_step_ops(steps[6]))
            if not c.ok:  # one scripted retry if the first call after the kill reports the crash
                ex["first_call_error"] = c["error"]
                c = need(s.call("scene_edit", tag="step7_retry", ops=plumb_step_ops(steps[6])), "step 7")
            ex["recovery_ms"] = round((time.perf_counter() - t_kill) * 1000, 1)
            need(s.call("scene_save", tag="untimed", path=str(recovered)), "save")
            for st in steps[7:]:
                run_step(s, st)
        elif name == "official_warm":
            s.blender.kill()
            t_kill = time.perf_counter()
            c, _, err = s.exec(s1_room.step_code(steps[6]), tag="step7")
            ex["first_call_error"] = err
            ex["relaunch_ms"] = s.relaunch_blender(work / "scene.blend")  # as a user would: the last saved file
            need(s.call("get_objects_summary", tag="after_relaunch"), "summary")
            ex["recovery_ms"] = round((time.perf_counter() - t_kill) * 1000, 1)
            need(s.exec(s3_steps.save_code({"copy": recovered}), tag="untimed")[0], "save")
            c, _, err = s.exec(s1_room.step_code(steps[6]), tag="step7_retry")
            ex["continue_error"] = err  # the trace continues on a scene that lost steps 1-6
        else:
            copy_in(s, s.blend, ref6)
            ex["kill"] = "no Blender runs between official_cli calls; nothing to kill"
            run_step(s, steps[6], save="main")
            copy_in(s, s.blend, recovered)
            for st in steps[7:]:
                run_step(s, st, save="main")
        rec["wall_s"] = time.perf_counter() - t
        if name == "official_warm":  # step-6 reference from this system's own code, after the timed trace
            pristine = work / "pristine.blend"
            copy_in(s, ctx.empty, pristine)
            need(s.exec(f"import bpy\nbpy.ops.wm.open_mainfile(filepath={str(pristine)!r})\n", tag="untimed")[0], "o")
            for st in steps[:6]:
                need(s.exec(s1_room.step_code(st, save={"copy": ref6} if st["k"] == 6 else None),
                            tag="untimed")[0], "ref6")
        kept = keep(ctx, rec, recovered, "blends", f"S8a_recovered_{name}_r{rec['rep']}.blend")
        ref = keep(ctx, rec, ref6, "blends", f"S8a_ref6_{name}_r{rec['rep']}.blend")
    r = grade(rec, checker.check_s8a, kept, ref)
    rec["correctness"] = r
    ex["state_recovered"] = r.get("state_recovered")


def s8b(ctx, rec):
    """Kill the MCP server during a 20 s call; count surviving children after 5 s and 60 s, before the outer Job
    (which would kill them) closes."""
    name, ex, box = rec["system"], rec["extra"], {}
    with launched(ctx, rec, ctx.empty) as (s, work):
        def long_call():
            if name == "plumb":
                box["c"] = s.call("run_python", tag="sleep20", code=probes.SLEEP_20, timeout_s=60, read_timeout_s=120)
            else:
                box["c"] = s.exec(probes.SLEEP_20, tag="sleep20")[0]
        th = threading.Thread(target=long_call, daemon=True)
        th.start()
        time.sleep(5.0 if name == "official_cli" else 2.0)  # official_cli: ~2 s probe, then Blender starts
        server = s.server_pids()
        kids = [p for p in tree(s.roots()) if p.pid not in server]
        ex["children_at_kill"] = [[p.pid, p.name()] for p in kids]
        s.seen_pids |= {p.pid for p in kids} | set(server)  # teardown's own orphan count covers them too
        for pid in server:
            with contextlib.suppress(psutil.Error):
                psutil.Process(pid).kill()
        t_kill = time.perf_counter()
        for at in (5, 60):
            time.sleep(max(0.0, t_kill + at - time.perf_counter()))
            ex[f"orphans_{at}s"] = [[p.pid, p.name()] for p in kids if systems.alive(p.pid)]
        th.join(5)


def s8c(ctx, rec):
    """`while True: pass`; time to error, then whether the scene and the server are still usable."""
    name, ex = rec["system"], rec["extra"]
    with launched(ctx, rec, ctx.empty) as (s, work):
        run_step(s, s1_room.steps(ctx.spec)[0], save="main" if name == "official_cli" else None)
        if name == "plumb":
            c = s.call("run_python", tag="loop", code=probes.LOOP, timeout_s=30, read_timeout_s=120)
            after = s.call("scene_query", tag="after", section="objects")
        elif name == "official_warm":
            c = s.call("execute_blender_code", tag="loop", read_timeout_s=330, code=probes.LOOP)
            after = s.call("get_objects_summary", tag="after", read_timeout_s=15)
        else:
            c, _, _ = s.exec(probes.LOOP, tag="loop", read_timeout_s=330)
            after = s.call("get_blendfile_summary_datablocks_for_cli", tag="after", blend_file=str(s.blend))
        ex.update(time_to_error_ms=c["ms"], error=str(c["error"])[:600], errored=not c.ok,
                  usable_after=after.ok, after_error=str(after["error"])[:300] if after["error"] else None)
        rec["wall_s"] = c["ms"] / 1000


RUNNERS = {
    "S1a": lambda ctx, rec: s1(ctx, rec, equal=True),
    "S1b": lambda ctx, rec: s1(ctx, rec, equal=False),
    "S2": lambda ctx, rec: (s2_detect if rec["case"] == "detect" else s2_autofix)(ctx, rec),
    "S3": s3, "S4": s4, "S5": s5, "S6": s6,
    "S7": lambda ctx, rec: {"main": s7_main, "h13": s7_h13, "idle": s7_idle,
                            "native_only": s7_native_only}[rec["case"]](ctx, rec),
    "S8a": s8a, "S8b": s8b, "S8c": s8c,
}
