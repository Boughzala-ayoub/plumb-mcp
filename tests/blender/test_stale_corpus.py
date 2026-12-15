"""S6 stale-API corpus (PLAN 4.4 S6): validity on raw Blender 5.2.5, then Plumb's run_python on every snippet.

Runs every bench/stale_corpus_*.json: half A (builder) here, and half B (Antigravity, written blind to the hint
table) whenever its file exists. Field names are read tolerantly (code|snippet, modern|modern_equivalent,
category wording), because half B's author did not see this file.

Hard failures for every corpus:
- validity on raw 5.2.5: each failing snippet fails (an exception, or the damage its raw_expect names), its modern
  equivalent succeeds, and each control succeeds. A snippet that works on 5.2.5 can't count as stale.
- the S6 gates: >= 90% caught pre-exec in the removed/renamed categories, the scene intact after 100% of failing
  snippets (the worker's live manifest equals HEAD, and HEAD did not move), 0 false positives on the controls.
Corpora marked builder_strict (half A) also hard-fail on each snippet's expected code, pre-exec flag and fix token;
for the others those are recorded as metrics.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from conftest import ROOT, gen_fixtures, ok, record_timing
from plumb_mcp import manifest as M

pytestmark = pytest.mark.blender
TIMINGS3 = ROOT / "bench" / "results" / "phase3_timings.json"
RESULTS = ROOT / "bench" / "results"
CORPORA = sorted((ROOT / "bench").glob("stale_corpus_*.json"))
RAW = Path(__file__).with_name("_raw_corpus.py")


def _load(corpus):
    doc = json.loads(corpus.read_text(encoding="utf-8"))
    out = []
    for s in doc["snippets"] if isinstance(doc, dict) else doc:
        cat = str(s.get("category", "")).lower()
        kind = ("control" if ("control" in cat or "valid" in cat) else
                "stale" if any(k in cat for k in ("removed", "renamed", "rename", "socket", "stale")) else
                "blocked" if "block" in cat else "other")
        out.append({**s, "kind": kind, "code": s.get("code") or s.get("snippet"),
                    "modern": s.get("modern") or s.get("modern_equivalent"),
                    "fix_tokens": s.get("fix_tokens") or [],
                    "raw_expect": s.get("raw_expect") or ("ok" if kind == "control" else
                                                          None if kind == "blocked" else "exception")})
    return doc, out


@pytest.fixture(scope="module")
def s6_base(tmp_path_factory):
    out = gen_fixtures(tmp_path_factory.mktemp("fx_s6"), "s6")
    return next(out.rglob("s6_base.blend"))


def _cleanup_outputs():
    for p in Path(tempfile.gettempdir()).glob("plumb_corpus_*"):
        p.unlink(missing_ok=True)


def _raw(blender_exe, corpus, blend, tmp, ids=None, tag="all"):
    work = tmp / f"raw_{tag}.blend"
    shutil.copy(blend, work)  # a raw save_mainfile must never touch the fixture
    out = tmp / f"raw_{tag}.json"
    p = subprocess.run([str(blender_exe), "--background", "--factory-startup", "--python", str(RAW), "--",
                        str(corpus), str(work), str(out), *([",".join(ids)] if ids else [])],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
                       env={**os.environ, "BLENDER_USER_RESOURCES": str(ROOT / ".plumb_phase0" / "fixture_user")})
    assert out.exists(), p.stdout[-2000:] + p.stderr[-2000:]
    return json.loads(out.read_text())


@pytest.mark.parametrize("corpus", CORPORA, ids=[c.stem for c in CORPORA])
def test_raw_validity(corpus, blender_exe, s6_base, tmp_path):
    """Each failing snippet really fails on raw 5.2.5 and its modern equivalent works; controls work."""
    _, snippets = _load(corpus)
    _cleanup_outputs()
    t = time.perf_counter()
    alone = [s for s in snippets if s["kind"] == "blocked" or s["raw_expect"] in ("writes_file", "process_exit")]
    res = _raw(blender_exe, corpus, s6_base, tmp_path, [s["id"] for s in snippets if s not in alone])
    for s in alone:  # one process each: they write files or end the process
        res.update(_raw(blender_exe, corpus, s6_base, tmp_path, [s["id"]], s["id"]))
    ms = round((time.perf_counter() - t) * 1000)
    _cleanup_outputs()
    bad = []
    for s in snippets:
        r, want = res.get(f"{s['id']}:code", {}), s["raw_expect"]
        if want == "exception" and r.get("ok") is not False:
            bad.append((s["id"], "should raise on raw 5.2.5", r))
        if want == "ok" and r.get("ok") is not True:
            bad.append((s["id"], "control fails on raw 5.2.5", r))
        if want == "writes_file" and not (r.get("ok") and r.get("path_exists")):
            bad.append((s["id"], "raw should write the file", r))
        if want == "process_exit" and not (r.get("started") and "ok" not in r):
            bad.append((s["id"], "raw process should exit mid-snippet", r))
        if s["modern"] and res.get(f"{s['id']}:modern", {}).get("ok") is not True:
            bad.append((s["id"], "modern equivalent fails on raw 5.2.5", res.get(f"{s['id']}:modern")))
    record_timing(f"s6_raw_validity_{corpus.stem}_ms", ms, TIMINGS3)
    (RESULTS / f"phase3_{corpus.stem}_raw.json").write_text(json.dumps(res, indent=1, sort_keys=True))
    assert not bad, json.dumps(bad, indent=1)


@pytest.mark.parametrize("corpus", CORPORA, ids=[c.stem for c in CORPORA])
def test_plumb_corpus(corpus, fresh_engine, s6_base, tmp_path):
    doc, snippets = _load(corpus)
    strict = isinstance(doc, dict) and doc.get("builder_strict") is True
    work = tmp_path / "s6.blend"
    shutil.copy(s6_base, work)
    e = fresh_engine()
    head0 = ok(e.scene_open(path=str(work)))["rev"]
    _cleanup_outputs()
    rows, gate, strict_bad = [], [], []
    for s in snippets:
        t = time.perf_counter()
        r = e.run_python(s["code"])
        ms = round((time.perf_counter() - t) * 1000, 1)
        live = e.worker_call("manifest")["manifest"]
        intact = e.store.head_rev() == head0 and not M.diff(e.store.manifest(head0), live)
        err = r.get("error") or {}
        text = (err.get("hint") or "") + " " + (err.get("message") or "")
        row = {"id": s["id"], "category": s.get("category"), "kind": s["kind"], "ok": r["ok"],
               "code": err.get("code"), "caught_pre_exec": bool(err.get("caught_pre_exec")),
               "hinted_after_failure": bool(err.get("hinted_after_failure")),
               "has_fix_tokens": bool(s["fix_tokens"]),
               "hint_correct": any(k in text for k in s["fix_tokens"]),
               "expected_code_match": s.get("plumb_code") is None or err.get("code") == s.get("plumb_code"),
               "ms": ms}
        if s["kind"] == "control":
            row["false_positive"] = not r["ok"]
            if not r["ok"]:
                gate.append((s["id"], "control rejected", err))
            ok(e.rev_checkout(head0, "rollback"))
        else:
            row["intact"] = intact
            if r["ok"]:
                gate.append((s["id"], "failing snippet ran clean through run_python", r["result"]))
            if not intact:
                gate.append((s["id"], "scene not intact after the failure", r.get("rolled_back_to")))
            if strict:
                if not row["expected_code_match"]:
                    strict_bad.append((s["id"], f"expected {s['plumb_code']}", err))
                if s.get("plumb_pre_exec") and not row["caught_pre_exec"]:
                    strict_bad.append((s["id"], "expected caught pre-exec", err))
                if s["fix_tokens"] and not row["hint_correct"]:
                    strict_bad.append((s["id"], f"hint names none of {s['fix_tokens']}", text))
            if s["modern"]:
                m = e.run_python(s["modern"])
                row["modern_ok"] = m["ok"]
                if not m["ok"] and strict:
                    strict_bad.append((s["id"], "modern equivalent rejected by run_python", m["error"]))
                ok(e.rev_checkout(head0, "rollback"))
        rows.append(row)
    _cleanup_outputs()
    stale = [r for r in rows if r["kind"] == "stale"]
    failing = [r for r in rows if r["kind"] != "control"]
    pct = lambda xs, k: round(100 * sum(bool(x.get(k)) for x in xs) / len(xs), 1) if xs else None  # noqa: E731
    summary = {"snippets": len(rows), "failing": len(failing), "stale": len(stale), "builder_strict": strict,
               "caught_pre_exec_stale_pct": pct(stale, "caught_pre_exec"),
               "caught_pre_exec_all_failing_pct": pct(failing, "caught_pre_exec"),
               "hint_correct_pct": pct([r for r in failing if r["has_fix_tokens"]], "hint_correct"),
               "hinted_after_failure": sum(r["hinted_after_failure"] for r in failing),
               "scene_intact_pct": pct(failing, "intact"),
               "false_positives": sum(r.get("false_positive", False) for r in rows),
               "modern_rejected": sum(r.get("modern_ok") is False for r in rows),
               "ms_median": sorted(r["ms"] for r in rows)[len(rows) // 2], "rows": rows}
    (RESULTS / f"phase3_{corpus.stem}_plumb.json").write_text(json.dumps(summary, indent=1))
    record_timing(f"s6_{corpus.stem}", {k: v for k, v in summary.items() if k != "rows"}, TIMINGS3)
    assert not gate, json.dumps(gate, indent=1, default=str)
    assert stale and summary["caught_pre_exec_stale_pct"] >= 90, summary["caught_pre_exec_stale_pct"]
    assert summary["scene_intact_pct"] == 100 and summary["false_positives"] == 0
    assert not strict_bad, json.dumps(strict_bad, indent=1, default=str)
