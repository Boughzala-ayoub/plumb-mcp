"""run_python inside the worker (PLAN 3.2 run_python, L2 + L3). Runs inside Blender.

- `lint(code)`: lint.py L0-L2 against the live RNA index (built once per worker, cached on disk per Blender build
  and index schema). A miss in the index is re-asked from the running binary (`Live`), so a stale cache or a
  class registered earlier in the session can never produce a false STALE_API.
- `run(code)`: L3. While the snippet runs, and only then, `bpy.ops._op_create_function` is wrapped (the technique
  upstream's weak sandbox uses) so blocked operators raise, and `sys.exit`, `os._exit`, `os.abort`, `exit()` and
  `quit()` raise too. The raised `Blocked` derives from BaseException so the snippet's `except Exception` can't
  swallow it, and a bare `except:` that does is still caught afterwards. Plumb's own calls never run inside the
  window, so its persistence never trips the guard (ops.OPS is captured at import anyway).
- Poll failures are not pre-checked: SP1 showed `ed.undo.poll()` returns False although the call works. Blender's
  own `Operator bpy.ops.x.poll() failed, context is incorrect` RuntimeError maps to POLL_FAILED with the mode, the
  active object, the selection and the matching scene_edit or data-API route.
- Runtime failures that a hint-table entry explains (a KeyError on a renamed socket, an AttributeError on a removed
  name, a missing operator, `import bgl`) come back as STALE_API with `hinted_after_failure`, never as caught
  pre-exec. This is not a security sandbox.
"""
import builtins
import contextlib
import importlib.util
import io
import math
import os
import sys
import time
import traceback

import bpy
import bpy.ops as _bpy_ops

from _plumb_shared import lint as L
from _plumb_shared.manifest import PlumbError

from . import introspect

POLL_HINTS = {
    "object.transform_apply": "scene_edit {op: 'apply_transform', names: [...]}",
    "object.shade_smooth": "scene_edit {op: 'shade', mode: 'smooth'} or mesh.shade_smooth()",
    "object.shade_flat": "scene_edit {op: 'shade', mode: 'flat'} or mesh.shade_flat()",
    "object.shade_auto_smooth": "scene_edit {op: 'shade', mode: 'auto', angle_deg: 30}",
    "object.modifier_apply": "scene_edit {op: 'modifier', action: 'apply', names: [...], name: ...}",
    "object.origin_set": "scene_edit {op: 'set_origin', to: 'geometry_center' | 'bounds_bottom' | 'world_origin'}",
    "object.delete": "scene_edit {op: 'delete'} or bpy.data.objects.remove(ob)",
    "object.duplicate": "scene_edit {op: 'duplicate'} or ob.copy() plus collection.objects.link()",
    "object.parent_set": "scene_edit {op: 'parent'} or child.parent = parent",
    "object.mode_set": "set an active object first: bpy.context.view_layer.objects.active = ob",
    "mesh.": "mesh operators need edit mode on an active mesh. Use bmesh (bm = bmesh.new(); bm.from_mesh(me); "
             "...; bm.to_mesh(me)) or scene_edit ops (recalc_normals, merge_by_distance, symmetrize).",
    "view3d.": "there is no 3D View in background mode: use the data API (scene.cursor.location, ob.location) "
               "or scene_edit.",
    "transform.": "use the data API (ob.location, ob.rotation_euler, ob.matrix_world) or scene_edit transform.",
    "uv.": "UV operators need edit mode: use mesh_process steps=['uv_unwrap'] or bmesh UV layers.",
}
POLL_GENERIC = ("Blender runs headless here, with no editor area. Set bpy.context.view_layer.objects.active and "
                "select the object, wrap the call in `with bpy.context.temp_override(object=ob, active_object=ob, "
                "selected_objects=[ob]):`, or use the data API or scene_edit.")


class Blocked(BaseException):
    """BaseException on purpose: `except Exception` in the snippet must not swallow it."""

    def __init__(self, what, reason):
        super().__init__(f"{what} is blocked in run_python: {reason}")
        self.what = what


# --------------------------------------------------------------------------- the live index

class Live:
    """Answers lint.Index misses from the running binary."""

    def __init__(self, data):
        self.enums = introspect._Enums(data["enums"])
        self.common = set(data.get("struct_common", ()))

    def struct(self, name):
        cls = getattr(bpy.types, name, None)
        rna = getattr(cls, "bl_rna", None)
        if rna is None:
            return None
        return introspect.struct_entry(cls, rna, self.enums, self.common)

    def op(self, opid):
        mod, _, name = opid.partition(".")
        if not name or mod.startswith("_") or name.startswith("_"):
            return None
        try:
            return introspect.op_entry(getattr(getattr(bpy.ops, mod), name), self.enums)
        except Exception:
            return None

    def node(self, idname):
        return introspect.node_info(idname)

    def module(self, name):
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            return False


_INDEX = {}


def index():
    if "ix" not in _INDEX:
        data, info = introspect.load_index(L.INDEX_SCHEMA)
        _INDEX["ix"], _INDEX["info"] = L.Index(data, Live(data)), info
    return _INDEX["ix"]


def index_info():
    index()
    ix = _INDEX["ix"]
    return {**_INDEX["info"], "structs": len(ix.structs), "ops": len(ix.ops), "names": len(ix.all_names())}


def lint(code):
    t = time.perf_counter()
    ix = index()
    r = L.lint(code, ix)
    for d in r["errors"] + r["warnings"]:
        d.pop("_stale", None)
    r["ms"] = round((time.perf_counter() - t) * 1000, 2)
    return r


def hint_tables():
    return {"nodes": L.NODE_HINTS, "ops": L.OP_HINTS, "attrs": L.ATTR_HINTS, "types": L.TYPE_HINTS,
            "blocked": sorted(L.BLOCKED_OPS)}


# --------------------------------------------------------------------------- L3 guard

@contextlib.contextmanager
def guard(state):
    """Active only while the snippet runs."""
    orig = _bpy_ops._op_create_function

    def create(module, func):
        opid = f"{module}.{func}"
        reason = L.blocked_reason(opid)
        if reason is None:
            return orig(module, func)

        def blocked(*a, **kw):
            state["blocked"] = f"bpy.ops.{opid}"
            raise Blocked(f"bpy.ops.{opid}", reason)
        return blocked

    def stop(what):
        def f(*a, **kw):
            state["blocked"] = what
            raise Blocked(what, "it would end the worker process")
        return f

    saved = [(o, a, getattr(o, a)) for o, a in ((sys, "exit"), (os, "_exit"), (os, "abort"), (builtins, "exit"),
                                                 (builtins, "quit")) if hasattr(o, a)]
    _bpy_ops._op_create_function = create
    for o, a, _ in saved:
        setattr(o, a, stop(f"{getattr(o, '__name__', 'builtins')}.{a}" if o is not builtins else f"{a}()"))
    try:
        yield
    finally:
        _bpy_ops._op_create_function = orig
        for o, a, v in saved:
            setattr(o, a, v)


def _poll_context(opid):
    vl = bpy.context.view_layer
    act = vl.objects.active
    hint = next((h for k, h in POLL_HINTS.items() if (opid == k or (k.endswith(".") and opid.startswith(k)))),
                None)
    return {"op": opid, "mode": bpy.context.mode, "active_object": act.name if act else None,
            "active_type": act.type if act else None, "selected": sum(1 for o in vl.objects if o.select_get()),
            "area": None, "background": bool(bpy.app.background),
            "hint": f"{hint.rstrip('.')}. {POLL_GENERIC}" if hint else POLL_GENERIC}


def _map(e, out):
    """A snippet's exception -> PlumbError (stage exec, never caught pre-exec)."""
    line = next((f.lineno for f in reversed(traceback.extract_tb(e.__traceback__)) if f.filename == "<run_python>"),
                None)
    name, msg = type(e).__name__, str(e)
    base = {"line": line, "stdout": out[-4000:], "mutated": True, "caught_pre_exec": False, "stage": "exec",
            "exception": name}
    if isinstance(e, (Blocked, SystemExit)):
        what = getattr(e, "what", "SystemExit")
        return PlumbError("BLOCKED_OP", f"{msg if isinstance(e, Blocked) else 'SystemExit would end the worker'}",
                          hint=L.BLOCKED_HINT, blocked=what, **base)
    if "poll() failed" in msg or "context is incorrect" in msg:
        opid = msg.split("bpy.ops.", 1)[1].split(".poll", 1)[0] if "bpy.ops." in msg else None
        ctx = _poll_context(opid or "?")
        return PlumbError("POLL_FAILED", f"{name}: {msg}", hint=ctx.pop("hint"), context=ctx, **base)
    hname, hint = L.runtime_hint(name, msg)
    if hint:
        return PlumbError("STALE_API", f"{name}: {msg}", hint=hint["hint"], removed_in=hint["removed_in"],
                          name=hname, hinted_after_failure=True, **base)
    return PlumbError("EXEC_ERROR", f"{name}: {msg}", traceback=traceback.format_exc()[-2000:], **base)


def run(code, state):
    """Guarded exec. Returns {result, stdout, updated_ids, exec_ms, zero_scale}; the caller settles and dumps the
    manifest. Raises PlumbError (mutated=True) on any failure, so the engine reloads HEAD."""
    compiled = compile(code, "<run_python>", "exec")
    bpy.context.view_layer.update()  # clear the change signal right before exec (B1 / SP13)
    state["updated"].clear()
    ns = {"bpy": bpy, "__name__": "__plumb_exec__", "result": None}
    buf = io.StringIO()
    gs = {"blocked": None}
    t = time.perf_counter()
    try:
        with guard(gs), contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            exec(compiled, ns)
        if gs["blocked"]:  # a bare `except:` swallowed it
            raise Blocked(gs["blocked"], "the snippet caught the block, the call is rejected anyway")
    except BaseException as e:  # noqa: B902 (SystemExit and Blocked included: the worker must survive)
        raise _map(e, buf.getvalue()) from None
    exec_ms = round((time.perf_counter() - t) * 1000, 2)
    bpy.context.view_layer.update()  # matrix_world must reflect what the snippet set
    touched = {o.name for o in bpy.data.objects if f"Object:{o.name}" in state["updated"]}
    # only objects this snippet touched: a NaN already in the scene must not fail every later call
    bad = [n for n in sorted(touched) if not all(math.isfinite(v) for row in bpy.data.objects[n].matrix_world for v in row)]
    if bad:
        raise PlumbError("EXEC_ERROR", f"the snippet left non-finite (NaN or inf) transforms on {bad[:10]}",
                         hint="check divisions and normalisations; the scene was rolled back", objects=bad[:50],
                         mutated=True, caught_pre_exec=False, stage="post", stdout=buf.getvalue()[-4000:])
    zero = [n for n in sorted(touched) if any(abs(v) < 1e-12 for v in bpy.data.objects[n].scale)]
    return {"result": ns.get("result"), "stdout": buf.getvalue()[-20000:], "exec_ms": exec_ms, "zero_scale": zero}
