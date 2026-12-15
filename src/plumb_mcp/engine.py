"""Plumb's tools as plain Python (Phases 1-2; server.py wraps these in MCP in Phase 3).

Every public method returns the PLAN 3.1 envelope:
    {"ok": true, "rev", "branch", "ran_on", "ms", "result", "diff", "findings", "warnings"}
    {"ok": false, "error": {"code", "message", ...}, "rolled_back_to"?, "ms"}

ran_on: "server" (answered in this process from manifests and the revision log), "native" (the native helper
process), "worker" (the Blender worker). This module stays stdlib-only: heavy wheels live in the native helper.
"""
import functools
import hashlib
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

from . import manifest as M
from . import tier0
from .manifest import PlumbError
from .native_client import NativeClient
from .revstore import RevStore, fingerprint
from .worker_client import WorkerClient

SERVER_VERSION = "0.1.1"
QUERY_SECTIONS = ("objects", "object", "datablocks", "missing_files", "libraries", "path", "materials",
                  "cameras_lights")
TIER1 = ("ground_contact", "interpenetration", "clearance", "manifold", "normals", "degenerate", "loose_parts",
         "symmetry", "uv")  # mirrors native/verify.py CHECKS (not imported: it pulls numpy)
CHECK_ORDER = tier0.CHECKS + TIER1
TOLERANCES = {"contact_mm": 1.0, "clearance_mm": 0.0, "penetration_mm": 0.5, "symmetry_mm": 1.0, "uv_overlap": 0.005}
MESH_STEPS = ("weld", "clean", "debris", "fix_normals", "fill_holes", "manifold_check", "decimate", "uv_unwrap")
DEFAULT_STEPS = ["weld", "clean", "debris", "fix_normals", "fill_holes", "manifold_check", "decimate",
                 "manifold_check", "uv_unwrap"]
GEOM_TYPES = ("MESH", "CURVE", "SURFACE", "FONT", "META")
# Above this the worker's smart_project unwraps instead of xatlas. The Phase 2 bisect
# (bench/results/phase2_xatlas_bisect.json) found no crash on S4's real meshes up to 140k tris; xatlas 0.0.11's
# segfault is input-specific (the regular 81,920-tri icosphere crashes, the same sphere decimated to 60k does not)
# and is recovered by the NATIVE_CRASHED fallback. So the cap is about time: xatlas takes ~9 s at 60k, ~48 s at 140k.
XATLAS_MAX_TRIS = int(os.environ.get("PLUMB_XATLAS_MAX_TRIS", 60000))


HEAVY_MODULES = ("numpy", "scipy", "trimesh", "manifold3d", "fast_simplification", "xatlas", "embreex", "rtree",
                 "PIL", "pymeshlab", "open3d")
_NVML = {}


def _nvml():
    """NVML handle of GPU 0, or None. nvidia-ml-py is pure ctypes, so it may live in the server."""
    if "h" not in _NVML:
        try:
            import pynvml
            pynvml.nvmlInit()
            _NVML["mod"], _NVML["h"] = pynvml, pynvml.nvmlDeviceGetHandleByIndex(0)
        except Exception:
            _NVML["h"] = None
    return _NVML["h"]


def vram_info():
    """{free_mb, used_mb, total_mb, forced?}. PLUMB_FORCE_FREE_VRAM_MB overrides free (tests, risk 4)."""
    h = _nvml()
    out = {"free_mb": None, "used_mb": None, "total_mb": None}
    if h is not None:
        m = _NVML["mod"].nvmlDeviceGetMemoryInfo(h)
        out = {"free_mb": m.free // 2**20, "used_mb": m.used // 2**20, "total_mb": m.total // 2**20}
    if os.environ.get("PLUMB_FORCE_FREE_VRAM_MB"):
        out.update(free_mb=int(os.environ["PLUMB_FORCE_FREE_VRAM_MB"]), forced=True)
    return out


class VramSampler:
    """Device-used VRAM peak minus the baseline right before, sampled every 50 ms (PLAN 4.4: a device delta,
    other apps add noise). delta_mb is None without NVML."""

    def __enter__(self):
        import threading
        self.delta_mb, self._stop = None, threading.Event()
        h = _nvml()
        if h is None:
            return self
        get = _NVML["mod"].nvmlDeviceGetMemoryInfo
        self._base = self._peak = get(h).used

        def poll():
            while not self._stop.wait(0.05):
                self._peak = max(self._peak, get(h).used)
        self._t = threading.Thread(target=poll, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if getattr(self, "_t", None):
            self._t.join()
            self.delta_mb = round((self._peak - self._base) / 2**20, 1)


def _counts(findings):
    out = {"total": len(findings)}
    for f in findings:
        out[f["severity"]] = out.get(f["severity"], 0) + 1
    return out


def _finding_id(rev, f):
    """Stable finding id derived from identity (check, objects, fix, where, message), not list index,
    so filtered vs full verify runs never assign the same id to a different object or fix."""
    key = {"check": f["check"], "objects": f["objects"], "fix": f.get("fix"),
           "where": f.get("where"), "message": f["message"]}
    h = hashlib.blake2b(json.dumps(key, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                        digest_size=5).hexdigest()
    return f"{rev}:F{h}"


def _merge_steps(steps):
    """Union of several fixes' steps in pipeline order; a decimation is always re-certified."""
    order = [s for s in MESH_STEPS[:-1] if s in steps]
    if "decimate" in steps and "manifold_check" in steps:
        order.append("manifold_check")
    return order + (["uv_unwrap"] if "uv_unwrap" in steps else [])


def _tool(ran_on):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *a, **kw):
            t0 = time.perf_counter()
            try:
                res = fn(self, *a, **kw)
            except PlumbError as e:
                out = {"ok": False, "error": e.to_dict()}
                if e.rolled_back_to:
                    out["rolled_back_to"] = e.rolled_back_to
            except Exception as e:  # a server-side bug must still come back as an envelope
                out = {"ok": False, "error": {"code": "EXEC_ERROR", "message": f"{type(e).__name__}: {e}"}}
            else:
                out = {"ok": True, "rev": self.store.head_rev() if self.store else None,
                       "branch": self.store.branch() if self.store else None, "ran_on": res.pop("_ran_on", ran_on),
                       "ms": None, "result": res.get("result", {}), "diff": res.get("diff", {}),
                       "findings": res.get("findings", []), "warnings": res.get("warnings", [])}
            out["ms"] = round((time.perf_counter() - t0) * 1000, 2)
            return out
        return wrapper
    return deco


class Engine:
    def __init__(self, blender=None, user_resources=None, mem_mb=None, idle_s=None, keep_snapshots=None,
                 scratch_dir=None):
        keep = keep_snapshots if keep_snapshots is not None else os.environ.get("PLUMB_KEEP_SNAPSHOTS", "all")
        self.keep = None if str(keep) == "all" else int(keep)
        self.scratch_dir = Path(scratch_dir or os.environ.get("PLUMB_SCRATCH_DIR")
                                or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "plumb" / "scratch")
        self.client = WorkerClient(blender, user_resources, mem_mb, idle_s, on_spawn=self._on_spawn)
        self.native = NativeClient(job=self.client.job, idle_s=idle_s)  # same Job Object as the worker
        self.store = None
        self.logical_path = None  # the user's .blend, or None for new / imported scenes
        self.started = time.time()
        self.last_timing = None
        self.last_verify = None  # (rev, findings) of the latest verify, for render_views overlays

    def close(self):
        self.native.close()
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------------ internals

    def _on_spawn(self):
        """A (re)spawned worker starts empty; put it back at HEAD."""
        if self.store is not None and self.store.head_rev():
            self._load(self.store.head_rev())

    def _load(self, rev):
        self.client.call("load_snapshot", {"path": str(self.store.snapshot_path(rev)),
                                           "logical_path": str(self.logical_path) if self.logical_path else None})

    def _need_scene(self):
        if self.store is None:
            raise PlumbError("INVALID_ARGS", "no scene is open", hint="call scene_open first")
        return self.store

    def _commit(self, tool, manifest, args, summary, allow_detached=False):
        """Snapshot the worker's state as the next revision. manifest=None (opens and external imports) loads
        the new snapshot and takes the manifest from it, so a file never saved before (whose `//` paths have
        no base yet) is described exactly as every later reload will see it."""
        store = self.store
        head = store.head_rev()
        rev = store.begin(allow_detached)
        self.client.call("snapshot", {"path": str(store.snapshot_path(rev))})
        if manifest is None:
            self._load(rev)
            manifest = self.client.call("manifest")["manifest"]
        d = M.diff(store.manifest(head) if head else None, manifest)
        store.commit(rev, tool, manifest, summary=summary, diff_stats=M.diff_stats(d), args=args)
        return rev, d

    def _rollback(self, e, head, mutated=True):
        """Put the worker back at HEAD after a failed mutating call and tag the error."""
        if mutated and e.code not in ("TIMEOUT", "WORKER_CRASHED"):  # a dead worker reloads HEAD on respawn
            self._load(head)
        e.rolled_back_to = head
        return e

    # ------------------------------------------------------------------ scene_open

    @_tool("worker")
    def scene_open(self, path=None, new=False, **kw):
        """scene_open(path=...) | scene_open(new=True) | scene_open(**{"import": "x.glb"})."""
        imp = kw.pop("import", None)
        if kw:
            raise PlumbError("INVALID_ARGS", f"unknown arguments {sorted(kw)}")
        if sum(map(bool, (path, new, imp))) != 1:
            raise PlumbError("INVALID_ARGS", "give exactly one of path, new=True or import")
        self.store, self.logical_path = None, None  # a respawn during open must not reload the old scene
        warnings, external = [], None
        if path:
            src = Path(path).resolve()
            if src.suffix.lower() != ".blend":
                raise PlumbError("INVALID_ARGS", f"scene_open path must be a .blend, got {src.name}",
                                 hint="use import= for glb, gltf, fbx, obj, usd, stl or ply")
            if not src.is_file():
                raise PlumbError("NOT_FOUND", f"file not found: {src}")
            root = src.with_suffix(".plumb")
            fresh = not RevStore.exists(root)
            store = RevStore(root, self.keep)
            self.logical_path = src
            if not fresh and store.head_rev():
                external = self._resume(store, src, warnings)
            else:
                fp = fingerprint(src)
                self.client.call("open", {"path": str(src)})
                self.store = store
                # _commit reloads the new snapshot: from here on the worker runs on revs/, and
                # bpy.data.filepath is never the user's source file
                rev, _ = self._commit("scene_open", None, {"path": str(src)}, f"open {src.name}")
                store.write_source(fp, rev)
        else:
            root = self.scratch_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.plumb"
            store = RevStore(root, self.keep)
            self.client.call("open", {"new": True} if new else {"import": str(Path(imp).resolve())})
            self.store = store
            self._commit("scene_open", None, {"new": new, "import": imp},
                         "new scene" if new else f"import {Path(imp).name}")
        head = self.store.head_rev()
        res = {"rev": head, "branch": self.store.branch(),
               "blend_path": str(self.logical_path) if self.logical_path else None, "repo_path": str(self.store.root),
               "blender_version": self.client.blender_version, "counts": M.counts(self.store.manifest(head))}
        if external:
            res["external_change"] = external
        return {"result": res, "warnings": warnings}

    def _resume(self, store, src, warnings):
        """B4: compare the source .blend with source.json; import an outside edit as a new revision."""
        self.store = store
        old = store.read_source() or {}
        fp = fingerprint(src, with_hash=False)
        if fp["size"] == old.get("size") and fp["mtime_ns"] == old.get("mtime_ns"):
            self._load(store.head_rev())
            return None
        fp = fingerprint(src)
        if fp["sha256"] == old.get("sha256"):
            store.write_source(fp, old.get("rev"))
            self._load(store.head_rev())
            return None
        previous = store.head_rev()
        self.client.call("open", {"path": str(src)})
        rev, d = self._commit("external_change", None, {"path": str(src), "sha256": fp["sha256"]},
                              f"external edit of {src.name}", allow_detached=True)
        store.write_source(fp, rev)
        warnings.append(f"{src.name} changed on disk outside Plumb; imported it as {rev}. "
                        f"The previous HEAD {previous} is one rev_checkout away.")
        return {"imported_as": rev, "previous_head": previous, "diff_stats": M.diff_stats(d)}

    # ------------------------------------------------------------------ scene_query

    @_tool("server")
    def scene_query(self, section, names=None, fields=None, limit=200):
        store = self._need_scene()
        if section not in QUERY_SECTIONS:
            raise PlumbError("INVALID_ARGS", f"unknown section {section!r}",
                             did_you_mean=M.did_you_mean(section, QUERY_SECTIONS))
        if section in ("objects", "object"):  # answered from HEAD's manifest, no worker round trip
            objs = store.manifest(store.head_rev())["objects"]
            if section == "object" and not names:
                raise PlumbError("INVALID_ARGS", "section 'object' needs names")
            sel = names or sorted(objs)
            for n in sel:
                if n not in objs:
                    raise M.not_found("object", n, objs)
            if section == "objects":
                keep = set(fields or ("type", "location", "rotation_deg", "scale", "aabb", "tris", "materials",
                                      "parent", "data", "data_users"))
                rows = [{"name": n, **{k: v for k, v in objs[n].items() if k in keep}} for n in sel[:limit]]
            else:
                rows = [{"name": n, **{k: v for k, v in objs[n].items() if not fields or k in fields}}
                        for n in sel[:limit]]
            return {"result": {section: rows, "total": len(sel), "truncated": len(sel) > limit}}
        res = self.client.call("query", {"section": section, "names": names, "fields": fields, "limit": limit})
        return {"result": res, "_ran_on": "worker"}

    # ------------------------------------------------------------------ scene_edit

    @_tool("worker")
    def scene_edit(self, ops, verify=0):
        """Atomic batch: one revision for the whole batch, or none of it (HEAD is reloaded on failure).
        verify=1 runs Tier 1 checks on the committed revision and returns findings."""
        if isinstance(verify, bool) or verify not in (0, 1):
            raise PlumbError("INVALID_ARGS", f"verify must be 0 or 1, got {verify!r}")
        store = self._need_scene()
        head = store.head_rev()
        if store.branch() is None:
            raise PlumbError("INVALID_ARGS", f"HEAD is detached at {head}; nothing was changed",
                             hint="rev_checkout(target='HEAD', mode='switch', new_branch='<name>') first")
        try:
            r = self.client.call("edit", {"ops": ops})
        except PlumbError as e:
            raise self._rollback(e, head, e.extra.get("mutated", True))
        self.last_timing = r["timing"]
        counts = {}
        for op in ops:
            counts[op["op"]] = counts.get(op["op"], 0) + 1
        summary = ", ".join(f"{k}x{v}" if v > 1 else k for k, v in counts.items())
        try:
            rev, d = self._commit("scene_edit", r["manifest"], ops, summary)
        except PlumbError as e:
            raise self._rollback(e, head)
        warnings = list(r["warnings"])
        if not d:
            warnings.append("no manifest-visible change")
        res = {"results": r["results"], "timing": r["timing"]}
        findings = []
        if verify == 1:
            try:
                findings, vinfo = self._verify_at(self._verify_params(1, ["all"], None, 0.0, None, None, None))
                res["verify"] = {"tier": 1, "verified_rev": rev, "counts": _counts(findings), **vinfo}
            except Exception as e:
                res["verify"] = {
                    "tier": 1,
                    "error": e.to_dict() if isinstance(e, PlumbError)
                    else {"code": "EXEC_ERROR", "message": f"{type(e).__name__}: {e}"},
                }
                warnings.append(f"edit committed as {rev}, but verify failed; re-run verify, do not repeat the edit")
        return {"result": res, "diff": d, "findings": findings, "warnings": warnings}

    # ------------------------------------------------------------------ bare exec (Phase 1)

    @_tool("worker")
    def exec_python(self, code, timeout_s=30):
        """Bare exec with the B1 commit rule. Phase 3's run_python adds lint and guards in front of it.
        Commits when the manifest diff is non-empty or depsgraph_update_post reported an ID update after a
        forced view_layer.update(); a read-only snippet commits nothing."""
        store = self._need_scene()
        head = store.head_rev()
        try:
            r = self.client.call("exec", {"code": code}, timeout=timeout_s)
        except PlumbError as e:
            raise self._rollback(e, head, e.extra.get("mutated", True))
        return self._exec_commit(store, head, code, r)

    def _exec_commit(self, store, head, code, r, warnings=None):
        """B1 commit rule shared by exec_python and run_python."""
        self.last_timing = r["timing"]
        d = M.diff(store.manifest(head), r["manifest"])
        res = {"result": r["result"], "stdout": r["stdout"], "updated_ids": r["updated_ids"], "committed": False}
        warnings = warnings or []
        if d or r["updated_ids"]:
            if store.branch() is None:
                raise self._rollback(PlumbError("INVALID_ARGS", f"HEAD is detached at {head}; the change was "
                                                "rolled back", hint="rev_checkout with new_branch first"), head)
            first = code.strip().splitlines()[0][:60] if code.strip() else ""
            try:
                rev, d = self._commit("run_python", r["manifest"], {"code": code}, f"python: {first}")
            except PlumbError as e:
                raise self._rollback(e, head)
            res["committed"] = True
            if not d:
                warnings.append("no manifest-visible change; committed on the depsgraph signal")
        else:
            warnings.append("no change detected; nothing was committed")
        return {"result": res, "diff": d, "warnings": warnings}

    # ------------------------------------------------------------------ run_python (Phase 3)

    @_tool("worker")
    def run_python(self, code, dry_run=False, timeout_s=30):
        """L0-L2 lint against the live RNA index, then the L3-guarded exec (worker/guarded.py) with the B1 commit
        rule. A lint error stops before anything runs (caught_pre_exec=True); dry_run returns the diagnostics only.
        Any runtime failure rolls back to HEAD. On timeout_s the worker is killed, respawned and put back at HEAD.
        ponytail: the kill fires at timeout_s + 3 s, the slack covering settle + manifest after a normal exec."""
        if not isinstance(code, str):
            raise PlumbError("INVALID_ARGS", "code must be a string")
        if not dry_run:
            store = self._need_scene()
        lint = self.client.call("lint", {"code": code})
        diags = {"errors": lint["errors"], "warnings": lint["warnings"], "lint_ms": lint["ms"]}
        warns = [f"{w['code']} line {w.get('line')}: {w['message']}" for w in lint["warnings"]]
        if lint["errors"]:
            e0 = lint["errors"][0]
            extra = {k: e0[k] for k in ("line", "col", "hint", "removed_in", "name", "did_you_mean") if k in e0}
            raise PlumbError(e0["code"], e0["message"], caught_pre_exec=True, stage="lint", diagnostics=diags,
                             **extra)
        if dry_run:
            return {"result": {"dry_run": True, "clean": True, **diags}, "warnings": warns,
                    "_ran_on": "worker"}
        head = store.head_rev()
        try:
            r = self.client.call("run", {"code": code}, timeout=float(timeout_s) + 3.0)
        except PlumbError as e:
            e.extra.setdefault("caught_pre_exec", False)
            if e.code in ("TIMEOUT", "WORKER_CRASHED"):
                e.extra.setdefault("stage", "exec")
                try:
                    self.client.call("ping")  # respawn now; on_spawn reloads HEAD
                    e.extra["respawned"] = True
                    if e.code == "TIMEOUT":
                        e.message = (f"run_python exceeded timeout_s={timeout_s}; the worker was killed, respawned "
                                     f"and reloaded at {head}")
                except PlumbError as e2:
                    e.extra["respawn_error"] = e2.message
            raise self._rollback(e, head, e.extra.get("mutated", True))
        if r.get("zero_scale"):
            warns.append(f"zero scale on {r['zero_scale'][:10]}: the object is invisible and breaks normals")
        out = self._exec_commit(store, head, code, r, warns)
        out["result"].update(exec_ms=r["exec_ms"], lint_ms=lint["ms"], lint_warnings=lint["warnings"])
        return out

    # ------------------------------------------------------------------ bpy_lookup (Phase 3)

    @_tool("worker")
    def bpy_lookup(self, query, limit=10):
        """bpy.ops.<mod>.<op>, bpy.types.<Type>[.<attr>], node:<bl_idname>, or free text, read from the live
        binary."""
        if not isinstance(query, str) or not query.strip():
            raise PlumbError("INVALID_ARGS", "query must be a non-empty string")
        return {"result": self.client.call("lookup", {"query": query, "limit": int(limit)})}

    # ------------------------------------------------------------------ scene_save

    @_tool("worker")
    def scene_save(self, path=None):
        """Write .blend (relative_remap=True) or glb/gltf/fbx/obj/usd/stl/ply. No path = the source .blend."""
        store = self._need_scene()
        target = Path(path).resolve() if path else self.logical_path
        if target is None:
            raise PlumbError("INVALID_ARGS", "this scene has no source .blend; give a path")
        res = self.client.call("save_as", {"path": str(target)})
        if self.logical_path is not None and os.path.normcase(str(target)) == os.path.normcase(str(self.logical_path)):
            store.write_source(fingerprint(target), store.head_rev())  # the next scene_open resumes, no import
            res["updated_source_fingerprint"] = True
        return {"result": res}

    # ------------------------------------------------------------------ revisions

    @_tool("server")
    def rev_log(self, branch=None, all=False, limit=20):
        return {"result": self._need_scene().log(branch, all, limit)}

    @_tool("server")
    def rev_diff(self, a, b="HEAD", detail=False):
        store = self._need_scene()
        ra, rb = store.resolve(a), store.resolve(b)
        d = M.diff(store.manifest(ra), store.manifest(rb), limit=None if detail else 20)
        return {"result": {"a": ra, "b": rb, "stats": M.diff_stats(d)}, "diff": d}

    @_tool("server")
    def rev_checkout(self, target, mode, new_branch=None):
        store = self._need_scene()
        refs, rev, needs_load = store.plan_checkout(target, mode, new_branch)
        if needs_load:
            self._load(rev)
        store.write_refs(refs)
        return {"result": {"head": refs["head"], "rev": rev, "detached": store.branch() is None,
                           "loaded_snapshot": needs_load}, "_ran_on": "worker" if needs_load else "server"}

    # ------------------------------------------------------------------ geometry cache (3.3)

    def _tmp(self, prefix):
        base = self.store.root / "tmp" if self.store else self.scratch_dir / "tmp"
        d = base / f"{prefix}-{time.strftime('%H%M%S')}-{secrets.token_hex(3)}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def geom_key(o):
        """Cache key of an object's evaluated local geometry: BLAKE2b(mesh data hash, modifier signature).
        None when the geometry can depend on anything else (geom_external): such objects export every time."""
        if o.get("geom_external", True) or not o.get("data_hash"):
            return None
        sig = json.dumps([o["data_hash"], o.get("modifiers", [])], sort_keys=True)
        return hashlib.blake2b(sig.encode(), digest_size=16).hexdigest()

    def _geometry(self, names=None):
        """[{name, npz, matrix_world}] for HEAD's objects with geometry, exporting only what the cache lacks (one
        worker call for all of them). Transforms come from the manifest, so a pure transform reuses every file."""
        store = self.store
        objs = store.manifest(store.head_rev())["objects"]
        items, need, scratch = [], [], None
        for n in sorted(objs):
            o = objs[n]
            if o["type"] not in GEOM_TYPES or not o.get("tris") or (names is not None and n not in names):
                continue
            key = self.geom_key(o)
            if key is None:
                scratch = scratch or self._tmp("geom")
                path = scratch / f"{hashlib.blake2b(n.encode(), digest_size=6).hexdigest()}.npz"
            else:
                path = store.root / "geom" / f"{key}.npz"
            if key is None or not path.exists():
                need.append({"object": n, "path": str(path)})
            items.append({"name": n, "npz": str(path), "matrix_world": o["matrix_world"]})
        if need:
            self.client.call("export_geometry", {"items": need})
        return items, {"objects": len(items), "exported": len(need), "cached": len(items) - len(need),
                       "uncacheable": sum(1 for it in items if scratch and Path(it["npz"]).parent == scratch)}, scratch

    # ------------------------------------------------------------------ verify

    def _verify_params(self, tier, checks, objects, ground_z, budgets, tolerances, symmetry):
        if tier not in (0, 1):
            raise PlumbError("INVALID_ARGS", f"tier must be 0 or 1, got {tier!r}")
        checks = [checks] if isinstance(checks, str) else list(checks or ["all"])
        bad = [c for c in checks if c != "all" and c not in CHECK_ORDER]
        if bad:
            raise PlumbError("INVALID_ARGS", f"unknown check {bad[0]!r}", did_you_mean=M.did_you_mean(bad[0],
                                                                                                    CHECK_ORDER))
        tol = dict(tolerances or {})
        bad = [k for k in tol if k not in TOLERANCES]
        if bad:
            raise PlumbError("INVALID_ARGS", f"unknown tolerance {bad[0]!r}", did_you_mean=M.did_you_mean(bad[0],
                                                                                                        TOLERANCES))
        bud = dict(budgets or {})
        bad = [k for k in bud if k not in tier0.BUDGETS]
        if bad:
            raise PlumbError("INVALID_ARGS", f"unknown budget {bad[0]!r}", did_you_mean=list(tier0.BUDGETS))
        objs = self.store.manifest(self.store.head_rev())["objects"]
        for n in [*(objects or []), *(symmetry or {})]:
            if n not in objs:
                raise M.not_found("object", n, objs)
        for n, ax in (symmetry or {}).items():
            if ax not in ("x", "y", "z"):
                raise PlumbError("INVALID_ARGS", f"symmetry axis for {n} must be 'x', 'y' or 'z', got {ax!r}")
        return {"tier": tier, "want": set(CHECK_ORDER) if "all" in checks else set(checks),
                "objects": list(objects) if objects else None, "ground_z": float(ground_z), "budgets": bud,
                "tolerances": {**TOLERANCES, **tol}, "symmetry": dict(symmetry or {})}

    def _verify_at(self, p):
        """Findings for HEAD, identified as '<rev>:F<10hex>' from finding identity (stable across filters)."""
        rev = self.store.head_rev()
        m = self.store.manifest(rev)
        found = tier0.run(m, p["want"], p["budgets"], p["ground_z"], p["tolerances"], p["tier"])
        info = {"geometry": None, "native_ms": None}
        if p["tier"] >= 1 and p["want"] & set(TIER1):
            items, info["geometry"], scratch = self._geometry()
            if items:
                t = time.perf_counter()
                r = self.native.call("verify", {"objects": items, "checks": sorted(p["want"] & set(TIER1)),
                                                "ground_z": p["ground_z"], "tolerances": p["tolerances"],
                                                "symmetry": p["symmetry"], "only": p["objects"]})
                info["native_ms"] = round((time.perf_counter() - t) * 1000, 1)
                info["certified"] = r["certified"]
                found += r["findings"]
            if scratch:  # uncacheable exports are single use
                shutil.rmtree(scratch, ignore_errors=True)
        if p["objects"]:
            found = [f for f in found if set(f["objects"]) & set(p["objects"])]
        found.sort(key=lambda f: (CHECK_ORDER.index(f["check"]), f["objects"], f["message"]))
        seen = {}
        for f in found:
            base = _finding_id(rev, f)
            n = seen.get(base, 0) + 1
            seen[base] = n
            f["id"] = base if n == 1 else f"{base}-{n}"
        self.last_verify = (rev, found)
        return found, info

    @_tool("server")
    def verify(self, tier=1, checks=("all",), objects=None, ground_z=0.0, budgets=None, tolerances=None,
               symmetry=None, autofix=False, autofix_ids=None, allow_lossy=False):
        """Numeric findings with fix ops. autofix applies every safe fix plus the review fixes named in
        autofix_ids (ids from HEAD's verify) as one revision, then verifies again."""
        store = self._need_scene()
        p = self._verify_params(tier, checks, objects, ground_z, budgets, tolerances, symmetry)
        before, info = self._verify_at(p)
        res = {"tier": tier, "verified_rev": store.head_rev(), "counts": _counts(before), **info}
        ran_on = "native" if tier >= 1 else "server"
        if not autofix:
            if autofix_ids:
                raise PlumbError("INVALID_ARGS", "autofix_ids needs autofix=true")
            return {"result": {**res, "findings": before}, "findings": before, "_ran_on": ran_on}
        applied, d, auto = self._autofix(before, list(autofix_ids or []), allow_lossy=bool(allow_lossy))
        warnings = list(auto.get("warnings", []))
        if applied:
            try:
                after, info2 = self._verify_at(p)
                res.update(before=before, after=after, applied=applied, autofix=auto, counts_after=_counts(after),
                           geometry_after=info2["geometry"], native_ms_after=info2["native_ms"])
            except Exception as e:
                after = []
                res.update(before=before, after=None, applied=applied, autofix=auto, counts_after=None,
                           verify_after_error=e.to_dict() if isinstance(e, PlumbError)
                           else {"code": "EXEC_ERROR", "message": f"{type(e).__name__}: {e}"})
                warnings.append(f"autofix committed as {auto['rev']}, but re-verify failed; "
                                "re-run verify, do not repeat autofix")
        else:
            after = before
            res.update(before=before, after=after, applied=applied, autofix=auto, counts_after=_counts(after),
                       geometry_after=info["geometry"], native_ms_after=info["native_ms"])
        return {"result": res, "findings": after, "diff": d, "_ran_on": ran_on, "warnings": warnings}

    def _autofix(self, findings, ids, allow_lossy=False):
        store = self.store
        head = store.head_rev()
        by_id = {f["id"]: f for f in findings}
        for i in ids:
            if not isinstance(i, str) or i.split(":")[0] != head:
                raise PlumbError("STALE_FINDING", f"finding {i!r} is not from HEAD {head}",
                                 hint="re-run verify and pass ids from its result; a fix measured on another "
                                      "revision can be wrong on this one")
            if i not in by_id:
                raise PlumbError("NOT_FOUND", f"finding {i!r} not found at HEAD {head}",
                                 hint="re-run verify with the same checks, budgets, tolerances, and objects to get "
                                      "current finding ids")
            if by_id[i]["fix"] is None:
                raise PlumbError("INVALID_ARGS", f"{i} ({by_id[i]['check']}) has no fix",
                                 hint="detect-only checks name the options in their message")
        chosen = [f for f in findings if f["fix"] and (f["fix_safety"] == "safe" or f["id"] in ids)]
        if not chosen:
            return [], {}, {"note": "nothing to apply"}
        if store.branch() is None:
            raise PlumbError("INVALID_ARGS", f"HEAD is detached at {head}; nothing was changed",
                             hint="rev_checkout(target='HEAD', mode='switch', new_branch='<name>') first")
        ops, mesh = [], {}
        for f in chosen:
            fx = f["fix"]
            if fx["tool"] == "scene_edit":
                ops += fx["args"]["ops"]
            else:
                a = fx["args"]
                e = mesh.setdefault(a["source"]["object"], {"steps": set(), "target": None, "fids": []})
                e["steps"] |= set(a["steps"])
                e["fids"].append(f["id"])
                if a.get("target_tris"):
                    e["target"] = min(e["target"] or a["target_tris"], a["target_tris"])
        objs = store.manifest(head)["objects"]
        imports, reports = [], {}
        for name, e in sorted(mesh.items()):
            out, rep = self._process_object(name, _merge_steps(e["steps"]), e["target"] or 20000)
            imports.append({"object": name, "path": out, "bake_modifiers": bool(objs[name].get("modifiers")),
                            "allow_lossy": bool(allow_lossy), "from_autofix": True, "finding_ids": e["fids"]})
            reports[name] = rep
        try:
            r = self.client.call("edit", {"ops": ops, "imports": imports})
        except PlumbError as e:
            raise self._rollback(e, head, e.extra.get("mutated", True))
        self.last_timing = r["timing"]
        applied = [f["id"] for f in chosen]
        try:
            rev, d = self._commit("verify_autofix", r["manifest"], {"applied": applied, "ops": ops,
                                                                    "mesh_process": {k: sorted(v["steps"]) for k, v
                                                                                     in mesh.items()}},
                                  f"autofix {', '.join(i.split(':')[1] for i in applied)}")
        except PlumbError as e:
            raise self._rollback(e, head)
        return applied, d, {"rev": rev, "scene_edit_ops": len(ops), "mesh_process": reports,
                            "warnings": r["warnings"]}

    # ------------------------------------------------------------------ mesh_process

    def _pipeline(self, src, steps, target, work, want_ref, tris=None):
        """Run steps natively in chunks. Every chunk ends on disk, so a worker fallback (Decimate modifier for a
        decimation that stays non-manifold, smart_project above PLUMB_XATLAS_MAX_TRIS) or an xatlas crash
        (NATIVE_CRASHED) resumes from the mesh the earlier steps produced."""
        todo, cur, report, fallbacks, k = list(steps), str(src), [], [], 0
        ref = str(work / "ref.npz") if want_ref else None
        while todo or not cur.endswith(".npz"):
            k += 1
            if todo and todo[0] == "uv_unwrap" and cur.endswith(".npz"):
                todo.pop(0)
                out = str(work / f"c{k}_uv.npz")
                if tris is not None and tris > XATLAS_MAX_TRIS:
                    fallbacks.append({"step": "uv_unwrap", "path": "worker_smart_project",
                                      "why": f"{tris} tris > PLUMB_XATLAS_MAX_TRIS={XATLAS_MAX_TRIS}"})
                else:
                    try:  # the pre-UV mesh is already on disk at `cur`: a crash loses nothing
                        r = self.native.call("meshproc", {"source": cur, "steps": ["uv_unwrap"], "out": out})
                        report += r["steps"]
                        cur = out
                        continue
                    except PlumbError as e:
                        if e.code != "NATIVE_CRASHED":
                            raise
                        fallbacks.append({"step": "uv_unwrap", "path": "worker_smart_project",
                                          "why": f"xatlas crashed the native helper (exit {e.extra.get('exit_code')})"})
                t = time.perf_counter()
                r = self.client.call("npz_op", {"op": "smart_project", "in": cur, "out": out})
                report.append({"step": "uv_unwrap", "path": "worker_smart_project",
                               "ms": round((time.perf_counter() - t) * 1000, 1), "tris": r["tris"], "verts": r["verts"]})
                cur = out
                continue
            chunk = []
            while todo and todo[0] != "uv_unwrap":
                chunk.append(todo.pop(0))
            out = str(work / f"c{k}.npz")
            r = self.native.call("meshproc", {"source": cur, "steps": chunk, "target_tris": target, "out": out,
                                              "ref_out": ref if k == 1 else None})
            report += r["steps"]
            if k == 1:
                report.insert(0, {"step": "load", "ms": r["load_ms"], **r["input"]})
            if r.get("fallback"):
                fb = r["fallback"]
                fout = str(work / f"c{k}_worker_decimate.npz")
                t = time.perf_counter()
                w = self.client.call("npz_op", {"op": "decimate", "in": fb["in"], "out": fout, "ratio": fb["ratio"]})
                fallbacks.append({"step": "decimate", "path": "worker_decimate_modifier",
                                  "why": "still not manifold after decimation and one repair retry",
                                  "ms": round((time.perf_counter() - t) * 1000, 1)})
                tris = w["tris"]
                cur, todo = fout, fb["remaining"] + todo
            else:
                cur = r["out"]
                tris = (report[-1] if report else r["input"]).get("tris", r["input"]["tris"])
        return cur, report, fallbacks, ref

    def _process_object(self, name, steps, target):
        items, _, _ = self._geometry(names={name})
        tris = self.store.manifest(self.store.head_rev())["objects"][name]["tris"]
        out, report, fallbacks, _ = self._pipeline(items[0]["npz"], steps, target, self._tmp("mp"), False, tris)
        return out, {"steps": report, "fallbacks": fallbacks}

    @_tool("native")
    def mesh_process(self, source, steps=None, target_tris=20000, export=None, add_to_scene=None, write_back=None,
                     allow_lossy=False):
        """Repair, decimate, UV and export natively. source: a mesh file (glb, gltf, ply, obj, stl) that never
        starts Blender unless add_to_scene or a fallback needs it, or {"object": name}, whose evaluated mesh is
        processed and written back over its mesh data as one revision (unless export is given)."""
        steps = list(DEFAULT_STEPS if steps is None else steps)
        bad = [s for s in steps if s not in MESH_STEPS]
        if bad:
            raise PlumbError("INVALID_ARGS", f"unknown step {bad[0]!r}", did_you_mean=M.did_you_mean(bad[0], MESH_STEPS))
        if not isinstance(target_tris, int) or target_tris < 4:
            raise PlumbError("INVALID_ARGS", f"target_tris must be an integer >= 4, got {target_tris!r}")
        exp = (export or {}).get("path") if isinstance(export, dict) else export
        calls0 = sum(self.client.method_counts.values())
        warnings, d = [], {}
        if isinstance(source, dict):
            store = self._need_scene()
            name = source.get("object")
            objs = store.manifest(store.head_rev())["objects"]
            if name not in objs:
                raise M.not_found("object", name, objs)
            if objs[name]["type"] != "MESH":
                raise PlumbError("INVALID_ARGS", f"'{name}' is {objs[name]['type']}, not a mesh")
            items, _, _ = self._geometry(names={name})
            src, tris = items[0]["npz"], objs[name]["tris"]
            back = (not exp) if write_back is None else bool(write_back)
        else:
            src = Path(str(source)).resolve()
            if not src.is_file():
                raise PlumbError("NOT_FOUND", f"file not found: {src}")
            src, name, back, tris = str(src), None, False, None
        work = self._tmp("mp")
        out, report, fallbacks, ref = self._pipeline(src, steps, target_tris, work, True, tris)
        stats = self.native.call("finalize", {"npz": out, "ref": ref, "export": str(Path(exp).resolve()) if exp
                                              else None})
        res = {"source": source, "steps": report, "fallbacks": fallbacks, "worker_fallback": bool(fallbacks),
               "stats": stats, "out_npz": out}
        head = self.store.head_rev() if self.store else None
        if back or add_to_scene:
            store = self._need_scene()
            if store.branch() is None:
                raise PlumbError("INVALID_ARGS", f"HEAD is detached at {head}; nothing was changed",
                                 hint="rev_checkout with new_branch first")
            if back:
                it = {"object": name, "path": out,
                      "bake_modifiers": bool(store.manifest(head)["objects"][name].get("modifiers")),
                      "allow_lossy": bool(allow_lossy)}
            else:
                a = add_to_scene if isinstance(add_to_scene, dict) else {}
                it = {"path": out, "new": {"name": a.get("name") or Path(src).stem, "location": a.get("location"),
                                           "collection": a.get("collection")}}
            try:
                r = self.client.call("edit", {"imports": [it]})
            except PlumbError as e:
                raise self._rollback(e, head, e.extra.get("mutated", True))
            warnings += r["warnings"]
            try:
                rev, d = self._commit("mesh_process", r["manifest"], {"source": source, "steps": steps},
                                      f"mesh_process {name or Path(src).name}")
            except PlumbError as e:
                raise self._rollback(e, head)
            res["committed"] = rev
        res["worker_calls"] = sum(self.client.method_counts.values()) - calls0
        return {"result": res, "diff": d, "warnings": warnings,
                "_ran_on": "worker" if (back or add_to_scene or fallbacks) else "native"}

    # ------------------------------------------------------------------ render_views

    @_tool("native")
    def render_views(self, kind="contact_sheet", views=None, passes=None, size=384, overlay_findings=True,
                     inline=False, max_inline_px=768, samples=32, frames=48, elevation_deg=20.0, out_dir=None,
                     device="auto"):
        """kind='contact_sheet': diagnostic passes on the CPU (Embree, native helper). kind='final' / 'turntable':
        Cycles in the worker (OptiX + OIDN behind the VRAM guard, worker/render.py)."""
        store = self._need_scene()
        if kind in ("final", "turntable"):
            return self._cycles(kind, views, size, samples, frames, elevation_deg, inline, max_inline_px, out_dir,
                                device)
        if kind != "contact_sheet":
            raise PlumbError("INVALID_ARGS", f"unknown kind {kind!r}",
                             did_you_mean=["contact_sheet", "final", "turntable"])
        items, geo, scratch = self._geometry()
        findings = []
        if overlay_findings:
            rev = store.head_rev()
            if not self.last_verify or self.last_verify[0] != rev:
                self._verify_at(self._verify_params(1, ["all"], None, 0.0, None, None, None))
            findings = self.last_verify[1]
        base = Path(out_dir).resolve() if out_dir else store.root / "tmp"
        base.mkdir(parents=True, exist_ok=True)
        out = base / f"contact_{store.head_rev()}_{time.strftime('%H%M%S')}_{secrets.token_hex(2)}.png"
        try:
            r = self.native.call("contact_sheet", {"objects": items, "views": views, "passes": passes, "size": size,
                                                   "findings": findings, "out": str(out), "inline": inline,
                                                   "max_inline_px": max_inline_px})
        finally:
            if scratch:
                shutil.rmtree(scratch, ignore_errors=True)
        return {"result": {**r, "geometry": geo, "findings_overlaid": len(findings)}}

    def _cycles(self, kind, views, size, samples, frames, elevation_deg, inline, max_inline_px, out_dir, device):
        """Tier 3. The worker renders with a temporary camera/light/engine setup and HEAD is reloaded afterwards,
        so the scene never keeps them. A turntable is one worker call per frame."""
        store = self.store
        if device not in ("auto", "cpu"):
            raise PlumbError("INVALID_ARGS", f"device must be 'auto' or 'cpu', not {device!r}")
        if views is not None and (not isinstance(views, list) or not views):
            raise PlumbError("INVALID_ARGS", "views must be a non-empty list of names or {azimuth_deg, "
                                             "elevation_deg, distance}")
        head = store.head_rev()
        tag = f"{kind}_{head}_{time.strftime('%H%M%S')}_{secrets.token_hex(2)}"
        base = Path(out_dir).resolve() if out_dir else store.root / "tmp"
        base.mkdir(parents=True, exist_ok=True)
        sim = os.environ.get("PLUMB_SIMULATE_GPU_OOM") == "1"
        p = {"size": size, "samples": samples, "device": device, "simulate_gpu_oom": sim}
        vram = vram_info()
        warnings = [] if vram["free_mb"] is not None else ["VRAM unknown (NVML unavailable); rendering on CPU"]
        try:
            with VramSampler() as vs:
                if kind == "final":
                    r = self.client.call("render", {**p, "views": views, "out": str(base / f"{tag}.png"),
                                                    "free_vram_mb": vram["free_mb"], "inline": inline,
                                                    "max_inline_px": max_inline_px}, timeout=900)
                    warnings += r.pop("warnings")
                    res = r
                else:
                    n = int(frames)
                    if not 1 <= n <= 720:
                        raise PlumbError("INVALID_ARGS", "frames must be 1..720")
                    d = base / tag
                    paths, dev, t0 = [], device, time.perf_counter()
                    for i in range(n):
                        view = {"azimuth_deg": -90.0 + 360.0 * i / n, "elevation_deg": float(elevation_deg)}
                        r = self.client.call("render", {**p, "device": "cpu" if dev in ("cpu", "cpu_fallback")
                                                        else device, "views": [view],
                                                        "out": str(d / f"frame_{i:04d}.png"),
                                                        "free_vram_mb": vram_info()["free_mb"]}, timeout=300)
                        if dev not in ("cpu", "cpu_fallback"):
                            dev = r["device"]
                        warnings += [w for w in r["warnings"] if w not in warnings]
                        paths.append(r["path"])
                    res = {"dir": str(d), "frames": n, "paths": paths, "device": dev, "size": r["size"],
                           "elevation_deg": float(elevation_deg), "ms": round((time.perf_counter() - t0) * 1000, 1),
                           "frame_ms_mean": round((time.perf_counter() - t0) * 1000 / n, 1)}
        finally:
            self._load(head)  # drop the temporary camera, lights and engine settings
        res["vram_delta_mb"] = vs.delta_mb
        res["free_vram_mb"] = vram["free_mb"]
        if vram.get("forced"):
            res["free_vram_forced"] = True
        return {"result": res, "warnings": warnings, "_ran_on": "worker"}

    # ------------------------------------------------------------------ status

    @_tool("server")
    def status(self):
        return {"result": {"server": SERVER_VERSION, "pid": os.getpid(), "python": sys.version.split()[0],
                           "uptime_s": round(time.time() - self.started, 1), "worker": self.client.info(),
                           "native": self.native.info(),
                           "repo": str(self.store.root) if self.store else None,
                           "head": self.store.head_rev() if self.store else None,
                           "branch": self.store.branch() if self.store else None,
                           "blend_path": str(self.logical_path) if self.logical_path else None,
                           "keep_snapshots": self.keep if self.keep is not None else "all",
                           "last_manifest_timing_ms": self.last_timing, "vram": vram_info(),
                           # numpy & co. must only ever load in the native helper (PLAN 3.4)
                           "server_heavy_modules": sorted(m for m in HEAVY_MODULES if m in sys.modules)}}

    # ------------------------------------------------------------------ test/diagnostic access

    def worker_call(self, method, params=None, timeout=None):
        """Raw worker call (ping, worker_info, manifest). Not a tool."""
        return self.client.call(method, params, timeout)
