"""Tier 3 beauty renders: Cycles in the worker (PLAN 3.2 render_views final / turntable, risk 4). Runs inside Blender.

The render adds a temporary camera (and a sun and a world when the scene has none) and switches the engine to
Cycles without cleaning up: the engine reloads HEAD after every render_views call, so the scene the agent sees
is never the one rendered here.

VRAM guard: the server passes NVML free memory (`free_vram_mb`, None when unknown). The estimate is
tris x 200 B + textures + framebuffer + 512 MB. Short -> halve the resolution down to 256 px, then Cycles on CPU
(`device: cpu_fallback`) with a VRAM_LOW warning. Unknown VRAM or no GPU device -> CPU. A GPU out-of-memory error
gets one retry on CPU. Metal (macOS) has unified memory and no NVML, so there unknown VRAM does not rule out the GPU.
"""
import base64
import math
import os
import sys
import time

import bpy
import numpy as np
from mathutils import Vector

from _plumb_shared.manifest import PlumbError

from . import introspect

BACKEND = "METAL" if sys.platform == "darwin" else "OPTIX"
MAX_PX = 2048
MIN_PX = 256
MARGIN_MB = 512
FB_BYTES_PX = 64  # combined + denoising albedo/normal + denoised output, RGBA float32 each
VIEWS = {"front": (-90.0, 0.0), "right": (0.0, 0.0), "top": (-90.0, 90.0), "iso": (-45.0, 35.264),
         "back": (90.0, 0.0), "left": (180.0, 0.0)}
TMP = "__plumb_render"


def _renderables():
    return [o for o in bpy.context.scene.objects if o.type in ("MESH", *introspect.GEOM_TYPES)
            and not o.hide_render and introspect._in_view_layer(o)]


def _bounds(obs, dg):
    if not obs:
        return np.zeros(3), 1.0
    lo, hi = zip(*(introspect.world_aabb(o, dg) for o in obs))
    lo, hi = np.min(lo, axis=0), np.max(hi, axis=0)
    return (lo + hi) / 2, max(float(np.linalg.norm(hi - lo)) / 2, 1e-3)


def _tris(obs, dg):
    n = 0
    for o in obs:
        me = o.evaluated_get(dg).data if o.type == "MESH" else None
        if me is not None and len(me.polygons):
            lt = np.empty(len(me.polygons), np.int32)
            me.polygons.foreach_get("loop_total", lt)
            n += int((lt - 2).sum())
    return n  # ponytail: curves/text/meta count 0 here; the 512 MB margin absorbs them


def _texture_bytes():
    total = 0
    for img in bpy.data.images:
        if img.users and img.source in ("FILE", "GENERATED", "TILED"):
            w, h = img.size
            total += w * h * (16 if img.is_float else 4)
    return total


def estimate_mb(tris, tex_bytes, px):
    return (tris * 200 + tex_bytes + px * px * FB_BYTES_PX) / 2**20 + MARGIN_MB


def plan(size, free_mb, tris, tex_bytes, gpu, want):
    """gpu: 'optix' | 'metal' | None -> (device, size, warnings). device: gpu | 'cpu' | 'cpu_fallback'."""
    if want == "cpu":
        return "cpu", size, []
    if not gpu:
        return "cpu", size, [f"no {BACKEND} device is enabled in this worker; rendering on CPU"]
    if free_mb is None and gpu == "metal":
        return gpu, size, []
    if free_mb is None:
        return "cpu", size, ["VRAM unknown (NVML unavailable); rendering on CPU"]
    need = estimate_mb(tris, tex_bytes, size)
    s = size
    while estimate_mb(tris, tex_bytes, s) > free_mb and s > MIN_PX:
        s = max(MIN_PX, s // 2)
    if estimate_mb(tris, tex_bytes, s) <= free_mb:
        w = [] if s == size else [f"VRAM_LOW: {free_mb:.0f} MB free < {need:.0f} MB needed at {size}px; "
                                  f"resolution lowered to {s}px"]
        return gpu, s, w
    return "cpu_fallback", size, [f"VRAM_LOW: {free_mb:.0f} MB free < {estimate_mb(tris, tex_bytes, s):.0f} MB "
                                  f"needed even at {s}px; rendering on CPU"]


def gpu():
    """The backend that has an enabled device in this worker: 'optix' | 'metal' | None."""
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        on = prefs.compute_device_type == BACKEND and any(d.use and d.type == BACKEND for d in prefs.devices)
        return BACKEND.lower() if on else None
    except (KeyError, AttributeError):
        return None


def _setup(scene, samples):
    scene.render.engine = "CYCLES"
    c = scene.cycles
    c.samples = samples
    c.use_denoising = True
    c.denoiser = "OPENIMAGEDENOISE"
    scene.render.film_transparent = False
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    if scene.world is None:
        scene.world = bpy.data.worlds.new(TMP)
        scene.world.color = (0.18, 0.18, 0.2)
    if not any(o.type == "LIGHT" and not o.hide_render for o in scene.objects):
        ob = bpy.data.objects.get(TMP + "_sun") or bpy.data.objects.new(TMP + "_sun", bpy.data.lights.new(TMP, "SUN"))
        if ob.name not in scene.collection.objects:
            scene.collection.objects.link(ob)
        ob.data.energy = 3.0
        ob.rotation_euler = (math.radians(40), 0.0, math.radians(30))
    cam = bpy.data.objects.get(TMP + "_cam") or bpy.data.objects.new(TMP + "_cam", bpy.data.cameras.new(TMP))
    if cam.name not in scene.collection.objects:
        scene.collection.objects.link(cam)
    scene.camera = cam
    return cam


def _place(cam, view, center, radius):
    if isinstance(view, str):
        if view not in VIEWS:
            raise PlumbError("INVALID_ARGS", f"unknown view {view!r}", did_you_mean=sorted(VIEWS))
        az, el = VIEWS[view]
        dist = None
    else:
        az, el, dist = float(view.get("azimuth_deg", 0)), float(view.get("elevation_deg", 0)), view.get("distance")
    fov = cam.data.angle
    dist = float(dist) if dist else radius / math.sin(fov / 2) * 1.05
    a, e = math.radians(az), math.radians(el)
    d = Vector((math.cos(e) * math.cos(a), math.cos(e) * math.sin(a), math.sin(e)))
    c = Vector(center)
    cam.location = c + d * dist
    cam.rotation_euler = (-d).to_track_quat("-Z", "Y").to_euler()
    cam.data.clip_start = max(1e-3, (dist - radius) * 0.5)
    cam.data.clip_end = dist + radius * 4
    return {"name": view if isinstance(view, str) else None, "azimuth_deg": az, "elevation_deg": el,
            "distance": round(dist, 4), "location": [round(v, 4) for v in cam.location],
            "lens_mm": cam.data.lens}


def _is_oom(msg):
    m = msg.lower()
    return "out of memory" in m or "out_of_memory" in m or ("memory" in m and ("cuda" in m or "optix" in m or "metal" in m))


def _render_one(scene, path, device, sim_oom):
    """-> (device, warning). Retries once on CPU after GPU OOM, and once without denoising after CPU OOM."""
    on_gpu = device == BACKEND.lower()
    scene.cycles.device = "GPU" if on_gpu else "CPU"
    scene.render.filepath = path
    notes = []

    def _go():
        try:
            bpy.ops.render.render(write_still=True)
        except RuntimeError as e:
            return e
        return None

    err = RuntimeError("Error: CUDA error: Out of memory in cuMemAlloc (simulated)") if (sim_oom and on_gpu) else _go()
    if err is not None:
        if on_gpu and _is_oom(str(err)):
            scene.cycles.device = "CPU"
            device = "cpu_fallback"
            notes.append(f"VRAM_LOW: GPU out of memory ({err}); retried once on CPU")
            err = _go()
        if err is not None and scene.cycles.use_denoising and _is_oom(str(err)):
            scene.cycles.use_denoising = False
            notes.append(f"MEM_LOW: CPU denoiser out of memory ({err}); retried once without denoising")
            err = _go()
        if err is not None:
            raise PlumbError("EXEC_ERROR", f"Cycles render failed: {err}", mutated=True)
    if not os.path.exists(path):
        raise PlumbError("EXEC_ERROR", f"Cycles wrote no image to {path}", mutated=True)
    return device, "; ".join(notes) or None


def _pixels(path):
    img = bpy.data.images.load(path, check_existing=False)
    w, h = img.size
    a = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(a)
    bpy.data.images.remove(img)
    return a.reshape(h, w, 4)


def _save(arr, path):
    h, w = arr.shape[:2]
    img = bpy.data.images.new(TMP + "_out", w, h, alpha=True)
    img.pixels.foreach_set(np.ascontiguousarray(arr, np.float32).ravel())
    img.filepath_raw = path
    img.file_format = "PNG"
    img.save()
    return img


def _thumb(path, cap):
    img = bpy.data.images.load(path, check_existing=False)
    w, h = img.size
    k = min(1.0, cap / max(w, h))
    if k < 1.0:
        img.scale(max(1, int(w * k)), max(1, int(h * k)))
    tp = os.path.splitext(path)[0] + "_thumb.png"
    img.filepath_raw = tp
    img.file_format = "PNG"
    img.save()
    size = list(img.size)
    bpy.data.images.remove(img)
    with open(tp, "rb") as fh:
        return {"mime": "image/png", "size": size, "base64": base64.b64encode(fh.read()).decode()}


def render(p, state):
    """{out, views, size, samples, free_vram_mb, device ('auto'|'cpu'), simulate_gpu_oom, inline, max_inline_px}
    -> {path, view_paths, grid, views, device, size, ms, estimate_mb, warnings, inline_image?}.
    One view renders straight to `out` (a turntable frame); several are composed into a grid."""
    t0 = time.perf_counter()
    scene = bpy.context.scene
    views = p.get("views") or ["front", "right", "top", "iso"]
    size = max(16, min(int(p.get("size") or 512), MAX_PX))
    warnings = [] if int(p.get("size") or 512) <= MAX_PX else [f"size capped at {MAX_PX}px"]
    dg = bpy.context.evaluated_depsgraph_get()
    obs = _renderables()
    center, radius = _bounds(obs, dg)
    tris, tex = _tris(obs, dg), _texture_bytes()
    device, size, w = plan(size, p.get("free_vram_mb"), tris, tex, gpu(), p.get("device", "auto"))
    warnings += w
    cam = _setup(scene, int(p.get("samples") or 32))
    scene.render.resolution_x = scene.render.resolution_y = size
    out = p["out"]
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    stem = os.path.splitext(out)[0]
    params, paths = [], []
    for i, v in enumerate(views):
        params.append(_place(cam, v, center, radius))
        path = out if len(views) == 1 else f"{stem}_v{i}.png"
        device, w = _render_one(scene, path, device, p.get("simulate_gpu_oom"))
        if w:
            warnings.append(w)
        paths.append(path)
    cols = math.ceil(math.sqrt(len(views)))
    rows = math.ceil(len(views) / cols)
    if len(views) > 1:
        grid = np.zeros((rows * size, cols * size, 4), np.float32)
        for i, path in enumerate(paths):
            r, c = divmod(i, cols)
            y0 = (rows - 1 - r) * size  # Blender pixel rows run bottom-up
            grid[y0:y0 + size, c * size:(c + 1) * size] = _pixels(path)
        _save(grid, out)
    res = {"path": out, "view_paths": paths if len(views) > 1 else [out], "grid": [rows, cols], "views": params,
           "device": device, "size": size, "tris": tris, "estimate_mb": round(estimate_mb(tris, tex, size), 1),
           "samples": scene.cycles.samples, "warnings": warnings,
           "ms": round((time.perf_counter() - t0) * 1000, 1)}
    if p.get("inline"):
        res["inline_image"] = _thumb(out, int(p.get("max_inline_px") or 768))
    return res
