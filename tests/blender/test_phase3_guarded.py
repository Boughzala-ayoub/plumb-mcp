"""Phase 3 on real Blender 5.2.5: the RNA index and hint tables, run_python (lint + L3 guards, poll mapping,
rollback, timeout recovery, B1 commit rule), bpy_lookup, and Tier 3 Cycles renders with the VRAM guard."""
import base64
import json
import struct
import time
from pathlib import Path

import pytest

from conftest import ROOT, ok, record_timing
from plumb_mcp import manifest as M

pytestmark = pytest.mark.blender
TIMINGS3 = ROOT / "bench" / "results" / "phase3_timings.json"

# Hint entries whose name still exists on some other struct: the hint is about this owner only.
OWNERS = {"select": "Object", "hide": "Object", "cursor_location": "Scene", "layers": "Armature",
          "node_tree": "Scene", "inputs": "NodeTree", "outputs": "NodeTree", "update": "Scene",
          "link": "SceneObjects"}
VERIFY_HINTS = r"""
import bpy, sys, importlib.util
L = sys.modules["_plumb_shared.lint"]
G = sys.modules["_plumb_worker.guarded"]
I = sys.modules["_plumb_worker.introspect"]
ix = G.index()
names = ix.all_names()
types = [getattr(bpy.types, t) for t in dir(bpy.types) if not t.startswith("_")]
OWNERS = %r
bad = []

def op_exists(opid):
    m, o = opid.split(".")
    try:
        getattr(getattr(bpy.ops, m), o).get_rna_type()
        return True
    except Exception:
        return False

for n in L.ATTR_HINTS:
    if n in OWNERS:
        rna = getattr(bpy.types, OWNERS[n]).bl_rna
        if n in rna.properties or n in rna.functions or hasattr(getattr(bpy.types, OWNERS[n]), n):
            bad.append(("attr still on owner", OWNERS[n], n))
    elif n in names or any(hasattr(t, n) for t in types):
        bad.append(("attr still exists", n))
for k in L.OP_HINTS:
    if k.endswith(".*"):  # applies to missing ops of that module: the module the hint points to must exist
        import re
        target = re.search(r"bpy\.ops\.(\w+)", L.OP_HINTS[k]["hint"]).group(1)
        if not any(op_exists(target + "." + o) for o in dir(getattr(bpy.ops, target))):
            bad.append(("wildcard hint points to a missing module", k, target))
    elif op_exists(k) or ix.op(k) is not None:
        bad.append(("op still exists", k))
for k in L.KWARG_HINTS:
    opid, kw = k.split(":")
    if not op_exists(opid):
        bad.append(("kwarg hint on a missing op", k))
    elif kw in [p.identifier for p in getattr(getattr(bpy.ops, opid.split(".")[0]), opid.split(".")[1]).get_rna_type().properties]:
        bad.append(("kwarg still exists", k))
for node, socks in L.SOCKET_HINTS.items():
    info = I.node_info(node)
    live = {n for side in ("inputs", "outputs") for pair in info[side] for n in pair}
    bad += [("socket still exists", node, s) for s in socks if s in live]
bad += [("node still exists", n) for n in L.NODE_HINTS if I.node_info(n) is not None]
bad += [("type still exists", t) for t in L.TYPE_HINTS if hasattr(bpy.types, t)]
engines = set(ix.data.get("render_engines", [])) | {e.bl_idname for e in bpy.types.RenderEngine.__subclasses__() if getattr(e, "bl_idname", None)}
ENUM_OWNER = {"GPENCIL": ("Object", "type"), "HEMI": ("Light", "type")}  # lint checks a literal against its own enum
for v in L.ENUM_HINTS:
    if v in ENUM_OWNER:
        o, p = ENUM_OWNER[v]
        live = [i.identifier for i in getattr(bpy.types, o).bl_rna.properties[p].enum_items]
        if v in live:
            bad.append(("enum still exists", f"{o}.{p}", v))
    elif v in engines:
        bad.append(("render engine still exists", v))
bad += [("module still importable", m) for m in L.MODULE_HINTS if importlib.util.find_spec(m) is not None]
bad += [("blocked op missing", o) for o in L.BLOCKED_OPS if not op_exists(o)]
recover = [o for o in dir(bpy.ops.wm) if any(("wm." + o).startswith(p) for p in L.BLOCKED_PREFIXES)]
result = {"bad": bad, "recover": recover,
          "counts": {"attrs": len(L.ATTR_HINTS), "ops": len(L.OP_HINTS), "kwargs": len(L.KWARG_HINTS),
                     "sockets": sum(map(len, L.SOCKET_HINTS.values())), "nodes": len(L.NODE_HINTS),
                     "types": len(L.TYPE_HINTS), "enums": len(L.ENUM_HINTS), "modules": len(L.MODULE_HINTS),
                     "blocked": len(L.BLOCKED_OPS)}}
""" % (OWNERS,)


@pytest.fixture(scope="module")
def scene(engine):
    ok(engine.scene_open(new=True))
    ok(engine.scene_edit([{"op": "add", "kind": "cube", "name": "Box", "location": [0, 0, 1]},
                          {"op": "add", "kind": "plane", "name": "Ground", "size": 6},
                          {"op": "material", "names": ["Box"], "material": "M", "base_color": [0.8, 0.3, 0.2]}]))
    return engine


def _intact(e, head):
    """HEAD did not move and the worker's live scene equals it."""
    live = e.worker_call("manifest")["manifest"]
    return e.store.head_rev() == head and not M.diff(e.store.manifest(head), live)


# --------------------------------------------------------------------------- RNA index and hint tables

def test_rna_index(scene, fresh_engine):
    """Delete the disk cache: the next worker builds the index live, the one after reads it from disk."""
    Path(scene.worker_call("index_info")["path"]).unlink()
    e1 = fresh_engine()
    ok(e1.scene_open(new=True))
    built = e1.worker_call("index_info")
    assert built["source"] == "built" and built["structs"] > 3000 and built["ops"] > 2000
    e2 = fresh_engine()
    ok(e2.scene_open(new=True))
    t = time.perf_counter()
    disk = e2.worker_call("index_info")
    assert disk["source"] == "disk" and disk["names"] == built["names"]
    record_timing("rna_index", {"build_ms": built["build_ms"], "build_and_write_ms": built["ms"],
                                "cached_load_ms": disk["ms"], "cached_call_ms": round((time.perf_counter() - t) * 1000, 1),
                                "structs": disk["structs"], "ops": disk["ops"], "names": disk["names"],
                                "bytes": Path(disk["path"]).stat().st_size}, TIMINGS3)


BUNDLED_LINT = r"""
import bpy, os, re, sys
G = sys.modules["_plumb_worker.guarded"]
I = sys.modules["_plumb_worker.introspect"]
root = os.path.join(bpy.utils.resource_path("LOCAL"), "scripts")
types = [getattr(bpy.types, t) for t in dir(bpy.types) if not t.startswith("_")]

def op_exists(opid):
    m, _, o = opid.partition(".")
    try:
        getattr(getattr(bpy.ops, m), o).get_rna_type()
        return True
    except Exception:
        return False

def live(d):
    # True when the flagged name exists in this worker after all, i.e. a false positive
    msg, name = d["message"], d.get("name")
    m = re.match(r"bpy\.ops\.(\w+\.\w+) does not exist", msg)
    if m:
        return op_exists(m.group(1))
    m = re.match(r"bpy\.types\.(\w+) does not exist", msg)
    if m:
        return hasattr(bpy.types, m.group(1))
    m = re.match(r"(\w+) has no attribute '(\w+)'", msg)
    if m and hasattr(bpy.types, m.group(1)):
        cls = getattr(bpy.types, m.group(1))
        return hasattr(cls, m.group(2)) or m.group(2) in cls.bl_rna.properties or m.group(2) in cls.bl_rna.functions
    m = re.match(r"(\w+)\.(inputs|outputs) has no socket '(.+)' in", msg)
    if m:
        info = I.node_info(m.group(1))
        return info is None or any(m.group(3) in pair for pair in info[m.group(2)])
    return True if not name else any(hasattr(t, name) for t in types)  # unions, enums, kwargs: conservative

res = {"files": 0, "lines": 0, "errors": {}, "warnings": 0, "false_positives": [], "absent_in_worker": []}
for sub in ("templates_py", "startup", "addons_core"):
    for dp, _, fns in sorted(os.walk(os.path.join(root, sub))):
        for fn in sorted(f for f in fns if f.endswith(".py")):
            p = os.path.join(dp, fn)
            code = open(p, encoding="utf-8", errors="replace").read()
            res["files"] += 1
            res["lines"] += code.count(chr(10))
            r = G.lint(code)
            res["warnings"] += len(r["warnings"])
            for d in r["errors"]:
                res["errors"][d["code"]] = res["errors"].get(d["code"], 0) + 1
                if d["code"] == "BLOCKED_OP":
                    continue  # bundled add-ons may save files; run_python blocks that on purpose
                row = [os.path.relpath(p, root), d.get("line"), d["message"][:160]]
                (res["false_positives"] if d["code"] != "STALE_API" or live(d) else res["absent_in_worker"]).append(row)
result = res
"""


def test_bundled_scripts_lint_without_false_positives(scene):
    """Independent false-positive gate: Blender 5.2.5's own templates, startup scripts and core add-ons. A
    STALE_API error is a false positive unless the flagged name is really absent from this worker (add-on-private
    properties registered only conditionally, ops of add-ons --factory-startup leaves off, and one real latent bug:
    io_anim_bvh's `arm_ob.edit_bones` on an Object)."""
    t = time.perf_counter()
    r = ok(scene.exec_python(BUNDLED_LINT, timeout_s=300))["result"]["result"]
    ms = round((time.perf_counter() - t) * 1000)
    (ROOT / "bench" / "results" / "phase3_bundled_lint.json").write_text(json.dumps(r, indent=1))
    record_timing("lint_bundled_scripts", {"files": r["files"], "lines": r["lines"], "ms": ms,
                                           "errors": r["errors"], "warnings": r["warnings"],
                                           "false_positives": len(r["false_positives"]),
                                           "absent_in_worker": len(r["absent_in_worker"])}, TIMINGS3)
    assert r["files"] > 400 and r["false_positives"] == [], r["false_positives"]


STATIC_SOCKETS = {  # renamed or removed sockets on nodes typed by nodes.new(literal), all probed gone on 5.2.5
    "mix_color1": ("m = bpy.data.materials.new('T')\nm.use_nodes = True\nmix = m.node_tree.nodes.new('ShaderNodeMix')\n"
                   "mix.data_type = 'RGBA'\nmix.inputs['Color1'].default_value = (1, 0, 0, 1)\n", "'A'"),
    "sss_texture_blur": ("m = bpy.data.materials.new('T')\nm.use_nodes = True\n"
                         "sss = m.node_tree.nodes.new('ShaderNodeSubsurfaceScattering')\n"
                         "sss.inputs['Texture Blur'].default_value = 0.5\n", "Removed"),
    "sheen_sigma": ("m = bpy.data.materials.new('T')\nm.use_nodes = True\nsh = m.node_tree.nodes.new('ShaderNodeBsdfSheen')\n"
                    "sh.inputs['Sigma'].default_value = 0.3\n", "Roughness"),
    "realize_legacy": ("ng = bpy.data.node_groups.new('G', 'GeometryNodeTree')\n"
                       "rz = ng.nodes.new('GeometryNodeRealizeInstances')\n"
                       "rz.inputs['Legacy Behavior'].default_value = True\n", None),  # no hint: static-node rule
}
DYNAMIC_SOCKETS = ("import bpy\nng = bpy.data.node_groups.new('G', 'GeometryNodeTree')\n"
                   "ng.interface.new_socket('Geometry', in_out='INPUT', socket_type='NodeSocketGeometry')\n"
                   "gi = ng.nodes.new('NodeGroupInput')\ncap = ng.nodes.new('GeometryNodeCaptureAttribute')\n"
                   "grp = ng.nodes.new('GeometryNodeGroup')\nsw = ng.nodes.new('GeometryNodeMenuSwitch')\n"
                   "a = gi.outputs['Geometry']\nb = cap.inputs['Value']\nc = grp.inputs['Anything']\n"
                   "d = sw.inputs['A']\n")


@pytest.mark.parametrize("name", sorted(STATIC_SOCKETS))
def test_static_node_sockets_caught_pre_exec(scene, name):
    code, token = STATIC_SOCKETS[name]
    e = scene.run_python("import bpy\n" + code, dry_run=True)["error"]
    assert e["code"] == "STALE_API" and e["caught_pre_exec"], e
    assert token is None or token in e["hint"], e


def test_dynamic_node_sockets_not_errors(scene):
    """Group in/out, group, capture and menu-switch nodes build sockets from an interface or items."""
    r = ok(scene.run_python(DYNAMIC_SOCKETS, dry_run=True))
    assert r["result"]["errors"] == []


def test_hint_tables_verified_live(scene):
    """Every hint-table entry is really gone from 5.2.5, and every blocked operator really exists."""
    r = ok(scene.exec_python(VERIFY_HINTS))["result"]["result"]
    assert r["bad"] == [], r["bad"]
    assert r["recover"], "no wm.recover_* operator to block"
    record_timing("hint_tables", r["counts"], TIMINGS3)


# --------------------------------------------------------------------------- run_python

def test_dry_run_and_lint_errors(scene):
    head = scene.store.head_rev()
    r = ok(scene.run_python("import bpy\nbpy.data.objects['Box'].location.x = 3", dry_run=True))
    assert r["result"]["dry_run"] and r["result"]["errors"] == [] and scene.store.head_rev() == head
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].data.use_auto_smooth = True", dry_run=True)
    e = r["error"]
    assert e["code"] == "STALE_API" and e["caught_pre_exec"] and e["stage"] == "lint" and e["line"] == 2
    assert "set_sharp_from_angle" in e["hint"] and e["diagnostics"]["errors"]
    r = scene.run_python("for x in range(3)\n    pass")
    assert r["error"]["code"] == "SYNTAX" and r["error"]["line"] == 1 and r["error"]["caught_pre_exec"]
    assert _intact(scene, head)


def test_property_registered_in_an_earlier_call_is_not_stale(fresh_engine):
    """The index is built once per worker; a member miss re-reads the struct live before it becomes an error.
    Own worker: a registered property is worker-session state (it enters the scene digest and is gone after a
    respawn), so it must not leak into the shared one."""
    scene = fresh_engine()
    ok(scene.scene_open(new=True))
    ok(scene.run_python("import bpy\nbpy.types.Scene.plumb_probe_prop = bpy.props.FloatProperty(default=2.5)"))
    r = ok(scene.run_python("import bpy\nresult = bpy.context.scene.plumb_probe_prop"))
    assert r["result"]["result"] == 2.5
    r = scene.run_python("import bpy\nresult = bpy.context.scene.plumb_never_registered", dry_run=True)
    diags = (r.get("error") or {}).get("diagnostics") or r.get("result") or {}
    assert any(d.get("name") == "plumb_never_registered" for d in diags["errors"] + diags["warnings"]), r


def test_run_commits_and_read_only_does_not(scene):
    head = scene.store.head_rev()
    r = ok(scene.run_python("import bpy\nprint('hello')\nbpy.data.objects['Box'].location.x = 1.25\nresult = 7"))
    assert r["result"]["committed"] and r["rev"] != head and r["result"]["result"] == 7
    assert "hello" in r["result"]["stdout"] and r["diff"]
    rev = r["rev"]
    r = ok(scene.run_python("import bpy\nresult = round(bpy.data.objects['Box'].location.x, 3)"))
    assert r["result"]["result"] == 1.25 and not r["result"]["committed"] and r["rev"] == rev


BLOCKED_STATIC = {
    "sys.exit": "import sys\nsys.exit(0)",
    "os._exit": "import os\nos._exit(0)",
    **{f"wm.{o}": f"import bpy\nbpy.ops.wm.{o}()" for o in (
        "quit_blender", "read_factory_settings", "read_factory_userpref", "read_userpref", "open_mainfile",
        "save_mainfile", "save_as_mainfile", "revert_mainfile", "recover_last_session", "recover_auto_save",
        "save_userpref")},
}


@pytest.mark.parametrize("name", sorted(BLOCKED_STATIC))
def test_blocked_pre_exec(scene, name):
    head = scene.store.head_rev()
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].location.z = 9\n" + BLOCKED_STATIC[name])
    assert r["error"]["code"] == "BLOCKED_OP" and r["error"]["caught_pre_exec"] is True, r
    assert _intact(scene, head)


@pytest.mark.parametrize("name", sorted(BLOCKED_STATIC))
def test_blocked_at_runtime(scene, name):
    """The same calls hidden from the linter (getattr on built strings) are stopped by the L3 guard, even inside
    a bare except, and the worker survives."""
    if name in ("sys.exit", "os._exit"):
        mod, fn = name.split(".")
        code = f"m = __import__('{mod}')\ntry:\n    getattr(m, '{fn[:2]}' + '{fn[2:]}')(0)\nexcept:\n    pass\n"
    else:
        op = name.split(".")[1]
        code = f"import bpy\ntry:\n    getattr(bpy.ops.wm, '{op[:3]}' + '{op[3:]}')()\nexcept:\n    pass\n"
    head = scene.store.head_rev()
    pid = scene.client.info()["pid"]
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].location.z = 9\n" + code)
    assert r["error"]["code"] == "BLOCKED_OP" and r["error"]["caught_pre_exec"] is False, r
    assert r["rolled_back_to"] == head and _intact(scene, head)
    assert scene.client.info()["pid"] == pid  # same worker, never exited


def test_poll_failure_maps_with_context(scene):
    head = scene.store.head_rev()
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].location.y = 4\nbpy.ops.mesh.subdivide()")
    e = r["error"]
    assert e["code"] == "POLL_FAILED" and not e["caught_pre_exec"] and "bmesh" in e["hint"]
    assert {"op", "mode", "active_object", "selected", "background"} <= set(e["context"])
    assert e["context"]["op"] == "mesh.subdivide" and e["context"]["background"] is True
    assert r["rolled_back_to"] == head and _intact(scene, head)


def test_runtime_socket_keyerror_is_hinted(scene):
    head = scene.store.head_rev()
    code = ("import bpy\nm = bpy.data.materials['M']\nk = 'Spec' + 'ular'\n"
            "next(n for n in m.node_tree.nodes if n.type == 'BSDF_PRINCIPLED').inputs[k].default_value = 0.5\n")
    e = scene.run_python(code)["error"]
    assert e["code"] == "STALE_API" and e["hinted_after_failure"] and not e["caught_pre_exec"]
    assert "Specular IOR Level" in e["hint"] and _intact(scene, head)


def test_partial_failure_rolls_back(scene):
    head = scene.store.head_rev()
    code = ("import bpy\nfor i in range(5):\n    bpy.context.scene.collection.objects.link("
            "bpy.data.objects['Box'].copy())\nbpy.data.objects.remove(bpy.data.objects['Ground'])\n1 / 0\n")
    r = scene.run_python(code)
    assert r["error"]["code"] == "EXEC_ERROR" and r["error"]["line"] == 5 and r["rolled_back_to"] == head
    assert _intact(scene, head)
    names = {o["name"] for o in ok(scene.scene_query("objects"))["result"]["objects"]}
    assert names == {"Box", "Ground"}


def test_post_checks(scene):
    head = scene.store.head_rev()
    e = scene.run_python("import bpy\nbpy.data.objects['Box'].location.x = float('nan')")["error"]
    assert e["code"] == "EXEC_ERROR" and e["stage"] == "post" and e["objects"] == ["Box"]
    assert _intact(scene, head)
    r = ok(scene.run_python("import bpy\nbpy.data.objects['Box'].scale.z = 0.0"))
    assert any("zero scale" in w and "Box" in w for w in r["warnings"])
    ok(scene.rev_checkout(head, "rollback"))


def test_timeout_kills_respawns_and_reloads(scene):
    head = scene.store.head_rev()
    pid = scene.client.info()["pid"]
    t = time.perf_counter()
    r = scene.run_python("import bpy\nbpy.data.objects['Box'].location.x = 99\nwhile True:\n    pass", timeout_s=2)
    ms = round((time.perf_counter() - t) * 1000)
    e = r["error"]
    assert e["code"] == "TIMEOUT" and e["respawned"] and r["rolled_back_to"] == head
    assert scene.client.info()["pid"] != pid and _intact(scene, head)
    r = ok(scene.run_python("import bpy\nresult = bpy.data.objects['Box'].location.x"))
    assert r["result"]["result"] != 99
    record_timing("run_python_timeout_2s_total_ms", ms, TIMINGS3)


def test_run_python_overhead(scene):
    """Lint + guard cost on top of the bare exec path, warm worker."""
    code = "import bpy\nresult = len(bpy.data.objects)"
    for _ in range(3):
        scene.run_python(code)
        scene.exec_python(code)
    guarded, bare, lint = [], [], []
    for _ in range(20):
        t = time.perf_counter()
        r = ok(scene.run_python(code))
        guarded.append((time.perf_counter() - t) * 1000)
        lint.append(r["result"]["lint_ms"])
        t = time.perf_counter()
        ok(scene.exec_python(code))
        bare.append((time.perf_counter() - t) * 1000)
    med = lambda xs: round(sorted(xs)[len(xs) // 2], 2)  # noqa: E731
    record_timing("run_python_warm_ms", {"guarded_median": med(guarded), "bare_exec_median": med(bare),
                                         "lint_median": med(lint)}, TIMINGS3)


# --------------------------------------------------------------------------- bpy_lookup

def test_bpy_lookup(scene):
    r = ok(scene.bpy_lookup("bpy.ops.mesh.primitive_cube_add"))["result"]
    assert r["kind"] == "operator" and {"size", "location"} <= {p["name"] for p in r["params"]}
    r = ok(scene.bpy_lookup("bpy.types.Mesh"))["result"]
    assert r["kind"] == "type" and "set_sharp_from_angle" in {f["name"] for f in r["functions"]}
    r = ok(scene.bpy_lookup("bpy.types.Object.location"))["result"]
    assert r["kind"] == "property" and r["type"] == "FLOAT"
    r = ok(scene.bpy_lookup("node:ShaderNodeBsdfPrincipled"))["result"]
    assert "Specular IOR Level" in {s["name"] for s in r["inputs"]} and r["default_name"] == "Principled BSDF"
    r = ok(scene.bpy_lookup("node:ShaderNodeBsdfGlossy"))["result"]  # nodes.new alias
    assert r["bl_idname"] == "ShaderNodeBsdfAnisotropic"
    r = ok(scene.bpy_lookup("bevel modifier width"))["result"]
    assert r["kind"] == "search" and any("BevelModifier.width" in x["name"] for x in r["results"])
    e = scene.bpy_lookup("bpy.ops.export_scene.obj")["error"]
    assert e["code"] == "NOT_FOUND" and "wm.obj_export" in e["hint"]
    e = scene.bpy_lookup("bpy.types.Mesh.use_auto_smooth")["error"]
    assert e["code"] == "NOT_FOUND" and "4.1" in e["removed_in"]
    e = scene.bpy_lookup("node:ShaderNodeTexMusgrave")["error"]
    assert e["code"] == "NOT_FOUND" and "ShaderNodeTexNoise" in e["hint"]
    r = ok(scene.bpy_lookup("bpy.ops.wm.quit_blender"))["result"]
    assert r["blocked_in_run_python"] is True


# --------------------------------------------------------------------------- Tier 3 render

def _png_size(path):
    with open(path, "rb") as fh:
        head = fh.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", head[16:24])


def test_render_plan_per_backend(scene):
    """plan() on every backend, whatever this machine has: Metal has no NVML, so unknown VRAM must not mean CPU."""
    got = ok(scene.exec_python("import sys\nplan = sys.modules['_plumb_worker.render'].plan\n"
                               "result = [plan(512, free, 1000, 0, gpu, want)[0] for free, gpu, want in ("
                               "(None, 'metal', 'auto'), (None, 'optix', 'auto'), (4000, 'optix', 'auto'), "
                               "(200, 'optix', 'auto'), (200, 'metal', 'auto'), (None, None, 'auto'), "
                               "(None, 'metal', 'cpu'))]"))["result"]["result"]
    assert got == ["metal", "cpu", "optix", "cpu_fallback", "cpu_fallback", "cpu", "cpu"]


def test_render_final(scene, gpu):
    head = scene.store.head_rev()
    ok(scene.render_views(kind="final", size=128, samples=4, views=["front"]))  # warm the GPU kernels
    t = time.perf_counter()
    r = ok(scene.render_views(kind="final", size=256, samples=16, inline=True, max_inline_px=200))
    ms = round((time.perf_counter() - t) * 1000)
    res = r["result"]
    assert r["ran_on"] == "worker" and res["grid"] == [2, 2] and len(res["views"]) == 4
    assert _png_size(res["path"]) == (512, 512)
    usable = gpu if gpu == "metal" or res["free_vram_mb"] is not None else None  # OptiX needs NVML's number
    assert res["device"] == (usable or "cpu")
    img = r["result"]["inline_image"]
    assert img["size"] == [200, 200] and base64.b64decode(img["base64"])[:4] == b"\x89PNG"
    assert _intact(scene, head)  # no temp camera, sun, world or engine change survives
    record_timing("render_final_4x256_16spp", {"ms": ms, "device": res["device"], "vram_delta_mb": res["vram_delta_mb"],
                                               "estimate_mb": res["estimate_mb"]}, TIMINGS3)


def test_render_custom_view_and_cap(scene):
    r = ok(scene.render_views(kind="final", size=4096, samples=1, device="cpu",
                              views=[{"azimuth_deg": 30, "elevation_deg": 45, "distance": 12}]))
    assert r["result"]["size"] == 2048 and any("capped" in w for w in r["warnings"])
    assert r["result"]["views"][0]["distance"] == 12 and r["result"]["device"] == "cpu"
    assert _png_size(r["result"]["path"]) == (2048, 2048)
    assert not any("oidn error" in line.lower() for line in list(scene.client.log)[-20:])


def test_render_vram_guard_cpu_fallback(scene, monkeypatch, gpu):
    monkeypatch.setenv("PLUMB_FORCE_FREE_VRAM_MB", "200")
    t = time.perf_counter()
    r = ok(scene.render_views(kind="final", size=256, samples=8, views=["iso"]))
    assert r["result"]["free_vram_forced"] and Path(r["result"]["path"]).is_file()
    if not gpu:  # nothing to guard: the render was going to the CPU anyway
        assert r["result"]["device"] == "cpu" and any(w.startswith("no ") for w in r["warnings"]), r["warnings"]
        return
    assert r["result"]["device"] == "cpu_fallback"
    assert any(w.startswith("VRAM_LOW") for w in r["warnings"]), r["warnings"]
    record_timing("render_forced_cpu_fallback_ms", round((time.perf_counter() - t) * 1000), TIMINGS3)


def test_render_gpu_oom_retries_on_cpu(scene, monkeypatch, gpu):
    monkeypatch.setenv("PLUMB_SIMULATE_GPU_OOM", "1")
    r = ok(scene.render_views(kind="final", size=128, samples=4, views=["front"]))
    if not gpu or (gpu == "optix" and r["result"]["free_vram_mb"] is None):
        pytest.skip("no GPU or no NVML: the guard already chose CPU, so there is no GPU attempt to fail")
    assert r["result"]["device"] == "cpu_fallback"
    assert any("out of memory" in w and "retried once on CPU" in w for w in r["warnings"])


def test_render_cpu_oom_retries_without_denoising(scene, tmp_path):
    """A CPU Cycles OOM (e.g. OIDN under a tight PLUMB_WORKER_MEM_MB) retries once with denoising off."""
    out = str(tmp_path / "cpu_oom.png")
    code = f"""
import os, sys, types
R = sys.modules['_plumb_worker.render']
orig_bpy = R.bpy
calls = []
sc = types.SimpleNamespace(
    cycles=types.SimpleNamespace(device='CPU', use_denoising=True),
    render=types.SimpleNamespace(filepath=''),
)
def fake_render(write_still=False):
    calls.append((sc.cycles.device, sc.cycles.use_denoising))
    if sc.cycles.use_denoising:
        raise RuntimeError('Error: out of memory\\nError: out of memory\\n')
    open(sc.render.filepath, 'wb').write(b'ok')
R.bpy = types.SimpleNamespace(ops=types.SimpleNamespace(render=types.SimpleNamespace(render=fake_render)))
try:
    dev, warn = R._render_one(sc, {out!r}, 'cpu', False)
finally:
    R.bpy = orig_bpy
result = {{'dev': dev, 'warn': warn, 'calls': calls, 'exists': os.path.exists({out!r})}}
"""
    got = ok(scene.exec_python(code))["result"]["result"]
    assert got["dev"] == "cpu" and got["exists"] is True
    assert got["calls"] == [["CPU", True], ["CPU", False]]
    assert "MEM_LOW" in got["warn"] and "without denoising" in got["warn"]


def test_turntable(scene, tmp_path):
    head = scene.store.head_rev()
    t = time.perf_counter()
    r = ok(scene.render_views(kind="turntable", size=128, samples=4, frames=6, out_dir=str(tmp_path)))
    ms = round((time.perf_counter() - t) * 1000)
    res = r["result"]
    assert res["frames"] == 6 and len(res["paths"]) == 6 and Path(res["dir"]).parent == tmp_path
    assert all(_png_size(p) == (128, 128) for p in res["paths"]) and res["device"] in ("optix", "metal", "cpu")
    assert {"dir", "frames", "paths", "device", "ms", "vram_delta_mb"} <= set(res)
    assert _intact(scene, head)
    record_timing("render_turntable_6x128_4spp", {"ms": ms, "frame_ms_mean": res["frame_ms_mean"],
                                                  "device": res["device"]}, TIMINGS3)


def test_status_vram_and_no_heavy_modules(scene):
    s = ok(scene.status())["result"]
    assert set(s["vram"]) >= {"free_mb", "used_mb", "total_mb"}
    assert isinstance(s["server_heavy_modules"], list)  # the real server process is checked in tests/e2e
    record_timing("status_vram", json.loads(json.dumps(s["vram"])), TIMINGS3)
