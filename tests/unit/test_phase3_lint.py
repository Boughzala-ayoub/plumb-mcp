"""lint.py L0/L1/L2 on a fake RNA index (no Blender): alias propagation, union types, node typing, compat-guard
demotion (Fable R2), blocked operators and exits, and the runtime hint mapper."""
import pytest

from plumb_mcp import lint as L

pytestmark = pytest.mark.unit

E_OBJTYPE, E_LIGHT, E_ENGINE, E_MOD, E_MODE = range(5)
FAKE = {
    "version": "5.2.5",
    "structs": {
        "BlendData": {"p": {"objects": ["C", "Object", "BlendDataObjects"],
                            "materials": ["C", "Material", "BlendDataMaterials"],
                            "meshes": ["C", "Mesh", "BlendDataMeshes"], "lights": ["C", "Light", "BlendDataLights"],
                            "node_groups": ["C", "NodeTree", "BlendDataNodeTrees"]}},
        "BlendDataObjects": {"f": {"new": ["Object", [["name", -1], ["object_data", -1]]]}},
        "BlendDataMaterials": {"f": {"new": ["Material", [["name", -1]]]}},
        "BlendDataMeshes": {"f": {"new": ["Mesh", [["name", -1]]]}},
        "BlendDataLights": {"f": {"new": ["Light", [["name", -1], ["type", E_LIGHT]]]}},
        "BlendDataNodeTrees": {"f": {"new": ["NodeTree", [["name", -1], ["type", -1]]]}},
        "Context": {"p": {"scene": ["P", "Scene"], "view_layer": ["P", "ViewLayer"],
                          "preferences": ["P", "Preferences"], "collection": ["P", "Collection"]}},
        "ID": {"p": {"name": ["V"]}},
        "Object": {"b": "ID", "p": {"data": ["P", "ID"], "location": ["V"], "type": ["E", E_OBJTYPE],
                                    "modifiers": ["C", "Modifier", "ObjectModifiers"]},
                   "f": {"select_set": [None, [["state", -1], ["view_layer", -1]]]}, "x": ["children_recursive"]},
        "Mesh": {"b": "ID", "p": {"vertices": ["C", "MeshVertex", "MeshVertices"]},
                 "f": {"set_sharp_from_angle": [None, [["angle", -1]]], "shade_smooth": [None, []]},
                 "x": ["from_pydata"]},
        "MeshVertex": {"p": {"co": ["V"], "select": ["V"]}},
        "Light": {"b": "ID", "p": {"energy": ["V"], "type": ["E", E_LIGHT]}},
        "SpotLight": {"b": "Light", "p": {"spot_size": ["V"]}},
        "Camera": {"b": "ID", "p": {"lens": ["V"]}},
        "Material": {"b": "ID", "p": {"node_tree": ["P", "NodeTree"], "use_nodes": ["V"]}},
        "NodeTree": {"b": "ID", "p": {"nodes": ["C", "Node", "Nodes"], "interface": ["P", "NodeTreeInterface"]}},
        "ShaderNodeTree": {"b": "NodeTree"},
        "NodeTreeInterface": {"f": {"new_socket": ["NodeTreeInterfaceSocket", [["name", -1], ["in_out", -1],
                                                                               ["socket_type", -1]]]}},
        "Nodes": {"f": {"new": ["Node", [["type", -1]]]}},
        "Node": {"p": {"name": ["V"], "location": ["V"], "hide": ["V"], "inputs": ["C", "NodeSocket", "NodeInputs"],
                       "outputs": ["C", "NodeSocket", "NodeOutputs"]}},
        "ShaderNodeBsdfPrincipled": {"b": "Node", "p": {"distribution": ["V"]}},
        "NodeInputs": {"f": {"new": ["NodeSocket", [["type", -1], ["name", -1]]]}},
        "NodeOutputs": {},
        "NodeSocket": {"p": {"default_value": ["V"]}},
        "Scene": {"b": "ID", "p": {"objects": ["C", "Object", "SceneObjects"], "render": ["P", "RenderSettings"],
                                   "collection": ["P", "Collection"], "frame_end": ["V"]}},
        "SceneObjects": {},
        "Collection": {"b": "ID", "p": {"objects": ["C", "Object", "CollectionObjects"]}},
        "CollectionObjects": {"f": {"link": [None, [["object", -1]]]}},
        "RenderSettings": {"p": {"engine": ["E", E_ENGINE], "resolution_x": ["V"]}},
        "ViewLayer": {"p": {"objects": ["C", "Object", "LayerObjects"]}, "f": {"update": [None, []]}},
        "LayerObjects": {"p": {"active": ["P", "Object"]}},
        "ObjectModifiers": {"f": {"new": ["Modifier", [["name", -1], ["type", E_MOD]]]}},
        "Modifier": {"p": {"name": ["V"]}},
        "SubsurfModifier": {"b": "Modifier", "p": {"levels": ["V"]}},
        "Preferences": {"p": {"addons": ["C", "Addon", "Addons"]}},
        "Addons": {},
        "Addon": {"p": {"preferences": ["P", "AddonPreferences"]}},
        "AddonPreferences": {},
        "Operator": {"p": {"bl_idname": ["V"]}, "f": {"report": [None, [["type", -1], ["message", -1]]]}},
        "SequenceEditor": {"p": {"strips": ["C", "Strip", None]}},
    },
    "enums": [["MESH", "CURVE", "LIGHT", "EMPTY"], ["POINT", "SUN", "SPOT", "AREA"], ["BLENDER_EEVEE"],
              ["SUBSURF", "BEVEL", "ARRAY"], ["OBJECT", "EDIT", "POSE"]],
    "ops": {"mesh.primitive_cube_add": {"p": {"size": -1, "location": -1}},
            "object.shade_smooth": {"p": {"keep_sharp_edges": -1}},
            "object.shade_auto_smooth": {"p": {"angle": -1}},
            "object.modifier_add": {"p": {"type": E_MOD}}, "object.mode_set": {"p": {"mode": E_MODE}},
            "wm.obj_export": {"p": {"filepath": -1, "export_selected_objects": -1}},
            "export_scene.gltf": {"p": {"filepath": -1, "export_format": -1}},
            "wm.save_mainfile": {"p": {}}, "wm.quit_blender": {"p": {}}},
    "nodes": {
        "ShaderNodeBsdfPrincipled": {"bl_idname": "ShaderNodeBsdfPrincipled",
                                     "inputs": [["Base Color", "Base Color"], ["Roughness", "Roughness"],
                                                ["Specular IOR Level", "Specular IOR Level"],
                                                ["Emission Color", "Emission Color"]], "outputs": [["BSDF", "BSDF"]]},
        "ShaderNodeEeveeSpecular": {"bl_idname": "ShaderNodeEeveeSpecular", "inputs": [["Specular", "Specular"]],
                                    "outputs": [["BSDF", "BSDF"]]},
        "ShaderNodeBsdfGlossy": {"bl_idname": "ShaderNodeBsdfAnisotropic", "inputs": [["Color", "Color"]],
                                 "outputs": [["BSDF", "BSDF"]]},
        "ShaderNodeTexMusgrave": None,
    },
    "modules": {"bgl": False},
    "render_engines": ["CYCLES"],
    "context_members": ["active_operator", "selected_objects"],
    "struct_common": ["keys", "get", "path_from_id", "keyframe_insert"],
}


def run(code):
    import copy
    return L.lint(code, L.Index(copy.deepcopy(FAKE)))


def errs(code):
    return run(code)["errors"]


def codes(code):
    return [d["code"] for d in errs(code)]


def test_l0_syntax_line_and_col():
    r = L.lint("import bpy\nx = (\n")
    assert r["errors"][0]["code"] == "SYNTAX" and r["errors"][0]["line"] == 2


def test_alias_propagation_and_hint():
    e = errs("ob = bpy.context.object\nme = ob.data\nme.use_auto_smooth = True\n")
    assert len(e) == 1 and e[0]["code"] == "STALE_API" and e[0]["line"] == 3
    assert "set_sharp_from_angle" in e[0]["hint"] and e[0]["removed_in"] == "4.1"


def test_direct_chain_and_union_data():
    assert codes("bpy.data.objects['Cube'].data.use_auto_smooth = True") == ["STALE_API"]
    # Object.data is a union: spot_size lives on SpotLight, a subclass of the Light member
    assert errs("bpy.data.objects['L'].data.spot_size = 0.5\nbpy.data.objects['C'].data.lens = 35") == []
    e = errs("bpy.data.objects['C'].data.not_a_thing = 1")
    assert e and e[0]["code"] == "STALE_API" and "no attribute 'not_a_thing'" in e[0]["message"]


def test_untyped_root_only_fires_for_names_absent_everywhere():
    assert codes("def f(m):\n    m.use_auto_smooth = True\n") == ["STALE_API"]
    assert errs("def f(o):\n    o.select = True\n") == []  # 'select' still exists on other structs


def test_single_binding_only():
    assert codes("ob = bpy.data.objects['x']\nob.hide = True") == ["STALE_API"]
    assert errs("ob = bpy.data.objects['x']\nob = 5\nob.hide = True") == []  # bound twice: untyped


def test_loop_and_comprehension_typing():
    e = errs("for o in bpy.data.objects:\n    o.select = True\n")
    assert e and "select_set" in e[0]["hint"]
    assert codes("names = [o.select for o in bpy.context.selected_objects]") == ["STALE_API"]
    assert codes("for i, o in enumerate(bpy.data.objects):\n    o.hide = False\n") == ["STALE_API"]


@pytest.mark.parametrize("code", [
    "me = bpy.context.object.data\nif hasattr(me, 'use_auto_smooth'):\n    me.use_auto_smooth = True\n",
    "me = bpy.context.object.data\ntry:\n    me.use_auto_smooth = True\nexcept AttributeError:\n    pass\n",
    "me = bpy.context.object.data\nif bpy.app.version < (4, 1):\n    me.use_auto_smooth = True\nelse:\n"
    "    me.set_sharp_from_angle(angle=0.5)\n",
    "import contextlib\nme = bpy.context.object.data\nwith contextlib.suppress(AttributeError):\n"
    "    me.use_auto_smooth = True\n",
    "x = bpy.context.object.data.use_auto_smooth if hasattr(bpy.context.object.data, 'use_auto_smooth') else None",
    "try:\n    import bgl\nexcept ImportError:\n    bgl = None\n",
])
def test_compat_guards_demote_to_warning(code):
    r = run(code)
    assert r["errors"] == [], r["errors"]
    assert r["warnings"] and "compat guard" in r["warnings"][0]["message"]


def test_unrelated_try_does_not_guard():
    assert codes("me = bpy.context.object.data\ntry:\n    me.use_auto_smooth = True\nexcept ValueError:\n    pass\n") \
        == ["STALE_API"]


def test_operators_kwargs_and_enums():
    e = errs("bpy.ops.export_scene.obj(filepath='x.obj')")
    assert e[0]["code"] == "STALE_API" and "wm.obj_export" in e[0]["hint"]
    e = errs("bpy.ops.object.shade_smooth(use_auto_smooth=True)")
    assert e[0]["code"] == "STALE_API" and "shade_auto_smooth" in e[0]["hint"]
    assert codes("bpy.ops.object.modifier_add(type='SUBSURFACE')") == ["STALE_API"]
    assert errs("bpy.ops.object.modifier_add(type='SUBSURF')\nbpy.ops.export_scene.gltf(filepath='a.glb', "
                "export_format='GLB')\nbpy.ops.object.mode_set(mode='EDIT')") == []  # empty enum list = unchecked
    e = errs("bpy.ops.gpencil.draw()")
    assert e and "grease_pencil" in e[0]["hint"]


def test_nodes_strong_and_default_name_typing():
    base = "mat = bpy.data.materials['M']\nnt = mat.node_tree\n"
    e = errs(base + "n = nt.nodes.new('ShaderNodeBsdfPrincipled')\nn.inputs['Specular'].default_value = 0.5\n")
    assert e[0]["code"] == "STALE_API" and "Specular IOR Level" in e[0]["hint"]
    e = errs(base + "nt.nodes['Principled BSDF'].inputs['Emission'].default_value = (1, 0, 0, 1)\n")
    assert e and "Emission Color" in e[0]["hint"]
    e = errs(base + "nt.nodes.get('Principled BSDF').inputs['Clearcoat'].default_value = 1\n")
    assert e and "Coat Weight" in e[0]["hint"]
    r = run(base + "nt.nodes['Principled BSDF'].inputs['Fancy'].default_value = 1\n")
    assert r["errors"] == [] and r["warnings"]  # weak typing (default name), no hint: only a warning
    assert errs(base + "s = nt.nodes.new(type='ShaderNodeEeveeSpecular')\ns.inputs['Specular'].default_value = 1\n"
                "g = nt.nodes.new('ShaderNodeBsdfGlossy')\ng.inputs['Color'].default_value = (1, 1, 1, 1)\n"
                "p = nt.nodes['Principled BSDF']\np.inputs['Specular IOR Level'].default_value = 0.5\n"
                "p.inputs[0].default_value = (1, 0, 0, 1)\n") == []
    e = errs(base + "nt.nodes.new('ShaderNodeTexMusgrave')\n")
    assert e and "ShaderNodeTexNoise" in e[0]["hint"]
    assert errs(base + "if 'Specular' in nt.nodes['Principled BSDF'].inputs:\n"
                "    nt.nodes['Principled BSDF'].inputs['Specular'].default_value = 0.5\n") == []


@pytest.mark.parametrize("code", [
    "bpy.ops.wm.save_mainfile()",
    "try:\n    bpy.ops.wm.quit_blender()\nexcept Exception:\n    pass\n",
    "import sys\nsys.exit(0)",
    "from sys import exit as bye\nbye()",
    "import os\nos._exit(1)",
    "exit()",
    "raise SystemExit(2)",
    "bpy.ops.wm.recover_auto_save()",
    "f = bpy.ops.wm.open_mainfile\n",
])
def test_blocked_ops_and_exits(code):
    e = errs(code)
    assert e and e[0]["code"] == "BLOCKED_OP", e
    assert "scene_save" in e[0]["hint"]


def test_blocked_sorted_first():
    e = errs("bpy.data.objects['a'].data.use_auto_smooth = 1\nbpy.ops.wm.save_mainfile()\n")
    assert [d["code"] for d in e] == ["BLOCKED_OP", "STALE_API"]


def test_modules_and_types():
    e = errs("import bgl")
    assert e[0]["code"] == "STALE_API" and "gpu" in e[0]["hint"]
    assert codes("from bgl import glEnable") == ["STALE_API"]
    assert codes("x = bpy.types.Sequence") == ["STALE_API"]
    assert errs("x = bpy.types.Object\nimport gpu") == []


def test_enum_assignments():
    assert run("bpy.context.scene.render.engine = 'CYCLES'") == {"errors": [], "warnings": []}
    e = errs("bpy.context.scene.render.engine = 'BLENDER_EEVEE_NEXT'")
    assert e and "'BLENDER_EEVEE'" in e[0]["hint"]
    r = run("bpy.context.scene.render.engine = 'WEIRD'")
    assert r["errors"] == [] and r["warnings"]  # a live list can be partial: never an error without a hint
    assert codes("bpy.data.lights.new('L', type='HEMI')") == ["STALE_API"]
    assert errs("bpy.data.lights.new('L', type='SUN')") == []


def test_collection_methods_and_context():
    e = errs("ob = bpy.data.objects.new('O', None)\nbpy.context.scene.objects.link(ob)")
    assert e and "collection.objects.link" in e[0]["hint"]
    assert errs("ob = bpy.data.objects.new('O', None)\nbpy.context.collection.objects.link(ob)\n"
                "bpy.context.view_layer.objects.active = ob\nbpy.context.view_layer.update()\n"
                "x = bpy.context.active_operator") == []
    assert codes("p = bpy.context.user_preferences") == ["STALE_API"]
    assert codes("bpy.context.object.select_set(stat=True)") == ["STALE_API"]


def test_no_false_positives_on_modern_code():
    code = """
import bpy, bmesh, math
from mathutils import Vector
me = bpy.data.meshes.new('M')
me.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
me.set_sharp_from_angle(angle=math.radians(30))
me.shade_smooth()
ob = bpy.data.objects.new('O', me)
bpy.context.scene.collection.objects.link(ob)
ob.select_set(True)
ob.location = Vector((1, 2, 3))
for c in ob.children_recursive:
    print(c.name)
mod = ob.modifiers.new(name='S', type='SUBSURF')
mod.levels = 2
mat = bpy.data.materials.new('Mat')
mat.use_nodes = True
bsdf = mat.node_tree.nodes['Principled BSDF']
bsdf.inputs['Base Color'].default_value = (1, 0, 0, 1)
bsdf.inputs['Specular IOR Level'].default_value = 0.5
prefs = bpy.context.preferences.addons['cycles'].preferences
prefs.compute_device_type = 'OPTIX'
bpy.types.Scene.my_prop = 1
bpy.context.scene.my_prop = 2
class MyOp(bpy.types.Operator):
    bl_idname = 'object.my_op'
    def execute(self, context):
        self.report({'INFO'}, 'x')
        return {'FINISHED'}
bpy.ops.object.my_op()
ng = bpy.data.node_groups.new('G', 'ShaderNodeTree')
ng.interface.new_socket('In', in_out='INPUT', socket_type='NodeSocketFloat')
result = {'n': len(bpy.data.objects), 'k': list(ob.keys())}
"""
    assert run(code) == {"errors": [], "warnings": []}


def test_runtime_hint_mapper():
    assert L.runtime_hint("KeyError", 'bpy_prop_collection[key]: key "Specular" not found')[0] == "Specular"
    assert L.runtime_hint("AttributeError", "'Mesh' object has no attribute 'use_auto_smooth'")[0] == "use_auto_smooth"
    assert L.runtime_hint("ModuleNotFoundError", "No module named 'bgl'")[0] == "bgl"
    assert L.runtime_hint("KeyError", 'key "Nothing" not found') == (None, None)
    assert L.blocked_reason("wm.recover_last_session") and not L.blocked_reason("wm.obj_export")


def test_server_op_fields_match_worker_spec():
    """server.py lists scene_edit's ops for the flat MCP schema; worker/ops.py (imports bpy) is the truth."""
    import ast
    from pathlib import Path

    from plumb_mcp.server import OP_FIELDS
    src = Path(__file__).resolve().parents[2] / "src" / "plumb_mcp" / "worker" / "ops.py"
    ns = {}
    for node in ast.parse(src.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in ("_N", "SPEC"):
            exec(compile(ast.Module([node], []), "ops.py", "exec"), ns)
    assert {k: set(v) for k, v in OP_FIELDS.items()} == ns["SPEC"]
