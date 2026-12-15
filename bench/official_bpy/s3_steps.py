"""S3 (rollback and branch recovery) for the official server: the manual equivalent an agent would use (PLAN 4.4 S3).

- Steps 1-10 are S1's steps (s1_room.step_code) with a `save_as_mainfile(copy=True)` checkpoint folded into each
  step's own call (B6: checkpoints cost zero extra calls). official_cli also saves the working file each call.
- Step 11 is destructive: an EXACT Boolean DIFFERENCE through the table top, applied with the operator under an
  explicit context (prompts.yml: operators for standard actions like applying modifiers, with active object and
  selection set explicitly), then the cutter and all four chairs deleted with the data API.
- Recovery is one call that runs `open_mainfile` on the step-8 checkpoint and returns the restored object summary.
  official_cli recovers by opening the step-8 file and saving it as the working file, also one call.
- Branch `dark` darkens every material, then checkpoints itself. The main/dark diff is computed client-side from
  summaries the calls already returned (0 calls). Switching back to main is one more `open_mainfile`.
"""
from s1_room import save_lines

SUMMARY = '''
bpy.context.view_layer.update()
result = {"objects": sorted(o.name for o in bpy.data.objects), "object_count": len(bpy.data.objects),
          "materials": {m.name: [round(c, 4) for c in m.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value]
                        for m in bpy.data.materials if m.node_tree and "Principled BSDF" in m.node_tree.nodes}}
'''


DESTRUCTIVE = '''import bpy, bmesh
scene = bpy.context.scene
top = bpy.data.objects["Table_Top"]
me = bpy.data.meshes.new("Cutter_Mesh")
bm = bmesh.new()
bmesh.ops.create_cube(bm, size=1.0)
bmesh.ops.scale(bm, vec=(0.9, 0.5, 0.4), verts=bm.verts)
bm.to_mesh(me)
bm.free()
cutter = bpy.data.objects.new("Cutter", me)
scene.collection.objects.link(cutter)
cutter.location = (0.2, 0.1, 0.76)
mod = top.modifiers.new("Wreck", "BOOLEAN")
mod.operation = "DIFFERENCE"
mod.solver = "EXACT"
mod.object = cutter
bpy.context.view_layer.objects.active = top
with bpy.context.temp_override(object=top, active_object=top, selected_objects=[top]):
    bpy.ops.object.modifier_apply(modifier=mod.name)
bpy.data.objects.remove(cutter, do_unlink=True)
for ob in [o for o in bpy.data.objects if o.name.startswith("Chair_")]:
    bpy.data.objects.remove(ob, do_unlink=True)
'''


def destructive_code(save=None):
    return DESTRUCTIVE + save_lines(save) + SUMMARY


def open_code(path, save=None):
    """Recovery / branch switch: load a checkpoint, then return the restored state."""
    return f"import bpy\nbpy.ops.wm.open_mainfile(filepath={str(path)!r})\n" + save_lines(save) + SUMMARY


DARK = '''import bpy
for m in bpy.data.materials:
    if m.node_tree and "Principled BSDF" in m.node_tree.nodes:
        bsdf = m.node_tree.nodes["Principled BSDF"]
        bsdf.inputs["Base Color"].default_value = (0.05, 0.05, 0.06, 1.0)
        bsdf.inputs["Roughness"].default_value = 0.3
'''


def dark_code(save=None):
    return DARK + save_lines(save) + SUMMARY


def save_code(save):
    return "import bpy\n" + save_lines(save) + "result = {'saved': True}\n"
