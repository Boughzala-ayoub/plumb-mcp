"""The official Blender Lab MCP server works on this machine, warm and CLI. If this fails, the benchmark is blocked.

Run: .venv\\Scripts\\python -m pytest -m official -q
Needs scripts/setup.ps1 and scripts/setup_official.ps1 first.
"""
import asyncio
import json
import os
import pathlib
import shutil
import socket
import subprocess
import threading
import time

import psutil
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

pytestmark = pytest.mark.official

ROOT = pathlib.Path(__file__).resolve().parents[2]
BLENDER = os.environ.get("PLUMB_BLENDER") or str(
    pathlib.Path(os.environ["LOCALAPPDATA"]) / "plumb/blender/blender-5.2.5-windows-x64/blender.exe")
ISO = ROOT / "third_party" / "blender_user"
OFFICIAL = ROOT / ".venv-official" / "Scripts" / "blender-mcp.exe"
OFFICIAL_PY = ROOT / ".venv-official" / "Scripts" / "python.exe"
SHIM = ROOT / "bench" / "official_cli_shim.py"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(port):
    # mcp's stdio client passes only a safe subset of os.environ, so every BLENDER_* is explicit.
    # A non-default port makes a stray server on 9876 fail loudly instead of answering.
    return {"BLENDER_USER_RESOURCES": str(ISO), "BLENDER_PATH": BLENDER,
            "BLENDER_MCP_HOST": "127.0.0.1", "BLENDER_MCP_PORT": str(port)}


def _blender_env():
    return {**os.environ, "BLENDER_USER_RESOURCES": str(ISO)}


async def _session(port, calls, cmd=None, call_timeout=None):
    cmd = cmd or [str(OFFICIAL)]
    params = StdioServerParameters(command=cmd[0], args=cmd[1:], env=_env(port))
    out = []
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        for tool, args in calls:
            t0 = time.perf_counter()
            res = await asyncio.wait_for(s.call_tool(tool, args), call_timeout)
            ms = (time.perf_counter() - t0) * 1000
            text = "".join(getattr(c, "text", "") for c in res.content)
            assert not res.isError, f"{tool} -> {text[:500]}"
            out.append((json.loads(text), ms))
    return out


def _find(d, key):
    if isinstance(d, dict):
        if key in d:
            return d[key]
        for v in d.values():
            hit = _find(v, key)
            if hit is not None:
                return hit
    return None


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    assert OFFICIAL.exists(), "run scripts/setup_official.ps1"
    assert (ISO / "extensions/user_default/mcp/__init__.py").exists(), "official extension not installed"
    path = tmp_path_factory.mktemp("official") / "scene.blend"
    subprocess.run([BLENDER, "--background", "--factory-startup", "--python-expr",
                    f"import bpy; bpy.ops.wm.save_as_mainfile(filepath={str(path)!r})"],
                   check=True, capture_output=True, timeout=120)
    assert path.exists()
    return path


def _no_orphans(pid):
    time.sleep(0.5)
    left = [p for p in psutil.process_iter(["name", "pid"]) if p.info["pid"] == pid]
    assert not left, f"blender.exe {pid} still alive"


def test_official_warm(scene, tmp_path):
    port = _free_port()
    proc = subprocess.Popen(
        # No --factory-startup: the warm instance must load the isolated prefs with the extension enabled.
        [BLENDER, "--online-mode", "--background", str(scene), "--command", "blender_mcp", "--port", str(port)],
        env=_blender_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    log = []
    threading.Thread(target=lambda: log.extend(proc.stdout), daemon=True).start()
    try:
        deadline = time.time() + 90
        while True:
            assert proc.poll() is None, b"".join(log).decode(errors="replace")[-2000:]
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                assert time.time() < deadline, "warm official Blender never opened its port"
                time.sleep(0.2)

        cpu = ("import bpy\nbpy.context.scene.render.engine = 'CYCLES'\n"
               "bpy.context.scene.cycles.device = 'CPU'\nresult = {'engine': 'CYCLES'}\n")
        (summary, ms_summary), _, (thumb, ms_thumb) = asyncio.run(_session(port, [
            ("get_objects_summary", {}),
            ("execute_blender_code", {"code": cpu}),
            ("render_thumbnail_to_path", {"output_path": "smoke_thumb.png"}),
        ]))
        assert "Cube" in json.dumps(summary)
        # The tool writes to bpy.app.tempdir/blender_mcp/<basename>; that dir dies with Blender, so copy now.
        fp = _find(thumb, "filepath")
        assert fp and os.path.isfile(fp), thumb
        kept = shutil.copy(fp, tmp_path / "thumb.png")
        from PIL import Image
        with Image.open(kept) as im:
            assert im.format == "PNG" and max(im.size) == 320, im.size
        print(f"\nofficial_warm: get_objects_summary {ms_summary:.0f} ms, "
              f"render_thumbnail_to_path {ms_thumb:.0f} ms, {fp}")
    finally:
        proc.kill()
        proc.wait(timeout=30)
    _no_orphans(proc.pid)


def _blender_pids():
    return {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "blender.exe"}


CLI_CODE = "import bpy\nresult = {'names': sorted(o.name for o in bpy.data.objects)}\n"


def test_official_cli(scene):
    """execute_blender_code_for_cli through the disclosed stdin shim (bench/official_cli_shim.py)."""
    port = _free_port()  # nothing listens here, so the add-on probe is refused and the CLI path runs
    before = _blender_pids()
    [(res, ms)] = asyncio.run(_session(port, [
        ("execute_blender_code_for_cli", {"blend_file": str(scene), "code": CLI_CODE})],
        cmd=[str(OFFICIAL_PY), str(SHIM)]))
    assert _find(res, "names") == ["Camera", "Cube", "Light"], res
    print(f"\nofficial_cli (shim): execute_blender_code_for_cli {ms:.0f} ms")
    time.sleep(1)
    assert _blender_pids() <= before, "orphan blender.exe"


def test_official_cli_as_shipped_deadlocks(scene):
    """Documents upstream dbbf836's Windows bug: the CLI Blender inherits the stdio server's stdin and hangs.
    If upstream fixes it, this fails with a message saying the shim can go."""
    port = _free_port()
    before = _blender_pids()
    t0 = time.perf_counter()
    try:
        asyncio.run(_session(port, [
            ("execute_blender_code_for_cli", {"blend_file": str(scene), "code": CLI_CODE})], call_timeout=20))
        returned = True
    except Exception:  # the 20 s client timeout surfaces wrapped by anyio
        returned = False
    elapsed = time.perf_counter() - t0
    time.sleep(3)  # the client tears down the server's process tree; the hung Blender must go with it
    assert _blender_pids() <= before, "orphan blender.exe after the as-shipped CLI hang"
    assert not returned and elapsed >= 20, \
        "as-shipped _for_cli returned: upstream fixed the stdin deadlock, so drop bench/official_cli_shim.py"
    print(f"\nofficial_cli (as shipped): no reply after {elapsed:.1f} s, no orphan blender.exe")
