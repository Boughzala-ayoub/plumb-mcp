"""S4 (messy mesh cleanup) for the official server: one execute_blender_code call running the whole pipeline.

The same steps Plumb's mesh_process runs (weld, clean, debris, normals, holes, decimate, UVs, export), written with
Blender's own tools the way an agent would: bmesh for topology, the Decimate modifier and smart_project operators
under an explicit context (prompts.yml), the glTF exporter for the output. Per-step perf_counter ms come back in
`result["steps_ms"]` so the report can break the wall time down (PLAN 4.4 S4).

Axes: the fixtures' GLB and PLY hold the same vertex coordinates. Blender's glTF importer treats a file as Y-up and
its exporter writes Y-up back, so a GLB round-trips unchanged. A PLY has no axis convention, so it is imported with
the glTF axes (up=Y, forward=-Z): the exported GLB then has the source's coordinates, as Plumb's does.
"""

TEMPLATE = '''import bpy, bmesh, math, time
from mathutils import Vector

SRC = {src!r}
OUT = {out!r}
TARGET = {target_tris}
DEBRIS_RATIO = 0.01
steps_ms = {{}}
T0 = time.perf_counter()


def lap(name, t):
    steps_ms[name] = round((time.perf_counter() - t) * 1000, 1)
    return time.perf_counter()


# Explicit context for every operator: the add-on runs code from its `--command` loop with no window in the context,
# so the PLY importer's poll fails, the glTF exporter can't set the cursor, and Blender can't derive active_object or
# edit_object (raw `blender --background --python` has all of these).
WIN = {{}}
if bpy.context.window is None and bpy.context.window_manager.windows:
    WIN["window"] = bpy.context.window_manager.windows[0]

t = time.perf_counter()
before = set(bpy.data.objects)
with bpy.context.temp_override(**WIN):
    if SRC.lower().endswith(".ply"):
        bpy.ops.wm.ply_import(filepath=SRC, forward_axis="NEGATIVE_Z", up_axis="Y")
    else:
        bpy.ops.import_scene.gltf(filepath=SRC)
ob = [o for o in bpy.data.objects if o not in before and o.type == "MESH"][0]
me = ob.data
src_tris = sum(len(p.vertices) - 2 for p in me.polygons)
t = lap("import", t)

bm = bmesh.new()
bm.from_mesh(me)
diag = (Vector([max(v.co[i] for v in bm.verts) for i in range(3)])
        - Vector([min(v.co[i] for v in bm.verts) for i in range(3)])).length
bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-6 * diag)
t = lap("weld", t)

bmesh.ops.dissolve_degenerate(bm, edges=bm.edges, dist=1e-6 * diag)
bm.verts.index_update()
seen, dupes = set(), []
for f in bm.faces:
    key = frozenset(v.index for v in f.verts)
    if key in seen:
        dupes.append(f)
    seen.add(key)
bmesh.ops.delete(bm, geom=dupes, context="FACES_ONLY")
bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context="VERTS")
t = lap("clean", t)

# Loose parts: flood fill over shared edges, keep parts with >= 1% of the largest part's area.
bm.faces.ensure_lookup_table()
part, parts = {{}}, []
for f in bm.faces:
    if f in part:
        continue
    stack, faces = [f], []
    part[f] = len(parts)
    while stack:
        g = stack.pop()
        faces.append(g)
        for e in g.edges:
            for h in e.link_faces:
                if h not in part:
                    part[h] = len(parts)
                    stack.append(h)
    parts.append(faces)
areas = [sum(f.calc_area() for f in fs) for fs in parts]
debris = [f for fs, a in zip(parts, areas) if a < DEBRIS_RATIO * max(areas) for f in fs]
bmesh.ops.delete(bm, geom=debris, context="FACES")
bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_faces], context="VERTS")
t = lap("debris", t)

bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
t = lap("fix_normals", t)

bmesh.ops.holes_fill(bm, edges=[e for e in bm.edges if e.is_boundary], sides=0)
left = [e for e in bm.edges if e.is_boundary]  # holes_fill skips some simple loops; fill what is left
if left:
    bmesh.ops.triangle_fill(bm, use_beauty=True, use_dissolve=False, edges=left)
bmesh.ops.triangulate(bm, faces=[f for f in bm.faces if len(f.verts) > 3])
bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
bm.to_mesh(me)
bm.free()
me.update()
t = lap("fill_holes", t)

vl = bpy.context.view_layer
vl.objects.active = ob
for o in vl.objects:
    o.select_set(o is ob)
CTX = dict(object=ob, active_object=ob, selected_objects=[ob], selected_editable_objects=[ob], **WIN)  # edit_object: Edit mode only
tris = len(me.polygons)
if tris > TARGET:
    mod = ob.modifiers.new("Decimate", "DECIMATE")
    mod.decimate_type = "COLLAPSE"
    mod.ratio = TARGET / tris * 0.98
    mod.use_collapse_triangulate = True
    with bpy.context.temp_override(**CTX):
        bpy.ops.object.modifier_apply(modifier=mod.name)
t = lap("decimate", t)

with bpy.context.temp_override(**CTX, edit_object=ob):
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    # 30 deg, not the 66 deg default: smooth tubes (torus knot) fold over themselves at 66 (3.3% overlap).
    bpy.ops.uv.smart_project(angle_limit=math.radians(30), island_margin=0.02)
    bpy.ops.object.mode_set(mode="OBJECT")
t = lap("uv_unwrap", t)

with bpy.context.temp_override(**CTX):
    bpy.ops.export_scene.gltf(filepath=OUT, export_format="GLB", use_selection=True, export_materials="NONE")
t = lap("export", t)

bm = bmesh.new()
bm.from_mesh(me)
result = {{"steps_ms": steps_ms, "total_ms": round((time.perf_counter() - T0) * 1000, 1), "source_tris": src_tris,
          "parts": len(parts), "debris_parts_removed": sum(a < DEBRIS_RATIO * max(areas) for a in areas),
          "tris": len(me.polygons), "non_manifold_edges": sum(not e.is_manifold for e in bm.edges),
          "out": OUT}}
bm.free()
'''


def code(src, out, target_tris=20000):
    return TEMPLATE.format(src=str(src), out=str(out), target_tris=int(target_tris))
