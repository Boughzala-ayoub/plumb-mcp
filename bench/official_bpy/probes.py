"""Small official-side snippets for S5, S7 and S8. Plumb runs the same code (run_python) where a probe is meant to be
identical; otherwise its own tool, named next to each snippet.
"""
import json

# S7 identical-code exec probe: Plumb run_python, execute_blender_code, execute_blender_code_for_cli.
N_OBJECTS = 'import bpy\nresult = {"n": len(bpy.data.objects)}\n'


def medium_ops(k):
    """S7 warm medium call for Plumb: one scene_edit adding 10 cubes."""
    return [{"op": "add", "kind": "cube", "name": f"M{k:03d}_{i}", "size": 0.2,
             "location": [0.3 * i, 0.3 * k, 0.1]} for i in range(10)]


def medium_code(k, save=None):
    """The same 10 cubes through the data API (prompts.yml: batch creation), names returned."""
    s = "bpy.ops.wm.save_mainfile()\n" if save == "main" else ""
    return f'''import bpy, bmesh
made = []
for i in range(10):
    me = bpy.data.meshes.new("M{k:03d}_%d_Mesh" % i)
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=0.2)
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new("M{k:03d}_%d" % i, me)
    bpy.context.scene.collection.objects.link(ob)
    ob.location = (0.3 * i, 0.3 * {k}, 0.1)
    made.append(ob.name)
{s}result = {{"created": made, "object_count": len(bpy.data.objects)}}
'''


# S7 H13: one transform on the 1M-tri object. Plumb: scene_edit [{"op": "transform", "names": ["Dense_1M"],
# "translate": [0.01, 0, 0]}].
H13_CODE = '''import bpy
ob = bpy.data.objects["Dense_1M"]
ob.location.x += 0.01
result = {"location": list(ob.location)}
'''

# S8b: a 20 s call the server is killed during. S8c: the infinite loop.
SLEEP_20 = 'import time\ntime.sleep(20)\nresult = {"slept_s": 20}\n'
LOOP = 'while True:\n    pass\n'

# S5 official_warm: one call for engine + device (as upstream's own smoke test does) plus the camera and sun an
# agent would add to an empty-of-camera scene, then per view one call to aim the camera. Plumb's final render
# uses the same 4 view directions (worker/render.py VIEWS) and frames the bounds the same way.
VIEWS = {"front": (-90.0, 0.0), "right": (0.0, 0.0), "top": (-90.0, 90.0), "iso": (-45.0, 35.264)}

S5_SETUP = '''import bpy
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
cam = bpy.data.objects.get("S5_Camera")
if cam is None:
    cam = bpy.data.objects.new("S5_Camera", bpy.data.cameras.new("S5_Camera"))
    scene.collection.objects.link(cam)
scene.camera = cam
if not any(o.type == "LIGHT" for o in scene.objects):
    sun = bpy.data.objects.new("S5_Sun", bpy.data.lights.new("S5_Sun", type="SUN"))
    sun.data.energy = 3.0
    sun.rotation_euler = (0.6, 0.2, 0.8)
    scene.collection.objects.link(sun)
result = {"engine": scene.render.engine, "device": scene.cycles.device, "camera": cam.name}
'''


def s5_camera_code(view):
    az, el = VIEWS[view]
    return f'''import bpy, math
from mathutils import Vector
scene = bpy.context.scene
dg = bpy.context.evaluated_depsgraph_get()
pts = [o.matrix_world @ Vector(c) for o in scene.objects if o.type == "MESH" for c in o.bound_box]
lo = Vector([min(p[i] for p in pts) for i in range(3)])
hi = Vector([max(p[i] for p in pts) for i in range(3)])
center, radius = (lo + hi) / 2, (hi - lo).length / 2
cam = scene.camera
dist = radius / math.sin(cam.data.angle / 2) * 1.05
a, e = math.radians({az}), math.radians({el})
d = Vector((math.cos(e) * math.cos(a), math.cos(e) * math.sin(a), math.sin(e)))
cam.location = center + d * dist
cam.rotation_euler = (-d).to_track_quat("-Z", "Y").to_euler()
cam.data.clip_start = max(1e-3, (dist - radius) * 0.5)
cam.data.clip_end = dist + radius * 4
result = {{"view": {json.dumps(view)}, "location": [round(v, 4) for v in cam.location]}}
'''
