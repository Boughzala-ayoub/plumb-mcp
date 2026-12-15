"""End to end over MCP stdio: spawn .venv/Scripts/plumb-mcp.exe with the official mcp client (the same mcp 1.30 the
official server uses), list the tools, call all 13, and check envelopes, error codes, the inline image block, that
no native wheel ever loads in the server process, and that nothing outlives the session."""
import asyncio
import json
import os
import time

import psutil
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import BLENDER, ROOT, record_timing

pytestmark = pytest.mark.e2e
EXE = ROOT / ".venv" / "Scripts" / "plumb-mcp.exe"
TIMINGS3 = ROOT / "bench" / "results" / "phase3_timings.json"
TOOLS = {"scene_open", "scene_query", "scene_edit", "run_python", "verify", "render_views", "mesh_process",
         "scene_save", "rev_log", "rev_diff", "rev_checkout", "bpy_lookup", "status"}
CODES = {"NOT_FOUND", "INVALID_ARGS", "SYNTAX", "STALE_API", "POLL_FAILED", "BLOCKED_OP", "EXEC_ERROR", "TIMEOUT",
         "WORKER_CRASHED", "NATIVE_CRASHED", "VRAM_LOW", "NATIVE_UNAVAILABLE", "STALE_FINDING", "SHARED_DATA"}


def _walk(s):
    yield s
    if isinstance(s, dict):
        for v in s.values():
            yield from _walk(v)
    elif isinstance(s, list):
        for v in s:
            yield from _walk(v)


def _schema_problems(name, schema):
    bad = []
    if schema.get("type") != "object":
        bad.append(f"{name}: top level is not an object")
    for node in _walk(schema):
        if isinstance(node, dict):
            if "$defs" in node or "$ref" in node or node.get("type") == "null":
                bad.append(f"{name}: $defs/$ref/null in {json.dumps(node)[:80]}")
            if "anyOf" in node and any(a.get("type") == "null" for a in node["anyOf"]):
                bad.append(f"{name}: anyOf-null")
    return bad


class Client:
    def __init__(self, session):
        self.s, self.ms = session, {}

    async def call(self, tool, /, **args):
        t = time.perf_counter()
        r = await self.s.call_tool(tool, args)
        self.ms.setdefault(tool, []).append(round((time.perf_counter() - t) * 1000, 1))
        env = json.loads(r.content[0].text)
        assert r.isError == (not env["ok"]), (tool, env)
        assert isinstance(env["ms"], (int, float))
        if env["ok"]:
            assert {"rev", "branch", "ran_on", "result", "diff", "findings", "warnings"} <= set(env), env
            assert env["ran_on"] in ("server", "native", "worker")
        else:
            assert env["error"]["code"] in CODES and env["error"]["message"], env
        return env, r

    async def ok(self, tool, /, **args):
        env, r = await self.call(tool, **args)
        assert env["ok"], (tool, env["error"])
        return env, r

    async def err(self, tool, want, /, **args):  # positional-only: run_python has an argument called `code`
        env, _ = await self.call(tool, **args)
        assert not env["ok"] and env["error"]["code"] == want, (tool, env)
        return env


async def _session(tmp_path):
    out = {}
    params = StdioServerParameters(command=str(EXE), args=[], env={
        "PLUMB_BLENDER": str(BLENDER), "PLUMB_SCRATCH_DIR": str(tmp_path / "scratch"), "PLUMB_IDLE_S": "600"})
    t0 = time.perf_counter()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            out["initialize_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            t = time.perf_counter()
            tools = (await session.list_tools()).tools
            out["list_tools_ms"] = round((time.perf_counter() - t) * 1000, 1)
            out["instructions"] = init.instructions
            out["tools"] = {t.name: t.inputSchema for t in tools}
            out["schema_bytes"] = len(json.dumps([t.inputSchema for t in tools]))
            c = Client(session)

            # protocol-level validation (jsonschema in the lowlevel server) stays an isError result
            r = await session.call_tool("scene_query", {"section": "bogus"})
            out["schema_rejects_bad_enum"] = r.isError and "validation" in r.content[0].text.lower()

            st, _ = await c.ok("status")
            out["pid"] = st["result"]["pid"]
            await c.err("scene_query", "INVALID_ARGS", section="objects")  # no scene yet

            await c.ok("scene_open", new=True)
            e, _ = await c.ok("scene_edit", ops=[{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 0.5]},
                                                 {"op": "add", "kind": "plane", "name": "Ground", "size": 4}])
            assert e["rev"] == "r0002" and e["diff"]
            await c.err("scene_edit", "NOT_FOUND", ops=[{"op": "delete", "names": ["Boxx"]}])
            await c.err("scene_edit", "INVALID_ARGS", ops=[{"op": "add", "kind": "cube", "radius_mm": 3}])
            r = await session.call_tool("scene_edit", {"ops": [{"op": "explode"}]})  # op enum: schema-level
            out["schema_rejects_bad_op"] = r.isError
            glb = tmp_path / "box.glb"
            await c.ok("scene_save", path=str(glb))
            e, _ = await c.ok("scene_open", **{"import": str(glb)})  # `import` is a Python keyword: alias path
            names = {o["name"] for o in (await c.ok("scene_query", section="objects"))[0]["result"]["objects"]}
            assert {"Box", "Ground"} <= names
            await c.ok("scene_open", new=True)
            await c.ok("scene_edit", ops=[{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 0.5]},
                                          {"op": "add", "kind": "plane", "name": "Ground", "size": 4}])
            q = await c.err("scene_query", "NOT_FOUND", section="object", names=["Bx"])
            assert "Box" in q["error"]["did_you_mean"]

            r, _ = await c.ok("run_python", code="import bpy\nbpy.data.objects['Box'].location.x = 0.25\nresult = 1")
            assert r["result"]["committed"] and r["result"]["result"] == 1
            e = await c.err("run_python", "STALE_API", code="import bpy\nbpy.data.objects['Box'].data.use_auto_smooth = 1")
            assert e["error"]["caught_pre_exec"] is True
            await c.err("run_python", "BLOCKED_OP", code="import bpy\nbpy.ops.wm.save_mainfile()")
            await c.ok("run_python", code="import bpy\nbpy.data.objects['Box'].location.x = 1", dry_run=True)

            v, _ = await c.ok("verify", tier=1)
            assert isinstance(v["findings"], list)
            cs, res = await c.ok("render_views", kind="contact_sheet", size=128, inline=True, max_inline_px=256)
            assert any(b.type == "image" and b.mimeType == "image/png" for b in res.content)
            assert "base64" not in json.dumps(cs["result"]["inline_image"])
            fin, res = await c.ok("render_views", kind="final", size=96, samples=2, views=["iso"], inline=True,
                                  max_inline_px=96)
            assert fin["ran_on"] == "worker" and os.path.isfile(fin["result"]["path"])
            assert any(b.type == "image" for b in res.content)
            mp, _ = await c.ok("mesh_process", source={"object": "Box"}, steps=["weld", "clean"],
                               export={"path": str(tmp_path / "box_clean.glb")})
            assert os.path.isfile(tmp_path / "box_clean.glb")
            await c.ok("scene_save", path=str(tmp_path / "scene.blend"))
            log, _ = await c.ok("rev_log")
            revs = [x["rev"] for x in log["result"]["revs"]]
            assert len(revs) >= 3
            d, _ = await c.ok("rev_diff", a="r0001", b="HEAD")
            await c.err("rev_diff", "NOT_FOUND", a="r9999")
            await c.ok("rev_checkout", target="r0002", mode="rollback")
            await c.ok("rev_checkout", target="HEAD", mode="switch", new_branch="variant")
            lk, _ = await c.ok("bpy_lookup", query="node:ShaderNodeBsdfPrincipled")
            assert "Specular IOR Level" in {s["name"] for s in lk["result"]["inputs"]}
            await c.err("bpy_lookup", "NOT_FOUND", query="bpy.types.Mesh.use_auto_smooth")

            st, _ = await c.ok("status")
            out["status"] = st["result"]
            out["calls_ms"] = c.ms
    out["session_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out


def test_stdio_end_to_end(tmp_path):
    assert EXE.is_file(), "pip install -e . first (the plumb-mcp console script)"
    out = asyncio.run(_session(tmp_path))
    from plumb_mcp.server import INSTRUCTIONS
    assert out["instructions"] == INSTRUCTIONS
    assert set(out["tools"]) == TOOLS and len(out["tools"]) == 13
    bad = [p for n, s in out["tools"].items() for p in _schema_problems(n, s)]
    assert not bad, bad
    op = out["tools"]["scene_edit"]["properties"]["ops"]["items"]
    assert op["required"] == ["op"] and "apply_transform" in op["properties"]["op"]["enum"]
    assert out["tools"]["scene_open"]["properties"].keys() >= {"path", "new", "import"}
    assert out["schema_rejects_bad_enum"] and out["schema_rejects_bad_op"]
    st = out["status"]
    assert st["server_heavy_modules"] == [], st["server_heavy_modules"]  # numpy & co. only in the native helper
    assert st["worker"]["pid"] and st["native"]["pid"]

    # nothing outlives the session: the server, its Blender worker and its native helper
    pids = {"server": out["pid"], "worker": st["worker"]["pid"], "native": st["native"]["pid"]}
    deadline = time.time() + 15
    alive = pids
    while time.time() < deadline:
        alive = {k: p for k, p in pids.items() if psutil.pid_exists(p) and psutil.Process(p).status() != "zombie"}
        if not alive:
            break
        time.sleep(0.2)
    assert not alive, f"orphans after the stdio session closed: {alive}"
    record_timing("e2e_stdio", {"initialize_ms": out["initialize_ms"], "list_tools_ms": out["list_tools_ms"],
                                "schema_bytes": out["schema_bytes"], "session_ms": out["session_ms"],
                                "calls_ms": out["calls_ms"]}, TIMINGS3)
