"""COMPARISON.md and charts/*.png, from benchmark_results.json alone (PLAN 4.6).

    .venv\\Scripts\\python bench\\report.py bench\\results\\<run_id>
    .venv\\Scripts\\python bench\\report.py --compare <run_dir_a> <run_dir_b>    # reproducibility gate (PLAN 4.5)

Charts follow the dataviz skill: horizontal bars of medians with p95 whiskers, <= 24 px bars with a 4 px rounded
data end, hairline grid, a log axis for latency labelled as log, one fixed colour per system (validated with the
skill's validate_palette.js: blue, orange, aqua pass every CVD and normal-vision gate; orange and aqua are under
3:1 on white, so every bar carries a visible value label and the tables in COMPARISON.md are the table view).
The probe-adjusted official_cli row is the same entity, so it keeps aqua and gains the 45-degree texture.
"""
import argparse
import hashlib
import json
import statistics
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Patch, PathPatch  # noqa: E402
from matplotlib.ticker import FuncFormatter, NullFormatter  # noqa: E402
from matplotlib.path import Path as MPath  # noqa: E402
from matplotlib.transforms import IdentityTransform  # noqa: E402

SYS = ("plumb", "official_warm", "official_cli")
COLOR = {"plumb": "#257de0", "official_warm": "#f47230", "official_cli": "#00b894"}
HATCH_INK = {"official_cli": "#00775f"}
INK, INK2, GRID, AXIS, SURF = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#ffffff"
SIZES = {"1920x1080": (19.2, 10.8), "1200x675": (12.0, 6.75)}


# --------------------------------------------------------------------------- small helpers

def get(node, *path):
    for k in path:
        if not isinstance(node, dict) or k not in node:
            return None
        node = node[k]
    return node


def med(st, key="median"):
    return st.get(key) if isinstance(st, dict) else None


def num(x, nd=None):
    if x is None:
        return "–"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, int) or (isinstance(x, float) and x.is_integer() and abs(x) >= 1000):
        return f"{int(x):,}"
    if isinstance(x, float):
        a = abs(x)
        nd = nd if nd is not None else (0 if a >= 100 else 1 if a >= 10 else 2 if a >= 1 else 3)
        return f"{x:,.{nd}f}"
    return str(x)


def table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in r) + " |" for r in rows]
    return "\n".join(out)


def blake2b(path):
    return hashlib.blake2b(Path(path).read_bytes()).hexdigest()


# --------------------------------------------------------------------------- charts

def _bar_path(x0, x1, yc, th, r):
    """A bar from the baseline x0 to x1 (display px), square at the baseline, r-rounded at the data end."""
    r = max(0.0, min(r, (x1 - x0) / 2, th / 2))
    y0, y1 = yc - th / 2, yc + th / 2
    v = [(x0, y0), (x1 - r, y0), (x1, y0), (x1, y0 + r), (x1, y1 - r), (x1, y1), (x1 - r, y1), (x0, y1), (x0, y0)]
    c = [MPath.MOVETO, MPath.LINETO, MPath.CURVE3, MPath.CURVE3, MPath.LINETO, MPath.CURVE3, MPath.CURVE3,
         MPath.LINETO, MPath.CLOSEPOLY]
    return MPath(v, c)


def hbar(out_dir, stem, title, subtitle, rows, unit, log):
    """rows: [(label, system, median, p95 or None, textured)] drawn top to bottom. Writes both sizes."""
    rows = [r for r in rows if r[2] is not None and (r[2] > 0 or not log)]
    if not rows:
        return []
    plt.rcParams.update({"font.family": "DejaVu Sans", "hatch.linewidth": 1.0})
    files = []
    for tag, (w, h) in SIZES.items():
        k = w / 12.0
        fig = plt.figure(figsize=(w, h), dpi=100, facecolor=SURF)
        ax = fig.add_axes([0.25, 0.13, 0.66, 0.66], facecolor=SURF)
        n = len(rows)
        tops = [max(r[2], r[3] or 0) for r in rows]
        if log:
            ax.set_xscale("log")
            lo, hi = min(r[2] for r in rows) / 3, max(tops) * 6
        else:
            lo, hi = 0, max(tops) * 1.3 or 1
        ax.set_xlim(lo, hi)
        ax.set_ylim(-0.6, n - 0.4)
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}" if v >= 1 else f"{v:g}"))
        ax.xaxis.set_minor_formatter(NullFormatter())
        ys = list(range(n))[::-1]
        ax.set_yticks(ys, [r[0] for r in rows], color=INK, fontsize=10.5 * k)
        ax.tick_params(axis="y", length=0, pad=8 * k)
        ax.tick_params(axis="x", colors=INK2, labelsize=9.5 * k, length=0)
        ax.grid(axis="x", which="major", color=GRID, linewidth=1, linestyle="-")
        ax.set_axisbelow(True)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(AXIS)
        ax.set_xlabel(f"{unit} (log scale)" if log else unit, color=INK2, fontsize=10 * k, labelpad=8 * k)
        fig.text(0.03, 0.925, title, color=INK, fontsize=15 * k, weight="bold", va="bottom")
        fig.text(0.03, 0.885, subtitle, color=INK2, fontsize=10.5 * k, va="bottom")
        fig.canvas.draw()  # size the left margin to the widest row label (8 pt pad), flush with the title
        label_px = max(t.get_window_extent().width for t in ax.get_yticklabels()) + 8 * k * 100 / 72
        left = 0.03 + label_px / (w * 100)
        ax.set_position([left, 0.13, 0.91 - left, 0.66])
        fig.canvas.draw()
        T = ax.transData.transform
        band = abs(T((lo if not log else lo, 1))[1] - T((lo if not log else lo, 0))[1])
        th, rad = min(24 * k, 0.62 * band), 4 * k
        for y, (label, sysn, m, p95, textured) in zip(ys, rows):
            x0, yc = T((lo, y))
            x1 = T((m, y))[0]
            ax.add_artist(PathPatch(_bar_path(x0, x1, yc, th, rad), facecolor=COLOR[sysn],
                                    edgecolor=HATCH_INK.get(sysn, COLOR[sysn]) if textured else "none",
                                    linewidth=0, hatch="//" if textured else None, transform=IdentityTransform()))
            end = m
            if p95 is not None and p95 > m:
                xp = T((p95, y))[0]
                for seg in (((x1, yc), (xp, yc)), ((xp, yc - th / 4), (xp, yc + th / 4))):
                    ax.add_artist(Line2D(*zip(*seg), color=INK2, linewidth=1.5 * k, transform=IdentityTransform(),
                                         solid_capstyle="butt"))
                end = p95
            ax.annotate(f"{num(m)} {unit.split(' ')[0]}", (end, y), xytext=(6 * k, 0), textcoords="offset points",
                        va="center", ha="left", color=INK, fontsize=10 * k)
        present = [s for s in SYS if any(r[1] == s for r in rows)]
        handles = [Patch(facecolor=COLOR[s], edgecolor="none", label=s) for s in present]
        if any(r[4] for r in rows):
            handles.append(Patch(facecolor=COLOR["official_cli"], edgecolor=HATCH_INK["official_cli"], hatch="//",
                                 linewidth=0, label="official_cli, probe-adjusted"))
        if len(handles) >= 2:
            fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(0.025, 0.875), ncol=len(handles),
                       frameon=False, fontsize=9.5 * k, labelcolor=INK2, handlelength=1.2, columnspacing=1.6)
        p = out_dir / f"{stem}_{tag}.png"
        fig.savefig(p, dpi=100, facecolor=SURF)
        plt.close(fig)
        files.append(p)
    return files


def wall_rows(systems, key="wall_s", scale=1.0, label=lambda s: s):
    """A system that failed the checker keeps its bar but says so in the row label: a fast wrong answer isn't a win."""
    rows = []
    for s in SYS:
        b = systems.get(s) or {}
        corr = b.get("correctness") or {}
        name = label(s) + (f", fails checker ({num(corr.get('score'))})" if corr.get("passed_all") is False else "")
        st = b.get(key)
        if isinstance(st, dict) and st.get("median") is not None:
            rows.append((name, s, st["median"] * scale, st["p95"] * scale, False))
        adj = get(b, "probe_adjusted", key)
        if isinstance(adj, dict) and adj.get("median") is not None:
            adj_label = name[:-1] + ", probe-adj.)" if name.endswith(")") else name + " (probe-adj.)"
            rows.append((adj_label, s, adj["median"] * scale, adj["p95"] * scale, True))
    return rows


def charts(res, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    sub = "median; whisker = p95"
    for S in res["scenarios"]:
        sid = S["id"]
        if sid in ("S1a", "S1b", "S3", "S8a") and S.get("systems"):
            files += hbar(out_dir, f"{sid}_wall", f"{sid}: {S['title']}", f"Wall time per run, {sub}",
                          wall_rows(S["systems"]), "s", log=True)
        if sid == "S2" and S.get("systems"):
            files += hbar(out_dir, "S2_wall", "S2: detect + fix + save on defect_combined (unlike work, no ratio)",
                          f"Wall time per run, {sub}. Official rows run custom bpy covering 4 of 8 classes",
                          wall_rows(S["systems"], label=custom), "s", log=True)
        if sid == "S5" and S.get("systems"):
            files += hbar(out_dir, "S5_wall", "S5: diagnostic images (different outputs, no ratio)",
                          f"Wall time per run, {sub}. Plumb: contact sheet + 4 Cycles views; official: 4 thumbnails",
                          wall_rows(S["systems"]), "s", log=True)
        if sid == "S4":
            rows = []
            for mesh in ("statue", "torus_knot", "hard_surface"):
                for fmt in ("glb", "ply"):
                    blk = get(S, mesh, fmt, "systems") or {}
                    rows += wall_rows(blk, label=lambda s, m=mesh, f=fmt: f"{m} {f.upper()} · {s}")
            files += hbar(out_dir, "S4_wall", "S4: messy mesh cleanup", f"Wall time per run, {sub}", rows, "s",
                          log=True)
        if sid == "S7":
            rows = []
            for tag, key in (("datablock probe", "datablock_probe_ms"), ("exec probe", "exec_probe_ms"),
                             ("cached objects (cache read)", "cached_objects_ms")):
                for s in SYS:
                    st = get(S, "systems", s, key)
                    if st:
                        rows.append((f"{tag} · {s}", s, st["p50"], st["p95"], False))
            files += hbar(out_dir, "S7_warm_latency", "S7: warm per-call latency",
                          "p50; whisker = p95. The cached-objects row is a manifest-cache read, never a ratio",
                          rows, "ms", log=True)
            rows = [(s, s, med(get(S, "systems", s, "cold_start_ms")), med(get(S, "systems", s, "cold_start_ms"),
                                                                             "p95"), False) for s in SYS]
            files += hbar(out_dir, "S7_cold_start", "S7: cold start (fresh process, warm file cache)",
                          f"Spawn to first successful datablock probe, {sub}", rows, "ms", log=True)
            rows = [(s, s, get(S, "idle_after_shutdown", s, "rss_mb"), None, False) for s in SYS]
            files += hbar(out_dir, "S7_idle_rss", "S7: idle process-tree RSS after PLUMB_IDLE_S=30",
                          "Plumb's worker and helper have exited; official_warm keeps its Blender", rows, "MB",
                          log=False)
            rows = [(s, s, med(get(S, "edit_1m_tri", s, "wall_ms")), med(get(S, "edit_1m_tri", s, "wall_ms"), "p95"),
                     False) for s in SYS]
            files += hbar(out_dir, "S7_edit_1m_tri", "S7 / H13: one transform on a 1M-tri scene",
                          f"Per call, {sub}. Plumb hashes and snapshots every commit (expected loss)", rows, "ms",
                          log=True)
    return files


# --------------------------------------------------------------------------- COMPARISON.md

def env_block(res):
    p, c = res["provenance"], res["config"]
    m = p["machine"]
    lines = [
        f"- Run `{res['run_id']}` ({res.get('label', '')}), traces `{p.get('traces_tag')}`, N = {c['n']}, "
        f"cold N = {c['n_cold']}, order {c['order']} (seed {c['seed']}), fixture seed {c['fixture_seed']}"
        + (" (dev seed: appendix-only results)" if c["fixture_seed"] < 10 else ""),
        f"- Machine: {m['cpu']} ({m['cores']} cores / {m['threads']} threads), {m['ram_gb']} GB RAM, {m['gpu']} "
        f"({m['vram']}, driver {m['driver']}), {m['os']}",
        f"- Blender {p['blender']['version']} (SHA-256 `{p['blender']['sha256'][:16]}…`)",
        f"- Plumb `{p['plumb']['git_sha'][:10]}`{' (dirty tree)' if p['plumb']['dirty'] else ''}; official "
        f"blender-mcp {p['official']['blender_mcp_version']} at `{p['official']['commit']}` "
        f"({p['official']['repo']}); mcp SDK {p['mcp_sdk']}",
        f"- official_cli runs through {p['official_cli_shim']}; refused-connect probe delay measured this run: "
        f"{num(p['probe_delay_ms']['median'])} ms median ({', '.join(num(x) for x in p['probe_delay_ms']['samples'])})",
        f"- AC power {num(p['ac_power'])}, power plan `{p.get('power_plan', '').split('(')[-1].rstrip(')')}`, "
        f"free RAM at start {num(p['free_ram_mb_at_start'])} MB, untimed warm-up launch "
        f"{num(p.get('warm_up_launch_ms'))} ms",
        f"- Independent checker passed: **{num(p['checker_passed'])}**"
        + (f" (errors: {p['checker_errors']})" if p.get("checker_errors") else "")
        + f"; orphan processes across all runs: **{res.get('orphans_total', 0)}**",
    ]
    if res.get("failed_runs"):
        lines.append(f"- Failed runs: {len(res['failed_runs'])} (listed under Caveats)")
    return "\n".join(lines)


FAIRNESS = """1. Ground truth, `bench/checker.py`, fixtures and `bench/HYPOTHESES.md` are owned by Antigravity; the builder
   doesn't edit them. Official runs use held-out seeds drawn at `bench-v1`.
2. Official traces use official tools where one exists, and `execute_blender_code` written the way upstream's
   `prompts.yml` recommends (data API for batch work, structured `result`), never `bpy.ops` loops.
3. `official_cli` does stateful work legitimately: each call opens the file, runs, saves, returns.
4. A missing capability is N/A or "custom bpy", never a speed win.
5. Different outputs (S5) are shown side by side with no ratio.
6. Correctness comes from the independent checker, which imports nothing from `plumb_mcp`.
7. Cold numbers include everything (Plumb's worker spawn; the official Blender launch, add-on and port).
8. One Blender at a time; at least 3 GB free RAM; the driver kills only what it launched.
9. System order shuffled per repetition with a fixed seed; one untimed Blender launch first.
10. Raw data ships: every call, every memory sample, every failure.
11. Losses are reported: see "Where the official server wins or ties"."""


def sys_table(systems, extra_cols=(), label=lambda s: s):
    head = ["System", "Wall median", "Wall p95", "Calls", "Errors", "Peak RSS MB", "Peak job commit MB", "CPU s",
            "Disk writes MB", "Job writes MB", "Correctness"] + [c[0] for c in extra_cols]
    rows = []
    for s in SYS:
        b = systems.get(s)
        if not isinstance(b, dict) or "wall_s" not in b:
            continue
        corr = b.get("correctness") or {}
        base = [label(s), f"{num(med(b['wall_s']))} s", f"{num(med(b['wall_s'], 'p95'))} s", num(b.get("tool_calls")),
                num(b.get("error_returns")), num(med(b.get("peak_rss_mb"))), num(med(b.get("peak_job_commit_mb"))),
                num(med(b.get("cpu_seconds"))), num((med(b.get("disk_bytes_written")) or 0) / 2**20),
                num((med(b.get("io_write_bytes")) or 0) / 2**20),
                f"{num(corr.get('score'))}{'' if corr.get('passed_all') else ' (not all passed)'}"]
        rows.append(base + [f(b) for _, f in extra_cols])
        adj = b.get("probe_adjusted")
        if adj and adj.get("wall_s"):
            rows.append([f"{s} (probe-adjusted, −{num(adj['probe_delay_ms'])} ms per `_for_cli` call)",
                         f"{num(med(adj['wall_s']))} s", f"{num(med(adj['wall_s'], 'p95'))} s"]
                        + [""] * (len(head) - 3))
        for f in b.get("failed_runs") or []:
            rows.append([f"{s} rep {f['rep']} FAILED", f["error"][:160]] + [""] * (len(head) - 2))
    return table(head, rows) if rows else "_No runs._"


def ratio_lines(ratios):
    out = []
    for k, r in (ratios or {}).items():
        if r:
            out.append(f"- `{k}` wall-time ratio of medians: **{num(r['median_ratio'])}×** "
                       f"(95% bootstrap CI {num(r['ci95'][0])}–{num(r['ci95'][1])}, n = {r['n'][0]}/{r['n'][1]})")
    return "\n".join(out)


def sec_generic(S):
    parts = [sys_table(S.get("systems", {}))]
    if S["id"] == "S3":
        rows = [[s, f"{num(med(get(S, 'systems', s, 'recovery_ms')))} ms",
                 num((med(get(S, "systems", s, "checkpoint_bytes")) or 0) / 2**20),
                 num(get(S, "systems", s, "correctness", "passed_all"))] for s in SYS if get(S, "systems", s)]
        parts.append(table(["System", "Recovery (median)", "Checkpoint disk MB", "Exact restore (checker)"], rows))
    if S["id"] == "S8a":
        rows = [[s, f"{num(med(get(S, 'systems', s, 'recovery_ms')))} ms" if get(S, "systems", s, "recovery_ms")
                 else "–", num(get(S, "systems", s, "state_recovered")),
                 (get(S, "systems", s, "kill") or get(S, "systems", s, "first_call_error") or "")[:120]]
                for s in SYS if get(S, "systems", s)]
        parts.append(table(["System", "Recovery", "State recovered (checker)", "Observed"], rows))
    if S["id"] == "S5":
        rows = [[s, num(med(get(S, "systems", s, "vram_delta_mb"))), num(get(S, "systems", s, "bytes_to_agent")),
                 num(get(S, "systems", s, "pixels_to_agent")), len(get(S, "systems", s, "images") or [])]
                for s in SYS if get(S, "systems", s)]
        parts.append(table(["System", "VRAM delta MB", "Bytes to agent", "Pixels to agent", "Images kept"], rows))
    parts.append(ratio_lines(S.get("ratios")))
    return parts


def custom(s):
    return s if s == "plumb" else f"{s} (custom bpy)"


def sec_s2(S):
    parts = [sys_table(S.get("systems", {}), label=custom),
             f"Official built-in detection: {S.get('official_builtin_detection', 'N/A')}. The official rows time "
             "bench/official_bpy/s2_checks.py, which covers 4 of the 8 classes, so no speed ratio is formed."]
    rows = []
    for s in SYS:
        b = get(S, "systems", s) or {}
        if "recall" in b:
            rows.append([s, num(b["recall"]), num(b.get("recall_covered")), num(b["precision"]),
                         num(b["clean_control_false_positives"]), b.get("label", "built-in (verify)")])
        elif "detection_error" in b:
            rows.append([s, "FAILED", "", "", "", b["detection_error"][:120]])
    parts.append(table(["System", "Recall (all classes)", "Recall (covered classes)", "Precision",
                        "Clean-control FPs", "Detector"], rows) if rows else "")
    classes = sorted({c for s in SYS for c in (get(S, "systems", s, "per_class") or {})})
    if classes:
        parts.append(table(["Class"] + [f"{s} recall / precision" for s in SYS if get(S, "systems", s, "per_class")],
                           [[c] + [f"{num(get(S, 'systems', s, 'per_class', c, 'recall'))} / "
                                   f"{num(get(S, 'systems', s, 'per_class', c, 'precision'))}"
                                   for s in SYS if get(S, "systems", s, "per_class")] for c in classes]))
    parts.append(ratio_lines(S.get("ratios")))
    return parts


def sec_s4(S):
    parts = []
    for mesh in ("statue", "torus_knot", "hard_surface"):
        for fmt in ("glb", "ply"):
            node = get(S, mesh, fmt)
            if not node:
                continue
            parts.append(f"**{mesh} ({fmt.upper()})**")
            parts.append(sys_table(node["systems"], (("Out tris", lambda b: num(b.get("tris"))),
                                                     ("Blender started", lambda b: num(b.get("blender_spawned"))),
                                                     ("Timed out", lambda b: num(b.get("timed_out"))))))
            steps = sorted({k for b in node["systems"].values() for k in (b.get("steps_ms") or {})})
            if steps:
                have = [s for s in SYS if s in node["systems"]]
                parts.append(table(["Step (median ms)"] + have,
                                   [[k] + [num(get(node, "systems", s, "steps_ms", k)) for s in have] for k in steps]))
            parts.append(ratio_lines(node.get("ratios")))
    return parts


def sec_s6(S):
    parts = []
    keys = (("caught_pre_exec_rate", "Caught pre-exec (stale)"), ("hinted_after_failure_rate", "Hinted after failure"),
            ("hint_correct_rate", "Hint correct"), ("scene_intact_rate", "Scene intact (failures)"),
            ("control_false_positive_rate", "Control FP rate"), ("time_to_error_ms_median", "Time to error ms"))
    for half, h in sorted((S.get("halves") or {}).items()):
        have = [s for s in SYS if s in h["systems"]]
        parts.append(f"**Half {half}**")
        parts.append(table(["Metric"] + have, [[lab] + [num(get(h, "systems", s, k)) for s in have]
                                               for k, lab in keys]))
    if not S.get("corpus_b_present"):
        parts.append("Half B (`bench/stale_corpus_b.json`) is sealed with Antigravity and absent from this run; "
                     "H5 stays inconclusive until it runs.")
    rows = []
    ids = sorted({i for s in SYS for i in (get(S, "systems", s, "mutation_before_failure") or {})})
    for i in ids:
        rows.append([i] + [num(get(S, "systems", s, "mutation_before_failure", i)) for s in SYS
                           if get(S, "systems", s, "mutation_before_failure") is not None])
    if rows:
        parts.append("Mutation before failure (measured), per failing snippet:")
        parts.append(table(["Snippet"] + [s for s in SYS if get(S, "systems", s, "mutation_before_failure")
                                          is not None], rows))
    for d in S.get("demo_errors") or []:
        parts.append(f"Side by side, `{d['id']}` ({d['category']}):")
        for s in SYS:
            if d.get(s) is not None:
                parts.append(f"- {s}:\n\n```\n{(d[s] or '(no error: the snippet ran)')[:900]}\n```")
    return parts


def sec_s7(S):
    parts = []
    rows = []
    for s in SYS:
        b = get(S, "systems", s)
        if not b:
            continue
        def p(st):
            return f"{num(st['p50'])} / {num(st['p95'])} / {num(st['p99'])}" if st else "–"
        rows.append([s, f"{num(med(b.get('cold_start_ms')))} ({num(med(b.get('cold_start_ms'), 'p95'))})",
                     p(b.get("datablock_probe_ms")), p(b.get("exec_probe_ms")), p(b.get("medium_call_ms")),
                     p(b.get("cached_objects_ms")), " / ".join(str(v) for v in (b.get("counts") or {}).values())])
        adj = b.get("probe_adjusted")
        if adj:
            rows.append([f"{s} (probe-adjusted)", "", p(adj.get("datablocks")), p(adj.get("exec")),
                         p(adj.get("medium")), "", ""])
    parts.append(table(["System", "Cold start ms median (p95)", "Datablock probe p50/p95/p99 ms",
                        "Exec probe p50/p95/p99 ms", "Medium call p50/p95/p99 ms",
                        "Cached objects read (own row)", "Counts (datablock / exec / cached / medium)"], rows)
                 if rows else "_No runs._")
    e = S.get("edit_1m_tri") or {}
    if e:
        parts.append("**1M-tri single transform (H13)**")
        def brk(s):
            ts = [b["timing"] for b in get(e, s, "breakdown") or [] if b.get("timing")]
            return ", ".join(f"{k.removesuffix('_ms').replace('_', ' ')} {num(statistics.median(t[k] for t in ts))}"
                             for k in ts[0]) if ts else ""
        parts.append(table(["System", "Median ms", "p95 ms", "Plumb manifest refresh, median ms per part"],
                           [[s, num(med(get(e, s, "wall_ms"))), num(med(get(e, s, "wall_ms"), "p95")), brk(s)]
                            for s in SYS if s in e]))
    if S.get("idle_after_shutdown"):
        parts.append("**Idle footprint (H9)**, process tree RSS / USS / commit MB:")
        rows = []
        for s in SYS:
            def f(x):
                return f"{num(x.get('rss_mb'))} / {num(x.get('uss_mb'))} / {num(x.get('commit_mb'))}" if x else "–"
            if s in S["idle_after_shutdown"]:
                a = get(S, "idle_after_shutdown", s) or {}
                rows.append([s, f(get(S, "idle_warm", s)), f(get(S, "idle_helper_alive", s)), f(a),
                             f"{num(a.get('offset_s'))} s" + ("" if a.get("shutdown_complete", True) else " (incomplete)"),
                             num(get(S, "wake_ms", s))])
        parts.append(table(["System", "Warm (+20 s)", "After a native call", "After idle shutdown",
                            "Measured at", "First call after idle, ms"], rows))
        parts.append(f"official_gui: {S.get('official_gui')}")
    if S.get("native_only"):
        n = S["native_only"]
        parts.append(f"Native-only `mesh_process` on a file: {num(n.get('ms'))} ms, worker spawns "
                     f"{n.get('worker_spawns')}, blender.exe seen {n.get('blender_pids_seen')}, zero-Blender "
                     f"assertion **{num(n.get('zero_blender'))}**.")
    return parts


def sec_s8bc(S):
    rows = []
    for s in SYS:
        b = get(S, "systems", s)
        if not b:
            continue
        if "na" in b:
            rows.append([s, b["na"], "", "", ""])
        elif S["id"] == "S8b":
            rows.append([s, len(b.get("children_at_kill") or []), len(b.get("orphans_5s") or []),
                         len(b.get("orphans_60s") or []), b.get("error") or ""])
        else:
            rows.append([s, f"{num(b.get('time_to_error_ms'))} ms", num(b.get("usable_after")),
                         (b.get("error") or "")[:160], (b.get("after_error") or "")[:120]])
    head = (["System", "Children at kill", "Alive after 5 s", "Alive after 60 s", "Error"] if S["id"] == "S8b"
            else ["System", "Time to error", "Usable afterwards", "Error", "After"])
    return [table(head, rows) if rows else "_No runs._"]


def wins_or_ties(res):
    out = []

    def judge(where, r, key):
        if not r:
            return
        lo, hi = r["ci95"]
        few = " (n < 2 per side: no real CI)" if min(r["n"]) < 2 else ""
        if r["median_ratio"] < 1:
            out.append(f"- {where}: `{key}` = {num(r['median_ratio'])}×, official faster (CI {num(lo)}–{num(hi)})"
                       + few)
        elif lo <= 1 <= hi:
            out.append(f"- {where}: `{key}` = {num(r['median_ratio'])}×, a tie (CI {num(lo)}–{num(hi)} spans 1)")
        elif r["median_ratio"] <= 1.25 and few:
            out.append(f"- {where}: `{key}` = {num(r['median_ratio'])}×, within 25%{few}")
    for S in res["scenarios"]:
        for key, r in (S.get("ratios") or {}).items():
            if "probe_adjusted" not in key:
                judge(f"{S['id']} wall time", r, key)
        if S["id"] == "S4":
            for mesh in ("statue", "torus_knot", "hard_surface"):
                for fmt in ("glb", "ply"):
                    for key, r in (get(S, mesh, fmt, "ratios") or {}).items():
                        if "probe_adjusted" not in key:
                            judge(f"S4 {mesh} {fmt.upper()} wall time", r, key)
        systems = S.get("systems") or {}
        p = med(get(systems, "plumb", "peak_rss_mb"))
        for s in ("official_warm", "official_cli"):
            o = med(get(systems, s, "peak_rss_mb"))
            if p and o and o < p:
                out.append(f"- {S['id']}: {s} peak process-tree RSS {num(o)} MB vs Plumb {num(p)} MB")
        if S["id"] == "S7":
            for key in ("datablock_probe_ms", "exec_probe_ms", "medium_call_ms"):
                p = get(systems, "plumb", key, "p50")
                o = get(systems, "official_warm", key, "p50")
                if p and o and o <= p:
                    out.append(f"- S7 {key}: official_warm p50 {num(o)} ms vs Plumb {num(p)} ms")
            p, o = (med(get(systems, s, "cold_start_ms")) for s in ("plumb", "official_warm"))
            if p and o and o <= p:
                out.append(f"- S7 cold start: official_warm {num(o)} ms vs Plumb {num(p)} ms")
    for h in res["hypotheses"]:
        if h["id"] in ("H3", "H11", "H13") and h["result"] == "supported":
            out.append(f"- {h['id']} (pre-registered expected loss) confirmed: {h['values']}")
    for c in res["capability_matrix"]:
        if c["plumb"].startswith("no"):
            out.append(f"- Capability: {c['capability']}: official {c['official']}, Plumb {c['plumb']}")
    return "\n".join(out) or "- Nothing in this run's data."


def comparison(res, chart_files, run_dir):
    L = [f"# Plumb vs the official Blender Lab MCP server: {res['run_id']}", ""]
    if res.get("label") == "quick":
        L += [f"> **quick run** (`--quick`): N = {res['config']['n']}, S4 statue only, 50 warm probes, no S8c.",
              ""]
    L += ["## Environment", "", env_block(res), "", "## Fairness rules", "", FAIRNESS, ""]
    L += ["## Hypotheses", "", table(["Id", "Verdict", "Evidence", "Values", "Rule"],
                                     [[h["id"], f"**{h['result']}**", f"`{h['evidence']}`",
                                       json.dumps(h["values"], default=str)[:220], h["rule"]]
                                      for h in res["hypotheses"]]), ""]
    for S in res["scenarios"]:
        L += [f"## {S['id']}: {S['title']}", ""]
        sid = S["id"]
        parts = (sec_s2(S) if sid == "S2" else sec_s4(S) if sid == "S4" else sec_s6(S) if sid == "S6"
                 else sec_s7(S) if sid == "S7" else sec_s8bc(S) if sid in ("S8b", "S8c") else sec_generic(S))
        L += [p for x in parts if x for p in (x, "")]
        if S.get("notes"):
            L += [f"- {n}" for n in S["notes"]] + [""]
        mine = [f for f in chart_files if f.name.startswith(sid + "_") and "1200x675" in f.name]
        L += [f"![{f.stem}](charts/{f.name})" for f in mine] + ([""] if mine else [])
    L += ["## Capability matrix", "", table(["Capability", "Plumb", "Official"],
                                            [[c["capability"], c["plumb"], c["official"]]
                                             for c in res["capability_matrix"]]), ""]
    L += ["## Where the official server wins or ties", "", wins_or_ties(res), ""]
    cav = ["Cold means a fresh process with a warm OS file cache.",
           "Process-tree RSS sums working sets, so DLLs shared between processes count more than once; USS and the "
           "kernel's job commit peak are reported next to it.",
           "VRAM is NVML device-used minus a baseline, not per process (WDDM); other apps add noise.",
           f"Every `_for_cli` call pays a refused-connect probe of about {num(res['provenance']['probe_delay_ms']['median'])}"
           " ms before Blender starts; official_cli rows appear raw and probe-adjusted.",
           "Plumb writes a .blend snapshot per commit; disk numbers include them (H11). \"Disk writes\" polls the "
           "run's work directory at 10 Hz: every new or rewritten .blend counts its full size (a file saved in "
           "place 12 times counts 12 times), other files count their growth, Blender's `@` temp files and "
           "`.blendN` backups are skipped. \"Job writes\" is the Job Object's WriteTransferCount, every byte "
           "written (files, pipes and sockets).",
           "official_cli runs through the disclosed stdin shim: as shipped, `_for_cli` deadlocks on Windows over "
           "stdio."]
    if res["config"]["fixture_seed"] < 10:
        cav.append("Fixture seed is a dev seed (1-9): these results belong in an appendix, not the headline run.")
    for f in res.get("failed_runs") or []:
        cav.append(f"Failed: {f['scenario']} {f['case']} {f['system']} rep {f['rep']}: {f['error'][:200]}")
    L += ["## Caveats", ""] + [f"- {c}" for c in cav] + [""]
    raws = ["raw/runs.jsonl"] + [f"raw/{S['id']}_{s}_{kind}.csv" for S in res["scenarios"] for s in SYS
                                 for kind in ("calls", "mem") if (run_dir / f"raw/{S['id']}_{s}_{kind}.csv").exists()]
    L += ["## Raw data", ""] + [f"- [{r}]({r})" for r in raws] + ["- [env/](env/) (pip freezes, doctor.json, "
                                                                   "power state, top processes, nvidia-smi)", ""]
    return "\n".join(L)


# --------------------------------------------------------------------------- --compare (PLAN 4.5 gate)

TIME_KEYS = {"wall_s": 1000.0, "call_ms": 1.0, "cold_start_ms": 1.0, "datablock_probe_ms": 1.0, "exec_probe_ms": 1.0,
             "medium_call_ms": 1.0, "cached_objects_ms": 1.0, "wall_ms": 1.0, "recovery_ms": 1.0,
             "detection_ms": 1.0}
EXACT_KEYS = ("score", "recall", "precision", "clean_control_false_positives", "caught_pre_exec_rate",
              "scene_intact_rate", "control_false_positive_rate", "state_recovered", "passed_all")


def flat(node, path=""):
    """{path: (kind, value)}: medians of time metrics (in ms) and exact correctness values."""
    out = {}
    if isinstance(node, dict):
        for k, v in node.items():
            p = f"{path}.{k}" if path else k
            if k in ("samples", "rows", "scores", "breakdown", "failed_runs", "notes", "images"):
                continue
            if k in TIME_KEYS and isinstance(v, dict) and ("median" in v or "p50" in v):
                m = v.get("median", v.get("p50"))
                if m is not None:
                    out[p] = ("time", m * TIME_KEYS[k])
            elif k in EXACT_KEYS and not isinstance(v, dict):
                out[p] = ("exact", v)
            else:
                out.update(flat(v, p))
    elif isinstance(node, list) and all(isinstance(x, dict) and "id" in x for x in node):
        for x in node:
            out.update(flat(x, f"{path}.{x['id']}" if path else x["id"]))
    return out


def compare(a_dir, b_dir):
    A = json.loads((Path(a_dir) / "benchmark_results.json").read_text(encoding="utf-8"))
    B = json.loads((Path(b_dir) / "benchmark_results.json").read_text(encoding="utf-8"))
    fa, fb = flat(A["scenarios"]), flat(B["scenarios"])
    fails, checked = [], 0
    for p in sorted(set(fa) | set(fb)):
        if p not in fa or p not in fb:
            fails.append(f"{p}: only in {'A' if p in fa else 'B'}")
            continue
        (kind, x), (_, y) = fa[p], fb[p]
        checked += 1
        if kind == "time":
            tol = max(0.15 * max(abs(x), abs(y)), 5.0)
            if abs(x - y) > tol:
                fails.append(f"{p}: {x:.1f} ms vs {y:.1f} ms (|d| {abs(x - y):.1f} > {tol:.1f})")
        elif x != y:
            fails.append(f"{p}: {x!r} vs {y!r} (correctness must match exactly)")
    print(f"compared {checked} metrics: {len(fails)} outside the gate max(15%, 5 ms) / exact correctness")
    for f in fails:
        print("  " + f)
    return 0 if not fails else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir", nargs="?")
    ap.add_argument("--compare", nargs=2, metavar=("DIR_A", "DIR_B"))
    args = ap.parse_args()
    if args.compare:
        return compare(*args.compare)
    if not args.run_dir:
        ap.error("give a run directory or --compare A B")
    run = Path(args.run_dir)
    res_path = run / "benchmark_results.json"
    res = json.loads(res_path.read_text(encoding="utf-8"))
    files = charts(res, run / "charts")
    res["artifacts"]["charts"] = [{"path": f.relative_to(run).as_posix(), "blake2b": blake2b(f),
                                   "bytes": f.stat().st_size} for f in files]
    res_path.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    (run / "COMPARISON.md").write_text(comparison(res, files, run), encoding="utf-8")
    print(f"wrote {run / 'COMPARISON.md'} and {len(files)} charts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
