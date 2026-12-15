"""CPU Embree contact sheets (PLAN 3.2 `render_views kind="contact_sheet"`). Native helper only.

One ray per pixel through trimesh's Embree engine (or its own r-tree caster without embreex), then every pass is
shaded from the same hit buffer: clay (2-light Lambert), wire (barycentric distance to the nearest edge against the
pixel footprint), normal, depth, id (hashed per-object palette). Views are framed on the scene bounds. Findings are
drawn as markers with their measured number, in DejaVu Sans from matplotlib's bundled fonts (no system fonts).
"""
import base64
import colorsys
import hashlib
import io
import math
import os
import time

import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFont

from ..manifest import PlumbError
from . import geom

PRESETS = {"front": (-90.0, 0.0), "back": (90.0, 0.0), "right": (0.0, 0.0), "left": (180.0, 0.0),
           "top": (-90.0, 89.9), "iso": (-45.0, 35.264)}
PASSES = ("clay", "wire", "normal", "depth", "id")
FOV = 30.0
BG = np.array([28, 30, 34], np.uint8)


def font(size):
    import matplotlib
    return ImageFont.truetype(os.path.join(matplotlib.get_data_path(), "fonts", "ttf", "DejaVuSans.ttf"), size)


def color_of(name):
    h = hashlib.blake2b(name.encode(), digest_size=4).digest()
    r, g, b = colorsys.hsv_to_rgb(int.from_bytes(h[:2], "little") / 65535, 0.55 + h[2] / 255 * 0.35, 0.95)
    return np.array([r, g, b]) * 255


def camera(view, lo, hi):
    """Perspective camera aimed at the centre of the box lo..hi, pulled back just far enough that all 8 corners
    fit the frame. A view dict's `distance` overrides the fit."""
    center = (lo + hi) / 2
    if isinstance(view, str):
        if view not in PRESETS:
            raise PlumbError("INVALID_ARGS", f"unknown view {view!r}", did_you_mean=[v for v in PRESETS
                             if v[0] == view[:1]])
        az, el, dist, label = *PRESETS[view], None, view
    else:
        az, el = float(view.get("azimuth_deg", -45)), float(view.get("elevation_deg", 30))
        dist, label = view.get("distance"), f"az{az:g} el{el:g}"
    a, e = math.radians(az), math.radians(el)
    back = np.array([math.cos(e) * math.cos(a), math.cos(e) * math.sin(a), math.sin(e)])
    fwd = -back
    up = np.array([0.0, 0.0, 1.0]) if abs(fwd[2]) < 0.999 else np.array([0.0, 1.0, 0.0])
    right = np.cross(fwd, up)
    right /= np.linalg.norm(right)
    up = np.cross(right, fwd)
    if not dist:
        c = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])]) - center
        t = math.tan(math.radians(FOV / 2))
        dist = max(float((c @ back + np.maximum(np.abs(c @ right), np.abs(c @ up)) / t).max()) * 1.06, 1e-3)
    dist = float(dist)
    eye = center + back * dist
    return {"name": label, "azimuth_deg": az, "elevation_deg": el, "distance": round(dist, 4),
            "eye": eye, "fwd": fwd, "right": right, "up": up}


def project(cam, p, size):
    v = np.asarray(p, float) - cam["eye"]
    z = v @ cam["fwd"]
    if z <= 1e-9:
        return None
    t = math.tan(math.radians(FOV / 2))
    x, y = (v @ cam["right"]) / (z * t), (v @ cam["up"]) / (z * t)
    return (x + 1) / 2 * size, (1 - y) / 2 * size


def _trace_rtree(tm, cam, size, xs, ys, d):
    """trace() without Embree. trimesh's own caster tests every triangle whose box overlaps the ray's box, and a
    slanted ray's box is the whole scene (2.3 GB for 5k tris at 96 px). After the perspective divide the pixel rays
    all run along z and their boxes are lines, so cast there (in pixel units) and map the hits back.
    ponytail: the r-tree query is a Python loop, a few seconds per view; Embree is the fast path."""
    dist, right, up, fwd = cam["distance"], cam["right"], cam["up"], cam["fwd"]
    near = dist * 1e-4
    V, F = np.asarray(tm.vertices) - cam["eye"], np.asarray(tm.faces)
    front = (V @ fwd)[F] > near
    whole, cut = np.flatnonzero(front.all(1)), np.flatnonzero(front.any(1) & ~front.all(1))
    Vs, Fs, src = [V], [F[whole]], [whole]
    for i in cut:  # e.g. a floor that runs on under the camera: clip it at the near plane
        v, f, _ = trimesh.intersections.slice_faces_plane(V[F[i]], np.array([[0, 1, 2]]), fwd, fwd * near)
        if not len(f):
            continue
        Fs.append(f + sum(map(len, Vs)))
        Vs.append(v)
        src.append(np.full(len(f), i))
    V, F, src = np.concatenate(Vs), np.concatenate(Fs), np.concatenate(src)
    if not len(F):
        return np.zeros((0, 3)), np.zeros(0, int), np.zeros(0, int)
    k = size / 2 / math.tan(math.radians(FOV / 2))
    z = np.maximum(V @ fwd, near)  # vertices behind the camera belong to no face by now
    flat = trimesh.Trimesh(np.column_stack([V @ right, V @ up, np.full(len(V), -dist)]) / z[:, None] * k, F,
                           process=False)
    o = np.column_stack([xs.ravel() * k, ys.ravel() * k, np.full(xs.size, flat.bounds[0, 2] - 1)])
    caster = trimesh.ray.ray_triangle.RayMeshIntersector(flat)
    hit, ray, tri = caster.intersects_location(o, np.tile([0.0, 0.0, 1.0], (len(o), 1)), multiple_hits=False)
    if not len(ray):
        return np.zeros((0, 3)), ray, tri
    along = -dist * k / hit[:, 2]
    return cam["eye"] + d[ray] * (along / (d[ray] @ fwd))[:, None], ray, src[tri]


def trace(tm, cam, size):
    t = math.tan(math.radians(FOV / 2))
    c = (np.arange(size) + 0.5) / size * 2 - 1
    xs, ys = np.meshgrid(c * t, -c * t)
    d = cam["fwd"] + xs.reshape(-1, 1) * cam["right"] + ys.reshape(-1, 1) * cam["up"]
    d /= np.linalg.norm(d, axis=1, keepdims=True)
    if not geom.embree(tm):
        return d, *_trace_rtree(tm, cam, size, xs, ys, d)
    o = np.tile(cam["eye"], (len(d), 1))
    loc, ray, tri = tm.ray.intersects_location(o, d, multiple_hits=False)
    return d, loc, ray, tri


def shade(tm, owner, colors, cam, size, passes):
    d, loc, ray, tri = trace(tm, cam, size)
    n = size * size
    imgs = {p: np.tile(BG, (n, 1)).astype(np.float64) for p in passes}
    if len(ray):
        fn = tm.face_normals[tri]
        dist = np.linalg.norm(loc - cam["eye"], axis=1)
        facing = np.where((np.einsum("ij,ij->i", fn, d[ray]) > 0)[:, None], -fn, fn)
        if "clay" in passes or "wire" in passes:
            l1 = -cam["fwd"] * 0.6 + cam["up"] * 0.6 - cam["right"] * 0.5
            l2 = -cam["fwd"] * 0.5 + cam["right"] * 0.8 - cam["up"] * 0.2
            l1, l2 = l1 / np.linalg.norm(l1), l2 / np.linalg.norm(l2)
            lam = 0.18 + 0.62 * np.clip(facing @ l1, 0, 1) + 0.25 * np.clip(facing @ l2, 0, 1)
            clay = np.clip(lam, 0, 1)[:, None] * np.array([228, 222, 212])
            if "clay" in passes:
                imgs["clay"][ray] = clay
            if "wire" in passes:
                T = tm.triangles[tri]
                bary = trimesh.triangles.points_to_barycentric(T, loc)
                e = np.stack([np.linalg.norm(T[:, (i + 1) % 3] - T[:, (i + 2) % 3], axis=1) for i in range(3)], 1)
                area2 = np.linalg.norm(np.cross(T[:, 1] - T[:, 0], T[:, 2] - T[:, 0]), axis=1)
                edge_d = (np.abs(bary) * area2[:, None] / np.maximum(e, 1e-12)).min(1)
                px = dist * 2 * math.tan(math.radians(FOV / 2)) / size
                w = clay * 0.9 + 25
                w[edge_d < 0.8 * px] = (40, 46, 60)
                imgs["wire"][ray] = w
        if "normal" in passes:
            imgs["normal"][ray] = (fn * 0.5 + 0.5) * 255
        if "depth" in passes:
            near, far = dist.min(), dist.max()
            g = 1 - 0.85 * (dist - near) / max(far - near, 1e-9)
            imgs["depth"][ray] = g[:, None] * 255
        if "id" in passes:
            imgs["id"][ray] = colors[owner[tri]]
    return {p: imgs[p].clip(0, 255).astype(np.uint8).reshape(size, size, 3) for p in passes}


def _label(f):
    """Short marker text: the finding number and its measured value ("F3 30.0 mm"); the findings list has the rest."""
    m = f.get("measure") or {}
    fid = f["id"].split(":")[-1]
    for k, fmt in (("gap_mm", "{:.1f} mm"), ("depth_mm", "{:.1f} mm"), ("mean_mm", "{:.1f} mm"),
                   ("boundary_edges", "{} open edges"), ("overlap_ratio", "{:.0%} UV overlap"), ("tris", "{} tris"),
                   ("faces", "{} faces"), ("debris", "{} debris")):
        if m.get(k) is not None:
            return f"{fid} " + fmt.format(m[k])
    return f"{fid} {f['check']}"


def focus_bounds(Vs):
    """Scene bounds without a ground slab: a floor much wider than it is tall would otherwise shrink every
    object to a sliver in the side views."""
    boxes = [(v.min(0), v.max(0)) for v in Vs]
    if len(boxes) > 1:
        ext = [h - lo for lo, h in boxes]
        k = int(np.argmax([e[0] * e[1] for e in ext]))
        if ext[k][2] < 0.1 * min(ext[k][0], ext[k][1]):
            boxes = boxes[:k] + boxes[k + 1:]
    return np.min([b[0] for b in boxes], 0), np.max([b[1] for b in boxes], 0)


def contact_sheet(p, cache):
    """{objects, views, passes, size, findings, out, inline, max_inline_px} -> {path, grid, views, ...}."""
    t0 = time.perf_counter()
    views, passes, size = p.get("views") or ["front", "right", "top", "iso"], p.get("passes") or list(PASSES), \
        int(p.get("size") or 384)
    bad = [x for x in passes if x not in PASSES]
    if bad:
        raise PlumbError("INVALID_ARGS", f"unknown pass {bad[0]!r}", did_you_mean=list(PASSES))
    if not 32 <= size <= 2048:
        raise PlumbError("INVALID_ARGS", f"size must be in [32, 2048], got {size}")
    Vs, Fs, own, names = [], [], [], []
    off = 0
    for k, o in enumerate(p["objects"]):
        m = cache.get(o["npz"])
        if not len(m.F):
            continue
        mw = np.asarray(o["matrix_world"], float)
        Vs.append(geom.to_world(m.V, mw))
        Fs.append((m.F[:, [0, 2, 1]] if np.linalg.det(mw[:3, :3]) < 0 else m.F) + off)
        own.append(np.full(len(m.F), len(names)))
        names.append(o["name"])
        off += len(m.V)
    if not Vs:
        raise PlumbError("INVALID_ARGS", "the scene has no mesh geometry to render")
    tm = trimesh.Trimesh(np.concatenate(Vs), np.concatenate(Fs), process=False)
    owner = np.concatenate(own)
    colors = np.array([color_of(n) for n in names])
    lo, hi = focus_bounds(Vs)
    sheet = Image.new("RGB", (len(passes) * size, len(views) * size), tuple(int(x) for x in BG))
    draw = ImageDraw.Draw(sheet)
    small, big = font(max(10, size // 28)), font(max(11, size // 22))
    cams, marked = [], 0
    for r, view in enumerate(views):
        cam = camera(view, lo, hi)
        cams.append({k: (v.round(4).tolist() if isinstance(v, np.ndarray) else v) for k, v in cam.items()})
        imgs = shade(tm, owner, colors, cam, size, passes)
        for c, ps in enumerate(passes):
            sheet.paste(Image.fromarray(imgs[ps]), (c * size, r * size))
            draw.text((c * size + 6, r * size + 4), f"{cam['name']} | {ps}", fill=(250, 250, 250), font=small)
            for f in p.get("findings") or []:  # markers in every cell, numbers in each view's first cell
                wp = (f.get("where") or {}).get("world_point")
                q = project(cam, wp, size) if wp else None
                if q is None or not (0 <= q[0] < size and 0 <= q[1] < size):
                    continue
                x, y, rad = c * size + q[0], r * size + q[1], max(5, size // 40)
                col = (255, 64, 48) if f.get("severity") == "error" else (255, 196, 40)
                draw.ellipse([x - rad, y - rad, x + rad, y + rad], outline=col, width=max(2, size // 160))
                if c == 0:
                    text = _label(f)
                    w = draw.textbbox((0, 0), text, font=big, stroke_width=2)[2]
                    tx = x + rad + 3 if x + rad + 3 + w <= size else max(0, x - rad - 3 - w)  # stay in the cell
                    draw.text((tx, y - rad), text, fill=col, font=big, stroke_width=2, stroke_fill=(0, 0, 0))
                marked += 1
    os.makedirs(os.path.dirname(p["out"]), exist_ok=True)
    sheet.save(p["out"])
    res = {"path": p["out"], "grid": [len(views), len(passes)], "passes": passes, "views": cams, "size": size,
           "device": "cpu_embree" if geom.embree(tm) else "cpu_trimesh",
           "tris": int(len(tm.faces)), "markers": marked, "vram_delta_mb": 0}
    if p.get("inline"):
        cap = int(p.get("max_inline_px") or 768)
        thumb = sheet.copy()
        thumb.thumbnail((cap, cap))
        buf = io.BytesIO()
        thumb.save(buf, "PNG")
        res["inline_image"] = {"mime": "image/png", "size": list(thumb.size),
                               "base64": base64.b64encode(buf.getvalue()).decode()}
    res["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return res
