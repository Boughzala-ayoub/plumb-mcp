"""S1 room for the official server: 12 steps of data-API bpy, one execute_blender_code call each (PLAN 4.4 S1, B6).

Written the way upstream's prompts.yml asks: "Data API for procedural/batch creation - avoids side effects
(selection changes, etc.)", every new object linked to a collection, and structured data returned in `result`
instead of prints. Each call returns what the next step needs: the names it created, their world AABBs and the
scene's object count. The values come from the same s1_spec.json every system builds from, written into the code
as literals, the way an agent would write them.

`step_code(step, save=...)` adds a save at the end of the same call when the trace needs one:
- `save="main"`: `bpy.ops.wm.save_mainfile()` (official_cli: each call opens the file, runs, saves, returns).
- `save={"copy": path}`: `save_as_mainfile(filepath=path, copy=True)`, a checkpoint folded into the step's own call
  (S3 checkpoints cost no extra calls, B6).
"""
import json

# The 12 steps of the room, as (title, spec groups or part names). Steps 1-10 feed S3, steps 1-6 feed S8a.
STEPS = [
    ("materials and floor", {"groups": ["floor"]}),
    ("table", {"groups": ["table"]}),
    ("chair 0", {"groups": ["chair_0"]}),
    ("chair 1", {"groups": ["chair_1"]}),
    ("chair 2", {"groups": ["chair_2"]}),
    ("chair 3", {"groups": ["chair_3"]}),
    ("bookshelf frame", {"names": ["Shelf_Bottom", "Shelf_Top", "Shelf_Side_L", "Shelf_Side_R", "Shelf_Back"]}),
    ("shelf boards", {"prefix": "Shelf_Board_"}),
    ("24 books", {"groups": ["books"]}),
    ("lamp and mug", {"groups": ["lamp", "mug"]}),
    ("lights", {"non_mesh": ["Lamp_Light", "Sun_Light"]}),
    ("camera", {"non_mesh": ["Main_Camera"]}),
]


def steps(spec):
    """The 12 steps as data: [{title, materials, parts, non_mesh}], every part of the spec exactly once.
    Each step creates the materials its own parts use, if missing: a .blend drops zero-user materials on save, so
    creating all of them up front would lose them on the official_cli path (one file save per call)."""
    out, used = [], set()
    for i, (title, sel) in enumerate(STEPS):
        parts = [p for p in spec["parts"] if p["group"] in sel.get("groups", ())
                 or p["name"] in sel.get("names", ()) or ("prefix" in sel and p["name"].startswith(sel["prefix"]))]
        nm = [n for n in spec["non_mesh"] if n["name"] in sel.get("non_mesh", ())]
        used |= {p["name"] for p in parts} | {n["name"] for n in nm}
        out.append({"k": i + 1, "title": title, "materials": sorted({p["material"] for p in parts}), "parts": parts,
                    "non_mesh": nm})
    missing = {p["name"] for p in spec["parts"]} | {n["name"] for n in spec["non_mesh"]}
    assert used == missing, f"steps miss {sorted(missing - used)}"
    return out


TEMPLATE = '''import bpy, bmesh, math

MATERIALS = {materials}
PARTS = {parts}
NON_MESH = {non_mesh}

scene = bpy.context.scene
for name in MATERIALS:
    if bpy.data.materials.get(name) is None:
        mat = bpy.data.materials.new(name)
        mat.use_nodes = True

created = []
for p in PARTS:
    me = bpy.data.meshes.new(p["name"] + "_Mesh")
    bm = bmesh.new()
    if p["kind"] == "box":
        bmesh.ops.create_cube(bm, size=1.0)
        bmesh.ops.scale(bm, vec=p["dims"], verts=bm.verts)
    else:  # cylinder: dims = (radius, depth)
        bmesh.ops.create_cone(bm, cap_ends=True, segments=24, radius1=p["dims"][0], radius2=p["dims"][0],
                              depth=p["dims"][1])
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new(p["name"], me)
    scene.collection.objects.link(ob)
    ob.location = p["location"]
    me.materials.append(bpy.data.materials[p["material"]])
    created.append(ob)

for n in NON_MESH:
    if n["type"] == "CAMERA":
        data = bpy.data.cameras.new(n["name"] + "_Data")
    else:
        data = bpy.data.lights.new(n["name"] + "_Data", type=n["light_type"])
        data.energy = n["energy"]
    ob = bpy.data.objects.new(n["name"], data)
    scene.collection.objects.link(ob)
    ob.location = n["location"]
    if "rotation_deg" in n:
        ob.rotation_euler = [math.radians(a) for a in n["rotation_deg"]]
    if n["type"] == "CAMERA":
        scene.camera = ob
    created.append(ob)

bpy.context.view_layer.update()
aabb = {{}}
for ob in created:
    pts = [ob.matrix_world @ v.co for v in ob.data.vertices] if ob.type == "MESH" else [ob.matrix_world.translation]
    aabb[ob.name] = [[round(min(q[i] for q in pts), 6) for i in range(3)],
                     [round(max(q[i] for q in pts), 6) for i in range(3)]]
{save}result = {{"created": [ob.name for ob in created], "aabb": aabb, "object_count": len(bpy.data.objects)}}
'''


def _lit(x):
    """A Python literal an agent would paste (JSON is valid Python here: no true/false/null in the spec rows)."""
    return json.dumps(x)


def save_lines(save):
    """None, "main", {"copy": path}, {"as": path}, or a list of those, as save statements in order."""
    out = ""
    for s in (save if isinstance(save, list) else [save] if save else []):
        if s == "main":
            out += "bpy.ops.wm.save_mainfile()\n"
        elif "copy" in s:
            out += f"bpy.ops.wm.save_as_mainfile(filepath={str(s['copy'])!r}, copy=True)\n"
        else:
            out += f"bpy.ops.wm.save_as_mainfile(filepath={str(s['as'])!r})\n"
    return out


def step_code(step, save=None):
    parts = [{k: p[k] for k in ("name", "kind", "dims", "location", "material")} for p in step["parts"]]
    nm = [{k: n[k] for k in ("name", "type", "light_type", "energy", "location", "rotation_deg") if k in n}
          for n in step["non_mesh"]]
    return TEMPLATE.format(materials=_lit(step["materials"]), parts=_lit(parts), non_mesh=_lit(nm),
                           save=save_lines(save))


# S1a's state query on official_cli, which has no get_objects_summary_for_cli: the same fields that tool returns
# for each object, read from the saved file by execute_blender_code_for_cli.
QUERY_CODE = '''import bpy
result = {"objects": sorted(({"name": o.name, "type": o.type, "parent": o.parent.name if o.parent else None,
                             "data_name": o.data.name if o.data else None,
                             "collections": [c.name for c in o.users_collection]} for o in bpy.data.objects),
                            key=lambda o: o["name"]),
          "object_count": len(bpy.data.objects)}
'''
