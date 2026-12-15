"""Blender-side procedural builder for benchmark & test .blend fixtures.

Invoked by tests/fixtures/gen_fixtures.py via:
    blender.exe --background --factory-startup --python tests/fixtures/_build_blend_fixtures.py -- <spec_json>

Owned independently by Antigravity (Reviewer & Tester). Imports nothing from plumb_mcp.
"""
from __future__ import annotations

import json
import math
import os
import random
import sys

import bmesh
import bpy
from mathutils import Euler, Matrix, Vector


def _clear_scene() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)


def _link_obj(name: str, data, collection=None, loc=(0, 0, 0), rot=(0, 0, 0), scale=(1, 1, 1)):
    obj = bpy.data.objects.new(name, data)
    col = collection or bpy.context.scene.collection
    col.objects.link(obj)
    obj.location = loc
    obj.rotation_euler = Euler(rot, "XYZ")
    obj.scale = scale
    return obj


def _make_box_mesh(name: str, sx: float, sy: float, sz: float, add_uv: bool = True):
    mesh = bpy.data.meshes.new(name + "_Mesh")
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    bmesh.ops.scale(bm, vec=Vector((sx, sy, sz)), verts=bm.verts)
    if add_uv:
        _add_box_uvs(bm)
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    return mesh


def _add_box_uvs(bm: bmesh.types.BMesh, uv_scale: float = 1.0) -> None:
    """Assign clean non-overlapping atlas UVs for a box (6 faces laid out in 3x2 grid)."""
    uv_layer = bm.loops.layers.uv.verify()
    bm.faces.ensure_lookup_table()
    cols, rows = 3, 2
    pad = 0.02
    for idx, face in enumerate(bm.faces):
        r = (idx // cols) % rows
        c = idx % cols
        u0 = (c + pad) / cols
        u1 = (c + 1 - pad) / cols
        v0 = (r + pad) / rows
        v1 = (r + 1 - pad) / rows
        coords = [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]
        for li, loop in enumerate(face.loops):
            u, v = coords[li % len(coords)]
            loop[uv_layer].uv = (u * uv_scale, v * uv_scale)


def _make_uv_sphere_mesh(name: str, radius: float, segs: int, rings: int, add_uv: bool = True):
    mesh = bpy.data.meshes.new(name + "_Mesh")
    bm = bmesh.new()
    bmesh.ops.create_uvsphere(bm, u_segments=segs, v_segments=rings, radius=radius, calc_uvs=add_uv)
    if add_uv:
        uv_layer = bm.loops.layers.uv.verify()
        for face in bm.faces:
            for loop in face.loops:
                u, v = loop[uv_layer].uv
                loop[uv_layer].uv = (0.02 + 0.96 * u, 0.02 + 0.96 * v)
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    return mesh


def _make_cylinder_mesh(name: str, radius: float, depth: float, segs: int = 24, add_uv: bool = True):
    mesh = bpy.data.meshes.new(name + "_Mesh")
    bm = bmesh.new()
    bmesh.ops.create_cone(
        bm,
        cap_ends=True,
        cap_tris=False,
        segments=segs,
        radius1=radius,
        radius2=radius,
        depth=depth,
    )
    if add_uv:
        _add_clean_cyl_uvs(bm, radius, depth)
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    return mesh


def _add_clean_cyl_uvs(bm: bmesh.types.BMesh, radius: float, depth: float) -> None:
    """Non-overlapping UV layout: side strip in bottom half, caps in top-left and top-right."""
    uv_layer = bm.loops.layers.uv.verify()
    bm.faces.ensure_lookup_table()
    # Build clean per-face non-overlapping patches by separating side vs top/bottom
    side_faces = [f for f in bm.faces if abs(f.normal.z) < 0.5]
    n_side = max(len(side_faces), 1)
    for idx, f in enumerate(side_faces):
        u0 = 0.02 + 0.96 * (idx / n_side)
        u1 = 0.02 + 0.96 * ((idx + 1) / n_side)
        # Sort loops by z to map consistently without self-intersection
        for loop in f.loops:
            v = 0.02 if loop.vert.co.z < 0 else 0.46
            # Pick left/right by angle around face normal
            ang_c = math.atan2(f.calc_center_median().y, f.calc_center_median().x)
            ang_v = math.atan2(loop.vert.co.y, loop.vert.co.x)
            diff = (ang_v - ang_c + math.pi) % (2.0 * math.pi) - math.pi
            u = u0 if diff <= 0 else u1
            loop[uv_layer].uv = (u, v)
    for f in bm.faces:
        if abs(f.normal.z) >= 0.5:
            cx = 0.25 if f.normal.z > 0 else 0.75
            cy = 0.75
            scale = 0.20 / max(radius, 1e-6)
            for loop in f.loops:
                loop[uv_layer].uv = (cx + loop.vert.co.x * scale, cy + loop.vert.co.y * scale)


def _make_material(name: str, color=(0.7, 0.7, 0.7, 1.0), roughness=0.5, metallic=0.0):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf:
        bsdf.inputs["Base Color"].default_value = color
        bsdf.inputs["Roughness"].default_value = roughness
        bsdf.inputs["Metallic"].default_value = metallic
    return mat


def _assign_mat(obj, mat) -> None:
    if obj.data.materials:
        obj.data.materials[0] = mat
    else:
        obj.data.materials.append(mat)


def _world_aabb(obj) -> list[list[float]]:
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    if eval_obj.type == "MESH" and len(eval_obj.data.vertices) > 0:
        mw = eval_obj.matrix_world
        pts = [mw @ v.co for v in eval_obj.data.vertices]
    else:
        pts = [eval_obj.matrix_world @ Vector(c) for c in eval_obj.bound_box]
    mn = [min(p[i] for p in pts) for i in range(3)]
    mx = [max(p[i] for p in pts) for i in range(3)]
    return [[round(x, 6) for x in mn], [round(x, 6) for x in mx]]


def _add_ground_and_lights() -> None:
    floor_mat = _make_material("Floor_Mat", (0.55, 0.52, 0.48, 1.0), roughness=0.75)
    floor = _link_obj("Floor", _make_box_mesh("Floor", 6.0, 4.0, 0.05), loc=(0.0, 0.0, -0.025))
    _assign_mat(floor, floor_mat)

    cam_data = bpy.data.cameras.new("Main_Camera_Data")
    cam = _link_obj("Main_Camera", cam_data, loc=(3.2, -3.4, 2.2), rot=(math.radians(62), 0.0, math.radians(42)))
    bpy.context.scene.camera = cam

    sun_data = bpy.data.lights.new("Sun_Light_Data", type="SUN")
    sun_data.energy = 3.0
    _link_obj("Sun_Light", sun_data, loc=(2.0, -2.0, 4.5), rot=(math.radians(35), math.radians(15), math.radians(30)))


def _add_dense_background_prop(name: str, loc: tuple[float, float, float], target_tris: int = 40000, mat=None):
    """Add a clean, grounded, watertight subdivided sphere to hit realistic ~120k-tri S2 scenes."""
    # UV sphere has roughly 2 * segs * (rings - 1) tris
    # Pick segs/rings close to target_tris without exceeding per-object 20k budget if split,
    # OR build a single sphere with clean UVs.
    segs = max(16, int(math.sqrt(target_tris)))
    rings = max(12, int(target_tris / (2 * segs)) + 1)
    radius = 0.22
    mesh = _make_uv_sphere_mesh(name, radius, segs, rings, add_uv=True)
    # Place resting cleanly on ground_z = 0
    obj = _link_obj(name, mesh, loc=(loc[0], loc[1], radius))
    if mat:
        _assign_mat(obj, mat)
    return obj


def build_s1_room(out_dir: str, seed: int) -> dict:
    """Build exact 70-object parametric reading room and export spec + reference .blend."""
    rng = random.Random(seed)
    _clear_scene()

    wood = _make_material("Wood", (0.42, 0.25, 0.12, 1.0), roughness=0.55)
    dark_wood = _make_material("Dark_Wood", (0.20, 0.12, 0.07, 1.0), roughness=0.45)
    fabric = _make_material("Fabric", (0.22, 0.34, 0.48, 1.0), roughness=0.85)
    ceramic = _make_material("Ceramic", (0.85, 0.82, 0.78, 1.0), roughness=0.25)
    brass = _make_material("Brass", (0.78, 0.62, 0.25, 1.0), roughness=0.30, metallic=0.85)
    floor_mat = _make_material("Floor_Mat", (0.58, 0.54, 0.49, 1.0), roughness=0.7)

    parts_spec = []

    def add_part(name: str, kind: str, dims, loc, mat, group: str, **extra):
        if kind == "box":
            mesh = _make_box_mesh(name, dims[0], dims[1], dims[2])
        elif kind == "cylinder":
            mesh = _make_cylinder_mesh(name, dims[0], dims[1], segs=24)
        else:
            raise ValueError(kind)
        obj = _link_obj(name, mesh, loc=loc)
        _assign_mat(obj, mat)
        aabb = _world_aabb(obj)
        parts_spec.append({
            "name": name,
            "kind": kind,
            "group": group,
            "dims": list(dims),
            "location": [round(v, 6) for v in loc],
            "material": mat.name,
            "world_aabb": aabb,
            **extra,
        })
        return obj

    # 1. Floor (1 object)
    add_part("Floor", "box", (6.0, 4.0, 0.05), (0.0, 0.0, -0.025), floor_mat, "floor")

    # 2. Table (5 objects): top + 4 inset legs
    tw, td, th = 1.60, 0.90, 0.04
    leg_h, leg_s = 0.72, 0.05
    inset = 0.08
    add_part("Table_Top", "box", (tw, td, th), (0.0, 0.0, leg_h + th / 2.0), wood, "table")
    for tag, sx, sy in [("FL", -1, -1), ("FR", 1, -1), ("BL", -1, 1), ("BR", 1, 1)]:
        lx = sx * (tw / 2.0 - inset - leg_s / 2.0)
        ly = sy * (td / 2.0 - inset - leg_s / 2.0)
        add_part(f"Table_Leg_{tag}", "box", (leg_s, leg_s, leg_h), (lx, ly, leg_h / 2.0), wood, "table")

    # 3. Four chairs, 6 parts each (24 objects), clear of table by >= 0.12 m
    chair_centers = [
        (-0.42, -0.82, -1),  # front-left, backrest on -Y
        (0.42, -0.82, -1),   # front-right, backrest on -Y
        (-0.42, 0.82, 1),    # back-left, backrest on +Y
        (0.42, 0.82, 1),     # back-right, backrest on +Y
    ]
    cw, cd, c_seat_h, c_seat_t = 0.44, 0.44, 0.44, 0.04
    c_leg_s = 0.035
    c_back_h, c_back_t = 0.42, 0.035
    for ci, (cx, cy, back_dir) in enumerate(chair_centers):
        grp = f"chair_{ci}"
        add_part(f"Chair_{ci}_Seat", "box", (cw, cd, c_seat_t), (cx, cy, c_seat_h + c_seat_t / 2.0), fabric, grp)
        by = cy + back_dir * (cd / 2.0 - c_back_t / 2.0)
        add_part(
            f"Chair_{ci}_Back",
            "box",
            (cw, c_back_t, c_back_h),
            (cx, by, c_seat_h + c_seat_t + c_back_h / 2.0),
            fabric,
            grp,
        )
        for tag, sx, sy in [("FL", -1, -1), ("FR", 1, -1), ("BL", -1, 1), ("BR", 1, 1)]:
            lx = cx + sx * (cw / 2.0 - 0.03 - c_leg_s / 2.0)
            ly = cy + sy * (cd / 2.0 - 0.03 - c_leg_s / 2.0)
            add_part(f"Chair_{ci}_Leg_{tag}", "box", (c_leg_s, c_leg_s, c_seat_h), (lx, ly, c_seat_h / 2.0), dark_wood, grp)

    # 4. Bookshelf (9 objects): bottom, top, 2 sides, back, 4 interior shelf boards
    bs_x, bs_y = 0.0, 1.72
    bs_w, bs_d, bs_h = 1.40, 0.34, 1.86
    panel_t = 0.03
    inner_w = bs_w - 2 * panel_t
    side_h = bs_h - 2 * panel_t
    add_part("Shelf_Bottom", "box", (bs_w, bs_d, panel_t), (bs_x, bs_y, panel_t / 2.0), dark_wood, "bookshelf")
    add_part("Shelf_Top", "box", (bs_w, bs_d, panel_t), (bs_x, bs_y, bs_h - panel_t / 2.0), dark_wood, "bookshelf")
    add_part(
        "Shelf_Side_L",
        "box",
        (panel_t, bs_d, side_h),
        (bs_x - bs_w / 2.0 + panel_t / 2.0, bs_y, panel_t + side_h / 2.0),
        dark_wood,
        "bookshelf",
    )
    add_part(
        "Shelf_Side_R",
        "box",
        (panel_t, bs_d, side_h),
        (bs_x + bs_w / 2.0 - panel_t / 2.0, bs_y, panel_t + side_h / 2.0),
        dark_wood,
        "bookshelf",
    )
    back_t = 0.015
    add_part(
        "Shelf_Back",
        "box",
        (inner_w, back_t, side_h),
        (bs_x, bs_y + bs_d / 2.0 - back_t / 2.0, panel_t + side_h / 2.0),
        dark_wood,
        "bookshelf",
    )
    board_d = bs_d - back_t
    board_y = bs_y - back_t / 2.0
    shelf_zs = [0.38, 0.74, 1.10, 1.46]
    for si, sz in enumerate(shelf_zs):
        add_part(
            f"Shelf_Board_{si}",
            "box",
            (inner_w, board_d, panel_t),
            (bs_x, board_y, sz + panel_t / 2.0),
            dark_wood,
            "bookshelf",
        )

    # 5. 24 seeded books (6 per shelf board), non-overlapping, resting cleanly on each board
    book_palette = [
        _make_material(f"Book_Mat_{i}", col, roughness=0.7)
        for i, col in enumerate([
            (0.62, 0.14, 0.14, 1.0),
            (0.14, 0.36, 0.56, 1.0),
            (0.18, 0.45, 0.24, 1.0),
            (0.72, 0.54, 0.16, 1.0),
        ])
    ]
    book_idx = 0
    for si, sz in enumerate(shelf_zs):
        board_top = sz + panel_t
        cursor_x = bs_x - inner_w / 2.0 + 0.06
        for _ in range(6):
            bw = round(rng.uniform(0.032, 0.052), 4)
            bd = round(rng.uniform(0.16, 0.22), 4)
            bh = round(rng.uniform(0.20, 0.28), 4)
            bx = round(cursor_x + bw / 2.0, 5)
            by = round(board_y, 5)
            bz = round(board_top + bh / 2.0, 5)
            add_part(
                f"Book_{book_idx:02d}",
                "box",
                (bw, bd, bh),
                (bx, by, bz),
                book_palette[book_idx % len(book_palette)],
                "books",
            )
            cursor_x += bw + round(rng.uniform(0.015, 0.035), 4)
            book_idx += 1

    # 6. Desk lamp (3 mesh parts + 1 point light) + Mug (1) on table top (z = 0.76)
    table_top_z = leg_h + th
    add_part("Lamp_Base", "cylinder", (0.08, 0.025), (-0.52, 0.20, table_top_z + 0.0125), brass, "lamp")
    add_part("Lamp_Stem", "cylinder", (0.014, 0.32), (-0.52, 0.20, table_top_z + 0.025 + 0.16), brass, "lamp")
    add_part("Lamp_Shade", "cylinder", (0.11, 0.14), (-0.52, 0.20, table_top_z + 0.025 + 0.32 + 0.07), ceramic, "lamp")
    add_part("Mug", "cylinder", (0.042, 0.095), (0.48, -0.18, table_top_z + 0.0475), ceramic, "mug")

    # 7. Lights & Camera (3 non-mesh objects -> 67 + 3 = 70 objects total)
    lamp_light_data = bpy.data.lights.new("Lamp_Light_Data", type="POINT")
    lamp_light_data.energy = 45.0
    _link_obj("Lamp_Light", lamp_light_data, loc=(-0.52, 0.20, table_top_z + 0.36))

    cam_data = bpy.data.cameras.new("Main_Camera_Data")
    cam = _link_obj("Main_Camera", cam_data, loc=(3.2, -3.1, 2.1), rot=(math.radians(64), 0.0, math.radians(44)))
    bpy.context.scene.camera = cam

    sun_data = bpy.data.lights.new("Sun_Light_Data", type="SUN")
    sun_data.energy = 2.5
    _link_obj("Sun_Light", sun_data, loc=(2.5, -2.0, 4.5), rot=(math.radians(38), math.radians(12), math.radians(32)))

    assert len(bpy.data.objects) == 70, f"Expected 70 objects, got {len(bpy.data.objects)}"
    blend_path = os.path.join(out_dir, "s1_room_ref.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend_path, compress=False)

    spec = {
        "scenario": "S1",
        "seed": seed,
        "object_count": len(bpy.data.objects),
        "mesh_count": sum(1 for o in bpy.data.objects if o.type == "MESH"),
        "ground_z": 0.0,
        "parts": parts_spec,
        "non_mesh": [
            {"name": "Lamp_Light", "type": "LIGHT", "light_type": "POINT", "energy": 45.0, "location": [-0.52, 0.20, round(table_top_z + 0.36, 6)]},
            {"name": "Main_Camera", "type": "CAMERA", "location": [3.2, -3.1, 2.1], "rotation_deg": [64.0, 0.0, 44.0]},
            {"name": "Sun_Light", "type": "LIGHT", "light_type": "SUN", "energy": 2.5, "location": [2.5, -2.0, 4.5], "rotation_deg": [38.0, 12.0, 32.0]},
        ],
        "reference_blend": blend_path,
    }
    spec_path = os.path.join(out_dir, "s1_spec.json")
    with open(spec_path, "w", encoding="utf-8") as f:
        json.dump(spec, f, indent=2)
    return spec


def _add_clean_inset_table(prefix: str, cx: float, cy: float, top_gap: float = 0.0, wood_mat=None):
    """8-vertex tabletop over 4 inset legs (80 mm inset). top_gap > 0 creates floated inset defect."""
    wood = wood_mat or _make_material(prefix + "_Wood", (0.45, 0.28, 0.14, 1.0))
    tw, td, th = 1.20, 0.80, 0.05
    leg_h, leg_s, inset = 0.70, 0.05, 0.08
    top = _link_obj(
        f"{prefix}_Top",
        _make_box_mesh(f"{prefix}_Top", tw, td, th),
        loc=(cx, cy, leg_h + top_gap + th / 2.0),
    )
    _assign_mat(top, wood)
    legs = []
    for tag, sx, sy in [("FL", -1, -1), ("FR", 1, -1), ("BL", -1, 1), ("BR", 1, 1)]:
        lx = cx + sx * (tw / 2.0 - inset - leg_s / 2.0)
        ly = cy + sy * (td / 2.0 - inset - leg_s / 2.0)
        leg = _link_obj(
            f"{prefix}_Leg_{tag}",
            _make_box_mesh(f"{prefix}_Leg_{tag}", leg_s, leg_s, leg_h),
            loc=(lx, ly, leg_h / 2.0),
        )
        _assign_mat(leg, wood)
        legs.append(leg)
    return top, legs


def _add_chair_group(prefix: str, cx: float, cy: float, lift_z: float = 0.0, mat=None):
    """6-part chair touching itself cleanly; lift_z > 0 lifts the entire connected group off the floor."""
    m = mat or _make_material(prefix + "_Mat", (0.28, 0.36, 0.48, 1.0))
    cw, cd, seat_h, seat_t = 0.44, 0.44, 0.44, 0.04
    leg_s, back_h, back_t = 0.035, 0.40, 0.035
    objs = []
    seat = _link_obj(f"{prefix}_Seat", _make_box_mesh(f"{prefix}_Seat", cw, cd, seat_t), loc=(cx, cy, lift_z + seat_h + seat_t / 2.0))
    _assign_mat(seat, m)
    objs.append(seat)
    back = _link_obj(
        f"{prefix}_Back",
        _make_box_mesh(f"{prefix}_Back", cw, back_t, back_h),
        loc=(cx, cy - cd / 2.0 + back_t / 2.0, lift_z + seat_h + seat_t + back_h / 2.0),
    )
    _assign_mat(back, m)
    objs.append(back)
    for tag, sx, sy in [("FL", -1, -1), ("FR", 1, -1), ("BL", -1, 1), ("BR", 1, 1)]:
        lx = cx + sx * (cw / 2.0 - 0.03 - leg_s / 2.0)
        ly = cy + sy * (cd / 2.0 - 0.03 - leg_s / 2.0)
        leg = _link_obj(f"{prefix}_Leg_{tag}", _make_box_mesh(f"{prefix}_Leg_{tag}", leg_s, leg_s, seat_h), loc=(lx, ly, lift_z + seat_h / 2.0))
        _assign_mat(leg, m)
        objs.append(leg)
    return objs


def _make_symmetric_mesh(name: str, displace_mm: float = 0.0):
    """Clean X-symmetric prism/statue; optional +X bulge of displace_mm for asymmetry defect."""
    mesh = bpy.data.meshes.new(name + "_Mesh")
    bm = bmesh.new()
    bmesh.ops.create_icosphere(bm, subdivisions=3, radius=0.25, calc_uvs=True)
    for v in bm.verts:
        v.co.z += 0.25  # rests on z = 0
        if displace_mm > 0.0 and v.co.x > 0.12:
            v.co.x += displace_mm / 1000.0
    uv_layer = bm.loops.layers.uv.verify()
    for f in bm.faces:
        for loop in f.loops:
            u, v = loop[uv_layer].uv
            loop[uv_layer].uv = (0.02 + 0.96 * u, 0.02 + 0.96 * v)
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    return mesh


def _make_uv_overlap_box(name: str, sx: float, sy: float, sz: float):
    """Box with two faces deliberately stacked on UVs to produce ~30%+ UV overlap."""
    mesh = _make_box_mesh(name, sx, sy, sz, add_uv=True)
    bm = bmesh.new()
    bm.from_mesh(mesh)
    uv_layer = bm.loops.layers.uv.verify()
    bm.faces.ensure_lookup_table()
    # Stack faces 0, 1, 2 onto identical [0.1, 0.7]x[0.1, 0.7] UV square (~50% overlap ratio)
    for fi in (0, 1, 2):
        coords = [(0.1, 0.1), (0.7, 0.1), (0.7, 0.7), (0.1, 0.7)]
        for li, loop in enumerate(bm.faces[fi].loops):
            loop[uv_layer].uv = coords[li % 4]
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    return mesh


def _make_hole_box(name: str, hole_faces: int = 6):
    """Subdivided cube (each side 3x3=9 quads) with `hole_faces` adjacent faces deleted -> clean non-manifold hole."""
    mesh = bpy.data.meshes.new(name + "_Mesh")
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=0.40)
    bmesh.ops.subdivide_edges(bm, edges=list(bm.edges), cuts=2, use_grid_fill=True)
    # Assign simple clean UVs per face on grid
    bm.faces.ensure_lookup_table()
    n = len(bm.faces)
    grid = int(math.ceil(math.sqrt(n)))
    uv_layer = bm.loops.layers.uv.verify()
    for idx, f in enumerate(bm.faces):
        r, c = divmod(idx, grid)
        u0, u1 = (c + 0.05) / grid, (c + 0.95) / grid
        v0, v1 = (r + 0.05) / grid, (r + 0.95) / grid
        pts = [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]
        for li, loop in enumerate(f.loops):
            loop[uv_layer].uv = pts[li % 4]
    # Delete `hole_faces` adjacent faces on +Z side (top)
    top_faces = [f for f in bm.faces if f.normal.z > 0.9]
    top_faces.sort(key=lambda f: (round(f.calc_center_median().x, 4), round(f.calc_center_median().y, 4)))
    to_delete = top_faces[:hole_faces]
    bmesh.ops.delete(bm, geom=to_delete, context="FACES")
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    return mesh


def _snapshot_clean_positions(exclude_names: set[str]) -> dict[str, list[float]]:
    bpy.context.view_layer.update()
    return {
        o.name: [round(v, 6) for v in o.matrix_world.translation]
        for o in bpy.data.objects
        if o.type == "MESH" and o.name not in exclude_names
    }


def build_s2_suite(out_dir: str, seed: int) -> dict:
    """Build all S2 defect scenes (9 core + 2 Fable B2) and 5 clean controls."""
    rng = random.Random(seed)
    s2_dir = os.path.join(out_dir, "s2")
    os.makedirs(s2_dir, exist_ok=True)
    index = {"scenario": "S2", "seed": seed, "scenes": {}}

    # Seeded magnitudes within declared ranges (dev seed 1 matches exact PLAN defaults)
    if seed == 1:
        gap_mm = 30.0
        pen_mm = 20.0
        asym_mm = 15.0
    else:
        gap_mm = round(rng.uniform(22.0, 38.0), 1)
        pen_mm = round(rng.uniform(15.0, 26.0), 1)
        asym_mm = round(rng.uniform(12.0, 20.0), 1)

    def save_s2(key: str, expected_defects: list[dict], symmetry: dict, budgets: dict, defect_objects: set[str], is_clean_control: bool = False):
        blend_path = os.path.join(s2_dir, f"{key}.blend")
        bpy.ops.wm.save_as_mainfile(filepath=blend_path, compress=False)
        gt = {
            "id": key,
            "seed": seed,
            "blend_path": blend_path,
            "is_clean_control": is_clean_control,
            "ground_z": 0.0,
            "symmetry": symmetry,
            "budgets": budgets,
            "expected_defects": expected_defects,
            "non_defect_positions": _snapshot_clean_positions(defect_objects),
            "total_tris": sum(len(o.data.loop_triangles) for o in bpy.data.objects if o.type == "MESH" and (o.data.calc_loop_triangles() or True)),
        }
        gt_path = os.path.join(s2_dir, f"{key}.json")
        with open(gt_path, "w", encoding="utf-8") as f:
            json.dump(gt, f, indent=2)
        index["scenes"][key] = {"blend": blend_path, "ground_truth": gt_path, "is_clean_control": is_clean_control}

    default_budgets = {"tris_total": 200000, "tris_per_object": 20000}

    # --- 9 Core Defect Scenes ---

    # 1. floating
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("Prop", (0.3, 0.5, 0.7, 1.0))
    _assign_mat(_link_obj("Crate_Clean", _make_box_mesh("Crate_Clean", 0.4, 0.4, 0.4), loc=(-0.8, 0.0, 0.2)), m)
    _assign_mat(_link_obj("Crate_Floating", _make_box_mesh("Crate_Floating", 0.4, 0.4, 0.4), loc=(0.6, 0.0, 0.2 + gap_mm / 1000.0)), m)
    save_s2("defect_floating", [{"check": "ground_contact", "objects": ["Crate_Floating"], "gap_mm": gap_mm}], {}, default_budgets, {"Crate_Floating"})

    # 2. interpenetration
    _clear_scene()
    _add_ground_and_lights()
    m1 = _make_material("A", (0.6, 0.3, 0.2, 1.0))
    m2 = _make_material("B", (0.2, 0.5, 0.6, 1.0))
    _assign_mat(_link_obj("Block_A", _make_box_mesh("Block_A", 0.6, 0.6, 0.6), loc=(0.0, 0.0, 0.3)), m1)
    # Overlap along +Y by pen_mm: touching would be at y = 0.6, pushed to 0.6 - pen_mm/1000
    _assign_mat(_link_obj("Block_B", _make_box_mesh("Block_B", 0.6, 0.6, 0.6), loc=(0.0, 0.6 - pen_mm / 1000.0, 0.3)), m2)
    save_s2("defect_interpenetration", [{"check": "interpenetration", "objects": ["Block_A", "Block_B"], "depth_mm": pen_mm}], {}, default_budgets, {"Block_A", "Block_B"})

    # 3. unapplied_scale
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("Scaled", (0.5, 0.6, 0.3, 1.0))
    obj = _link_obj("Box_Unapplied", _make_box_mesh("Box_Unapplied", 0.4, 0.4, 0.4), loc=(0.0, 0.0, 0.1), scale=(2.0, 2.0, 0.5))
    _assign_mat(obj, m)
    save_s2("defect_unapplied_scale", [{"check": "unapplied_scale", "objects": ["Box_Unapplied"], "scale": [2.0, 2.0, 0.5]}], {}, default_budgets, {"Box_Unapplied"})

    # 4. inverted_normals
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("Inv", (0.7, 0.4, 0.4, 1.0))
    mesh = _make_box_mesh("Box_Inverted", 0.5, 0.5, 0.5)
    mesh.flip_normals()
    obj = _link_obj("Box_Inverted", mesh, loc=(0.0, 0.0, 0.25))
    _assign_mat(obj, m)
    save_s2("defect_inverted_normals", [{"check": "normals", "objects": ["Box_Inverted"]}], {}, default_budgets, {"Box_Inverted"})

    # 5. non_manifold_hole (6 deleted faces)
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("Hole", (0.4, 0.6, 0.5, 1.0))
    obj = _link_obj("Box_Hole", _make_hole_box("Box_Hole", hole_faces=6), loc=(0.0, 0.0, 0.2))
    _assign_mat(obj, m)
    save_s2("defect_non_manifold_hole", [{"check": "manifold", "objects": ["Box_Hole"], "deleted_faces": 6}], {}, default_budgets, {"Box_Hole"})

    # 6. asymmetry (15 mm displacement on declared X-symmetric mesh)
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("Asym", (0.6, 0.5, 0.7, 1.0))
    obj = _link_obj("Statue_Asym", _make_symmetric_mesh("Statue_Asym", displace_mm=asym_mm), loc=(0.0, 0.0, 0.0))
    _assign_mat(obj, m)
    save_s2("defect_asymmetry", [{"check": "symmetry", "objects": ["Statue_Asym"], "axis": "x", "displace_mm": asym_mm}], {"Statue_Asym": "x"}, default_budgets, {"Statue_Asym"})

    # 7. uv_overlap
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("UV", (0.7, 0.6, 0.3, 1.0))
    obj = _link_obj("Box_UVOverlap", _make_uv_overlap_box("Box_UVOverlap", 0.5, 0.5, 0.5), loc=(0.0, 0.0, 0.25))
    _assign_mat(obj, m)
    save_s2("defect_uv_overlap", [{"check": "uv", "objects": ["Box_UVOverlap"]}], {}, default_budgets, {"Box_UVOverlap"})

    # 8. tri_budget (60k-tri object vs 20k per-object budget)
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("Dense", (0.4, 0.4, 0.7, 1.0))
    # 200 * 151 * 2 - 200*2 ≈ 60,000 tris
    mesh = _make_uv_sphere_mesh("Sphere_OverBudget", 0.30, segs=200, rings=151, add_uv=True)
    obj = _link_obj("Sphere_OverBudget", mesh, loc=(0.0, 0.0, 0.30))
    _assign_mat(obj, m)
    save_s2("defect_tri_budget", [{"check": "tri_budget", "objects": ["Sphere_OverBudget"], "budget": 20000}], {}, default_budgets, {"Sphere_OverBudget"})

    # 9. combined (~120k tris total, all 8 defect classes + clean reference props)
    _clear_scene()
    _add_ground_and_lights()
    m_clean = _make_material("CleanProp", (0.55, 0.55, 0.55, 1.0))
    m_def = _make_material("DefectProp", (0.75, 0.32, 0.28, 1.0))

    # Clean props (~60k tris across 4 clean objects, each <= 16k tris -> under 20k per-object budget!)
    for i, pos in enumerate([(-2.2, 1.3, 0.0), (-1.4, 1.3, 0.0), (-0.6, 1.3, 0.0), (0.2, 1.3, 0.0)]):
        _add_dense_background_prop(f"Clean_Orb_{i}", pos, target_tris=14500, mat=m_clean)

    # Planted defects spaced cleanly apart so fixes don't collide
    _assign_mat(_link_obj("Def_Floating", _make_box_mesh("Def_Floating", 0.35, 0.35, 0.35), loc=(-2.0, -0.8, 0.175 + gap_mm / 1000.0)), m_def)
    _assign_mat(_link_obj("Def_Pen_A", _make_box_mesh("Def_Pen_A", 0.40, 0.40, 0.40), loc=(-1.0, -0.8, 0.20)), m_clean)
    _assign_mat(_link_obj("Def_Pen_B", _make_box_mesh("Def_Pen_B", 0.40, 0.40, 0.40), loc=(-1.0, -0.8 + 0.40 - pen_mm / 1000.0, 0.20)), m_def)
    _assign_mat(_link_obj("Def_Unapplied", _make_box_mesh("Def_Unapplied", 0.25, 0.25, 0.25), loc=(0.0, -0.8, 0.0625), scale=(2.0, 2.0, 0.5)), m_def)
    inv_mesh = _make_box_mesh("Def_Inverted", 0.35, 0.35, 0.35)
    inv_mesh.flip_normals()
    _assign_mat(_link_obj("Def_Inverted", inv_mesh, loc=(1.0, -0.8, 0.175)), m_def)
    _assign_mat(_link_obj("Def_Hole", _make_hole_box("Def_Hole", hole_faces=6), loc=(2.0, -0.8, 0.20)), m_def)
    _assign_mat(_link_obj("Def_Asym", _make_symmetric_mesh("Def_Asym", displace_mm=asym_mm), loc=(1.2, 0.6, 0.0)), m_def)
    _assign_mat(_link_obj("Def_UVOverlap", _make_uv_overlap_box("Def_UVOverlap", 0.35, 0.35, 0.35), loc=(2.1, 0.6, 0.175)), m_def)
    over_mesh = _make_uv_sphere_mesh("Def_OverBudget", 0.28, segs=200, rings=151, add_uv=True)
    _assign_mat(_link_obj("Def_OverBudget", over_mesh, loc=(1.6, 1.35, 0.28)), m_def)

    combined_defects = [
        {"check": "ground_contact", "objects": ["Def_Floating"], "gap_mm": gap_mm},
        {"check": "interpenetration", "objects": ["Def_Pen_A", "Def_Pen_B"], "depth_mm": pen_mm},
        {"check": "unapplied_scale", "objects": ["Def_Unapplied"], "scale": [2.0, 2.0, 0.5]},
        {"check": "normals", "objects": ["Def_Inverted"]},
        {"check": "manifold", "objects": ["Def_Hole"]},
        {"check": "symmetry", "objects": ["Def_Asym"], "axis": "x", "displace_mm": asym_mm},
        {"check": "uv", "objects": ["Def_UVOverlap"]},
        {"check": "tri_budget", "objects": ["Def_OverBudget"], "budget": 20000},
    ]
    combined_defect_objs = {
        "Def_Floating", "Def_Pen_A", "Def_Pen_B", "Def_Unapplied",
        "Def_Inverted", "Def_Hole", "Def_Asym", "Def_UVOverlap", "Def_OverBudget",
    }
    save_s2("defect_combined", combined_defects, {"Def_Asym": "x"}, default_budgets, combined_defect_objs)

    # --- 2 Extra Fable R2 Defect Scenes (B2 bidirectional gap & contact-chain-to-ground) ---

    # 10. floated_inset_support: 8-vertex tabletop hovering gap_mm above 4 inset legs
    _clear_scene()
    _add_ground_and_lights()
    _add_clean_inset_table("InsetTable", 0.0, 0.0, top_gap=gap_mm / 1000.0)
    save_s2(
        "defect_floated_inset_support",
        [{"check": "ground_contact", "objects": ["InsetTable_Top"], "gap_mm": gap_mm, "support_expected": "legs_not_floor"}],
        {},
        default_budgets,
        {"InsetTable_Top"},
    )

    # 11. floating_group: 6-part chair touching itself cleanly, lifted gap_mm off floor
    _clear_scene()
    _add_ground_and_lights()
    chair_objs = _add_chair_group("FloatChair", 0.0, 0.0, lift_z=gap_mm / 1000.0)
    chair_names = [o.name for o in chair_objs]
    save_s2(
        "defect_floating_group",
        [{"check": "ground_contact", "objects": chair_names, "gap_mm": gap_mm, "group_floating": True}],
        {},
        default_budgets,
        set(chair_names),
    )

    # --- 5 Clean Controls (0 expected defects!) ---

    # C1: clean_simple
    _clear_scene()
    _add_ground_and_lights()
    mc = _make_material("CleanC1", (0.5, 0.6, 0.7, 1.0))
    _assign_mat(_link_obj("Clean_Box", _make_box_mesh("Clean_Box", 0.4, 0.4, 0.4), loc=(-0.7, 0.0, 0.2)), mc)
    _assign_mat(_link_obj("Clean_Cyl", _make_cylinder_mesh("Clean_Cyl", 0.18, 0.5), loc=(0.0, 0.0, 0.25)), mc)
    _assign_mat(_link_obj("Clean_Sphere", _make_uv_sphere_mesh("Clean_Sphere", 0.22, 32, 20), loc=(0.7, 0.0, 0.22)), mc)
    save_s2("clean_simple", [], {}, default_budgets, set(), is_clean_control=True)

    # C2: clean_stacked_mini (table + chair + mug, flush 0 mm contact, zero penetration)
    _clear_scene()
    _add_ground_and_lights()
    _add_clean_inset_table("MiniTable", 0.0, 0.0, top_gap=0.0)
    _add_chair_group("MiniChair", 0.0, -0.85, lift_z=0.0)
    mug_mat = _make_material("MugMat", (0.85, 0.8, 0.75, 1.0))
    _assign_mat(_link_obj("Mini_Mug", _make_cylinder_mesh("Mini_Mug", 0.045, 0.10), loc=(0.2, 0.0, 0.75 + 0.05)), mug_mat)
    save_s2("clean_stacked_mini", [], {}, default_budgets, set(), is_clean_control=True)

    # C3: clean_symmetric (exact X symmetry)
    _clear_scene()
    _add_ground_and_lights()
    ms = _make_material("SymClean", (0.4, 0.65, 0.55, 1.0))
    _assign_mat(_link_obj("Statue_Clean", _make_symmetric_mesh("Statue_Clean", displace_mm=0.0), loc=(0.0, 0.0, 0.0)), ms)
    save_s2("clean_symmetric", [], {"Statue_Clean": "x"}, default_budgets, set(), is_clean_control=True)

    # C4: clean_inset_tabletop (Fable B2 control 1: 8-vert tabletop resting on 4 legs inset 80 mm)
    _clear_scene()
    _add_ground_and_lights()
    _add_clean_inset_table("ControlTable", 0.0, 0.0, top_gap=0.0)
    save_s2("clean_inset_tabletop", [], {}, default_budgets, set(), is_clean_control=True)

    # C5: clean_pedestal_box (Fable B2 control 2: 1.2 m wide box resting on 0.3 m narrow pedestal)
    _clear_scene()
    _add_ground_and_lights()
    mp = _make_material("Pedestal", (0.52, 0.48, 0.44, 1.0))
    _assign_mat(_link_obj("Narrow_Pedestal", _make_box_mesh("Narrow_Pedestal", 0.30, 0.30, 0.60), loc=(0.0, 0.0, 0.30)), mp)
    _assign_mat(_link_obj("Wide_TopBox", _make_box_mesh("Wide_TopBox", 1.20, 1.20, 0.12), loc=(0.0, 0.0, 0.60 + 0.06)), mp)
    save_s2("clean_pedestal_box", [], {}, default_budgets, set(), is_clean_control=True)

    idx_path = os.path.join(s2_dir, "s2_index.json")
    with open(idx_path, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2)
    return index


def build_s6_base(out_dir: str) -> dict:
    """Clean reference scene used before every S6 stale-API / context-error snippet."""
    _clear_scene()
    _add_ground_and_lights()
    m = _make_material("Default_PBR", (0.6, 0.4, 0.3, 1.0), roughness=0.4)
    cube = _link_obj("Cube", _make_box_mesh("Cube", 1.0, 1.0, 1.0), loc=(0.0, 0.0, 0.5))
    _assign_mat(cube, m)
    sphere = _link_obj("Sphere", _make_uv_sphere_mesh("Sphere", 0.4, 24, 16), loc=(1.5, 0.0, 0.4))
    _assign_mat(sphere, m)
    blend_path = os.path.join(out_dir, "s6_base.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend_path, compress=False)
    return {"scenario": "S6", "blend_path": blend_path, "objects": sorted(o.name for o in bpy.data.objects)}


def build_h13_1m_tri(out_dir: str) -> dict:
    """Single ~1,002,528-triangle closed grid mesh for H13 commit-scaling measurement."""
    _clear_scene()
    mesh = bpy.data.meshes.new("Dense_1M_Mesh")
    bm = bmesh.new()
    # 709 x 709 grid has 708*708 = 501,264 quads = 1,002,528 triangles
    bmesh.ops.create_grid(bm, x_segments=708, y_segments=708, size=2.0)
    bm.to_mesh(mesh)
    bm.free()
    mesh.update()
    obj = _link_obj("Dense_1M", mesh, loc=(0.0, 0.0, 0.0))
    mesh.calc_loop_triangles()
    tris = len(mesh.loop_triangles)
    blend_path = os.path.join(out_dir, "h13_1m_tri.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend_path, compress=False)
    return {"scenario": "H13", "blend_path": blend_path, "object": obj.name, "tris": tris}


def main() -> None:
    argv = sys.argv
    spec_path = argv[argv.index("--") + 1]
    with open(spec_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    out_dir = cfg["out_dir"]
    seed = int(cfg["seed"])
    targets = set(cfg["targets"])
    os.makedirs(out_dir, exist_ok=True)
    results = {}

    if "s1" in targets:
        results["s1"] = build_s1_room(out_dir, seed)
    if "s2" in targets:
        results["s2"] = build_s2_suite(out_dir, seed)
    if "s6" in targets:
        results["s6"] = build_s6_base(out_dir)
    if "h13" in targets:
        results["h13"] = build_h13_1m_tri(out_dir)

    with open(cfg["result_json"], "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)


if __name__ == "__main__":
    main()
