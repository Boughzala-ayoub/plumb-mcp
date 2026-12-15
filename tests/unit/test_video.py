"""demo/build_demo_video.py: integrity gates, number audit, and the built MP4 (when demo/out has one)."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [p for p in (str(ROOT), str(ROOT / "demo")) if p not in sys.path]

import build_demo_video as video  # noqa: E402
from bench.render_assets import MESHES, MESSY, GateError, verify_run  # noqa: E402

pytestmark = pytest.mark.unit
OUT = ROOT / "demo" / "out"
MP4, SOURCES = OUT / "plumb_vs_official.mp4", OUT / "video_sources.json"
RESULTS = ROOT / "bench" / "results" / "bench_v1"
built = pytest.mark.skipif(not (MP4.is_file() and SOURCES.is_file()), reason="no built video in demo/out")
has_run = pytest.mark.skipif(not (RESULTS / "artifacts").is_dir(), reason="bench_v1/artifacts is gitignored")


def b2(p):
    return hashlib.blake2b(p.read_bytes()).hexdigest()


def put(root, rel, data=b"x"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data + rel.encode())
    return {"path": rel, "blake2b": b2(p)}


@pytest.fixture
def run_dir(tmp_path):
    """The smallest results directory that passes every gate. Tests break one thing in it."""
    meshes = {k: put(tmp_path, rel) for k, rel in MESHES.items()}
    res = {"run_id": "r1", "provenance": {"checker_passed": True}, "scenarios": [],
           "artifacts": {"meshes": list(meshes.values()), "renders": [put(tmp_path, "artifacts/renders/a.png")]}}
    tt = {k: {"mesh": m, "frames": [put(tmp_path, f"turntables/{k}/{i}.png") for i in range(video.FRAMES)]}
          for k, m in meshes.items()}
    meta = {"run_id": "r1", "turntables": tt,
            "messy_preview": {"mesh": put(tmp_path, MESSY), "images": {"full": put(tmp_path, "turntables/m.png")}}}

    def write():
        (tmp_path / "benchmark_results.json").write_text(json.dumps(res))
        (tmp_path / "turntables" / "meta.json").write_text(json.dumps(meta))
    write()
    return tmp_path, res, meta, write


def run_script(results, out):
    return subprocess.run([sys.executable, str(ROOT / "demo" / "build_demo_video.py"), "--results", str(results),
                           "--out", str(out / "v.mp4")], capture_output=True, text=True, timeout=120)


def test_untouched_run_passes_the_gates(run_dir):
    root, *_ = run_dir
    video.verify_turntables(root, verify_run(root))


def test_refuses_when_checker_did_not_pass(run_dir, tmp_path):
    root, res, _, write = run_dir
    res["provenance"]["checker_passed"] = False
    write()
    p = run_script(root, tmp_path / "out")
    assert p.returncode != 0 and "checker_passed" in p.stderr
    assert not (tmp_path / "out").exists()


def test_refuses_a_tampered_artifact(run_dir, tmp_path):
    root, *_ = run_dir
    (root / "artifacts/renders/a.png").write_bytes(b"edited")
    p = run_script(root, tmp_path / "out")
    assert p.returncode != 0 and "hash mismatch: artifacts/renders/a.png" in p.stderr
    assert not (tmp_path / "out").exists()


def test_refuses_without_results(tmp_path):
    p = run_script(tmp_path, tmp_path / "out")
    assert p.returncode != 0 and "benchmark_results.json" in p.stderr


@pytest.mark.parametrize("what", ["mesh", "frame", "messy", "run", "short"])
def test_refuses_turntables_that_do_not_match(run_dir, what):
    root, _, meta, write = run_dir
    plumb = meta["turntables"]["plumb"]
    if what == "mesh":
        plumb["mesh"] = {**plumb["mesh"], "blake2b": "0" * 128}
    elif what == "frame":
        (root / plumb["frames"][7]["path"]).write_bytes(b"edited")
    elif what == "messy":
        (root / MESSY).write_bytes(b"edited")
    elif what == "run":
        meta["run_id"] = "another"
    else:
        plumb["frames"].pop()
    write()
    with pytest.raises(GateError):
        video.verify_turntables(root, verify_run(root))


def test_a_number_that_did_not_come_from_num_is_refused(run_dir):
    root, res, _, write = run_dir
    res["scenarios"] = [{"id": "S9", "ms": 12.34, "nested": '{"deep": [{"id": "k", "v": 7}]}'}]
    write()
    s = video.Segment("t", video.Book(root), {})
    assert s.num("S9.ms", "{:.1f} ms") == "12.3 ms"
    assert s.num("S9.nested.deep.k.v") == "7"
    s.name("S9")
    s.check("S9 took 12.3 ms, 7 times")
    for bad in ("12.4 ms", "S9 took 3 ms", "17 times", "S90"):
        with pytest.raises(ValueError, match="did not come from num"):
            s.check(bad)


def test_a_caption_the_run_does_not_support_is_refused(run_dir):
    root, res, _, write = run_dir
    res["scenarios"] = [{"id": "S9", "ours": 2.0, "theirs": 1.0}]
    write()
    s = video.Segment("t", video.Book(root), {})
    s.claim("theirs is faster", ("S9.ours", "S9.theirs"), "b < a")
    with pytest.raises(GateError, match="doesn't support 'ours is faster'"):
        s.claim("ours is faster", ("S9.ours", "S9.theirs"), "a < b")
    with pytest.raises(GateError, match="no S9.missing"):
        s.num("S9.missing")


def test_race_bars_stay_proportional_to_the_medians():
    assert video.race_seconds(64.9, 2.0) == 2.0 * video.RACE_SPEED  # still running: one shared clock
    assert video.race_seconds(0.41, 2.0) == 0.41                    # finished: stops at its median
    assert video.race_seconds(0.41, -1.0) == 0


@built
def test_mp4_length_size_and_codec():
    import imageio_ffmpeg
    frames, secs = imageio_ffmpeg.count_frames_and_secs(str(MP4))
    gen = imageio_ffmpeg.read_frames(str(MP4))
    meta = next(gen)
    gen.close()
    assert 80 <= secs <= 88 and frames == json.loads(SOURCES.read_text(encoding="utf-8"))["video"]["frames"]
    assert meta["source_size"] == (1920, 1080) and meta["fps"] == 30
    assert meta["codec"] == "h264" and meta["pix_fmt"].startswith("yuv420p")
    head = MP4.read_bytes()[:4096]
    assert b"moov" in head  # +faststart puts the index first


@built
def test_sources_and_stills_cover_every_segment():
    from PIL import Image
    src = json.loads(SOURCES.read_text(encoding="utf-8"))
    ids = [sid for sid, *_ in video.SEGMENTS]
    assert list(src["segments"]) == ids
    assert sorted(p.stem for p in (OUT / "stills").glob("*.png")) == ids
    at = 0
    for sid in ids:
        seg = src["segments"][sid]
        assert seg["start_s"] == pytest.approx(at, abs=0.05) and seg["end_s"] > seg["start_s"] and seg["numbers"], sid
        at = seg["end_s"]
        with Image.open(OUT / seg["still"]) as im:
            im.load()
            assert im.size == (1920, 1080) and len(set(im.resize((64, 36)).convert("L").tobytes())) > 5, sid
    assert at == pytest.approx(src["video"]["seconds"], abs=0.05)


@built
@has_run
def test_every_logged_number_and_file_still_matches_the_run():
    src, book = json.loads(SOURCES.read_text(encoding="utf-8")), video.Book(RESULTS)
    for sid, seg in src["segments"].items():
        for e in seg["numbers"]:
            assert [book.get(p) for p in e["paths"]] == e["values"], (sid, e["paths"])
        for a in seg["artifacts"]:
            assert b2(RESULTS / a["path"]) == a["blake2b"], (sid, a["path"])
    for f in src["json_files"]:
        assert b2(RESULTS / f["path"]) == f["blake2b"], f["path"]
