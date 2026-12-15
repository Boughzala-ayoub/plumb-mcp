"""Phase 0 spikes that run inside Blender. doctor.py launches one Blender per spike:

    blender --background --factory-startup --python scripts/spikes_blender.py -- <SPIKE> <workdir> [args]

Each spike prints one line `SPIKE_RESULT <json>`. Throwaway code: Phase 1 rewrites what survives.
"""
import json
import math
import os
import socket
import sys
import time
import traceback

import bpy
import bmesh


def out(d):
    print("SPIKE_RESULT " + json.dumps(d, default=repr), flush=True)


def clear():
    for coll in (bpy.data.objects, bpy.data.meshes, bpy.data.materials, bpy.data.lights, bpy.data.cameras):
        for idb in list(coll):
            coll.remove(idb)


def add_mesh(name, build, loc=(0, 0, 0)):
    me = bpy.data.meshes.new(name)
    bm = bmesh.new()
    build(bm)
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new(name, me)
    ob.location = loc
    bpy.context.scene.collection.objects.link(ob)
    return ob


def cube(size):
    return lambda bm: bmesh.ops.create_cube(bm, size=size)


def ico(subdiv, radius=1.0):
    return lambda bm: bmesh.ops.create_icosphere(bm, subdivisions=subdiv, radius=radius)


def tris(ob):
    return sum(len(p.vertices) - 2 for p in ob.data.polygons)


def room70():
    """~70 boxes, a stand-in for the S1 reading room."""
    clear()
    add_mesh("Floor", cube(1)).scale = (6, 4, 0.02)
    for i in range(69):
        add_mesh(f"Part.{i:03d}", cube(0.2), loc=(i % 10 * 0.5 - 2.5, i // 10 * 0.5 - 1.5, 0.1))


def big_mesh(target_tris=1_000_000):
    clear()
    seg = int(math.sqrt(target_tris / 2)) + 1
    return add_mesh("Big", lambda bm: bmesh.ops.create_grid(bm, x_segments=seg, y_segments=seg, size=2.0))


def scene_120k():
    """122,880 tris. bmesh counts subdivisions from 1 = icosahedron, so subdivisions=7 is 81,920 tris."""
    clear()
    obs = [add_mesh("Statue", ico(7)), add_mesh("A", ico(6, 0.5), (2, 0, 0)), add_mesh("B", ico(6, 0.5), (-2, 0, 0))]
    add_mesh("Ground", cube(1)).scale = (10, 10, 0.01)
    cam = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
    cam.location = (0, -7, 3)
    cam.rotation_euler = (math.radians(70), 0, 0)
    bpy.context.scene.collection.objects.link(cam)
    bpy.context.scene.camera = cam
    sun = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", "SUN"))
    bpy.context.scene.collection.objects.link(sun)
    return sum(tris(o) for o in obs)


# --------------------------------------------------------------------------- spikes

def sp1_undo(work):
    r = {}
    bpy.context.preferences.edit.undo_steps = 32
    r["undo_poll"] = bpy.ops.ed.undo.poll()
    r["undo_push_poll"] = bpy.ops.ed.undo_push.poll()
    n0 = len(bpy.data.objects)
    try:
        bpy.ops.ed.undo_push(message="before")
        add_mesh("UndoProbe", cube(1))
        bpy.ops.ed.undo_push(message="after")
        t = time.perf_counter()
        bpy.ops.ed.undo()
        r["undo_ms"] = (time.perf_counter() - t) * 1000
        r["objects_before_after_undo"] = [n0, len(bpy.data.objects)]
        r["undo_restored"] = len(bpy.data.objects) == n0
        r["undo_poll_after_push"] = bpy.ops.ed.undo.poll()
        # data-API edits of several kinds inside one step, then one undo
        ob = bpy.data.objects["Cube"]
        mat = bpy.data.materials.new("UndoMat")
        mat.use_nodes = True
        mat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.2
        bpy.ops.ed.undo_push(message="base")
        co0 = tuple(ob.data.vertices[0].co)
        ob.data.vertices[0].co = (9, 9, 9)
        ob.location.x += 3
        mat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.9
        bpy.context.scene.frame_end = 777
        bpy.ops.ed.undo_push(message="edit")
        bpy.ops.ed.undo()
        ob = bpy.data.objects["Cube"]  # references are invalid after undo
        mat = bpy.data.materials["UndoMat"]
        r["multi_edit_restored"] = {
            "vertex": tuple(ob.data.vertices[0].co) == co0, "location_x": abs(ob.location.x) < 1e-6,
            "node_value": abs(mat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value - 0.2) < 1e-6,
            "frame_end": bpy.context.scene.frame_end != 777}
    except Exception as e:
        r["error"] = f"{type(e).__name__}: {e}"
        r["undo_restored"] = False
    return r


def sp2_open_mainfile_loop(work, port_file):
    """A blocking TCP loop on the main thread that serves open_mainfile, then keeps serving."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    with open(port_file, "w") as f:
        f.write(str(srv.getsockname()[1]))
    conn, _ = srv.accept()
    rf = conn.makefile("r", encoding="utf-8")

    def paths():
        img = bpy.data.images.get("checker.png")
        lib = bpy.data.libraries[0] if bpy.data.libraries else None
        libob = bpy.data.objects.get("LibCube")
        d = {"bpy.data.filepath": bpy.data.filepath, "is_dirty": bpy.data.is_dirty}
        if img:
            img.reload()
            d["image_raw"] = img.filepath
            d["image_abs"] = bpy.path.abspath(img.filepath)
            d["image_exists"] = os.path.exists(bpy.path.abspath(img.filepath))
            d["image_has_data"] = bool(img.has_data and img.size[0] > 0)
        if lib:
            d["library_raw"] = lib.filepath
            d["library_abs"] = bpy.path.abspath(lib.filepath)
            d["library_exists"] = os.path.exists(bpy.path.abspath(lib.filepath))
            d["library_is_missing"] = getattr(lib, "is_missing", None)
        d["libcube_linked_ok"] = bool(libob and libob.library and libob.data and len(libob.data.vertices) == 8)
        return d

    for line in rf:
        req = json.loads(line)
        m, a = req["method"], req.get("args", {})
        try:
            if m == "ping":
                res = {"pong": True, "objects": len(bpy.data.objects)}
            elif m == "open":
                bpy.ops.wm.open_mainfile(filepath=a["path"])
                res = paths()
            elif m == "snapshot":
                t = time.perf_counter()
                bpy.ops.wm.save_as_mainfile(filepath=a["path"], copy=True, compress=False,
                                            relative_remap=a["remap"])
                res = {"ms": (time.perf_counter() - t) * 1000, **paths()}
            elif m == "paths":
                res = paths()
            elif m == "quit":
                conn.sendall(b'{"ok": true}\n')
                break
            msg = {"ok": True, "result": res}
        except Exception as e:
            msg = {"ok": False, "error": f"{type(e).__name__}: {e}", "tb": traceback.format_exc()[-800:]}
        conn.sendall((json.dumps(msg, default=repr) + "\n").encode())
    return {"served_until_quit": True}


def sp2_make_fixture(work):
    """lib/lib.blend with LibCube, tex/checker.png, scene.blend with //tex image and //lib link."""
    os.makedirs(os.path.join(work, "lib"), exist_ok=True)
    os.makedirs(os.path.join(work, "tex"), exist_ok=True)
    clear()
    add_mesh("LibCube", cube(1))
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(work, "lib", "lib.blend"))
    bpy.ops.wm.read_homefile(use_empty=True)
    img = bpy.data.images.new("checker.png", 16, 16)
    img.filepath_raw = os.path.join(work, "tex", "checker.png")
    img.file_format = "PNG"
    img.save()
    bpy.data.images.remove(img)
    scene_path = os.path.join(work, "scene.blend")
    bpy.ops.wm.save_as_mainfile(filepath=scene_path)  # set bpy.data.filepath first so // works
    img = bpy.data.images.load(os.path.join(work, "tex", "checker.png"))
    img.filepath = bpy.path.relpath(img.filepath)
    mat = bpy.data.materials.new("Tex")
    mat.use_fake_user = True
    mat.use_nodes = True
    mat.node_tree.nodes.new("ShaderNodeTexImage").image = img
    with bpy.data.libraries.load(os.path.join(work, "lib", "lib.blend"), link=True, relative=True) as (src, dst):
        dst.objects = ["LibCube"]
    for ob in dst.objects:
        bpy.context.scene.collection.objects.link(ob)
    bpy.ops.wm.save_as_mainfile(filepath=scene_path)
    return {"scene": scene_path, "image_raw": img.filepath, "library_raw": bpy.data.libraries[0].filepath}


def sp3_save_timing(work):
    r = {}
    for label, build in (("room70", room70), ("grid_1M", big_mesh)):
        build()
        n_tris = sum(tris(o) for o in bpy.data.objects if o.type == "MESH")
        path = os.path.join(work, f"{label}.blend")
        saves = []
        for _ in range(5):
            t = time.perf_counter()
            bpy.ops.wm.save_as_mainfile(filepath=path, copy=True, compress=False)
            saves.append((time.perf_counter() - t) * 1000)
        # B1 hash cost: every attribute layer of every mesh, BLAKE2b
        import hashlib
        import numpy as np
        t = time.perf_counter()
        h = hashlib.blake2b(digest_size=16)
        for me in bpy.data.meshes:
            for a in me.attributes:
                n = len(a.data)
                width = {"FLOAT_VECTOR": 3, "FLOAT_COLOR": 4, "BYTE_COLOR": 4, "FLOAT2": 2, "INT32_2D": 2,
                         "QUATERNION": 4, "FLOAT4X4": 16}.get(a.data_type, 1)
                prop = {"FLOAT_VECTOR": "vector", "FLOAT_COLOR": "color", "BYTE_COLOR": "color", "FLOAT2": "vector",
                        "INT32_2D": "value", "QUATERNION": "value", "FLOAT4X4": "value", "STRING": None}.get(a.data_type, "value")
                if prop is None or n == 0:
                    continue
                dtype = np.int32 if a.data_type in ("INT", "INT8", "INT32_2D") else (np.bool_ if a.data_type == "BOOLEAN" else np.float32)
                buf = np.empty(n * width, dtype=dtype)
                a.data.foreach_get(prop, buf)
                h.update(a.name.encode())
                h.update(buf.tobytes())
        hash_ms = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        bpy.ops.wm.open_mainfile(filepath=path)
        load_ms = (time.perf_counter() - t) * 1000
        r[label] = {"tris": n_tris, "save_copy_ms": [round(x, 1) for x in saves],
                    "save_median_ms": round(sorted(saves)[2], 1), "bytes": os.path.getsize(path),
                    "open_mainfile_ms": round(load_ms, 1), "hash_all_attributes_ms": round(hash_ms, 1)}
    return r


def sp4_render_background(work):
    # the static enum only lists BLENDER_EEVEE; Cycles and Workbench register at runtime
    r = {"static_engine_enum": [e.identifier for e in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items],
         "render_engine_subclasses": sorted(getattr(c, "bl_idname", c.__name__) for c in bpy.types.RenderEngine.__subclasses__())}
    n = scene_120k()
    sc = bpy.context.scene
    sc.render.resolution_x = sc.render.resolution_y = 320
    sc.render.resolution_percentage = 100
    for engine in ["BLENDER_WORKBENCH", "CYCLES", "BLENDER_EEVEE"]:
        sc.render.engine = engine
        if engine == "CYCLES":
            sc.cycles.device = "CPU"
            sc.cycles.samples = 16
        sc.render.filepath = os.path.join(work, f"sp4_{engine}.png")
        t = time.perf_counter()
        try:
            bpy.ops.render.render(write_still=True)
            ok = os.path.exists(sc.render.filepath)
            r[engine] = {"ok": ok, "ms": round((time.perf_counter() - t) * 1000)}
        except Exception as e:
            r[engine] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    r["tris"] = n
    return r


def sp5_cycles_gpu(work, device_type="OPTIX"):
    import numpy as np  # noqa: F401  (bundled numpy present)
    prefs = bpy.context.preferences.addons["cycles"].preferences
    r = {"compute_device_types": [i.identifier for i in prefs.bl_rna.properties["compute_device_type"].enum_items]}
    prefs.compute_device_type = device_type
    prefs.refresh_devices()
    devs = prefs.get_devices_for_type(device_type)
    for d in devs:
        d.use = d.type == device_type
    r["devices"] = [{"name": d.name, "type": d.type, "use": d.use} for d in devs]
    n = scene_120k()
    sc = bpy.context.scene
    sc.render.engine = "CYCLES"
    sc.cycles.device = "GPU" if any(d.use for d in devs) else "CPU"
    sc.cycles.samples = 32
    sc.cycles.use_denoising = True
    sc.render.resolution_x = sc.render.resolution_y = 512
    sc.render.resolution_percentage = 100
    times = []
    for i in range(2):  # first render loads/compiles kernels, second is warm
        sc.render.filepath = os.path.join(work, f"sp5_{device_type}_{i}.png")
        t = time.perf_counter()
        bpy.ops.render.render(write_still=True)
        times.append(round((time.perf_counter() - t) * 1000))
    r.update(tris=n, device_used=sc.cycles.device, render_ms_first_warm=times,
             denoiser=getattr(sc.cycles, "denoiser", None))
    return r


def alloc(work, mb):
    try:
        b = bytearray(int(mb) * 2**20)
        b[::4096] = b"\x01" * len(b[::4096])  # touch pages
        return {"allocated_mb": int(mb)}
    except MemoryError:
        return {"allocated_mb": 0, "memory_error": True}


def sp10_versions(work):
    import numpy
    return {"blender": bpy.app.version_string, "python": sys.version, "numpy": numpy.__version__,
            "user_resource": bpy.utils.resource_path("USER"), "tempdir": bpy.app.tempdir}


def sp13_change_signals(work):
    """For each edit type: does depsgraph_update_post fire, does is_dirty flip, with and without view_layer.update()."""
    clear()
    ob = add_mesh("Box", cube(1))
    ob.vertex_groups.new(name="G").add([0, 1, 2], 1.0, "REPLACE")
    mat = bpy.data.materials.new("M")
    mat.use_nodes = True
    ob.data.materials.append(mat)
    light = bpy.data.objects.new("L", bpy.data.lights.new("L", "POINT"))
    bpy.context.scene.collection.objects.link(light)
    if bpy.context.scene.world is None:
        bpy.context.scene.world = bpy.data.worlds.new("W")
    w = bpy.context.scene.world
    w.use_nodes = True
    path = os.path.join(work, "sp13.blend")

    fired = []

    def handler(scene, depsgraph):
        fired.append(sorted({type(u.id).__name__ for u in depsgraph.updates}))

    bpy.app.handlers.depsgraph_update_post.append(handler)

    def bsdf():
        return next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")

    def sharp():
        a = ob.data.attributes.get("sharp_edge") or ob.data.attributes.new("sharp_edge", "BOOLEAN", "EDGE")
        a.data[0].value = not a.data[0].value

    edits = {
        "transform": lambda: setattr(ob, "location", (ob.location.x + 1, 0, 0)),
        "material_node_value": lambda: setattr(bsdf().inputs["Roughness"], "default_value", 0.123),
        "light_energy": lambda: setattr(light.data, "energy", light.data.energy + 10),
        "world_color": lambda: setattr(w.node_tree.nodes["Background"].inputs[0], "default_value", (1, 0, 0, 1)),
        "scene_frame_end": lambda: setattr(bpy.context.scene, "frame_end", bpy.context.scene.frame_end + 1),
        "render_samples": lambda: setattr(bpy.context.scene.cycles, "samples", 77),
        "vertex_group_weight": lambda: ob.vertex_groups["G"].add([3], 0.5, "REPLACE"),
        "sharp_edge_attr": sharp,
        "custom_property": lambda: ob.__setitem__("note", "x"),
        "mesh_vertex_co": lambda: setattr(ob.data.vertices[0], "co", (5, 5, 5)),
    }
    table = {}
    for name, fn in edits.items():
        row = {}
        for with_update in (False, True):
            bpy.ops.wm.save_as_mainfile(filepath=path)  # resets is_dirty
            bpy.context.view_layer.update()
            fired.clear()
            clean = bpy.data.is_dirty
            fn()
            if with_update:
                bpy.context.view_layer.update()
            key = "with_update" if with_update else "no_update"
            row[key] = {"was_dirty_before": clean, "is_dirty": bpy.data.is_dirty,
                        "depsgraph_fired": bool(fired), "update_id_types": fired[:1]}
        table[name] = row
    bpy.app.handlers.depsgraph_update_post.remove(handler)
    return {"matrix": table}


def sp14_ops(work):
    r = {}
    clear()
    ob = add_mesh("Bev", cube(1))
    mod = ob.modifiers.new("Bevel", "BEVEL")
    mod.segments = 2
    v0 = len(ob.data.vertices)
    with bpy.context.temp_override(object=ob, active_object=ob, selected_objects=[ob]):
        r["modifier_apply_poll"] = bpy.ops.object.modifier_apply.poll()
        try:
            bpy.ops.object.modifier_apply(modifier="Bevel")
            r["modifier_apply"] = {"ok": True, "verts_before_after": [v0, len(ob.data.vertices)],
                                   "modifiers_left": len(ob.modifiers)}
        except Exception as e:
            r["modifier_apply"] = {"ok": False, "error": str(e)}
    # shape keys: Blender refuses; the evaluated-mesh fallback is what Plumb must do instead
    sk = add_mesh("SK", cube(1))
    sk.shape_key_add(name="Basis")
    sk.modifiers.new("Bevel", "BEVEL")
    with bpy.context.temp_override(object=sk, active_object=sk, selected_objects=[sk]):
        try:
            bpy.ops.object.modifier_apply(modifier="Bevel")
            r["modifier_apply_with_shape_keys"] = {"ok": True}
        except Exception as e:
            r["modifier_apply_with_shape_keys"] = {"ok": False, "error": str(e).strip()[:200]}
    # multi-user data
    a = add_mesh("MU_A", cube(1))
    b = bpy.data.objects.new("MU_B", a.data)
    bpy.context.scene.collection.objects.link(b)
    r["multi_user_users_before"] = a.data.users
    a.modifiers.new("Bevel", "BEVEL")
    with bpy.context.temp_override(object=a, active_object=a, selected_objects=[a]):
        try:
            bpy.ops.object.modifier_apply(modifier="Bevel")
            r["modifier_apply_multi_user"] = {"ok": True, "a_data_is_b_data": a.data == b.data,
                                              "b_verts": len(b.data.vertices)}
        except Exception as e:
            r["modifier_apply_multi_user"] = {"ok": False, "error": str(e).strip()[:200]}
    # set_sharp_from_angle + smooth shading
    sph = add_mesh("Sph", ico(2))
    me = sph.data
    r["has_set_sharp_from_angle"] = hasattr(me, "set_sharp_from_angle")
    r["has_shade_smooth"] = hasattr(me, "shade_smooth")
    try:
        me.shade_smooth()
        me.set_sharp_from_angle(angle=math.radians(10))
        attr = me.attributes.get("sharp_edge")
        r["sharp_edges_at_10deg"] = sum(1 for d in attr.data if d.value) if attr else 0
        me.set_sharp_from_angle(angle=math.radians(30))
        attr = me.attributes.get("sharp_edge")
        r["sharp_edges_at_30deg"] = sum(1 for d in attr.data if d.value) if attr else 0
        r["faces_smooth"] = all(p.use_smooth for p in me.polygons)
    except Exception as e:
        r["set_sharp_error"] = f"{type(e).__name__}: {e}"
    # B3 building blocks
    r["has_mesh_transform"] = hasattr(me, "transform")
    r["has_mesh_flip_normals"] = hasattr(me, "flip_normals")
    return r


SPIKES = {
    "SP1": sp1_undo, "SP2_fixture": sp2_make_fixture, "SP2_loop": sp2_open_mainfile_loop,
    "SP3": sp3_save_timing, "SP4": sp4_render_background, "SP5": sp5_cycles_gpu, "ALLOC": alloc,
    "SP10": sp10_versions, "SP13": sp13_change_signals, "SP14": sp14_ops,
}

if __name__ == "__main__":
    argv = sys.argv[sys.argv.index("--") + 1:]
    name, work, extra = argv[0], argv[1], argv[2:]
    os.makedirs(work, exist_ok=True)
    try:
        out({"ok": True, **SPIKES[name](work, *extra)})
    except Exception as e:
        out({"ok": False, "error": f"{type(e).__name__}: {e}", "tb": traceback.format_exc()[-1500:]})
