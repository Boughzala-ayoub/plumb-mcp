"""Plumb warm worker. Runs inside Blender (PLAN 3.4):

    blender --background --factory-startup --python-exit-code 1 --python <pkg>/worker/main.py

Env: PLUMB_WORKER_TOKEN (auth, never argv), PLUMB_PKG_DIR (the plumb_mcp package dir), BLENDER_USER_RESOURCES.
Prints one `PLUMB_WORKER_READY {json}` line, then serves one authenticated JSON-lines TCP connection on
127.0.0.1 from Blender's main thread. Exits on EOF or on a bad token.

Imports: Blender's Python 3.13 must never see the venv's cp311 wheels, so nothing here touches sys.path. The
shared stdlib module (manifest.py) and the worker modules load by file path into synthetic packages
`_plumb_shared` (-> PLUMB_PKG_DIR) and `_plumb_worker` (-> PLUMB_PKG_DIR/worker).
"""
import contextlib
import hmac
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import socket
import sys
import time
import traceback

import bpy

PKG_DIR = os.environ["PLUMB_PKG_DIR"]
TOKEN = os.environ.pop("PLUMB_WORKER_TOKEN")  # popped so snippet code can't read it from os.environ


def _package(name, path):
    spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = [path]
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    return mod


_package("_plumb_shared", PKG_DIR)
_package("_plumb_worker", os.path.join(PKG_DIR, "worker"))
if os.name == "posix":  # on Windows the server's Job Object does this
    importlib.import_module("_plumb_shared.procs").watch_parent()
M = importlib.import_module("_plumb_shared.manifest")
# Importing ops captures Plumb's own operator callables (ops.OPS) before any snippet code or a future
# Phase 3 `_op_create_function` patch can run, so the guard can never block Plumb's own persistence.
ops = importlib.import_module("_plumb_worker.ops")
introspect = importlib.import_module("_plumb_worker.introspect")
guarded = importlib.import_module("_plumb_worker.guarded")  # Phase 3 run_python: lint + L3 guard
render = importlib.import_module("_plumb_worker.render")  # Phase 3 Tier 3: Cycles final / turntable
OPS = ops.OPS
PlumbError = M.PlumbError

STATE = {"logical_path": None, "updated": set(), "gpu_ms": None, "started": time.time()}


@bpy.app.handlers.persistent
def _on_depsgraph(scene, depsgraph):
    for u in depsgraph.updates:
        try:
            STATE["updated"].add(f"{type(u.id.original).__name__}:{u.id.name}")
        except (ReferenceError, AttributeError):
            pass


def _enable_gpu():
    """--factory-startup leaves Cycles on NONE; enable the OptiX (or, on macOS, Metal) devices once per spawn (SP5)."""
    t = time.perf_counter()
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = render.BACKEND
        prefs.refresh_devices()
        for d in prefs.get_devices_for_type(render.BACKEND):
            # macOS VMs expose an "Apple Paravirtual device" that is no real Metal GPU: leave those on CPU
            d.use = d.type == render.BACKEND and "paravirtual" not in d.name.lower()
    except Exception as e:  # no usable GPU: Cycles stays on CPU, renders report it (Phase 3)
        STATE["gpu_error"] = f"{type(e).__name__}: {e}"
    STATE["gpu_ms"] = round((time.perf_counter() - t) * 1000, 1)


def _settle():
    """Make the live state equal to what a save persists: purge orphans (a 0-user ID is not written, and an
    ID used only by one is written with 0 users) and bring matrix_world and the depsgraph up to date."""
    bpy.data.orphans_purge(do_local_ids=True, do_linked_ids=True, do_recursive=True)
    bpy.context.view_layer.update()


def _manifest():
    m, timing = introspect.manifest()
    return {"manifest": m, "timing": timing}


# --------------------------------------------------------------------------- methods

def m_ping(p):
    return {"pong": True, "pid": os.getpid(), "blender": bpy.app.version_string}


def m_worker_info(p):
    mods = {n: getattr(m, "__file__", None) for n, m in list(sys.modules.items())}
    prefs = bpy.context.preferences.addons["cycles"].preferences
    import numpy
    return {"pid": os.getpid(), "blender": bpy.app.version_string, "python": sys.version,
            "executable": sys.executable, "sys_path": list(sys.path),
            "modules": mods,
            "numpy_file": numpy.__file__, "logical_path": STATE["logical_path"], "filepath": bpy.data.filepath,
            "cycles_compute_device_type": prefs.compute_device_type,
            "cycles_devices_used": [d.name for d in prefs.devices if d.use],  # the CPU is in here too
            "cycles_gpu": render.gpu(), "gpu_ms": STATE["gpu_ms"],
            "gpu_error": STATE.get("gpu_error"), "user_resources": bpy.utils.resource_path("USER"),
            "uptime_s": round(time.time() - STATE["started"], 1)}


def m_open(p):
    """{path} opens a .blend; {new: true} starts empty; {import: path} imports into an empty scene."""
    if p.get("path"):
        OPS["open_mainfile"](filepath=p["path"], load_ui=False)
        STATE["logical_path"] = p["path"]
    else:
        OPS["read_homefile"](use_empty=True)
        STATE["logical_path"] = None
        if p.get("import"):
            ops.run_batch([{"op": "import", "path": p["import"]}])
    _settle()
    return {"blender": bpy.app.version_string, "logical_path": STATE["logical_path"]}


def m_manifest(p):
    bpy.context.view_layer.update()
    return _manifest()


def m_query(p):
    return introspect.query(p["section"], p.get("names"), p.get("fields"), p.get("limit", 200), STATE)


def m_edit(p):
    """{ops} and/or {imports: [import_geometry items]}. Imports run first: a fix that rewrites mesh data and an
    apply_transform on the same object must bake the scale into the new data, not the old."""
    results, warnings = [], []
    for i, it in enumerate(p.get("imports") or []):
        try:
            results.append(ops.import_geometry(it, warnings))
        except PlumbError as e:
            e.extra["mutated"] = True if i else e.extra.get("mutated", True)
            raise
    if p.get("ops") or not p.get("imports"):
        try:
            r, w = ops.run_batch(p.get("ops"))
        except PlumbError as e:
            if p.get("imports"):
                e.extra["mutated"] = True
            raise
        results += r
        warnings += w
    _settle()
    return {"results": results, "warnings": warnings, **_manifest()}


def m_export_geometry(p):
    return introspect.export_geometry(p["items"])


def m_npz_op(p):
    return ops.npz_op(p)


def m_exec(p):
    """Bare exec (Phase 1, engine.exec_python). run_python uses m_lint + m_run (guarded.py)."""
    code = p["code"]
    try:
        compiled = compile(code, "<run_python>", "exec")
    except SyntaxError as e:
        raise PlumbError("SYNTAX", f"{e.msg}", line=e.lineno, col=e.offset, mutated=False)
    # Clear the change signal right before exec, after a forced update, so load-time and earlier updates
    # can never make a read-only snippet commit (B1 / SP13).
    bpy.context.view_layer.update()
    STATE["updated"].clear()
    ns = {"bpy": bpy, "__name__": "__plumb_exec__", "result": None}
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            exec(compiled, ns)
    except Exception as e:
        line = next((f.lineno for f in reversed(traceback.extract_tb(e.__traceback__))
                     if f.filename == "<run_python>"), None)
        raise PlumbError("EXEC_ERROR", f"{type(e).__name__}: {e}", line=line, stdout=buf.getvalue()[-4000:],
                         mutated=True)
    bpy.context.view_layer.update()
    updated = sorted(STATE["updated"])
    _settle()
    return {"result": _jsonable(ns.get("result")), "stdout": buf.getvalue()[-20000:], "updated_ids": updated,
            **_manifest()}


def m_lint(p):
    """run_python L0-L2 against the live RNA index (nothing runs)."""
    return guarded.lint(p["code"])


def m_run(p):
    """run_python L3: guarded exec. The engine lints first (a separate call, so timeout_s covers only exec)."""
    r = guarded.run(p["code"], STATE)
    updated = sorted(STATE["updated"])
    _settle()
    return {**r, "result": _jsonable(r["result"]), "updated_ids": updated, **_manifest()}


def m_lookup(p):
    return introspect.lookup(p["query"], p.get("limit", 10), guarded.hint_tables())


def m_index_info(p):
    return guarded.index_info()


def m_render(p):
    return render.render(p, STATE)


def _save_blend(path):
    """The only way the worker writes a .blend: always a copy, so the session's own file path never changes
    and nothing ever saves 'the current file' over the user's source (B4)."""
    t = time.perf_counter()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    OPS["save_as_mainfile"](filepath=path, copy=True, compress=False, relative_remap=True)
    return {"path": path, "ms": round((time.perf_counter() - t) * 1000, 2), "bytes": os.path.getsize(path)}


def m_snapshot(p):
    return _save_blend(p["path"])


def m_load_snapshot(p):
    t = time.perf_counter()
    OPS["open_mainfile"](filepath=p["path"], load_ui=False)
    STATE["logical_path"] = p.get("logical_path")
    bpy.context.view_layer.update()
    return {"filepath": bpy.data.filepath, "ms": round((time.perf_counter() - t) * 1000, 2)}


EXPORTERS = {".glb": ("export_gltf", {"export_format": "GLB"}), ".gltf": ("export_gltf", {"export_format": "GLTF_SEPARATE"}),
             ".fbx": ("export_fbx", {}), ".obj": ("export_obj", {}), ".usd": ("export_usd", {}),
             ".usda": ("export_usd", {}), ".usdc": ("export_usd", {}), ".usdz": ("export_usd", {}),
             ".stl": ("export_stl", {}), ".ply": ("export_ply", {})}


def m_save_as(p):
    path = p["path"]
    ext = os.path.splitext(path)[1].lower()
    if ext == ".blend":
        return {"format": "blend", **_save_blend(path)}
    if ext not in EXPORTERS:
        raise PlumbError("INVALID_ARGS", f"unsupported format {ext!r}",
                         did_you_mean=M.did_you_mean(ext, [".blend", *EXPORTERS]))
    name, kw = EXPORTERS[ext]
    t = time.perf_counter()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    OPS[name](filepath=path, **kw)
    return {"format": ext[1:], "path": path, "ms": round((time.perf_counter() - t) * 1000, 2),
            "bytes": os.path.getsize(path) if os.path.exists(path) else None}


METHODS = {"ping": m_ping, "worker_info": m_worker_info, "open": m_open, "manifest": m_manifest, "query": m_query,
           "edit": m_edit, "exec": m_exec, "snapshot": m_snapshot, "load_snapshot": m_load_snapshot,
           "save_as": m_save_as, "export_geometry": m_export_geometry, "npz_op": m_npz_op,
           "lint": m_lint, "run": m_run, "lookup": m_lookup, "index_info": m_index_info, "render": m_render}


def _jsonable(v):
    try:
        json.dumps(v)
        return v
    except (TypeError, ValueError):
        if isinstance(v, dict):
            return {str(k): _jsonable(x) for k, x in v.items()}
        if isinstance(v, (list, tuple, set)):
            return [_jsonable(x) for x in v]
        return repr(v)


# --------------------------------------------------------------------------- loop

def serve():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(120)  # the client connects right after READY; give up if it never does
    print("PLUMB_WORKER_READY " + json.dumps({"port": srv.getsockname()[1], "pid": os.getpid(),
                                              "blender": bpy.app.version_string}), flush=True)
    try:
        conn, _ = srv.accept()
    except socket.timeout:
        return
    finally:
        srv.close()
    conn.settimeout(None)
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    rfile = conn.makefile("rb")
    for raw in rfile:
        t = time.perf_counter()
        try:
            req = json.loads(raw)
        except ValueError:
            break
        if not hmac.compare_digest(str(req.get("token", "")), TOKEN):
            break
        rid = req.get("id")
        try:
            fn = METHODS.get(req.get("method"))
            if fn is None:
                raise PlumbError("INVALID_ARGS", f"unknown worker method {req.get('method')!r}",
                                 did_you_mean=M.did_you_mean(req.get("method"), METHODS))
            resp = {"id": rid, "ok": True, "result": fn(req.get("params") or {})}
        except PlumbError as e:
            resp = {"id": rid, "ok": False, "error": e.to_dict()}
        except Exception as e:
            resp = {"id": rid, "ok": False, "error": {"code": "EXEC_ERROR", "message": f"{type(e).__name__}: {e}",
                                                      "traceback": traceback.format_exc()[-2000:], "mutated": True}}
        resp["ms"] = round((time.perf_counter() - t) * 1000, 3)
        conn.sendall((json.dumps(resp, default=repr) + "\n").encode())
    conn.close()


if __name__ == "__main__":
    bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph)
    _enable_gpu()
    serve()
