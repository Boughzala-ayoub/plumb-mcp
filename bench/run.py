"""Head-to-head benchmark driver (PLAN 4). Writes bench/results/<run_id>/ as laid out in PLAN 4.6.

    .venv\\Scripts\\python bench\\run.py                                  # full run, N = 5
    .venv\\Scripts\\python bench\\run.py --quick                          # N = 3, statue only in S4, no S8c
    .venv\\Scripts\\python bench\\run.py --scenarios S1b,S3 --n 1 --out C:\\tmp\\smoke
    .venv\\Scripts\\python bench\\run.py --resume 2026-12-20T14-03-11Z_ab12cd

Order: scenarios in the order given; per (scenario, case, rep) the systems run in an order shuffled with
`--seed`. Every finished (scenario, case, system, rep) appends one line to raw/runs.jsonl at once, which
`--resume` reads to skip finished work. benchmark_results.json is rebuilt from runs.jsonl at the end.
"""
import argparse
import ast
import csv
import hashlib
import json
import os
import platform
import random
import secrets
import shutil
import socket
import subprocess
import sys
import time
import traceback
import winreg
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

import numpy as np
import psutil

BENCH = Path(__file__).resolve().parent
ROOT = BENCH.parent
sys.path.insert(0, str(BENCH))

import sampler  # noqa: E402
import scenarios as sc  # noqa: E402
import systems  # noqa: E402

ALL = ("S1a", "S1b", "S2", "S3", "S4", "S5", "S6", "S7", "S8a", "S8b", "S8c")
TITLES = {
    "S1a": "Room assembly, equal-call trace (12 mutations + 12 queries)",
    "S1b": "Room assembly, idiomatic trace (12 mutations)",
    "S2": "Defect detection and correction",
    "S3": "Rollback and branch recovery",
    "S4": "Messy mesh cleanup",
    "S5": "Diagnostic multi-view images (different outputs)",
    "S6": "Stale API and context-error corpus",
    "S7": "Cold and warm latency, memory and idle footprint",
    "S8a": "Blender killed mid-session",
    "S8b": "MCP server killed during a call",
    "S8c": "Infinite loop",
}
CALL_FIELDS = ("rep", "case", "tag", "tool", "t_start", "ms", "ok", "bytes", "pixels")
MEM_FIELDS = ("rep", "case", "t_s", "rss_mb", "uss_mb", "commit_mb", "vram_delta_mb", "procs", "blender_procs")


# --------------------------------------------------------------------------- plan

def plan(scen, syss, n, n_cold, quick):
    """[(scenario, case, rep, systems that run this rep)]: N where it measures something, 1 where it can't."""
    out = []
    every = list(syss)

    def add(s, case, reps, who=every):
        for rep in range(reps):
            out.append((s, case, rep, [x for x in syss if x in who]))
    for s in scen:
        if s in ("S1a", "S1b"):
            add(s, "main", n)
        elif s == "S2":
            add(s, "detect", 1)
            add(s, "autofix", n)
        elif s in ("S3", "S8a"):  # official_cli rows are correctness-only there (PLAN 4.5): N = 1
            for rep in range(n):
                out.append((s, "main", rep, [x for x in syss if rep == 0 or x != "official_cli"]))
        elif s == "S4":
            for mesh in (("statue",) if quick else sc.S4_MESHES):
                for fmt in ("glb", "ply"):
                    add(s, f"{mesh}.{fmt}", n)
        elif s == "S5":
            add(s, "main", n, ("plumb", "official_warm"))  # no thumbnail tool on the CLI path
        elif s == "S6":
            add(s, "main", 1)
        elif s == "S7":
            add(s, "main", n_cold)
            add(s, "h13", 1, ("plumb", "official_warm"))
            add(s, "idle", 1)
            add(s, "native_only", 1, ("plumb",))
        elif s == "S8b":
            add(s, "main", 1, ("plumb", "official_cli"))  # official_warm: Blender is user-launched by design
        elif s == "S8c" and not quick:
            add(s, "main", 1)
    return [p for p in out if p[3]]


# --------------------------------------------------------------------------- environment and provenance

def sh(cmd, timeout=120, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return f"unavailable: {e}"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def machine():
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            cpu = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    except OSError:
        cpu = platform.processor()
    gpu = sh(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"]).split(", ")
    return {"cpu": cpu, "cores": psutil.cpu_count(logical=False), "threads": psutil.cpu_count(),
            "ram_gb": round(psutil.virtual_memory().total / 2**30, 1), "gpu": gpu[0] if gpu else None,
            "driver": gpu[1] if len(gpu) > 1 else None, "vram": gpu[2] if len(gpu) > 2 else None,
            "os": f"Windows {11 if int(platform.version().split('.')[-1]) >= 22000 else 10} "
                  f"{platform.win32_edition()} {platform.version()}"}


def probe_delay(k):
    """official_cli's refused-connect probe, re-measured every run (PLAN 4.1): connect to a port nobody holds."""
    samples = []
    for _ in range(k):
        port = systems.free_port()
        t = time.perf_counter()
        try:
            socket.create_connection(("127.0.0.1", port), timeout=10).close()
        except OSError:
            pass
        samples.append(round((time.perf_counter() - t) * 1000, 1))
    return {"median": float(np.median(samples)), "samples": samples}


def checker_is_independent():
    tree = ast.parse((BENCH / "checker.py").read_text(encoding="utf-8"))
    mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    return not any(m.split(".")[0] == "plumb_mcp" for m in mods)


def write_env(out, stage):
    env = out / "env"
    env.mkdir(parents=True, exist_ok=True)
    (env / f"top_processes_{stage}.json").write_text(json.dumps(sampler.top_processes(15), indent=1))
    if stage != "start":
        return
    (env / "pip_freeze_plumb.txt").write_text(sh([sys.executable, "-m", "pip", "freeze"]))
    (env / "pip_freeze_official.txt").write_text(sh([str(systems.OFFICIAL_PY), "-m", "pip", "freeze"]))
    (env / "powercfg.txt").write_text(sampler.power_plan())
    (env / "power_state.json").write_text(json.dumps(sampler.power_status(), indent=1))
    (env / "nvidia-smi.txt").write_text(sh(["nvidia-smi"]))
    spikes = BENCH / "results" / "phase0_spikes.json"
    if spikes.exists():
        shutil.copy(spikes, env / "spikes.json")
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "doctor.py")], capture_output=True, text=True,
                       timeout=600, cwd=ROOT)
    doc = ROOT / ".plumb_phase0" / "doctor.json"
    if doc.exists():
        shutil.copy(doc, env / "doctor.json")
    else:
        (env / "doctor.json").write_text(json.dumps({"error": r.stdout[-2000:] + r.stderr[-2000:]}))


def provenance(args, delay):
    git = lambda *a: sh(["git", "-C", str(ROOT), *a])  # noqa: E731
    sha = git("rev-parse", "HEAD")
    tag = args.traces_tag or sh(["git", "-C", str(ROOT), "describe", "--tags", "--exact-match"]) or ""
    if not tag or tag.startswith("unavailable") or "fatal" in tag:
        tag = f"untagged@{sha[:7]}"
    ver = sh([str(systems.BLENDER), "--factory-startup", "--version"], timeout=60).splitlines()
    return {
        "machine": machine(),
        "blender": {"version": ver[0].replace("Blender ", "") if ver else None, "sha256": sha256(systems.BLENDER),
                    "path": str(systems.BLENDER)},
        "plumb": {"git_sha": sha, "dirty": bool(git("status", "--porcelain"))},  # untracked bench files count
        "official": {"repo": "https://projects.blender.org/lab/blender_mcp",
                     "commit": sh(["git", "-C", str(ROOT / "third_party" / "blender_mcp"), "rev-parse", "--short",
                                   "HEAD"]),
                     "blender_mcp_version": sh([str(systems.OFFICIAL_PY), "-c",
                                                "import importlib.metadata as m; print(m.version('blender-mcp'))"])},
        "mcp_sdk": metadata.version("mcp"),
        "traces_tag": tag,
        "free_ram_mb_at_start": sampler.free_ram_mb(),
        "ac_power": sampler.power_status()["ac_power"],
        "allow_battery": args.allow_battery,
        "allow_low_ram": args.allow_low_ram,
        "power_plan": sampler.power_plan(),
        "official_cli_shim": "bench/official_cli_shim.py (stdin=DEVNULL)",
        "probe_delay_ms": delay,
        "fixture_seed": args.fixture_seed,
        "checker_passed": None,
    }


def prepare(out, fixture_seed):
    """Fixtures for this run (gen_fixtures.py, Antigravity's) and the empty start scene every trace builds on."""
    fx = out / "fixtures"
    if not (fx / "fixtures_manifest.json").exists():
        subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "gen_fixtures.py"), "--seed",
                        str(fixture_seed), "--out", str(fx)], check=True, capture_output=True, timeout=900)
    empty = fx / "empty.blend"
    if not empty.exists():
        subprocess.run([str(systems.BLENDER), "--background", "--factory-startup", "--python-expr",
                        "import bpy\nbpy.ops.wm.read_factory_settings(use_empty=True)\n"
                        f"bpy.ops.wm.save_as_mainfile(filepath={str(empty)!r})\n"],
                       check=True, capture_output=True, timeout=300, stdin=subprocess.DEVNULL)
    return fx, empty


def warm_up():
    """One untimed Blender launch so every system starts with a warm OS file cache (PLAN 4.2 rule 9)."""
    t = time.perf_counter()
    subprocess.run([str(systems.BLENDER), "--background", "--factory-startup", "--python-expr", "import bpy"],
                   capture_output=True, timeout=300, stdin=subprocess.DEVNULL)
    return round((time.perf_counter() - t) * 1000, 1)


# --------------------------------------------------------------------------- statistics

def stats(xs, nd=4):
    xs = [float(x) for x in xs if x is not None]
    if not xs:
        return None
    a = np.array(xs)
    return {"median": round(float(np.median(a)), nd), "p95": round(float(np.percentile(a, 95)), nd),
            "min": round(float(a.min()), nd), "max": round(float(a.max()), nd), "n": len(xs),
            "samples": [round(x, nd) for x in xs]}


def pct(xs):
    xs = [float(x) for x in xs if x is not None]
    if not xs:
        return None
    a = np.array(xs)
    return {"p50": round(float(np.percentile(a, 50)), 3), "p95": round(float(np.percentile(a, 95)), 3),
            "p99": round(float(np.percentile(a, 99)), 3), "mean": round(float(a.mean()), 3), "n": len(xs)}


def ratio(num, den, seed, resamples=10_000):
    """Ratio of medians with a 95% bootstrap CI (PLAN 4.5)."""
    a = np.array([x for x in num if x is not None], float)
    b = np.array([x for x in den if x is not None], float)
    if not len(a) or not len(b) or np.median(b) == 0:
        return None
    rng = np.random.default_rng(seed)
    ra = np.median(a[rng.integers(0, len(a), (resamples, len(a)))], axis=1)
    rb = np.median(b[rng.integers(0, len(b), (resamples, len(b)))], axis=1)
    r = ra / np.where(rb == 0, np.nan, rb)
    lo, hi = np.nanpercentile(r, [2.5, 97.5])
    return {"median_ratio": round(float(np.median(a) / np.median(b)), 4), "ci95": [round(float(lo), 4),
            round(float(hi), 4)], "n": [len(a), len(b)]}


# --------------------------------------------------------------------------- aggregation

def timed(rec):
    return [c for c in rec["calls"] if c["tag"] not in sc.UNTIMED]


def block(recs, system, delay_ms):
    """One system's row for one scenario (or S4 case) from its repetitions."""
    good = [r for r in recs if not r["error"]]
    calls = [c for r in recs for c in timed(r)]
    per_rep = lambda f: stats([f(r) for r in good])  # noqa: E731
    corr = [r.get("correctness") or {} for r in good]
    b = {"runs": len(recs), "failed_runs": [{"rep": r["rep"], "error": r["error"]} for r in recs if r["error"]],
         "wall_s": per_rep(lambda r: r["wall_s"]),
         "call_ms": pct([c["ms"] for c in calls]),
         "peak_rss_mb": per_rep(lambda r: r["peak"].get("rss_mb")),
         "peak_uss_mb": per_rep(lambda r: r["peak"].get("uss_mb")),
         "peak_commit_mb": per_rep(lambda r: r["peak"].get("commit_mb")),
         "vram_delta_mb": per_rep(lambda r: r["peak"].get("vram_delta_mb")),
         "peak_job_commit_mb": per_rep(lambda r: r.get("peak_job_commit_mb")),
         "cpu_seconds": per_rep(lambda r: r.get("cpu_seconds")),
         "disk_bytes_written": per_rep(lambda r: r.get("disk_bytes_written")),
         "io_write_bytes": per_rep(lambda r: r.get("io_write_bytes")),
         "tool_calls": int(np.median([len(timed(r)) for r in good])) if good else None,
         "error_returns": int(np.median([sum(not c["ok"] for c in timed(r)) for r in good])) if good else None,
         "bytes_to_agent": int(np.median([sum(c["bytes"] for c in timed(r)) for r in good])) if good else None,
         "pixels_to_agent": int(np.median([sum(c["pixels"] for c in timed(r)) for r in good])) if good else None,
         "orphans": sum(len(r.get("orphans") or []) for r in recs),
         "job_processes_total": per_rep(lambda r: (r.get("job") or {}).get("processes_total")),
         "correctness": {"score": round(float(np.median([c.get("score") or 0 for c in corr])), 4) if corr else None,
                         "scores": [c.get("score") for c in corr],
                         "passed_all": bool(corr) and all(c.get("passed") for c in corr),
                         "assertions": corr[0].get("assertions", {}) if corr else {}}}
    if system == "official_cli" and delay_ms:
        cli_calls = lambda r: sum(c["tool"].endswith("_for_cli") for c in timed(r))  # noqa: E731
        b["probe_adjusted"] = {
            "probe_delay_ms": delay_ms,
            "wall_s": per_rep(lambda r: r["wall_s"] - cli_calls(r) * delay_ms / 1000 if r["wall_s"] else None),
            "call_ms": pct([c["ms"] - delay_ms if c["tool"].endswith("_for_cli") else c["ms"] for c in calls])}
    return b


def ratios(blocks, seed, key="wall_s"):
    out = {}
    p = (blocks.get("plumb") or {}).get(key)
    for other in ("official_warm", "official_cli"):
        o = (blocks.get(other) or {}).get(key)
        if p and o:
            out[f"{other}/plumb"] = ratio(o["samples"], p["samples"], seed)
        adj = ((blocks.get(other) or {}).get("probe_adjusted") or {}).get(key)
        if p and adj:
            out[f"{other}_probe_adjusted/plumb"] = ratio(adj["samples"], p["samples"], seed)
    return out


def ext_stats(recs, f):
    return stats([f(r) for r in recs if not r["error"]])


def aggregate(recs, seed, ctx, delay_ms):
    by = {}
    for r in recs:
        by.setdefault(r["scenario"], {}).setdefault(r["case"], {}).setdefault(r["system"], []).append(r)
    out = []
    for sid in [s for s in ALL if s in by]:
        cases = by[sid]
        S = {"id": sid, "title": TITLES[sid], "notes": list(NOTES.get(sid, []))}
        if sid in ("S1a", "S1b", "S3", "S5", "S8a"):
            S["systems"] = {k: block(v, k, delay_ms) for k, v in cases["main"].items()}
            if sid != "S5":
                S["ratios"] = ratios(S["systems"], seed)
            if sid == "S3":
                for k, v in cases["main"].items():
                    S["systems"][k].update(recovery_ms=ext_stats(v, lambda r: r["extra"].get("recovery_ms")),
                                           checkpoint_bytes=ext_stats(v, lambda r: r["extra"].get("checkpoint_bytes")))
            if sid == "S5":
                for k, v in cases["main"].items():
                    S["systems"][k]["images"] = [a for r in v for a in r["artifacts"]]
            if sid == "S8a":
                for k, v in cases["main"].items():
                    good = [r for r in v if not r["error"]]
                    S["systems"][k].update(
                        recovery_ms=ext_stats(v, lambda r: r["extra"].get("recovery_ms")),
                        state_recovered=float(np.median([r["extra"].get("state_recovered") or 0 for r in good]))
                        if good else None,
                        first_call_error=next((r["extra"].get("first_call_error") for r in good), None),
                        continue_error=next((r["extra"].get("continue_error") for r in good), None),
                        kill=next((r["extra"].get("kill") for r in good), None))
        elif sid == "S2":
            S["systems"] = {k: block(v, k, delay_ms) for k, v in cases.get("autofix", {}).items()}
            S["ratios"] = {}  # unlike work (8-class verify vs 4-class custom bpy): no speed ratio is formed
            S["official_builtin_detection"] = "N/A: the official server has no built-in spatial verification"
            for k, v in cases.get("detect", {}).items():
                if v[0]["error"]:
                    S["systems"].setdefault(k, {})["detection_error"] = v[0]["error"]
                    continue
                score = sc.s2_score(ctx, v[0]["extra"]["scenes"],
                                    None if k == "plumb" else sc.s2_checks.CHECKS)
                S["systems"].setdefault(k, {}).update(score)
                S["systems"][k]["detection_calls"] = len(timed(v[0]))
                S["systems"][k]["detection_ms"] = pct([c["ms"] for c in timed(v[0])])
            for k in S["systems"]:
                if k != "plumb":
                    S["systems"][k]["label"] = "custom bpy (bench/official_bpy/s2_checks.py), not an upstream feature"
        elif sid == "S4":
            for case, per in cases.items():
                mesh, fmt = case.split(".")
                blk = {k: block(v, k, delay_ms) for k, v in per.items()}
                for k, v in per.items():
                    good = [r for r in v if not r["error"]]
                    steps = {}
                    for r in good:
                        for name, ms in r["extra"].get("steps", []):
                            steps.setdefault(name, []).append(ms)
                    blk[k].update(steps_ms={n: round(float(np.median([x for x in m if x is not None])), 1)
                                            for n, m in steps.items() if any(x is not None for x in m)},
                                  tris=next((r["extra"].get("tris") for r in good), None),
                                  blender_spawned=any(r["extra"].get("blender_spawned") for r in good),
                                  timed_out=any(r.get("timed_out") for r in v),
                                  fallbacks=next((r["extra"].get("fallbacks") for r in good), None))
                S.setdefault(mesh, {})[fmt] = {"systems": blk, "ratios": ratios(blk, seed)}
        elif sid == "S6":
            S["systems"], S["halves"], demo = {}, {}, {}
            for k, v in cases["main"].items():
                if v[0]["error"]:
                    S["systems"][k] = {"error": v[0]["error"]}
                    continue
                rows = v[0]["extra"]["rows"]
                S["systems"][k] = {**sc.s6_summary(rows), **{x: block(v, k, delay_ms)[x] for x in
                                                              ("cpu_seconds", "peak_rss_mb", "orphans")}}
                S["systems"][k]["rows"] = rows
                for half in sorted({r["half"] for r in rows}):
                    S["halves"].setdefault(half, {"systems": {}})["systems"][k] = sc.s6_summary(
                        [r for r in rows if r["half"] == half])
                for r in rows:
                    demo.setdefault(r["id"], {"category": r["category"]})[k] = r["error"]
            for half, h in S["halves"].items():
                p = h["systems"].get("plumb") or {}
                h.update(caught_pre_exec_rate=p.get("caught_pre_exec_rate"),
                         control_false_positive_rate=p.get("control_false_positive_rate"))
            S["corpus_b_present"] = "B" in S["halves"]
            picks = [next((i for i, d in demo.items() if d["category"] == cat), None)
                     for cat in ("renamed_op", "renamed_socket")]
            S["demo_errors"] = [{"id": i, **demo[i]} for i in picks if i]
        elif sid == "S7":
            S["systems"], S["edit_1m_tri"] = {}, {}
            for key in ("idle_warm", "idle_helper_alive", "idle_after_shutdown", "wake_ms"):
                S[key] = {}
            for k, v in cases.get("main", {}).items():
                r0 = next((r for r in v if r["rep"] == 0 and not r["error"]), None)
                tagged = lambda t: pct([c["ms"] for c in r0["calls"] if c["tag"] == t]) if r0 else None  # noqa
                S["systems"][k] = {"cold_start_ms": ext_stats(v, lambda r: r["extra"].get("cold_ms")),
                                   "datablock_probe_ms": tagged("datablocks"), "exec_probe_ms": tagged("exec"),
                                   "medium_call_ms": tagged("medium"), "counts": r0["extra"].get("counts") if r0
                                   else None, "failed_runs": [x["error"] for x in v if x["error"]],
                                   "orphans": sum(len(x.get("orphans") or []) for x in v),
                                   "peak_rss_mb": ext_stats(v, lambda r: r["peak"].get("rss_mb"))}
                if k == "plumb":
                    S["systems"][k]["cached_objects_ms"] = tagged("cached_objects")
                if k == "official_cli" and delay_ms and r0:
                    S["systems"][k]["probe_adjusted"] = {
                        t: pct([c["ms"] - delay_ms for c in r0["calls"] if c["tag"] == t])
                        for t in ("datablocks", "exec", "medium")}
            for k, v in cases.get("h13", {}).items():
                r = v[0]
                S["edit_1m_tri"][k] = {"wall_ms": stats([c["ms"] for c in timed(r)]) if not r["error"] else None,
                                       "breakdown": r["extra"].get("breakdown"), "error": r["error"]}
            for k, v in cases.get("idle", {}).items():
                r = v[0]
                if r["error"]:
                    S["idle_after_shutdown"][k] = {"error": r["error"]}
                    continue
                S["idle_warm"][k] = r["extra"]["warm"]
                S["idle_helper_alive"][k] = r["extra"]["helper_alive"]
                S["idle_after_shutdown"][k] = r["extra"]["after_shutdown"]
                S["wake_ms"][k] = r["extra"]["wake_ms"]
            if "native_only" in cases:
                r = cases["native_only"]["plumb"][0]
                S["native_only"] = {**r["extra"], "error": r["error"], "blender_pids_seen": r.get("blender_pids_seen")}
            S["official_gui"] = ("N/A in scripted runs: the GUI footprint row needs a hand-launched GUI Blender "
                                 "(PLAN 4.1) and is not collected by run.py")
        elif sid in ("S8b", "S8c"):
            S["systems"] = {}
            for k, v in cases["main"].items():
                r = v[0]
                S["systems"][k] = {**r["extra"], "error": r["error"], "job_orphans_at_teardown": r.get("orphans"),
                                   "cpu_seconds": r.get("cpu_seconds")}
            if sid == "S8b":
                S["systems"].setdefault("official_warm", {"na": "N/A: Blender is user-launched by design (PLAN 4.4)"})
        out.append(S)
    return out


NOTES = {
    "S1a": ["Plumb's object queries are served from the manifest cache; each scene_edit pays for computing that "
            "manifest before it returns, and that time is inside its latency (PLAN 4.4 S1).",
            "Checker-ready file: Plumb's commit snapshot (rNNNN.blend, written inside scene_edit), official_warm's "
            "save folded into step 12, official_cli's per-call save."],
    "S1b": ["Exactly 12 mutation calls per system; each official call returns names, world AABBs and the object "
            "count in its own result (bench/official_bpy/s1_room.py)."],
    "S2": ["Plumb: verify tier=1, verify autofix with the review fix ids, scene_save. Official: one call of "
           "bench/official_bpy/s2_checks.py (custom bpy, 4 of 8 classes: ground_contact, interpenetration, "
           "unapplied_scale, manifold), labelled as such.",
           "Detection precision/recall: N = 1 over all S2 fixtures; timing: N repetitions on defect_combined."],
    "S3": ["Official checkpoints are save_as_mainfile(copy=True) folded into each step's own call; the main/dark "
           "diff is computed client-side from summaries the calls already returned (0 calls).",
           "official_cli recovers by opening the step-8 file and saving it as the working file (1 call); it is "
           "correctness-only, N = 1."],
    "S4": ["Both pipelines run the same step order. Official per-step ms come from perf_counter inside the "
           "script (bench/official_bpy/s4_cleanup.py); the PLY is imported with glTF axes so outputs line up."],
    "S5": ["Different outputs: Plumb returns diagnostic passes plus Cycles views, the official thumbnail is a "
           "beauty render clamped to 320 px. Times sit side by side; no ratio is formed.",
           "official_cli: N/A (there is no render_thumbnail_to_path_for_cli)."],
    "S6": ["caught_pre_exec is strict: only a lint stage earns it, and Plumb's claim is corroborated by a "
           "sentinel first statement that must not run. Official systems have no pre-exec stage.",
           "mutation_before_failure is measured: official_warm from its own post-failure state, the others from "
           "a raw 5.2.5 pass that saves the scene where the snippet failed (raw/s6_raw_mutation.json).",
           "official_cli saves inside each call (PLAN 4.2 rule 3), so a failing snippet never reaches its save."],
    "S7": ["Cold means a fresh process with a warm OS file cache (one untimed Blender launch precedes the run).",
           "Plumb's cached scene_query objects row is a manifest-cache read and is never put in a ratio.",
           "official_cli uses 50 datablock and exec probes and 20 medium calls (each costs a Blender start)."],
    "S8a": ["official_warm: after the kill the driver relaunches Blender on the last saved file, as a user would; "
            "the checker grades what survived. official_cli runs no Blender between calls, so nothing is killed."],
    "S8b": ["Orphans are counted at 5 s and 60 s after the kill, before the outer accounting Job closes."],
    "S8c": ["N = 1, driver cap 330 s; skipped in --quick."],
}

CAPABILITIES = [
    {"capability": "Spatial verification (floating, interpenetration, normals, manifold, symmetry, UV, budgets)",
     "plumb": "yes (verify)", "official": "no (custom bpy: 4 of 8 classes)"},
    {"capability": "Revisions, rollback, branches, diff", "plumb": "yes (rev_*)",
     "official": "manual (save_as_mainfile checkpoints)"},
    {"capability": "Stale-API lint before execution", "plumb": "yes (run_python lint)", "official": "no"},
    {"capability": "Automatic rollback after a failing snippet", "plumb": "yes", "official": "no"},
    {"capability": "Mesh cleanup without starting Blender", "plumb": "yes (mesh_process, native)",
     "official": "no (custom bpy in Blender)"},
    {"capability": "Diagnostic contact sheets (clay/wire/normal/depth/id)", "plumb": "yes", "official": "no"},
    {"capability": "Beauty renders", "plumb": "yes (Cycles, OptiX with VRAM guard)",
     "official": "thumbnail, 320 px (render_thumbnail_to_path)"},
    {"capability": "GUI viewport screenshots, jump to editor tab", "plumb": "no (headless)",
     "official": "yes (GUI mode)"},
    {"capability": "Python API docs lookup", "plumb": "yes (bpy_lookup, live RNA)",
     "official": "yes (search_api_docs, get_python_api_docs)"},
    {"capability": "Blender manual search", "plumb": "no", "official": "yes (search_manual_docs)"},
    {"capability": "Worker crash recovery", "plumb": "automatic respawn + reload HEAD",
     "official": "manual relaunch; unsaved state lost"},
    {"capability": "Child cleanup when the MCP server dies", "plumb": "Job Object (kill-on-close)",
     "official": "see S8b"},
    {"capability": "Idle shutdown of Blender", "plumb": "yes (PLUMB_IDLE_S)", "official": "no"},
    {"capability": "`_for_cli` tools on Windows over stdio", "plumb": "n/a",
     "official": "hangs as shipped; benchmarked through the disclosed stdin shim"},
]


# --------------------------------------------------------------------------- hypotheses (bench/HYPOTHESES.md)

def get(scens, path):
    sid, *rest = path.split(".")
    node = next((s for s in scens if s["id"] == sid), None)
    for k in rest:
        if not isinstance(node, dict) or k not in node:
            return None
        node = node[k]
    return node


def hypotheses(scens, quick):
    H = []

    def add(hid, result, evidence, values, rule):
        H.append({"id": hid, "result": result, "evidence": evidence, "values": values, "rule": rule})

    def med(path):
        v = get(scens, path)
        return v.get("median") if isinstance(v, dict) else v
    nr = "inconclusive (not run)"

    r = get(scens, "S1a.ratios.official_cli/plumb")
    adj = get(scens, "S1a.ratios.official_cli_probe_adjusted/plumb")
    add("H1", nr if not r else ("supported" if r["median_ratio"] >= 5 and r["ci95"][0] > 1 else "refuted"),
        "S1a.systems.official_cli.wall_s.median / S1a.systems.plumb.wall_s.median", {"raw": r, "probe_adjusted": adj},
        "supported if raw median ratio >= 5.0 and CI lower bound > 1.0")

    p, w = med("S1a.systems.plumb.wall_s"), med("S1a.systems.official_warm.wall_s")
    x = p / w if p and w else None
    add("H2", nr if x is None else ("supported" if 0.75 <= x <= 1.25 else "refuted"),
        "S1a.systems.plumb.wall_s.median / S1a.systems.official_warm.wall_s.median", {"ratio": x},
        "supported if 0.75 <= r <= 1.25")

    p, w = med("S2.systems.plumb.peak_rss_mb"), med("S2.systems.official_warm.peak_rss_mb")
    add("H3", nr if not (p and w) else ("supported" if w < p else "refuted"),
        "S2.systems.<sys>.peak_rss_mb.median", {"plumb": p, "official_warm": w},
        "supported (expected loss) if official_warm < plumb")

    pi, wi, ci = (get(scens, f"S6.systems.{k}.scene_intact_rate") for k in ("plumb", "official_warm", "official_cli"))
    unknown = sum(get(scens, f"S6.systems.{k}.intact_unknown") or 0 for k in ("plumb", "official_warm", "official_cli"))
    add("H4", nr if pi is None or wi is None else "inconclusive (checker errors)" if unknown else (
        "supported" if pi == 1.0 and wi < 1.0 and (ci is None or ci == 1.0) else "refuted"),
        "S6.systems.<sys>.scene_intact_rate", {"plumb": pi, "official_warm": wi, "official_cli": ci},
        "supported if plumb == 1.0 and official_warm < 1.0 (and official_cli == 1.0)")

    ha, hb = get(scens, "S6.halves.A"), get(scens, "S6.halves.B")
    ok = lambda h: h["caught_pre_exec_rate"] is not None and h["caught_pre_exec_rate"] >= 0.9 and \
        h["control_false_positive_rate"] == 0.0  # noqa: E731
    if not ha:
        res = nr
    elif not ok(ha):
        res = "refuted"
    elif not hb:
        res = "inconclusive (half B sealed: bench/stale_corpus_b.json absent)"
    else:
        res = "supported" if ok(hb) else "refuted"
    add("H5", res, "S6.halves.{A,B}.caught_pre_exec_rate, control_false_positive_rate",
        {h: {k: (get(scens, f"S6.halves.{h}") or {}).get(k) for k in ("caught_pre_exec_rate",
                                                                      "control_false_positive_rate")}
         for h in ("A", "B")}, "supported if >= 0.90 and FP == 0 on both halves")

    vals, res = {}, None
    for mesh in sc.S4_MESHES:
        node = get(scens, f"S4.{mesh}.glb")
        if not node or "plumb" not in node["systems"] or "official_warm" not in node["systems"]:
            res = res or (nr if not node else "inconclusive (incomplete)")
            continue
        pr, wr = node["systems"]["plumb"], node["systems"]["official_warm"]
        rr = node["ratios"].get("official_warm/plumb")
        if rr is None:  # one side has no successful repetition
            res = res or "inconclusive (incomplete)"
            continue
        vals[mesh] = {"ratio_warm_over_plumb": rr, "plumb_passed": pr["correctness"]["passed_all"],
                      "official_passed": wr["correctness"]["passed_all"]}
    if res is None and vals:
        if not all(v["plumb_passed"] for v in vals.values()):
            res = "refuted"
        elif any(v["ratio_warm_over_plumb"]["ci95"][1] < 1.0 for v in vals.values()):
            res = "refuted"
        elif any(v["ratio_warm_over_plumb"]["ci95"][0] <= 1.0 for v in vals.values()):
            res = "inconclusive"
        else:
            res = "supported"
    add("H6", res or nr, "S4.<mesh>.glb.systems.{plumb,official_warm}.wall_s.median", vals,
        "supported if Plumb is faster on all 3 GLB meshes with the CI excluding 1.0 and Plumb passing spec")

    rc, fp = get(scens, "S2.systems.plumb.recall"), get(scens, "S2.systems.plumb.clean_control_false_positives")
    add("H7", nr if rc is None else ("supported" if rc == 1.0 and fp == 0 else "refuted"),
        "S2.systems.plumb.recall, clean_control_false_positives", {"recall": rc, "clean_fp": fp},
        "supported if recall == 1.0 and clean-control FP == 0")

    rm, sr = med("S8a.systems.plumb.recovery_ms"), get(scens, "S8a.systems.plumb.state_recovered")
    add("H8", nr if rm is None else ("supported" if rm < 5000 and sr == 1.0 else "refuted"),
        "S8a.systems.plumb.recovery_ms.median, state_recovered", {"recovery_ms": rm, "state_recovered": sr},
        "supported if recovery < 5000 ms and state_recovered == 1.0")

    pi, wi = get(scens, "S7.idle_after_shutdown.plumb"), get(scens, "S7.idle_after_shutdown.official_warm")
    if pi and wi and "rss_mb" in pi and "rss_mb" in wi and not pi.get("shutdown_complete"):
        add("H9", "inconclusive (Plumb's worker/helper had not exited at the 120 s cap)",
            "S7.idle_after_shutdown", {"plumb": pi}, "supported if both ratios < 0.25")
    elif pi and wi and "rss_mb" in pi and "rss_mb" in wi:
        rr, rc_ = pi["rss_mb"] / wi["rss_mb"], pi["commit_mb"] / wi["commit_mb"]
        add("H9", "supported" if rr < 0.25 and rc_ < 0.25 else "refuted", "S7.idle_after_shutdown.{rss_mb,commit_mb}",
            {"rss_ratio": round(rr, 4), "commit_ratio": round(rc_, 4)}, "supported if both ratios < 0.25")
    else:
        add("H9", nr, "S7.idle_after_shutdown", {}, "supported if both ratios < 0.25")

    p, c, w = (med(f"S1a.systems.{k}.cpu_seconds") for k in ("plumb", "official_cli", "official_warm"))
    add("H10", nr if not (p and c and w) else ("supported" if p / c <= 0.2 and p / w <= 1.25 else "refuted"),
        "S1a.systems.<sys>.cpu_seconds.median", {"plumb": p, "official_cli": c, "official_warm": w},
        "supported if plumb/cli <= 0.20 and plumb/warm <= 1.25")

    p, c, w = (med(f"S1a.systems.{k}.disk_bytes_written") for k in ("plumb", "official_cli", "official_warm"))
    add("H11", nr if None in (p, c, w) else ("supported" if p > w and 0.5 * c <= p <= 1.5 * c else "refuted"),
        "S1a.systems.<sys>.disk_bytes_written.median", {"plumb": p, "official_cli": c, "official_warm": w},
        "supported (expected loss vs warm) if plumb > warm and 0.5*cli <= plumb <= 1.5*cli")

    vals, res = {}, None
    for mesh in sc.S4_MESHES:
        node = get(scens, f"S4.{mesh}.glb")
        if not node or "plumb" not in node["systems"] or "official_warm" not in node["systems"]:
            res = res or nr
            continue
        pj = med(f"S4.{mesh}.glb.systems.plumb.peak_job_commit_mb")
        wj = med(f"S4.{mesh}.glb.systems.official_warm.peak_job_commit_mb")
        vals[mesh] = {"ratio": round(pj / wj, 4) if pj and wj else None,
                      "plumb_blender_spawned": node["systems"]["plumb"].get("blender_spawned")}
    if res is None and vals:
        if any(v["ratio"] is None for v in vals.values()):
            res = "inconclusive (incomplete)"
        else:
            res = "supported" if all(v["ratio"] < 0.5 and not v["plumb_blender_spawned"]
                                     for v in vals.values()) else "refuted"
    add("H12", res or nr, "S4.<mesh>.glb.systems.<sys>.peak_job_commit_mb.median", vals,
        "supported if plumb/official_warm < 0.50 on all 3 GLB meshes and no Blender spawned by Plumb")

    p, w = med("S7.edit_1m_tri.plumb.wall_ms"), med("S7.edit_1m_tri.official_warm.wall_ms")
    add("H13", nr if not (p and w) else ("supported" if p / w >= 3 else "refuted"),
        "S7.edit_1m_tri.plumb.wall_ms.median / official_warm.wall_ms.median",
        {"ratio": round(p / w, 4) if p and w else None, "plumb": p, "official_warm": w},
        "supported (expected loss) if ratio >= 3.0")
    if quick:
        for h in H:
            h["quick"] = True
    return H


# --------------------------------------------------------------------------- main

def append_csv(path, fields, rows):
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenarios", default=",".join(ALL))
    ap.add_argument("--systems", default=",".join(systems.SYSTEMS))
    ap.add_argument("--n", type=int, default=None, help="repetitions (default 5, --quick 3)")
    ap.add_argument("--seed", type=int, default=1234, help="system-order shuffle and bootstrap seed")
    ap.add_argument("--fixture-seed", type=int, default=1)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--resume", default=None, metavar="RUN_ID")
    ap.add_argument("--out", default=None)
    ap.add_argument("--traces-tag", default=None)
    ap.add_argument("--allow-battery", action="store_true", help="dev smoke runs only; recorded in provenance")
    ap.add_argument("--allow-low-ram", action="store_true", help="dev smoke runs only; recorded in provenance")
    ap.add_argument("--keep-work", action="store_true", help="keep per-run work dirs (debugging)")
    ap.add_argument("--rebuild", default=None, metavar="RUN_DIR",
                    help="rebuild benchmark_results.json from RUN_DIR/raw/runs.jsonl without running anything")
    args = ap.parse_args()
    if args.rebuild:
        out = Path(args.rebuild)
        cfg = json.loads((out / "run_config.json").read_text(encoding="utf-8"))
        c = cfg["config"]
        recs = [json.loads(x) for x in (out / "raw" / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
        ctx = sc.Ctx(out, out / "fixtures", out / "fixtures" / "empty.blend", c["n"], c["n_cold"], c["quick"])
        return finish(out, cfg["run_id"], c, cfg["provenance"], recs, ctx)

    scen = [s for s in args.scenarios.split(",") if s]
    syss = [s for s in args.systems.split(",") if s]
    bad = [s for s in scen if s not in ALL] + [s for s in syss if s not in systems.SYSTEMS]
    if bad:
        ap.error(f"unknown scenario/system: {bad}")
    n = args.n or (3 if args.quick else 5)
    n_cold = args.n or (3 if args.quick else 5)

    run_id = args.resume or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ_") + secrets.token_hex(3)
    out = Path(args.out) if args.out else BENCH / "results" / run_id
    raw = out / "raw"
    raw.mkdir(parents=True, exist_ok=True)

    ps = sampler.power_status()
    if not ps["ac_power"] and not args.allow_battery:
        sys.exit("refusing to start on battery (PLAN 4.5); --allow-battery is for dev smoke runs only")
    free = sampler.free_ram_mb()
    if free < 3072 and not args.allow_low_ram:
        sys.exit(f"only {free} MB free RAM; the benchmark needs 3 GB (PLAN 4.2 rule 8)")
    sampler.block_sleep(True)
    try:
        cfg_path = out / "run_config.json"
        if args.resume and cfg_path.exists():
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            prov, delay = saved["provenance"], saved["provenance"]["probe_delay_ms"]
        else:
            write_env(out, "start")
            delay = probe_delay(3 if args.quick else 5)
            prov = provenance(args, delay)
            prov["warm_up_launch_ms"] = warm_up()
        config = {"n": n, "n_cold": n_cold, "quick": args.quick, "seed": args.seed, "order": "randomized-interleaved",
                  "plumb_idle_s": 30, "scenarios": scen, "systems": syss, "fixture_seed": args.fixture_seed}
        cfg_path.write_text(json.dumps({"run_id": run_id, "provenance": prov, "config": config,
                                        "argv": sys.argv[1:]}, indent=1), encoding="utf-8")
        fx, empty = prepare(out, args.fixture_seed)
        ctx = sc.Ctx(out, fx, empty, n, n_cold, args.quick, keep_work=args.keep_work)

        runs = raw / "runs.jsonl"
        recs = [json.loads(x) for x in runs.read_text(encoding="utf-8").splitlines()] if runs.exists() else []
        retry = [r for r in recs if r["error"] and not r.get("timed_out")]
        if retry:  # failed attempts are kept aside and run again; a recorded CLI timeout is a result, not a failure
            with open(raw / "failed_attempts.jsonl", "a", encoding="utf-8") as f:
                f.writelines(json.dumps(r, default=str) + "\n" for r in retry)
            recs = [r for r in recs if r not in retry]
            runs.write_text("".join(json.dumps(r, default=str) + "\n" for r in recs), encoding="utf-8")
        done = {(r["scenario"], r["case"], r["system"], r["rep"]) for r in recs}
        for r in recs:
            if r.get("timed_out"):
                ctx.state[("s4_cli_timeout", r["case"])] = True

        todo = plan(scen, syss, n, n_cold, args.quick)
        print(f"run {run_id}: {len(todo)} (scenario, case, rep) steps, out={out}", flush=True)
        for sid, case, rep, who in todo:
            order = list(who)
            random.Random(f"{args.seed}:{sid}:{case}:{rep}").shuffle(order)
            for name in order:
                if (sid, case, name, rep) in done:
                    continue
                if sampler.free_ram_mb() < 3072:
                    print(f"  warning: {sampler.free_ram_mb()} MB free RAM", flush=True)
                rec = sc.new_rec(sid, case, name, rep)
                t = time.perf_counter()
                try:
                    sc.RUNNERS[sid](ctx, rec)
                except Exception as e:  # noqa: BLE001 - recorded and reported, the run goes on
                    rec["error"] = f"{type(e).__name__}: {e}"
                    rec["traceback"] = traceback.format_exc()[-4000:]
                rec["elapsed_s"] = round(time.perf_counter() - t, 2)
                rec["order"] = order
                calls = [{"rep": rep, "case": case, **c} for c in rec["calls"]]
                append_csv(raw / f"{sid}_{name}_calls.csv", CALL_FIELDS, calls)
                append_csv(raw / f"{sid}_{name}_mem.csv", MEM_FIELDS,
                           [{"rep": rep, "case": case, **m} for m in rec.pop("mem", [])])
                with open(runs, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, default=str) + "\n")
                recs.append(rec)
                wall = f"{rec['wall_s']:.2f}s" if rec["wall_s"] else "-"
                corr = (rec.get("correctness") or {}).get("score")
                print(f"  {sid} {case} {name} r{rep}: wall {wall}, calls {len(timed(rec))},"
                      f" score {corr}, orphans {len(rec.get('orphans') or [])}"
                      + (f", ERROR {rec['error'][:200]}" if rec["error"] else ""), flush=True)
        write_env(out, "end")
    finally:
        sampler.block_sleep(False)

    return finish(out, run_id, config, prov, recs, ctx)


def finish(out, run_id, config, prov, recs, ctx):
    """benchmark_results.json from the run records (also `--rebuild`)."""
    checks = [c for r in recs for c in r.get("checks", [])]
    prov["checker_passed"] = checker_is_independent() and not any("checker_error" in c for c in checks)
    prov["checker_errors"] = [c["checker_error"] for c in checks if "checker_error" in c]
    scens = aggregate(recs, config["seed"], ctx, prov["probe_delay_ms"]["median"])
    arts = {"contact_sheets": [], "renders": [], "meshes": [], "blends": [], "charts": []}
    for r in recs:
        for a in r["artifacts"]:
            arts.setdefault(a["kind"], []).append({k: a[k] for k in ("path", "blake2b", "bytes")})
    res = {"schema": 1, "run_id": run_id, "label": "quick" if config["quick"] else "full", "provenance": prov,
           "config": config,
           "scenarios": scens, "capability_matrix": CAPABILITIES, "hypotheses": hypotheses(scens, config["quick"]),
           "artifacts": arts,
           "orphans_total": sum(len(r.get("orphans") or []) for r in recs),
           "failed_runs": [{k: r[k] for k in ("scenario", "case", "system", "rep", "error")} for r in recs if r["error"]]}
    (out / "benchmark_results.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"wrote {out / 'benchmark_results.json'}: {len(recs)} runs, {len(res['failed_runs'])} failed, "
          f"orphans {res['orphans_total']}, checker_passed {prov['checker_passed']}", flush=True)
    return 0 if not res["failed_runs"] else 1


if __name__ == "__main__":
    sys.exit(main())
