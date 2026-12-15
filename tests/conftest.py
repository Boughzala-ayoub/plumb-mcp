"""Shared test setup. Markers live in pyproject.toml: unit (no Blender), blender (real headless Blender 5.2.5).

Blender comes from PLUMB_BLENDER, else the Phase 0 default path. A missing Blender fails the blender tests
rather than skipping them. At session end, every worker PID the tests spawned must be gone (orphan gate).
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

ROOT = Path(__file__).resolve().parents[1]
BLENDER = Path(os.environ.get("PLUMB_BLENDER") or Path(os.environ.get("LOCALAPPDATA", ""))
               / "plumb/blender/blender-5.2.5-windows-x64/blender.exe")
TIMINGS = ROOT / "bench" / "results" / "phase1_timings.json"


@pytest.fixture(scope="session")
def blender_exe():
    if not BLENDER.is_file():
        pytest.fail(f"Blender not found at {BLENDER}; set PLUMB_BLENDER (blender tests fail, never skip)")
    return BLENDER


@pytest.fixture(scope="module")
def engine(blender_exe, tmp_path_factory):
    from plumb_mcp.engine import Engine
    e = Engine(blender=blender_exe, scratch_dir=tmp_path_factory.mktemp("scratch"))
    yield e
    e.close()


@pytest.fixture
def fresh_engine(blender_exe, tmp_path):
    from plumb_mcp.engine import Engine
    engines = []

    def make(**kw):
        e = Engine(blender=blender_exe, scratch_dir=tmp_path / "scratch", **kw)
        engines.append(e)
        return e
    yield make
    for e in engines:
        e.close()


def run_blender(blender_exe, code, *args, timeout=120):
    """Run a throwaway Blender (not a Plumb worker) to build or edit fixture files outside Plumb."""
    script = Path(os.environ.get("TEMP", ".")) / f"plumb_fixture_{os.getpid()}_{time.monotonic_ns()}.py"
    script.write_text(code, encoding="utf-8")
    try:
        p = subprocess.run([str(blender_exe), "--background", "--factory-startup", "--python-exit-code", "1",
                            "--python", str(script), "--", *map(str, args)], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "BLENDER_USER_RESOURCES": str(ROOT / ".plumb_phase0" / "fixture_user")})
    finally:
        script.unlink(missing_ok=True)
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-2000:]
    return p.stdout


def ok(env):
    """Assert a Plumb envelope succeeded and return it."""
    assert env["ok"], json.dumps(env.get("error"), indent=1)
    return env


def record_timing(key, value, path=TIMINGS):
    """Measured numbers for the phase reports, written where reviewers can read them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(path.read_text()) if path.exists() else {}
    data[key] = value
    data["_machine"] = {"python": sys.version.split()[0], "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
    path.write_text(json.dumps(data, indent=1, sort_keys=True))


TIMINGS2 = ROOT / "bench" / "results" / "phase2_timings.json"


def gen_fixtures(out, only, blender=None):
    """Antigravity's tests/fixtures/gen_fixtures.py, dev seed 1, written under a pytest tmp dir only."""
    env = {**os.environ, **({"PLUMB_BLENDER": str(blender)} if blender else {})}
    p = subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "gen_fixtures.py"), "--seed", "1",
                        "--only", only, "--out", str(out)], stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, timeout=600, env=env)
    assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-2000:]
    return Path(out)


@pytest.fixture(scope="session")
def s4_fixtures(tmp_path_factory):
    return gen_fixtures(tmp_path_factory.mktemp("fx_s4_seed1"), "s4") / "s4"


@pytest.fixture(scope="session")
def s2_fixtures(tmp_path_factory, blender_exe):
    return gen_fixtures(tmp_path_factory.mktemp("fx_s2_seed1"), "s2", blender_exe) / "s2"


@pytest.fixture(scope="session", autouse=True)
def no_orphan_workers():
    yield
    from plumb_mcp.native_client import SPAWNED_NATIVE_PIDS
    from plumb_mcp.worker_client import SPAWNED_PIDS

    def alive():
        out = []
        for pid, exe in [(p, "blender.exe") for p in SPAWNED_PIDS] + [(p, "python.exe") for p in SPAWNED_NATIVE_PIDS]:
            try:
                if psutil.Process(pid).name().lower() == exe:
                    out.append((pid, exe))
            except psutil.NoSuchProcess:
                pass
        return out
    deadline = time.time() + 5
    while alive() and time.time() < deadline:
        time.sleep(0.1)
    assert not alive(), f"orphan worker / native helper processes after the test session: {alive()}"
