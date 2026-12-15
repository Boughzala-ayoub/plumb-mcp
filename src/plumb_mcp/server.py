"""Plumb's MCP server (PLAN 3.1-3.5): FastMCP over stdio, 13 tools over engine.Engine.

Every call returns the PLAN 3.1 envelope as JSON text in a CallToolResult (isError = not ok). An inline render
thumbnail rides along as an ImageContent block instead of base64 inside the JSON. Calls run one at a time on a
worker thread (one lock), so the event loop keeps answering pings while Blender works.

Schemas are post-processed to stay flat for every mainstream client: `X | None` becomes X (no anyOf-null), no
$defs, and scene_edit's op is one flat object with an `op` enum (PLAN 3.2's fallback form), validated server-side
by the worker. This process never imports numpy, scipy, trimesh or any other native wheel (status reports it).
"""
import json
import threading
from typing import Annotated, Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import Field

INSTRUCTIONS = (
    "Use `scene_edit` for standard modelling and layout. `run_python` is the escape hatch. Its rollback restores "
    "the scene only, not files you write or modules you import, and inside it `bpy.data.filepath` is a snapshot "
    "path (use `scene_query path`). Every mutating call returns `rev` and `diff`, so you rarely need to re-query. "
    "Run `verify` with tier 1 before you say a scene is done, and apply its `fix` ops or use `autofix` with ids "
    "from the latest `verify`. To undo, `rev_checkout mode=rollback` to an earlier revision. To try a variant, "
    "`rev_checkout` with `new_branch`. Use `bpy_lookup` before writing unfamiliar `bpy`. Images are for humans, "
    "so prefer numeric findings.")

# scene_edit ops and their fields. Mirrors worker/ops.py SPEC (which imports bpy); tests/unit checks for drift.
_N = ("names",)
OP_FIELDS = {
    "add": ("kind", "name", "size", "dims", "location", "rotation_deg", "scale", "collection", "segments", "rings",
            "subdivisions", "radius", "depth", "major_radius", "minor_radius", "major_segments", "minor_segments",
            "x_segments", "y_segments", "light_type", "energy", "color", "lens", "empty_display_type"),
    "import": ("path", "name", "location", "scale_to_m"),
    "transform": _N + ("location", "rotation_deg", "scale", "translate", "rotate_deg", "scale_by", "space"),
    "apply_transform": _N + ("location", "rotation", "scale", "single_user"),
    "delete": _N, "duplicate": _N + ("count", "offset", "linked"), "rename": _N + ("new_names",),
    "parent": _N + ("child", "parent", "keep_transform"),
    "material": _N + ("material", "base_color", "metallic", "roughness", "emission_color", "emission_strength",
                      "alpha", "slot"),
    "modifier": _N + ("action", "type", "name", "props", "single_user"),
    "shade": _N + ("mode", "angle_deg"), "recalc_normals": _N + ("outside",),
    "merge_by_distance": _N + ("distance",), "symmetrize": _N + ("axis", "direction"),
    "set_origin": _N + ("to", "single_user"), "snap": _N + ("onto", "gap_mm", "ground_z"),
    "align": _N + ("axis", "mode", "value"), "distribute": _N + ("axis", "spacing"),
}
_NUM, _STR, _BOOL, _INT = {"type": "number"}, {"type": "string"}, {"type": "boolean"}, {"type": "integer"}
_VEC = {"type": "array", "items": _NUM, "minItems": 3, "maxItems": 3}
_FIELD_SCHEMA = {
    "names": {"type": "array", "items": _STR, "description": "object names (every op resolves them first)"},
    "kind": {"type": "string", "enum": ["cube", "uv_sphere", "ico_sphere", "cylinder", "cone", "plane", "grid",
                                        "torus", "monkey", "empty", "camera", "light"]},
    "name": _STR, "collection": _STR, "path": _STR, "material": _STR, "child": _STR, "parent": _STR, "type": _STR,
    "onto": {"type": "string", "description": "'ground' or an object name"},
    "location": {"description": "add/import/transform: [x, y, z] in m; apply_transform: bool"},
    "rotation_deg": _VEC, "rotate_deg": _VEC, "translate": _VEC, "offset": _VEC, "dims": _VEC,
    "scale": {"description": "add/transform: number or [x, y, z]; apply_transform: bool"},
    "scale_by": {"description": "number or [x, y, z]"}, "rotation": _BOOL,
    "base_color": {"type": "array", "items": _NUM, "description": "RGB or RGBA, 0..1"},
    "emission_color": {"type": "array", "items": _NUM}, "color": {"type": "array", "items": _NUM},
    "new_names": {"type": "array", "items": _STR},
    "props": {"type": "object", "description": "modifier RNA properties, checked against the modifier type"},
    "action": {"type": "string", "enum": ["add", "apply", "remove"]},
    "mode": {"type": "string", "description": "shade: flat | smooth | auto; align: min | center | max | value"},
    "space": {"type": "string", "enum": ["world", "local"]},
    "single_user": {"type": "string", "enum": ["make", "error"]},
    "to": {"type": "string", "enum": ["geometry_center", "bounds_bottom", "world_origin"]},
    "axis": {"type": "string", "description": "x | y | z"},
    "direction": {"type": "string", "enum": ["+to-", "-to+"]},
    "light_type": {"type": "string", "enum": ["POINT", "SUN", "SPOT", "AREA"]},
    "empty_display_type": _STR, "keep_transform": _BOOL, "linked": _BOOL, "outside": _BOOL,
    "count": _INT, "segments": _INT, "rings": _INT, "subdivisions": _INT, "major_segments": _INT,
    "minor_segments": _INT, "x_segments": _INT, "y_segments": _INT, "slot": _INT,
}
OP_SCHEMA = {
    "type": "object", "required": ["op"],
    "properties": {"op": {"type": "string", "enum": list(OP_FIELDS)},
                   **{f: _FIELD_SCHEMA.get(f, _NUM) for f in sorted({f for fs in OP_FIELDS.values() for f in fs})}},
    "description": "One flat op: `op` plus that op's fields. " + "; ".join(
        f"{k}: {', '.join(v)}" for k, v in OP_FIELDS.items()),
}

mcp = FastMCP("plumb", instructions=INSTRUCTIONS)
_LOCK = threading.Lock()  # ponytail: one call at a time; Blender's main thread is single anyway
_STATE = {}


def engine():
    if "engine" not in _STATE:
        from .engine import Engine
        _STATE["engine"] = Engine()
    return _STATE["engine"]


def _envelope_result(env):
    blocks = []
    img = None
    if env.get("ok") and isinstance(env.get("result"), dict) and "inline_image" in env["result"]:
        img = env["result"]["inline_image"]
        env["result"]["inline_image"] = {"mime": img["mime"], "size": img["size"], "content_block": 1}
    blocks.append(TextContent(type="text", text=json.dumps(env, default=str)))
    if img:
        blocks.append(ImageContent(type="image", data=img["base64"], mimeType=img["mime"]))
    return CallToolResult(content=blocks, isError=not env.get("ok", False))


async def _call(method, **kw):
    kw = {k: v for k, v in kw.items() if v is not None}

    def run():
        with _LOCK:
            return getattr(engine(), method)(**kw)
    return _envelope_result(await anyio.to_thread.run_sync(run))


# --------------------------------------------------------------------------- the 13 tools

@mcp.tool()
async def scene_open(path: str | None = None, new: bool = False,
                     import_: Annotated[str | None, Field(alias="import")] = None) -> CallToolResult:
    """Open a .blend (`path`), start empty (`new: true`), or import glb/gltf/fbx/obj/usd/stl/ply into an empty
    scene (`import`). Creates or resumes the revision repo next to the file; returns rev r0001 or the resumed HEAD."""
    raise AssertionError("replaced below")  # FastMCP passes `import=`; see _scene_open


async def _scene_open(**kw):
    return await _call("scene_open", path=kw.get("path"), new=kw.get("new", False), **(
        {"import": kw["import"]} if kw.get("import") else {}))


@mcp.tool()
async def scene_query(section: Literal["objects", "object", "datablocks", "missing_files", "libraries", "path",
                                       "materials", "cameras_lights"],
                      names: list[str] | None = None, fields: list[str] | None = None,
                      limit: int = 200) -> CallToolResult:
    """Read the scene: objects (summary), object (full detail for `names`), datablocks, missing_files, libraries,
    path (the real .blend path), materials, cameras_lights. `fields` trims per-object output."""
    return await _call("scene_query", section=section, names=names, fields=fields, limit=limit)


@mcp.tool()
async def scene_edit(ops: list[dict[str, Any]], verify: Literal[0, 1] = 0) -> CallToolResult:
    """Declarative edits with no bpy.ops context traps. The whole batch commits as one revision or none of it
    does; names are resolved before anything changes. Each op is {op, ...fields}; see the op schema for every op
    and field. `verify: 1` runs Tier 1 checks on the result."""
    return await _call("scene_edit", ops=ops, verify=verify)


@mcp.tool()
async def run_python(code: str, dry_run: bool = False, timeout_s: int = 30) -> CallToolResult:
    """Escape hatch: run bpy code in the warm Blender 5.2 worker. It is linted against the live RNA index first
    (stale APIs, removed operators, renamed sockets and blocked calls fail before anything runs, with a hint),
    then executed under guards; any failure rolls back to HEAD. Set `result = ...` to return a value.
    `dry_run: true` lints only."""
    return await _call("run_python", code=code, dry_run=dry_run, timeout_s=timeout_s)


@mcp.tool()
async def verify(tier: Literal[0, 1] = 1, checks: list[str] | None = None, objects: list[str] | None = None,
                 ground_z: float = 0.0, budgets: dict[str, int] | None = None,
                 tolerances: dict[str, float] | None = None, symmetry: dict[str, str] | None = None,
                 autofix: bool = False, autofix_ids: list[str] | None = None,
                 allow_lossy: bool = False) -> CallToolResult:
    """Numeric findings with fix ops. Tier 0: manifest checks (names, materials, missing files, transforms,
    budgets). Tier 1 adds geometry: ground_contact, interpenetration, clearance, manifold, normals, degenerate,
    loose_parts, symmetry, uv. `autofix` applies the safe fixes plus `autofix_ids` (ids from HEAD's latest verify)
    as one revision. Set `allow_lossy: true` to permit mesh write-backs that drop custom attributes/groups/shape keys."""
    return await _call("verify", tier=tier, checks=checks, objects=objects, ground_z=ground_z, budgets=budgets,
                       tolerances=tolerances, symmetry=symmetry, autofix=autofix, autofix_ids=autofix_ids,
                       allow_lossy=allow_lossy)


@mcp.tool()
async def render_views(kind: Literal["contact_sheet", "final", "turntable"] = "contact_sheet",
                       views: list[str | dict[str, float]] | None = None, passes: list[str] | None = None,
                       size: int = 384, samples: int = 32, frames: int = 48, overlay_findings: bool = True,
                       inline: bool = False, max_inline_px: int = 768, elevation_deg: float = 20.0,
                       out_dir: str | None = None, device: Literal["auto", "cpu"] = "auto") -> CallToolResult:
    """Images for humans. contact_sheet: CPU diagnostic passes (depth, normal, id, wire, clay) with findings drawn
    on. final: denoised Cycles (OptiX behind a VRAM guard, or Metal, else CPU) of `views` (front, right, top, iso, back,
    left, or {azimuth_deg, elevation_deg, distance}) in one grid PNG. turntable: `frames` Cycles frames around
    the scene. Files are written to disk; `inline: true` adds a thumbnail."""
    return await _call("render_views", kind=kind, views=views, passes=passes, size=size, samples=samples,
                       frames=frames, overlay_findings=overlay_findings, inline=inline, max_inline_px=max_inline_px,
                       elevation_deg=elevation_deg, out_dir=out_dir, device=device)


@mcp.tool()
async def mesh_process(source: str | dict[str, str], steps: list[str] | None = None, target_tris: int = 20000,
                       export: dict[str, str] | None = None, add_to_scene: dict[str, Any] | None = None,
                       write_back: bool | None = None, allow_lossy: bool = False) -> CallToolResult:
    """Repair, decimate, UV-unwrap and export a mesh natively. `source`: a mesh file path or {"object": name}.
    Steps (default all, in order): weld, clean, debris, fix_normals, fill_holes, manifold_check, decimate,
    manifold_check, uv_unwrap. `export: {path}` writes a file; `add_to_scene: {name, location}` adds the result.
    Write-back preserves per-face materials and smooth shading; set `allow_lossy: true` to drop custom attributes,
    vertex groups, shape keys, or UV layers."""
    return await _call("mesh_process", source=source, steps=steps, target_tris=target_tris, export=export,
                       add_to_scene=add_to_scene, write_back=write_back, allow_lossy=allow_lossy)


@mcp.tool()
async def scene_save(path: str | None = None) -> CallToolResult:
    """Write the scene to .blend, glb, gltf, fbx, obj, usd, stl or ply. No path saves over the source .blend."""
    return await _call("scene_save", path=path)


@mcp.tool()
async def rev_log(branch: str | None = None, all: bool = False, limit: int = 20) -> CallToolResult:
    """Revision history: head, branches, and per revision its tool, summary, diff stats and verify errors."""
    return await _call("rev_log", branch=branch, all=all, limit=limit)


@mcp.tool()
async def rev_diff(a: str, b: str = "HEAD", detail: bool = False) -> CallToolResult:
    """Diff two revisions or branches from their stored manifests."""
    return await _call("rev_diff", a=a, b=b, detail=detail)


@mcp.tool()
async def rev_checkout(target: str, mode: Literal["rollback", "switch"],
                       new_branch: str | None = None) -> CallToolResult:
    """rollback: move the current branch back to `target` (later revisions stay addressable). switch: move HEAD
    to a branch or revision. `new_branch` starts a branch there (target='HEAD' just writes the pointer)."""
    return await _call("rev_checkout", target=target, mode=mode, new_branch=new_branch)


@mcp.tool()
async def bpy_lookup(query: str, limit: int = 10) -> CallToolResult:
    """Exact docs from the running Blender: `bpy.ops.mod.op` (params, enums), `bpy.types.Type[.attr]`,
    `node:<bl_idname>` (real socket names), or free text (fuzzy search over the RNA index)."""
    return await _call("bpy_lookup", query=query, limit=limit)


@mcp.tool()
async def status() -> CallToolResult:
    """Versions, worker and helper PIDs, RSS, uptime and restarts, VRAM, repo path and HEAD."""
    return await _call("status")


# --------------------------------------------------------------------------- schema post-processing

def _flatten(s):
    """Drop anyOf-null and null defaults recursively; inline nothing else (pydantic emits no $defs here)."""
    if isinstance(s, dict):
        if "anyOf" in s:
            alts = [a for a in s["anyOf"] if a != {"type": "null"}]
            if len(alts) == 1:
                rest = {k: v for k, v in s.items() if k != "anyOf"}
                s = {**alts[0], **rest}
        if s.get("default", 0) is None:
            s = {k: v for k, v in s.items() if k != "default"}
        return {k: _flatten(v) for k, v in s.items()}
    if isinstance(s, list):
        return [_flatten(x) for x in s]
    return s


def _finish():
    tools = mcp._tool_manager._tools
    tools["scene_open"].fn = _scene_open
    for t in tools.values():
        t.parameters = _flatten(t.parameters)
        t.parameters.pop("title", None)
        for p in t.parameters.get("properties", {}).values():
            p.pop("title", None)
        assert "$defs" not in json.dumps(t.parameters), t.name
    tools["scene_edit"].parameters["properties"]["ops"]["items"] = OP_SCHEMA


_finish()


def main():
    try:
        mcp.run("stdio")
    finally:
        if "engine" in _STATE:
            _STATE["engine"].close()
