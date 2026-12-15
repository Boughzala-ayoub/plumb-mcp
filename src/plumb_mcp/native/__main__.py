"""The native helper: `python -m plumb_mcp.native` (PLAN 3.4, native helper protocol).

JSON lines over stdin/stdout: one READY line, then {"id", "method", "params"} in and {"id", "ok", "result" |
"error", "ms"} out. Exits on stdin EOF. All heavy native wheels load here and never in the MCP server, so a
segfault in one of them (Phase 0: xatlas) kills this process only and the server reports NATIVE_CRASHED.
"""
import json
import os
import sys
import time
import traceback

PROTO = sys.stdout
sys.stdout = sys.stderr  # a stray print from any library must never corrupt the framing

from ..procs import watch_parent  # noqa: E402

watch_parent()  # before the slow imports

import numpy as np  # noqa: E402
import trimesh  # noqa: E402

from ..manifest import PlumbError  # noqa: E402
from . import geom, meshproc, verify, views  # noqa: E402

CACHE = geom.Cache()


def _ping(p):
    return {"pong": True, "pid": os.getpid()}


def _sleep(p):  # diagnostics: a call that is still running when a test kills the helper
    time.sleep(float(p.get("s", 1.0)))
    return {"slept": p.get("s", 1.0)}


def _crash(p):  # diagnostics: a native SIGSEGV, like a crashing wheel (ctypes would catch an access violation)
    import faulthandler
    faulthandler.disable()
    faulthandler._sigsegv()


METHODS = {"ping": _ping, "sleep": _sleep, "crash": _crash,
           "verify": lambda p: verify.run(p, CACHE),
           "meshproc": meshproc.run, "finalize": meshproc.finalize,
           "contact_sheet": lambda p: views.contact_sheet(p, CACHE)}


def _plain(o):
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    return repr(o)


def main():
    box = trimesh.creation.box()
    engine = type(box.ray).__module__
    ready = {"ready": True, "pid": os.getpid(), "python": sys.version.split()[0],
             "embree": geom.embree(box), "ray_engine": engine}
    PROTO.write(json.dumps(ready) + "\n")
    PROTO.flush()
    for line in sys.stdin:
        if not line.strip():
            continue
        t = time.perf_counter()
        req = json.loads(line)
        try:
            fn = METHODS.get(req.get("method"))
            if fn is None:
                raise PlumbError("INVALID_ARGS", f"unknown native method {req.get('method')!r}")
            resp = {"id": req.get("id"), "ok": True, "result": fn(req.get("params") or {})}
        except PlumbError as e:
            resp = {"id": req.get("id"), "ok": False, "error": e.to_dict()}
        except Exception as e:
            resp = {"id": req.get("id"), "ok": False, "error": {"code": "EXEC_ERROR",
                    "message": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()[-2000:]}}
        resp["ms"] = round((time.perf_counter() - t) * 1000, 2)
        PROTO.write(json.dumps(resp, default=_plain) + "\n")
        PROTO.flush()


if __name__ == "__main__":
    main()
