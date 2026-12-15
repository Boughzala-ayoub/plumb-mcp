"""Demo video from one benchmark run (PLAN 5): 1920x1080, 30 fps, H.264, about 87 s.

    .venv\\Scripts\\python demo\\build_demo_video.py --results bench\\results\\bench_v1 --out demo\\out\\plumb_vs_official.mp4

Refuses to run unless the checker passed, every artifact matches its BLAKE2b, and turntables/meta.json (written by
bench/render_assets.py) points at the hashed meshes. Every number on screen comes from `Segment.num`, which logs the
JSON path and value. `Canvas.text` raises on any digit that num didn't produce and that isn't a declared name such as
"S1a", so a hand-typed result can't reach a frame. The log is <out dir>/video_sources.json; <out dir>/stills/ has one
PNG per segment. `--stills-only` skips the encode.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

import imageio_ffmpeg
from matplotlib import font_manager
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.render_assets import FRAMES, MESHES, GateError, check_hash, verify_run  # noqa: E402
from bench.report import COLOR, blake2b  # noqa: E402

W, H, FPS, FADE = 1920, 1080, 30, 10  # FADE: frames of crossfade into each segment
BG, PANEL, LINE, INK, INK2, BAD = "#111d2a", "#1b2b3c", "#34485d", "#f3f7fb", "#afbfce", "#ff7b72"
M = 80  # page margin
RACE_SPEED = 8  # playback factor of the S1 race
RESULTS = "benchmark_results.json"
WARM, CLI = "official_warm", "official_cli"


# --------------------------------------------------------------------------- integrity gates

def verify_turntables(results, res):
    """-> turntables/meta.json, or GateError unless it shows this run's hashed meshes and no frame changed since."""
    path = results / "turntables" / "meta.json"
    if not path.is_file():
        raise GateError("no turntables/meta.json; run bench/render_assets.py first")
    meta = json.loads(path.read_text(encoding="utf-8"))
    if meta.get("run_id") != res["run_id"]:
        raise GateError("turntables/meta.json is from another run")
    meshes = {a["path"]: a["blake2b"] for a in res["artifacts"]["meshes"]}
    for sysn, rel in MESHES.items():
        tt = meta["turntables"].get(sysn) or {}
        mesh = tt.get("mesh", {})
        if mesh.get("path") != rel or rel not in meshes or mesh.get("blake2b") != meshes[rel]:
            raise GateError(f"turntable mesh hash for {sysn} doesn't match artifacts.meshes")
        if len(tt["frames"]) != FRAMES:
            raise GateError(f"{sysn} turntable has {len(tt['frames'])} frames, expected {FRAMES}")
        for f in tt["frames"]:
            check_hash(results, f["path"], f["blake2b"])
    messy = meta["messy_preview"]
    check_hash(results, messy["mesh"]["path"], messy["mesh"]["blake2b"])
    for im in messy["images"].values():
        check_hash(results, im["path"], im["blake2b"])
    return meta


# --------------------------------------------------------------------------- numbers

class Book:
    """The run's JSON files, addressed as `path` (benchmark_results.json) or `file::path`."""

    def __init__(self, results):
        self.results, self.docs, self.hashes = Path(results), {}, {}

    def doc(self, name):
        if name not in self.docs:
            p = self.results / name
            text = p.read_text(encoding="utf-8")
            self.docs[name] = [json.loads(x) for x in text.splitlines()] if p.suffix == ".jsonl" else json.loads(text)
            self.hashes[name] = blake2b(p)
        return self.docs[name]

    def get(self, ref):
        """`S1a.systems.plumb.wall_s.median`. List items go by id or index, `#len` counts, and a JSON string is
        parsed when the path goes into it."""
        name, _, path = ref.rpartition("::")
        node = self.doc(name or RESULTS)
        if not name and isinstance(node, dict):
            node = {**node, **{s["id"]: s for s in node["scenarios"]}}
        try:
            for key in path.split("."):
                if key == "#len":
                    return len(node)
                if isinstance(node, str):
                    node = json.loads(node)
                if isinstance(node, list):
                    node = next((x for x in node if isinstance(x, dict) and x.get("id") == key), None) or node[int(key)]
                else:
                    node = node[key]
        except (KeyError, IndexError, ValueError, TypeError) as e:
            raise GateError(f"this run has no {ref} (the video needs a full run, not --quick)") from e
        return node


DIGITS = re.compile(r"\d[\d.,:\-]*\d|\d")


class Segment:
    """One storyboard segment's audit log: the numbers, names and files its frames use."""

    def __init__(self, sid, book, hashes):
        self.id, self.book, self.hashes = sid, book, hashes
        self.numbers, self.artifacts, self.names = [], {}, set()
        self.tokens, self.allowed = set(), []

    def num(self, ref, fmt="{}", calc=None):
        """The only way a number reaches the screen. `ref` is a path or a tuple of paths; `calc` is an expression
        over a, b, c (the values in order). fmt=None returns the raw value, for bar lengths."""
        refs = (ref,) if isinstance(ref, str) else tuple(ref)
        vals = [self.book.get(r) for r in refs]
        v = eval(calc, {"__builtins__": {}}, dict(zip("abc", vals))) if calc else vals[0]  # noqa: S307 (our strings)
        text = None if fmt is None else fmt.format(v)
        entry = {"paths": list(refs), "values": vals, "text": text}
        if calc:
            entry["calc"] = calc
        if entry not in self.numbers:
            self.numbers.append(entry)
        if text is None:
            return v
        self.tokens |= set(DIGITS.findall(text))
        return text

    def name(self, *labels):
        """Declare names that contain digits and aren't results: scenario ids, step labels."""
        self.allowed += labels

    def claim(self, caption, refs, calc):
        """A caption that states a verdict in words. Refuses the run if its data no longer says so."""
        if not self.num(refs, None, calc):
            raise GateError(f"{self.id}: this run doesn't support {caption!r}: {self.numbers[-1]['values']}")

    def check(self, text, names=()):
        rest = text
        for n in sorted((*self.allowed, *names), key=len, reverse=True):
            rest, hits = re.subn(rf"(?<!\w){re.escape(n)}(?!\w)", " ", rest)
            if hits:
                self.names.add(n)
        loose = [t for t in DIGITS.findall(rest) if t not in self.tokens]
        if loose:
            raise ValueError(f"{self.id}: {loose} in {text!r} did not come from num()")

    def file(self, rel, want=None, **extra):
        """Log a file this segment shows; the gate has already checked its hash."""
        self.artifacts[rel] = {"path": rel, "blake2b": want or self.hashes[rel], **extra}

    def image(self, rel, want=None, crop=None):
        self.file(rel, want, **({"crop": crop} if crop else {}))
        im = Image.open(self.book.results / rel).convert("RGB")
        return im.crop(crop) if crop else im


# --------------------------------------------------------------------------- drawing

_FONTS = {}


def font(size, bold=False, mono=False):
    key = (size, bold, mono)
    if key not in _FONTS:
        prop = font_manager.FontProperties(family="DejaVu Sans Mono" if mono else "DejaVu Sans",
                                           weight="bold" if bold else "normal")
        _FONTS[key] = ImageFont.truetype(font_manager.findfont(prop, fallback_to_default=False), size)
    return _FONTS[key]


class Canvas:
    """1920x1080 coordinates. A fresh canvas draws at 2x and is reduced; one over a `base` frame draws at 1x."""

    def __init__(self, seg, base=None):
        self.seg, self.k = seg, 1 if base else 2
        self.im = base.copy() if base else Image.new("RGB", (W * 2, H * 2), BG)
        self.d = ImageDraw.Draw(self.im)

    def text(self, x, y, s, size=34, fill=INK, bold=False, mono=False, anchor="lm", maxw=None, names=()):
        """Draws one line and returns its right edge. Raises if it would leave the page or pass `maxw`."""
        self.seg.check(s, names)
        f, k = font(size * self.k, bold, mono), self.k
        x0, _, x1, _ = self.d.textbbox((x * k, y * k), s, font=f, anchor=anchor)
        if x0 < 0 or x1 > (W - 40) * k or (maxw and x1 - x0 > maxw * k):
            raise ValueError(f"{self.seg.id}: {s!r} is {(x1 - x0) / k:.0f}px wide at x={x}, limit {maxw}")
        self.d.text((x * k, y * k), s, font=f, fill=fill, anchor=anchor)
        return x1 / k

    def para(self, x, y, s, size=34, maxw=600, lh=1.36, **kw):
        line, k = "", self.k
        f = font(size * k, kw.get("bold", False), kw.get("mono", False))
        for word in s.split() + [None]:
            trial = f"{line} {word}".strip() if word else None
            if trial and f.getlength(trial) <= maxw * k:
                line = trial
                continue
            self.text(x, y, line, size, maxw=maxw, **kw)
            line, y = word, y + size * lh
        return y

    def box(self, x, y, w, h, fill=PANEL, r=14, outline=None, width=2):
        k = self.k
        self.d.rounded_rectangle([x * k, y * k, (x + w) * k - 1, (y + h) * k - 1], r * k, fill, outline, width * k)

    def line(self, pts, fill=INK2, width=3):
        self.d.line([(a * self.k, b * self.k) for a, b in pts], fill, width * self.k, joint="curve")

    def arrow(self, pts, fill=INK2, width=3, head=12):
        self.line(pts, fill, width)
        (x0, y0), (x1, y1) = pts[-2:]
        n = max(((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5, 1)
        ux, uy = (x1 - x0) / n * head, (y1 - y0) / n * head
        self.d.polygon([(a * self.k, b * self.k) for a, b in
                        ((x1, y1), (x1 - ux * 1.3 - uy, y1 - uy * 1.3 + ux), (x1 - ux * 1.3 + uy, y1 - uy * 1.3 - ux))],
                       fill)

    def dot(self, x, y, r, fill, outline=None, width=4):
        k = self.k
        self.d.ellipse([(x - r) * k, (y - r) * k, (x + r) * k, (y + r) * k], fill, outline, width * k)

    def paste(self, im, x, y, w=None, h=None):
        size = ((w or im.width) * self.k, (h or im.height) * self.k)
        self.im.paste(im if im.size == size else im.resize(size, Image.LANCZOS), (x * self.k, y * self.k))

    def system(self, x, y, sysn, size=34, label=None):
        """The colour chip and name that mean the same system in every segment."""
        c = round(size * 0.7)
        self.box(x, y - c / 2, c, c, COLOR[sysn], r=5)
        return self.text(x + c + 14, y, label or ("Plumb" if sysn == "plumb" else sysn), size, bold=True)

    def head(self, title, sub=None):
        self.text(M, 72, title, 56, bold=True)
        if sub:
            self.text(M, 134, sub, 34, INK2)

    def foot(self):
        n = self.seg.num
        self.line([(M, 1018), (W - M, 1018)], LINE, 1)
        self.text(M, 1046, f"source: benchmark_results.json | run {n('run_id')} | N={n('config.n')} | Blender "
                  f"{n('provenance.blender.version')} | seed {n('provenance.fixture_seed')}", 24, INK2, mono=True)

    def done(self):
        return self.im.reduce(2) if self.k == 2 else self.im


def ease(t):
    t = min(max(t, 0.0), 1.0)
    return t * t * (3 - 2 * t)


# --------------------------------------------------------------------------- segments
# Each takes its Segment and returns (frame(t) -> Image, time of the still). Same image object = same encoded bytes.

def title(s):
    n, c = s.num, Canvas(s)
    c.box(M, 190, 12, 250, COLOR["plumb"], r=6)
    c.text(M + 50, 250, "Plumb vs Official", 104, bold=True)
    c.text(M + 50, 380, "Blender Lab MCP", 104, bold=True)
    c.text(M + 50, 500, f"Same laptop, same Blender {n('provenance.blender.version')}, same MCP client.", 40, INK2)
    tiles = ((n("raw/runs.jsonl::#len"), "runs"), (n("failed_runs.#len"), "failed runs"),
             (n("orphans_total"), "orphans at exit"), (n("config.n"), "repeats (N)"),
             (n("provenance.fixture_seed"), "held-out seed"))
    w = (W - 2 * M - 4 * 24) / 5
    for i, (v, lab) in enumerate(tiles):
        x = M + i * (w + 24)
        c.box(x, 600, w, 190)
        c.text(x + 28, 670, v, 72, bold=True)
        c.text(x + 28, 748, lab, 32, INK2, maxw=w - 40)
    cpu = n("provenance.machine.cpu", calc="a.split(') ')[-1]")
    gpu = n("provenance.machine.gpu", calc="a.split('GeForce ')[-1].replace(' GPU', '')")
    win = n("provenance.machine.os", calc="a.split(' Core')[0]")
    c.text(M, 870, f"Intel {cpu}, {n('provenance.machine.ram_gb', '{:.0f}')} GB RAM, {gpu}, {win}", 36)
    c.text(M, 930, f"Benchmark tag {n('provenance.traces_tag')}, run {n('run_id')}", 36, INK2)
    c.foot()
    im = c.done()
    return lambda t: im, 2.5


def architecture(s):
    n, c = s.num, Canvas(s)
    c.head("Three systems, one Blender build", "All three speak MCP over stdio to the same benchmark client.")
    probe = n("provenance.probe_delay_ms.median", "{:.2f} s", "a / 1000")
    lanes = ((CLI, [("blender-mcp server", None), ("probe for a live add-on", f"{probe}, refused"),
                    ("cold blender.exe", "a new one for every call")],
              "Hangs on Windows over stdio as shipped. Benchmarked through a disclosed stdin shim."),
             (WARM, [("blender-mcp server", None), ("add-on TCP bridge", "inside Blender"),
                     ("blender.exe, always on", "you start it, you restart it")],
              "Fast calls. If that Blender dies, unsaved work goes with it."),
             ("plumb", [("plumb-mcp server", None), ("warm Blender worker", "starts and restarts itself"),
                        ("native mesh helper", "own process, no Blender")],
              "Every edit is a revision snapshot, so a crash or a bad edit rolls back."))
    w, gap = 560, 40
    for i, (sysn, boxes, note) in enumerate(lanes):
        x = M + i * (w + gap)
        c.box(x, 190, w, 800)
        c.box(x, 190, w, 10, COLOR[sysn], r=5)
        c.system(x + 32, 250, sysn, 40)
        ys = (310, 468, 626)
        for j, (a, b) in enumerate(boxes):
            c.box(x + 32, ys[j], w - 64, 118, "#26394d", outline=COLOR[sysn])
            c.text(x + 52, ys[j] + (59 if not b else 38), a, 34, bold=True, maxw=w - 84)
            if b:
                c.text(x + 52, ys[j] + 84, b, 32, INK2, maxw=w - 84)
        mid = x + w / 2
        c.arrow([(mid, 428), (mid, 466)])
        if sysn == "plumb":  # the helper hangs off the server, not off the Blender worker
            c.arrow([(x + 34, 369), (x + 14, 369), (x + 14, 685), (x + 30, 685)])
        else:
            c.arrow([(mid, 586), (mid, 624)])
        c.para(x + 32, 800, note, 34, w - 64)
    c.foot()
    im = c.done()
    return lambda t: im, 4.0


def race_seconds(median, t):
    """Benchmark seconds a bar shows after t seconds of race: real time x RACE_SPEED, stopped at its median."""
    return min(median, max(t, 0.0) * RACE_SPEED)


def s1_race(s):
    s.name("S1", "S1a", "S1b", "95% CI", f"{RACE_SPEED}×")
    n, c = s.num, Canvas(s)
    X0, RX, TH, LEAD = 430, 1400, 34, 0.8
    c.head("S1: build a room, call by call", "Bar length is the median wall time. Both races share one time axis.")
    c.box(W - M - 470, 44, 470, 60, PANEL, r=30)
    c.text(W - M - 235, 74, f"playback {RACE_SPEED}× real time", 32, bold=True, anchor="mm")
    blocks = []
    longest = n(f"S1a.systems.{CLI}.wall_s.median", None)
    px = 730 / longest
    for sid, y0, what in (("S1a", 200, "each edit followed by a query"), ("S1b", 612, "edits only")):
        c.text(M, y0 + 24, f"{sid}: {n(f'{sid}.systems.plumb.tool_calls')} calls, {what}", 38, bold=True)
        c.text(RX, y0 + 24, "Plumb speedup, 95% CI", 32, INK2)
        rows = []
        for j, sysn in enumerate(("plumb", WARM, CLI)):
            y, p = y0 + 96 + j * 84, f"{sid}.systems.{sysn}.wall_s.median"
            c.system(M, y, sysn)
            med = n(p, None)
            rows.append([y, sysn, med, n(p, "{:.1f} s" if med > 10 else "{:.2f} s"), None, []])
            if sysn != "plumb":
                r = f"{sid}.ratios.{sysn}/plumb"
                f = "{:.0f}" if med > 10 else "{:.2f}"
                rows[-1][5] = [(y, n(f"{r}.median_ratio", f + "×"),
                                f"{n(f'{r}.ci95.0', f)} to {n(f'{r}.ci95.1', f)}")]
        adj = n(f"{sid}.systems.{CLI}.probe_adjusted.wall_s.median", None)
        r = f"{sid}.ratios.official_cli_probe_adjusted/plumb"
        y = rows[-1][0]
        rows[-1][4] = adj
        rows[-1][5].append((y + 54, n(f"{r}.median_ratio", "{:.1f}×"),
                            f"{n(f'{r}.ci95.0', '{:.1f}')} to {n(f'{r}.ci95.1', '{:.1f}')}"))
        adj_text = n(f"{sid}.systems.{CLI}.probe_adjusted.wall_s.median", "{:.1f} s")
        blocks.append((rows, f"{adj_text} without the refused-connect probe (dark)"))
        c.line([(X0, y0 + 62), (X0, y + 26)], LINE, 2)
    s.claim("official_warm is ahead only in S1b", tuple(f"{i}.ratios.{WARM}/plumb.median_ratio" for i in ("S1a", "S1b")),
            "a >= 1 > b")
    s.claim("but the CI includes parity", f"S1b.ratios.{WARM}/plumb.ci95.1", "a >= 1")
    c.line([(M, 592), (W - M, 592)], LINE, 1)
    c.foot()
    base = c.done()

    def draw(t):
        o = Canvas(s, base)
        for rows, adj_text in blocks:
            for y, sysn, med, label, adj, ratios in rows:
                shown = race_seconds(med, t - LEAD)
                x1 = X0 + shown * px
                o.d.rectangle([X0, y - TH / 2, max(x1, X0 + 1), y + TH / 2], COLOR[sysn])
                if adj and (shown - adj) * px > 2:  # the share of the bar that is the probe, not the work
                    o.d.rectangle([X0 + adj * px + 2, y - TH / 2, x1, y + TH / 2], "#0b5a4c")
                if shown >= med:
                    o.text(x1 + 14, y, label, 36, bold=True)
                    if adj:
                        o.text(X0, y + 54, adj_text, 32, INK2)
                    for ry, v, ci in ratios:
                        ahead = float(v[:-1]) < 1
                        o.text(RX, ry, v, 36, bold=True)
                        o.text(RX + 130, ry, ci, 32, INK2)
                        if ahead:
                            o.text(RX, ry - 92, f"{WARM} is ahead,", 32, "#ffb27d")
                            o.text(RX, ry - 50, "but the CI includes parity", 32, "#ffb27d")
        return o.done()
    end = LEAD + longest / RACE_SPEED
    final = draw(end + 1)
    return lambda t: final if t > end else draw(t), 11.5


def s2_verify(s):
    s.name("S2")
    n, c = s.num, Canvas(s)
    c.head("S2: find geometry defects, then fix them",
           "Isometric row of Plumb's contact sheet. Recall is one pass over all S2 fixtures.")
    crop = (0, 1636, 1536, 2048)  # isometric row, first three passes of the 4-view, 5-pass sheet
    before, after = (s.image(f"artifacts/contact_sheets/S2_{k}_plumb.png", crop=crop).resize((W - 2 * M, 472),
                                                                                            Image.LANCZOS)
                     for k in ("prefix", "postfix"))
    classes = n("S2.systems.plumb.per_class.#len")
    covered = n(f"S2.systems.{WARM}.covered_classes.#len")
    pct = "{:.0%}"
    run = next(i for i, r in enumerate(s.book.doc("raw/runs.jsonl"))
               if (r["scenario"], r["system"], r["case"], r["rep"]) == ("S2", "plumb", "autofix", 0))
    found, fixed = (n(f"raw/runs.jsonl::{run}.extra.{k}") for k in ("found", "applied"))
    s.claim("only the asymmetry is left", tuple(f"raw/runs.jsonl::{run}.extra.{k}" for k in ("found", "applied")), "a - b == 1")
    cards = (("plumb", "Plumb verify (built in)", n("S2.systems.plumb.recall", pct),
              n("S2.systems.plumb.clean_control_false_positives"), n("S2.systems.plumb.correctness.score", "{:.2f}"),
              f"All {classes} classes, inset supports and floating groups. Here it finds {found} and fixes {fixed}. "
              f"Asymmetry is report-only. Took {n('S2.systems.plumb.wall_s.median', '{:.2f} s')}."),
             (WARM, "official_warm + our bpy script", n(f"S2.systems.{WARM}.recall", "{:.1%}"),
              n(f"S2.systems.{WARM}.clean_control_false_positives"), n(f"S2.systems.{WARM}.correctness.score", "{:.3f}"),
              f"No built-in check exists. Our script covers {covered} of {classes} classes, in "
              f"{n(f'S2.systems.{WARM}.wall_s.median', '{:.2f} s')}."))
    w = (W - 2 * M - 40) / 2
    for i, (sysn, name, recall, fp, sc, note) in enumerate(cards):
        x = M + i * (w + 40)
        c.box(x, 672, w, 332)
        c.box(x, 672, 10, 332, COLOR[sysn], r=5)
        c.system(x + 36, 710, sysn, 36, name)
        for j, (v, lab) in enumerate(((recall, "recall"), (fp, "false positives"), (sc, "checker score"))):
            c.text(x + 36 + j * 275, 776, v, 56, bold=True)
            c.text(x + 36 + j * 275, 826, lab, 32, INK2)
        c.para(x + 36, 882, note, 32, w - 60, lh=1.3)
    c.foot()
    base = c.done()
    frames = []
    for im, cap in ((before, "before: what verify found, with measurements"),
                    (after, "after autofix: only the asymmetry is left (no marker on this sheet)")):
        o = Canvas(s, base)
        o.paste(im, M, 176)
        o.box(M + 20, 594, font(32, True).getlength(cap) + 48, 54, "#0b131c", r=10)
        o.text(M + 44, 621, cap, 32, bold=True)
        frames.append(o.done())

    def frame(t):
        a = ease((t - 6.0) / 1.5)
        return frames[0] if a == 0 else frames[1] if a == 1 else Image.blend(*frames, a)
    return frame, 4.0


def s3_s8(s):
    s.name("S3", "S8", "step 8", "step 11")
    n = s.num
    at5 = n("S8b.notes.0", calc="a.split(' at ')[1].split(' and ')[0]")
    at60 = n("S8b.notes.0", calc="a.split(' and ')[1].split(' after')[0]")
    rec = {k: n(f"S3.systems.{k}.recovery_ms.median", "{:,.1f} ms" if k != CLI else "{:.1f} s",
                None if k != CLI else "a / 1000") for k in ("plumb", WARM, CLI)}
    every = ("plumb", WARM, CLI)
    s.claim("All restore step 8 exactly", tuple(f"S3.systems.{k}.correctness.assertions.exact_restore" for k in every), "a and b and c")
    s.claim("official_cli's rollback ran once", f"S3.systems.{CLI}.recovery_ms.n", "a == 1")
    s.claim("usable again, still wedged, usable again", tuple(f"S8c.systems.{k}.usable_after" for k in every), "a and not b and c")
    s.claim("never saved; saved per call", tuple(f"S8a.systems.{k}.state_recovered" for k in (WARM, CLI)), "a == 0 and b == 1")
    s.claim("0 orphans, 1 orphan", tuple(f"S8b.systems.{k}.orphans_5s.#len" for k in ("plumb", CLI)), "a == 0 and b == 1")
    rows = (("Blender killed", "mid-session",
             (f"{n('S8a.systems.plumb.state_recovered', '{:.0%}')} of scene back", f"in {n('S8a.systems.plumb.recovery_ms.median', '{:.0f} ms')}"),
             (f"{n(f'S8a.systems.{WARM}.state_recovered', '{:.0%}')} back (never saved)", f"relaunch {n(f'S8a.systems.{WARM}.recovery_ms.median', '{:.0f} ms')}"),
             (f"{n(f'S8a.systems.{CLI}.state_recovered', '{:.0%}')}, saved per call", "no resident Blender")),
            ("Infinite loop", "in a script",
             ("usable again", f"after {n('S8c.systems.plumb.time_to_error_ms', '{:.1f} s', 'a / 1000')}"),
             ("still wedged", f"after {n(f'S8c.systems.{WARM}.time_to_error_ms', '{:.0f} s', 'a / 1000')}"),
             ("usable again", f"after {n(f'S8c.systems.{CLI}.time_to_error_ms', '{:.0f} s', 'a / 1000')}")),
            ("MCP server killed", "during a call",
             (f"{n('S8b.systems.plumb.orphans_5s.#len')} orphans", f"{at5} after the kill"),
             ("N/A", "you launch Blender"),
             (f"{n(f'S8b.systems.{CLI}.orphans_5s.#len')} orphan at {at5}", f"{n(f'S8b.systems.{CLI}.orphans_60s.#len')} at {at60}")))

    def stage(k):
        """k nodes of the history, then the rollback (12) and the branch (13)."""
        c = Canvas(s)
        c.head("S3 and S8: undo a bad edit, survive a crash")
        x, y, dx = M + 40, 236, 104
        for i in range(1, min(k, 11) + 1):
            cx = x + (i - 1) * dx
            if i > 1:
                c.line([(cx - dx + 24, y), (cx - 24, y)], BAD if i == 11 else COLOR["plumb"], 5)
            c.dot(cx, y, 25, BAD if i == 11 else COLOR["plumb"])
            c.text(cx, y, str(i), 26, "#111d2a" if i == 11 else INK, bold=True, anchor="mm", names=(str(i),))
        x8, x11 = x + 7 * dx, x + 10 * dx
        if k >= 11:
            c.text(x11 + 44, y, "step 11 wrecks the table", 32, BAD, bold=True)
        if k >= 12:
            c.arrow([(x11, y - 32), (x11, y - 72), (x8, y - 72), (x8, y - 32)], INK, 4)
            c.text(x11 + 44, y - 72, "rev_checkout back to step 8", 32)
        if k >= 13:
            c.line([(x8, y + 27), (x8, y + 76), (x8 + 86, y + 76)], INK2, 5)
            c.dot(x8 + 108, y + 76, 22, INK2)
            c.text(x8 + 152, y + 76, "branch: dark", 32, INK2, bold=True)
        c.text(M, 386, "Rollback:", 34, bold=True)
        px = 290
        for sysn in ("plumb", WARM, CLI):
            e = c.system(px, 386, sysn)
            px = c.text(e + 16, 386, rec[sysn], 34) + 48
        c.text(M, 432, "All restore step 8 exactly (checker). official_cli's rollback, the loop and the server kill ran once each.", 32, INK2)
        xs, top = (M, 470, 950, 1430), 480
        c.box(M - 20, top, W - 2 * M + 40, 520)
        for sysn, cx in zip(("plumb", WARM, CLI), xs[1:]):
            c.system(cx, top + 44, sysn)
        for j, (a, b, *cells) in enumerate(rows):
            ry = top + 86 + j * 144
            c.line([(M, ry), (W - M, ry)], LINE, 2)
            c.text(M, ry + 48, a, 34, bold=True, maxw=370)
            c.text(M, ry + 94, b, 32, INK2)
            for cx, (l1, l2), sysn in zip(xs[1:], cells, ("plumb", WARM, CLI)):
                bad = sysn == WARM and j < 2 or sysn == CLI and j == 2
                c.text(cx, ry + 48, l1, 34, BAD if bad else INK, bold=True, maxw=465)
                c.text(cx, ry + 94, l2, 32, INK2, maxw=465)
        c.foot()
        return c.done()
    ims = {k: stage(k) for k in range(1, 14)}

    def frame(t):
        return ims[13 if t > 3.6 else 12 if t > 2.8 else 11 if t > 2.0 else min(10, 1 + int(max(t - 0.3, 0) / 0.15))]
    return frame, 7.0


def s4_mesh(s, meta):
    s.name("S4")
    n = s.num
    dmg = "fixtures/s4/statue.json::damage_meta."
    c = Canvas(s)
    c.head("S4: clean up a damaged AI-style mesh",
           f"Input: {n(dmg + 'messy_tris', '{:,}')} loose triangles that share no vertices.")
    img = meta["messy_preview"]["images"]
    s.file(meta["messy_preview"]["mesh"]["path"], meta["messy_preview"]["mesh"]["blake2b"])
    z = meta["size"][0]  # contact sheet cell: clay, wire, normal left to right, pass label in the top 40 px
    shots = (("full", (100, 100, z - 100, z - 100), f"{n(dmg + 'debris_islands')} floating debris islands"),
             ("close", (z + 40, 60, 2 * z - 40, z - 20), f"{n(dmg + 'deleted_faces', '{:,}')} faces missing"),
             ("close", (2 * z + 40, 60, 3 * z - 40, z - 20), f"{n(dmg + 'flipped_faces', '{:,}')} faces flipped"))
    for i, (key, crop, cap) in enumerate(shots):
        x = M + i * 600
        c.paste(s.image(img[key]["path"], img[key]["blake2b"], crop), x, 190, 560, 560)
        c.text(x, 800, cap, 36, bold=True, maxw=560)
        c.text(x, 850, ("clay pass", "wire pass, close up", "normal pass, specks face inward")[i], 32, INK2, maxw=580)
    c.text(M, 940, "Target: watertight, outward normals, no debris, clean UVs, at most "
           f"{n('fixtures/s4/statue.json::target_spec.max_tris', '{:,}')} triangles.", 34)
    c.foot()
    messy = c.done()

    c = Canvas(s)
    c.head("S4: both outputs pass the same checks",
           "Same camera, light and material for both. Rendered by Plumb with Cycles.")
    xs = (M, W - M - 800)
    p = {k: f"S4.statue.glb.systems.{k}." for k in ("plumb", WARM)}
    for (sysn, label), x in zip((("plumb", "Plumb, no Blender started"), (WARM, "official_warm, bpy script")), xs):
        s.file(MESHES[sysn])
        c.system(x, 198, sysn, 36, label)
        other = WARM if sysn == "plumb" else "plumb"
        cells = (("wall_s.median", "{:.2f} s", "wall time"), ("peak_rss_mb.median", "{:,.0f} MB", "peak RSS"),
                 ("peak_job_commit_mb.median", "{:,.0f} MB", "peak commit"))
        for j, (key, fmt, lab) in enumerate(cells):
            best = n(p[sysn] + key, None) < n(p[other] + key, None)
            cx = x + j * 272
            c.text(cx, 806, n(p[sysn] + key, fmt), 42, INK if best else INK2, bold=best)
            c.text(cx, 852, lab, 32, INK2)
    a, b = (n(p[k] + "steps_ms.uv_unwrap", "{:,.0f} ms") for k in (WARM, "plumb"))
    c.text(M, 914, f"official_warm wins wall time. UV step: {a} (smart_project) vs {b} (xatlas).", 34,
           bold=True)
    c.text(M, 966, f"Bold is the better value. Triangles out: {n(p['plumb'] + 'tris', '{:,}')} and {n(p[WARM] + 'tris', '{:,}')}. "
           "Plumb: under half the RSS, more commit.", 32, INK2)
    for cap, key, calc in (("official_warm wins wall time", "wall_s.median", "b < a"),
                           ("under half the RSS", "peak_rss_mb.median", "a < b / 2"),
                           ("more commit", "peak_job_commit_mb.median", "a > b"),
                           ("both outputs pass the same checks", "correctness.passed_all", "a and b"),
                           ("Plumb, no Blender started", "blender_spawned", "b and not a")):
        s.claim(cap, (p["plumb"] + key, p[WARM] + key), calc)
    c.foot()
    base = c.done()
    crop = (80, 225, 880, 765)  # the statue stays inside this box through the whole turn
    turns = []
    for i in range(FRAMES):
        o = base.copy()
        for sysn, x in zip(("plumb", WARM), xs):
            f = meta["turntables"][sysn]["frames"][i]
            o.paste(s.image(f["path"], f["blake2b"], crop), (x, 228))
        turns.append(o)
    cut = 4.3

    def frame(t):
        if t < cut:
            return messy
        i = int((t - cut) * 10)  # 10 turntable frames a second: one revolution in 4.8 s
        fr = turns[i % FRAMES]
        a = ease((t - cut) / 0.4)
        return Image.blend(messy, fr, a) if a < 1 else fr
    return frame, 8.0


def s6_stale(s):
    s.name("S6", "A10", "Half A", "Half B")
    n, c = s.num, Canvas(s)
    c.head("S6: catch stale Blender API before it runs",
           f"{n('S6.systems.plumb.snippets')} snippets, each run once. Half B was written blind and sealed until the run.")
    xs = (M, 900, 1240, 1560)
    for x, sysn in zip(xs[1:], ("plumb", WARM, CLI)):
        c.system(x, 196, sysn, 32)
    pre, pct = "caught_pre_exec_rate", "{:.0%}"

    def cell(path, f=pct):
        return n(path, f)
    rows = [(f"Caught before running, {lab}", [cell(f"S6.halves.{h}.systems.{k}.{pre}") for k in ("plumb", WARM, CLI)])
            for h, lab in (("A", "Half A"), ("B", "Half B (blind)"))]
    rows.append(("Scene intact after a failure",
                 [cell("S6.systems.plumb.scene_intact_rate"), cell(f"S6.systems.{WARM}.scene_intact_rate", "{:.1%}"),
                  cell(f"S6.systems.{CLI}.scene_intact_rate")]))
    rows.append(("False alarms on valid code",
                 [cell(f"S6.systems.{k}.control_false_positive_rate") for k in ("plumb", WARM, CLI)]))
    for j, (lab, cells) in enumerate(rows):
        y = 262 + j * 70
        c.line([(M, y - 35), (W - M, y - 35)], LINE, 1)
        c.text(M, y, lab, 36)
        for x, v in zip(xs[1:], cells):
            c.text(x, y, v, 42, bold=True)
    y0 = 516
    c.text(M, y0 + 22, "Same stale snippet, A10:", 36, bold=True)
    code = n("S6.demo_errors.A10.plumb.name", 'bsdf.inputs["{}"].default_value = …')
    c.text(M + 520, y0 + 22, code, 34, INK2, mono=True)
    w, err = (W - 2 * M - 40) / 2, "S6.demo_errors.A10."
    for i, sysn in enumerate(("plumb", WARM)):
        x = M + i * (w + 40)
        c.box(x, y0 + 62, w, 320)
        c.box(x, y0 + 62, 10, 320, COLOR[sysn], r=5)
        note_x = c.system(x + 36, y0 + 104, sysn) + 24
        if i == 0:
            c.text(note_x, y0 + 104, f"stopped in {n(err + 'plumb.diagnostics.lint_ms', '{:.1f} ms')}, nothing ran", 32, INK2)
        else:
            c.text(note_x, y0 + 104, "failed while running", 32, INK2)
    x = M + 36
    c.text(x, y0 + 164, n(err + "plumb.code"), 34, BAD, bold=True, mono=True)
    c.para(x, y0 + 214, n(err + "plumb.message"), 32, w - 60, mono=True,
           fill=INK2)
    c.para(x, y0 + 324, n(err + "plumb.hint"), 34, w - 50, mono=True, bold=True)
    x = M + w + 76
    last = n(f"{err}{WARM}", calc="a.split('\\\\n')[-2]")
    key, _, msg = last.partition(": ")
    c.text(x, y0 + 164, key, 34, BAD, bold=True, mono=True)
    c.para(x, y0 + 214, msg.replace('\\"', '"').strip("'"), 32, w - 60, mono=True, fill=INK2)
    c.text(x, y0 + 324, "no hint", 34, INK2, mono=True)
    c.text(M, 958, "Rates cover removed and renamed API. Counting runtime and context errors too, Plumb stops "
           f"{n('S6.systems.plumb.caught_pre_exec_rate_all_failing', pct)} early.", 32, INK2)
    c.foot()
    im = c.done()
    return lambda t: im, 5.0


def s7_losses(s):
    s.name("S7", "S4", "S1b", "S2", "1M")
    n, c = s.num, Canvas(s)
    c.head("S7: latency, idle memory, and where official wins")
    db = [f"S7.systems.{k}.datablock_probe_ms.p50" for k in ("plumb", WARM)]
    idle = "S7.idle_after_shutdown."
    blocks = (("Datablock query, median", f"{n((db[1], db[0]), '{:.0f}×', 'a / b')} faster", db, "{:.3g} ms"),
              ("Idle RSS after shutdown", f"{n((idle + 'plumb.rss_mb', idle + WARM + '.rss_mb'), '{:.0%}', '1 - a / b')} lower",
               [f"{idle}{k}.rss_mb" for k in ("plumb", WARM)], "{:.3g} MB"),
              ("Idle commit after shutdown", f"{n((idle + 'plumb.commit_mb', idle + WARM + '.commit_mb'), '{:.0%}', '1 - a / b')} lower",
               [f"{idle}{k}.commit_mb" for k in ("plumb", WARM)], "{:.3g} MB"))
    wl = 800
    for i, (lab, gain, paths, fmt) in enumerate(blocks):
        s.claim(f"{lab}: Plumb is {gain}", tuple(paths), "a < b")
        y = 176 + i * 214
        c.text(M, y, lab, 34, bold=True)
        c.text(M + wl, y, gain, 34, bold=True, anchor="rm")
        top = max(n(p, None) for p in paths)
        for j, (p, sysn) in enumerate(zip(paths, ("plumb", WARM))):
            yy = y + 54 + j * 56
            c.system(M, yy, sysn, 32)
            c.box(M + 300, yy - 15, max(340 * n(p, None) / top, 4), 30, COLOR[sysn], r=4)
            c.text(M + 300 + 340 * n(p, None) / top + 14, yy, n(p, fmt), 34, bold=True)
    once = [r["case"] for r in s.book.doc("raw/runs.jsonl") if r["scenario"] == "S7" and r["system"] == "plumb"]
    if (once.count("idle"), once.count("h13")) != (1, 1):
        raise GateError(f"{s.id}: the caption says the idle and 1M-tri figures come from one session each")
    c.para(M, 812, f"For this test Plumb stops Blender after {n('config.plumb_idle_s')} s idle. "  # shipped default: 900 s
           f"The default is longer. The next call takes "
           f"{n('S7.wake_ms.plumb', '{:.0f} ms')}, against {n(f'S7.wake_ms.{WARM}', '{:.0f} ms')} for official_warm. "
           "Idle and 1M-tri figures: one session each.", 34, wl, fill=INK2)

    x, w = 940, W - M - 940
    c.box(x, 150, w, 846)
    c.box(x, 150, w, 10, COLOR[WARM], r=5)
    c.text(x + 36, 206, "Where the official server wins", 42, bold=True)
    c1, c2 = x + 470, x + 700
    c.system(c1 - 52, 268, WARM, 32)
    c.system(c2 + 10, 268, "plumb", 32)
    e, ms = "S7.edit_1m_tri.", "{:,.0f} ms"
    mb = "a / 2**20"
    gui, manual = (next(i for i, r in enumerate(s.book.get("capability_matrix")) if r["capability"].startswith(k))
                   for k in ("GUI viewport", "Blender manual"))
    rows = (("S4 statue, wall time", n(f"S4.statue.glb.systems.{WARM}.wall_s.median", "{:.2f} s"),
             n("S4.statue.glb.systems.plumb.wall_s.median", "{:.2f} s")),
            ("One edit, 1M-tri scene", n(f"{e}{WARM}.wall_ms.median", "{:.1f} ms"), n(f"{e}plumb.wall_ms.median", ms)),
            ("Medium call, median", n(f"S7.systems.{WARM}.medium_call_ms.p50", "{:.1f} ms"),
             n("S7.systems.plumb.medium_call_ms.p50", ms)),
            ("S1b, wall time", n(f"S1b.systems.{WARM}.wall_s.median", "{:.2f} s"),
             n("S1b.systems.plumb.wall_s.median", "{:.2f} s")),
            ("S1b, disk writes", n(f"S1b.systems.{WARM}.disk_bytes_written.median", "{:.2f} MB", mb),
             n("S1b.systems.plumb.disk_bytes_written.median", "{:.1f} MB", mb)),
            ("S2, peak RSS", n(f"S2.systems.{WARM}.peak_rss_mb.median", "{:.0f} MB"),
             n("S2.systems.plumb.peak_rss_mb.median", "{:.0f} MB")),
            *((lab, *(n(f"capability_matrix.{i}.{k}", calc="a.split(' ')[0]") for k in ("official", "plumb")))
              for lab, i in (("GUI viewport tools", gui), ("Blender manual search", manual))))
    for key in ("S4.statue.glb.systems.{}.wall_s.median", e + "{}.wall_ms.median", "S7.systems.{}.medium_call_ms.p50",
                "S1b.systems.{}.wall_s.median", "S1b.systems.{}.disk_bytes_written.median",
                "S2.systems.{}.peak_rss_mb.median"):
        s.claim(f"official_warm wins {key}", (key.format(WARM), key.format("plumb")), "a < b")
    for j, (lab, a, b) in enumerate(rows):
        y = 338 + j * 82
        c.line([(x + 36, y - 41), (x + w - 36, y - 41)], LINE, 1)
        c.text(x + 36, y, lab, 34, maxw=425)
        c.text(c1, y, a, 38, bold=True)
        c.text(c2 + 10, y, b, 38, INK2)
    c.foot()
    im = c.done()
    return lambda t: im, 4.0


def closing(s):
    n, c = s.num, Canvas(s)
    c.head("What you get, and what to keep in mind")
    cap = {r["capability"].split(" (")[0]: i for i, r in enumerate(s.book.get("capability_matrix"))}
    xs = (M, 1130, 1500)
    c.system(xs[1], 150, "plumb", 36)
    c.text(xs[2], 150, "official server", 36, bold=True)
    for j, (lab, key) in enumerate((("Measures and fixes spatial defects", "Spatial verification"),
                                    ("Revisions, rollback, branches", "Revisions, rollback, branches, diff"),
                                    ("Catches stale API before running it", "Stale-API lint before execution"),
                                    ("Cleans meshes without Blender", "Mesh cleanup without starting Blender"),
                                    ("GUI viewport screenshots", "GUI viewport screenshots, jump to editor tab"))):
        y = 226 + j * 78
        c.line([(M, y - 39), (W - M, y - 39)], LINE, 1)
        c.text(M, y, lab, 38)
        for x, side in zip(xs[1:], ("plumb", "official")):
            v = n(f"capability_matrix.{cap[key]}.{side}", calc="a.split(' ')[0]")
            c.text(x, y, v, 38, INK if v == "yes" else INK2, bold=v == "yes")
    c.text(M, 656, "Caveats", 42, bold=True)
    probe = n("provenance.probe_delay_ms.median", "{:.2f} s", "a / 1000")
    for j, line in enumerate(("official_cli only runs here through our stdin shim.",
                              "Cold starts are measured with a warm OS file cache.",
                              f"Windows adds a {probe} probe delay to every official_cli call.")):
        c.dot(M + 10, 716 + j * 54, 6, INK2)
        c.text(M + 36, 716 + j * 54, line, 36, INK2)
    c.box(M, 870, W - 2 * M, 116)
    c.text(M + 36, 928, "plumb-mcp", 48, bold=True, mono=True)
    s.name("GPL-3.0-or-later")
    c.text(M + 340, 928, "open source, GPL-3.0-or-later", 36)
    c.text(W - M - 36, 928, f"raw data: {n('provenance.traces_tag')}", 36, INK2, anchor="rm")
    c.foot()
    im = c.done()
    return lambda t: im, 4.0


# (still name, seconds, builder)
SEGMENTS = (("01_title", 5.0, title), ("02_architecture", 8.0, architecture), ("03_s1_race", 13.0, s1_race),
            ("04_s2_verify_autofix", 14.0, s2_verify), ("05_s3_rollback_s8_crash", 10.0, s3_s8),
            ("06_s4_mesh_cleanup", 13.0, s4_mesh), ("07_s6_stale_api", 9.0, s6_stale),
            ("08_s7_latency_losses", 8.0, s7_losses), ("09_closing", 7.5, closing))


# --------------------------------------------------------------------------- build

def build(results, out, stills_only=False):
    results, out = Path(results).resolve(), Path(out).resolve()
    res = verify_run(results)
    meta = verify_turntables(results, res)
    hashes = {a["path"]: a["blake2b"] for group in res["artifacts"].values() for a in group}
    book, ready = Book(results), []
    for sid, secs, fn in SEGMENTS:  # every refusal happens here, before any old output is touched
        seg = Segment(sid, book, hashes)
        ready.append((sid, secs, seg, *(fn(seg, meta) if fn is s4_mesh else fn(seg))))
    stills = out.parent / "stills"
    stills.mkdir(parents=True, exist_ok=True)
    for old in stills.glob("*.png"):
        old.unlink()
    writer, partial = None, out.with_suffix(".partial.mp4")  # renamed only when the whole build succeeded
    if not stills_only:
        writer = imageio_ffmpeg.write_frames(
            str(partial), (W, H), fps=FPS, codec="libx264", quality=None, pix_fmt_out="yuv420p", macro_block_size=1,
            output_params=["-crf", "18", "-preset", "slow", "-movflags", "+faststart"])
        writer.send(None)
    log, start, prev = {}, 0, None
    for sid, secs, seg, frame, still_t in ready:
        count = round(secs * FPS)
        still = stills / f"{sid}.png"
        frame(still_t).save(still)
        if writer:
            last, data = None, None
            for i in range(count):
                im = frame(i / FPS)
                if prev is not None and i < FADE:
                    im = Image.blend(prev, im, ease((i + 1) / (FADE + 1)))
                if im is not last:
                    last, data = im, im.tobytes()
                writer.send(data)
            prev = last
        log[sid] = {"start_s": round(start / FPS, 3), "end_s": round((start + count) / FPS, 3),
                    "still": f"stills/{still.name}", "still_at_s": round(start / FPS + still_t, 3),
                    "numbers": seg.numbers, "names_with_digits": sorted(seg.names),
                    "artifacts": list(seg.artifacts.values())}
        start += count
        print(f"{sid}: {secs} s, {len(seg.numbers)} numbers, {len(seg.artifacts)} files", flush=True)
    if writer:
        writer.close()
        partial.replace(out)
    sources = {"run_id": res["run_id"], "results": results.name, "built": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "video": {"file": out.name, "size": [W, H], "fps": FPS, "frames": start, "seconds": start / FPS,
                         "s1_race_playback_speed": RACE_SPEED},
               "json_files": [{"path": k, "blake2b": v} for k, v in book.hashes.items()], "segments": log}
    (out.parent / "video_sources.json").write_text(json.dumps(sources, indent=1, ensure_ascii=False), encoding="utf-8")
    return sources


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--results", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--stills-only", action="store_true", help="write stills and video_sources.json, skip the MP4")
    args = ap.parse_args()
    try:
        build(args.results, args.out, args.stills_only)
    except GateError as e:
        sys.exit(f"refusing to build the video: {e}")


if __name__ == "__main__":
    main()
