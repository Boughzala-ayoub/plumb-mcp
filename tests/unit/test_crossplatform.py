"""What differs per OS: default paths, the ray caster without embreex, and the POSIX Job and parent watchdog (those
run real processes, so on Linux and macOS only; tests/unit/test_winjob.py covers Windows)."""
import signal
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import psutil
import pytest
import trimesh

from plumb_mcp import paths
from plumb_mcp.manifest import PlumbError
from plumb_mcp.native import geom, verify, views
from plumb_mcp.worker_client import WorkerClient, find_blender

pytestmark = pytest.mark.unit
posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")


# --------------------------------------------------------------------------- paths

@pytest.mark.parametrize("plat,env,home,blender", [
    ("win32", {"LOCALAPPDATA": "/la"}, "/la/plumb", "blender-5.2.5-windows-x64/blender.exe"),
    ("win32", {"LOCALAPPDATA": ""}, "/home/me/AppData/Local/plumb", "blender-5.2.5-windows-x64/blender.exe"),
    ("linux", {"XDG_DATA_HOME": "/xdg"}, "/xdg/plumb", "blender-5.2.5-linux-x64/blender"),
    ("linux", {"XDG_DATA_HOME": ""}, "/home/me/.local/share/plumb", "blender-5.2.5-linux-x64/blender"),
    ("darwin", {"XDG_DATA_HOME": "/xdg"}, "/home/me/Library/Application Support/plumb",
     "blender-5.2.5-macos-arm64/Blender.app/Contents/MacOS/Blender"),
])
def test_default_paths(monkeypatch, plat, env, home, blender):
    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(Path, "home", lambda: Path("/home/me"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert paths.plumb_home().as_posix() == home
    assert paths.default_blender_path().as_posix() == f"{home}/blender/{blender}"
    assert paths.default_user_resources().as_posix() == f"{home}/blender_user"
    assert paths.default_scratch_dir().as_posix() == f"{home}/scratch"


def test_env_overrides_and_missing_blender_hint(monkeypatch, tmp_path):
    exe = tmp_path / "blender"
    exe.touch()
    monkeypatch.setenv("PLUMB_BLENDER", str(exe))
    monkeypatch.setenv("PLUMB_USER_RESOURCES", str(tmp_path / "res"))
    c = WorkerClient()
    try:
        assert c.blender == exe and c.user_resources == tmp_path / "res"
    finally:
        c.close()
    exe.unlink()
    with pytest.raises(PlumbError) as e:
        find_blender()
    assert e.value.code == "NOT_FOUND" and "PLUMB_BLENDER" in e.value.extra["hint"]


# --------------------------------------------------------------------------- ray casting without embreex

def _scene():
    ball = trimesh.creation.icosphere(subdivisions=3).apply_translation([0, 0, 1])
    floor = trimesh.creation.box([40, 40, 0.1]).apply_translation([0, 0, -0.05])  # runs on behind a close camera
    return ball, trimesh.util.concatenate([ball, floor])


@pytest.mark.parametrize("view", ["front", "iso", {"azimuth_deg": 20, "elevation_deg": 5, "distance": 1.5}])
def test_trace_without_embree_hits_the_same_pixels(view):
    ball, m = _scene()
    plain = trimesh.Trimesh(m.vertices, m.faces, process=False, use_embree=False)
    assert not geom.embree(plain)
    if not geom.embree(m):
        pytest.skip("embreex is not installed, so there is nothing to compare with")
    cam = views.camera(view, *ball.bounds)
    _, loc, ray, _ = views.trace(m, cam, 48)
    _, loc2, ray2, tri2 = views.trace(plain, cam, 48)
    assert len(ray) and sorted(ray) == sorted(ray2)
    err = np.linalg.norm(loc[np.argsort(ray)] - loc2[np.argsort(ray2)], axis=1)
    assert np.quantile(err, 0.99) < 1e-5
    on_plane = np.einsum("ij,ij->i", loc2 - plain.triangles[tri2][:, 0], plain.face_normals[tri2])
    assert np.abs(on_plane).max() < 1e-6  # each hit lies on the source triangle it names
    pts = np.random.default_rng(0).uniform(-1, 1, (200, 3)) + [0, 0, 1]
    assert np.array_equal(geom.contains(m, pts), geom.contains(plain, pts))


def test_contact_sheet_without_embree(monkeypatch, tmp_path):
    monkeypatch.setattr(trimesh.ray, "has_embree", False)  # what trimesh sees when embreex can't be imported
    ball, _ = _scene()
    geom.save(tmp_path / "ball.npz", ball.vertices, ball.faces)
    r = views.contact_sheet({"objects": [{"name": "Ball", "npz": str(tmp_path / "ball.npz"),
                                          "matrix_world": np.eye(4).tolist()}], "views": ["iso"], "size": 48,
                             "out": str(tmp_path / "sheet.png")}, geom.Cache())
    assert r["device"] == "cpu_trimesh" and (tmp_path / "sheet.png").stat().st_size > 0


@pytest.mark.parametrize("embree", [True, False])
def test_open_mesh_overlap_depth_when_the_boxes_share_faces(monkeypatch, tmp_path, embree):
    """Only points on the shared faces span the overlap. Rounding put them in or out, so both casters could miss it."""
    if embree and not trimesh.ray.has_embree:
        pytest.skip("embreex is not installed")
    monkeypatch.setattr(trimesh.ray, "has_embree", embree)
    box = trimesh.creation.box([0.5, 0.5, 0.5])
    geom.save(tmp_path / "open.npz", box.vertices, box.faces[box.face_normals[:, 2] < 0.9])
    geom.save(tmp_path / "closed.npz", box.vertices, box.faces)
    for x in (9.0, 0.0, -3.3):
        objs = [{"name": n, "npz": str(tmp_path / f"{n}.npz"),
                 "matrix_world": trimesh.transformations.translation_matrix([at, 0, 0.25]).tolist()}
                for n, at in (("open", x), ("closed", x + 0.45))]
        r = verify.run({"objects": objs, "checks": ["interpenetration"]}, geom.Cache())
        assert [f["measure"]["depth_mm"] for f in r["findings"]] == [pytest.approx(50, abs=1)], x


# --------------------------------------------------------------------------- POSIX Job and parent watchdog

STUBBORN = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
print(g.pid, flush=True)
time.sleep(600)
"""

SERVER = '''
import os, subprocess, sys, threading, time
from plumb_mcp.procs import spawn
CHILD = f"""
import os, sys
sys.platform = {sys.argv[1]!r}
from plumb_mcp.procs import watch_parent
watch_parent()
os._exit = None  # run_python's guard replaces it while a snippet runs
print('up', flush=True)
while True: pass
"""
box = []
def tool_call():
    p = spawn([sys.executable, "-c", CHILD], dict(os.environ), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    assert p.stdout.readline() == b"up\\n"
    box.append(p)
t = threading.Thread(target=tool_call); t.start(); t.join()
time.sleep(1.5)
print(box[0].pid, box[0].poll(), flush=True)
time.sleep(600)
'''


def _gone(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.02)
    return False


@posix
def test_posix_job_close_kills_the_whole_group():
    import os

    from plumb_mcp.procs import Job, spawn
    with Job(mem_mb=256) as job:
        p = spawn([sys.executable, "-c", STUBBORN], dict(os.environ), stdout=subprocess.PIPE, text=True)
        job.assign(p)
        grandchild = int(p.stdout.readline())
        assert os.getpgid(p.pid) == os.getpgid(grandchild) == p.pid != os.getpgid(0)
        assert job.stats() == {"supported": False, "processes_active": 1}
        t = time.monotonic()
        job.terminate(grace_s=0.3)  # the leader ignores SIGTERM
        assert p.returncode == -signal.SIGKILL and _gone(grandchild) and time.monotonic() - t < 5
        assert job.stats()["processes_active"] == 0
    assert job.handle is None
    job.close()  # idempotent


@posix
def test_posix_job_still_kills_a_group_whose_leader_is_gone_and_spares_recycled_pids():
    import os

    from plumb_mcp.procs import Job, spawn
    job = Job()
    p = spawn([sys.executable, "-c", STUBBORN], dict(os.environ), stdout=subprocess.PIPE, text=True)
    job.assign(p)
    grandchild = int(p.stdout.readline())
    p.kill()
    p.wait(5)
    assert psutil.pid_exists(grandchild) and job.stats()["processes_active"] == 1
    job.close()
    assert _gone(grandchild)

    other = spawn([sys.executable, "-c", "import time; time.sleep(600)"], dict(os.environ))
    try:
        p.pid = other.pid  # as if the kernel had handed the dead leader's pid to an unrelated group leader
        job = Job()
        job.assign(p)
        job.close()
        assert other.poll() is None
    finally:
        other.kill()
        other.wait(5)


@posix
@pytest.mark.parametrize("plat", sorted({sys.platform, "darwin"}))  # on Linux, "darwin" tests the polling alone
def test_child_outlives_the_spawning_thread_but_not_the_server(plat):
    srv = subprocess.Popen([sys.executable, "-c", SERVER, plat], stdout=subprocess.PIPE, text=True)
    try:
        pid, code = srv.stdout.readline().split()
        assert code == "None", "the child died with the thread that spawned it (PR_SET_PDEATHSIG is per thread)"
        srv.kill()
        assert _gone(int(pid)), "the child outlived a SIGKILLed server"
    finally:
        srv.kill()
        srv.wait(5)
