"""Static lint for run_python (PLAN 3.2, L0 to L2). Pure stdlib, runs on 3.11 (server, unit tests) and 3.13 (inside
Blender, loaded by path as `_plumb_shared.lint`).

    lint(code, index) -> {"errors": [diag], "warnings": [diag]}
    diag = {"code", "message", "line", "col", "name"?, "hint"?, "did_you_mean"?, "removed_in"?}

- L0: `ast.parse`; a SyntaxError is one SYNTAX error with line and column.
- L1: the hint tables below. A hint never fires on its own: it only decorates (or, for the "absent everywhere" rule,
  triggers) an error that the live index confirms, so an entry can't misfire on a binary where the name still works.
- L2: a resolver over `Index`, a dump of the running binary's RNA (worker/introspect.py builds it; unit tests pass a
  small dict in the same format). It types `bpy.data`, `bpy.context`, `bpy.types`, `bpy.ops` chains, names bound
  exactly once (B7 alias propagation, union types for the polymorphic `Object.data`), loop variables over typed
  collections, and nodes made by `nodes.new("<idname>")` (strong) or found by a default node name such as
  `nodes["Principled BSDF"]` (weak: only hint-table sockets are errors there).
- Compat code is not an error: inside a `hasattr(x, "<name>")` branch, a `bpy.app.version` branch, a
  `try/except AttributeError|KeyError|ImportError|TypeError|Exception` body or `contextlib.suppress(...)`, a
  STALE_API error is demoted to a warning (Fable R2).
- BLOCKED_OP: statically visible blocked operators and process exits. Never demoted.

This is a linter, not a sandbox: the worker's runtime guard (worker/guarded.py) is the backstop.
"""
import ast
import difflib

INDEX_SCHEMA = 2  # bump when the index format (worker/introspect.build_index) changes: it keys the disk cache


def _h(removed_in, hint):
    return {"removed_in": removed_in, "hint": hint}


# ----------------------------------------------------------------------------------------------- L1 hint tables
# Each entry is checked on the pinned 5.2.5 binary by tests/blender/test_phase3_guarded.py: the name must be absent
# where the hint says, and the replacement must exist. Names still alive on 5.2.5 (Mesh.vertex_colors,
# Material.blend_method, use_screen_refraction, show_transparent_back, ShaderNodeBsdfGlossy as a nodes.new alias)
# are deliberately not here.
ATTR_HINTS = {
    "use_auto_smooth": _h("4.1", "Mesh.use_auto_smooth was removed in 4.1. Use scene_edit {op: 'shade', mode: 'auto', "
                                 "angle_deg: 30}, or mesh.set_sharp_from_angle(angle=math.radians(30)) plus "
                                 "mesh.shade_smooth(), or bpy.ops.object.shade_auto_smooth()."),
    "auto_smooth_angle": _h("4.1", "Removed with use_auto_smooth in 4.1. Use mesh.set_sharp_from_angle(angle=...) "
                                   "or scene_edit {op: 'shade', mode: 'auto', angle_deg: ...}."),
    "calc_normals": _h("4.0", "Normals are always up to date: read mesh.vertex_normals, mesh.polygon_normals or "
                              "mesh.corner_normals."),
    "calc_normals_split": _h("4.1", "Split normals are always available: read mesh.corner_normals."),
    "free_normals_split": _h("4.1", "Not needed any more: mesh.corner_normals is computed on demand."),
    "create_normals_split": _h("4.1", "Not needed any more: mesh.corner_normals is computed on demand."),
    "face_maps": _h("4.0", "Face maps were removed. Use a boolean face attribute: "
                           "mesh.attributes.new('name', 'BOOLEAN', 'FACE')."),
    "shadow_method": _h("4.2", "Material.shadow_method was removed with EEVEE Next. Use "
                               "material.use_transparent_shadow (and object.visible_shadow)."),
    "use_ssr": _h("4.2", "Screen-space reflections are now ray tracing: scene.eevee.use_raytracing."),
    "use_ssr_refraction": _h("4.2", "Use material.use_raytrace_refraction (and scene.eevee.use_raytracing)."),
    "use_gtao": _h("4.2", "EEVEE Next has no separate AO toggle: use scene.eevee.use_fast_gi and "
                          "scene.eevee.fast_gi_distance."),
    "gtao_distance": _h("4.2", "Use scene.eevee.fast_gi_distance."),
    "use_bloom": _h("4.2", "Bloom was removed from EEVEE. Add a compositor Glare node with glare_type='BLOOM'."),
    "use_soft_shadows": _h("4.2", "Removed in EEVEE Next: shadow softness follows light.shadow_soft_size."),
    "shadow_cube_size": _h("4.2", "Shadows are virtual shadow maps now: scene.eevee.shadow_resolution_scale."),
    "shadow_cascade_size": _h("4.2", "Shadows are virtual shadow maps now: scene.eevee.shadow_resolution_scale."),
    "use_contact_shadow": _h("4.2", "Contact shadows were removed in EEVEE Next; light.use_shadow remains."),
    "select": _h("2.80", "Object.select was replaced by ob.select_set(True) and ob.select_get()."),
    "hide": _h("2.80", "Object.hide was replaced by ob.hide_set(True), ob.hide_viewport and ob.hide_render."),
    "draw_type": _h("2.80", "Renamed to display_type."),
    "empty_draw_type": _h("2.80", "Renamed to empty_display_type."),
    "cursor_location": _h("2.80", "Use scene.cursor.location."),
    "user_preferences": _h("2.80", "Use bpy.context.preferences."),
    "layers": _h("4.0", "Armature and bone layers became bone collections (armature.collections, "
                        "bone.collections) in 4.0; scene and object layers became collections in 2.80."),
    "bone_groups": _h("4.0", "Bone groups became bone collections (armature.collections) plus bone.color."),
    "sequences": _h("5.0", "Sequences were renamed to strips: scene.sequence_editor.strips."),
    "sequences_all": _h("5.0", "Use scene.sequence_editor.strips_all."),
    "node_tree": _h("5.0", "Scene.node_tree was removed: the compositor is a node group, "
                           "scene.compositing_node_group."),
    "inputs": _h("4.0", "Node group sockets moved to the interface: "
                        "tree.interface.new_socket(name, in_out='INPUT', socket_type='NodeSocketFloat')."),
    "outputs": _h("4.0", "Node group sockets moved to the interface: "
                         "tree.interface.new_socket(name, in_out='OUTPUT', socket_type='NodeSocketFloat')."),
    "update": _h("2.80", "Scene.update() was removed: use bpy.context.view_layer.update()."),
    "link": _h("2.80", "Scene.objects.link() was removed: use bpy.context.collection.objects.link(ob) or "
                       "scene.collection.objects.link(ob)."),
    "uv_textures": _h("2.80", "Use mesh.uv_layers."),
    "tessfaces": _h("2.80", "Use mesh.loop_triangles (after mesh.calc_loop_triangles())."),
    "calc_tessface": _h("2.80", "Use mesh.calc_loop_triangles() and mesh.loop_triangles."),
    "lamps": _h("2.80", "Lamps were renamed to lights: bpy.data.lights."),
    "viewport_shade": _h("2.80", "Use space.shading.type."),
}

OP_HINTS = {
    "export_scene.obj": _h("4.0", "Use bpy.ops.wm.obj_export(filepath=..., export_selected_objects=...), or "
                                  "scene_save with a .obj path."),
    "import_scene.obj": _h("4.0", "Use bpy.ops.wm.obj_import(filepath=...), or scene_edit {op: 'import'}."),
    "export_mesh.stl": _h("4.2", "Use bpy.ops.wm.stl_export(filepath=...), or scene_save with a .stl path."),
    "import_mesh.stl": _h("4.2", "Use bpy.ops.wm.stl_import(filepath=...), or scene_edit {op: 'import'}."),
    "export_mesh.ply": _h("4.0", "Use bpy.ops.wm.ply_export(filepath=...), or scene_save with a .ply path."),
    "import_mesh.ply": _h("4.0", "Use bpy.ops.wm.ply_import(filepath=...), or scene_edit {op: 'import'}."),
    "wm.collada_export": _h("5.0", "COLLADA was removed in 5.0. Use bpy.ops.export_scene.gltf or "
                                   "bpy.ops.wm.usd_export."),
    "wm.collada_import": _h("5.0", "COLLADA was removed in 5.0. Use bpy.ops.import_scene.gltf or "
                                   "bpy.ops.wm.usd_import."),
    "object.gpencil_add": _h("4.3", "Grease Pencil v3: use bpy.ops.object.grease_pencil_add."),
    "object.lamp_add": _h("2.80", "Use bpy.ops.object.light_add(type='POINT')."),
    "gpencil.*": _h("4.3", "Grease Pencil v3 operators live under bpy.ops.grease_pencil.*."),
}

KWARG_HINTS = {
    "object.shade_smooth:use_auto_smooth": _h("4.1", "Use bpy.ops.object.shade_auto_smooth(angle=...), "
                                                     "bpy.ops.object.shade_smooth_by_angle(), or scene_edit "
                                                     "{op: 'shade', mode: 'auto'}."),
    "object.shade_smooth:auto_smooth_angle": _h("4.1", "Use bpy.ops.object.shade_auto_smooth(angle=...)."),
    "mesh.primitive_cube_add:radius": _h("2.80", "Use size= (the edge length, 2 * the old radius)."),
    "wm.obj_export:use_selection": _h("4.0", "Use export_selected_objects=."),
    "wm.obj_export:axis_forward": _h("4.0", "Use forward_axis= (for example 'NEGATIVE_Z')."),
    "wm.obj_export:axis_up": _h("4.0", "Use up_axis= (for example 'Y')."),
    "wm.obj_export:use_materials": _h("4.0", "Use export_materials=."),
    "wm.obj_export:use_triangles": _h("4.0", "Use export_triangulated_mesh=."),
    "wm.obj_export:use_mesh_modifiers": _h("4.0", "Use apply_modifiers=."),
    "wm.stl_export:use_selection": _h("4.2", "Use export_selected_objects=."),
}

# Principled BSDF socket renames (4.0), keyed per node type: "Specular" is a live socket of ShaderNodeEeveeSpecular
# and "Emission" a live output of ShaderNodeEmission, so a socket hint must never fire without the node type.
SOCKET_HINTS = {
    "ShaderNodeBsdfPrincipled": {
        "Specular": _h("4.0", "Renamed to 'Specular IOR Level'."),
        "Subsurface": _h("4.0", "Renamed to 'Subsurface Weight'."),
        "Subsurface Color": _h("4.0", "Removed: subsurface scattering takes its color from 'Base Color'."),
        "Emission": _h("4.0", "Renamed to 'Emission Color' (strength is 'Emission Strength')."),
        "Clearcoat": _h("4.0", "Renamed to 'Coat Weight'."),
        "Clearcoat Roughness": _h("4.0", "Renamed to 'Coat Roughness'."),
        "Clearcoat Normal": _h("4.0", "Renamed to 'Coat Normal'."),
        "Sheen": _h("4.0", "Renamed to 'Sheen Weight'."),
        "Transmission": _h("4.0", "Renamed to 'Transmission Weight'."),
        "Transmission Roughness": _h("4.0", "Removed: transmission uses 'Roughness'."),
    },
    # Probed live on 5.2.5 (tests/blender/test_phase3_guarded.py re-verifies every entry is gone).
    "ShaderNodeMix": {  # the MixRGB names; ShaderNodeMix (3.4+) has typed A/B sockets per data_type
        "Fac": _h("3.4", "ShaderNodeMix calls it 'Factor'."),
        "Color1": _h("3.4", "ShaderNodeMix calls it 'A' (set data_type='RGBA' first; there is one 'A' per type, "
                     "so index the RGBA one or use inputs[6])."),
        "Color2": _h("3.4", "ShaderNodeMix calls it 'B' (set data_type='RGBA' first; index the RGBA 'B' or use "
                     "inputs[7])."),
    },
    "ShaderNodeSubsurfaceScattering": {
        "Texture Blur": _h("4.0", "Removed with the 4.0 subsurface rewrite."),
        "Sharpness": _h("4.0", "Removed with the 4.0 subsurface rewrite (falloff is a node property)."),
    },
    "ShaderNodeBsdfSheen": {"Sigma": _h("4.0", "Velvet's 'Sigma' is the Sheen BSDF's 'Roughness'.")},
}

NODE_HINTS = {  # node bl_idnames for nodes.new(...) and bpy.types
    "ShaderNodeTexMusgrave": _h("4.1", "Musgrave merged into Noise: nodes.new('ShaderNodeTexNoise') and set "
                                       "noise_type (for example 'FBM')."),
    "ShaderNodeBsdfVelvet": _h("4.0", "Renamed: nodes.new('ShaderNodeBsdfSheen')."),
    "ShaderNodeSeparateRGB": _h("3.3", "Use nodes.new('ShaderNodeSeparateColor')."),
    "ShaderNodeCombineRGB": _h("3.3", "Use nodes.new('ShaderNodeCombineColor')."),
    "CompositorNodeComposite": _h("5.0", "The compositor is a node group (scene.compositing_node_group) whose result "
                                         "goes to a NodeGroupOutput node."),
    "CompositorNodeSepRGBA": _h("3.3", "Use nodes.new('CompositorNodeSeparateColor')."),
    "GeometryNodeAttributeTransfer": _h("3.4", "Use GeometryNodeSampleNearestSurface, GeometryNodeSampleIndex or "
                                               "GeometryNodeSampleNearest."),
}

TYPE_HINTS = {
    **NODE_HINTS,
    "Sequence": _h("5.0", "Renamed to bpy.types.Strip."),
    "NodeSocketInterface": _h("4.0", "Use bpy.types.NodeTreeInterfaceSocket."),
    "Lamp": _h("2.80", "Renamed to bpy.types.Light."),
    "GreasePencilv3": _h("4.3", "Grease Pencil v3 is bpy.types.GreasePencil."),
}

ENUM_HINTS = {
    "BLENDER_EEVEE_NEXT": _h("5.0", "EEVEE Next is just 'BLENDER_EEVEE' again in 5.0."),
    "BLENDER_RENDER": _h("2.80", "Use 'BLENDER_EEVEE' or 'CYCLES'."),
    "BLENDER_GAME": _h("2.80", "Use 'BLENDER_EEVEE' or 'CYCLES'."),
    "GPENCIL": _h("4.3", "Grease Pencil v3 object type is 'GREASEPENCIL'."),
    "HEMI": _h("2.80", "Use 'SUN' or 'AREA'."),
}

MODULE_HINTS = {
    "bgl": _h("5.0", "The bgl module was removed. Use the gpu module (gpu.state, gpu.shader, gpu.types)."),
}

# Plumb owns persistence and the process lifetime (PLAN 3.2 L3).
BLOCKED_OPS = {
    "wm.quit_blender": "terminates the worker",
    "wm.read_factory_settings": "resets the session and preferences",
    "wm.read_factory_userpref": "resets preferences",
    "wm.read_userpref": "reloads preferences",
    "wm.save_userpref": "writes preferences",
    "wm.read_homefile": "replaces the scene; use scene_open new=true",
    "wm.save_homefile": "writes the startup file",
    "wm.open_mainfile": "replaces the scene; use scene_open or rev_checkout",
    "wm.revert_mainfile": "replaces the scene; use rev_checkout",
    "wm.save_mainfile": "Plumb owns persistence; use scene_save",
    "wm.save_as_mainfile": "Plumb owns persistence; use scene_save path=...",
}
BLOCKED_PREFIXES = ("wm.recover_",)  # wm.recover_last_session, wm.recover_auto_save, ...
BLOCKED_HINT = "Plumb owns persistence and the worker's life: use scene_save, scene_open or rev_checkout instead."


def blocked_reason(opid):
    if opid in BLOCKED_OPS:
        return BLOCKED_OPS[opid]
    if opid.startswith(BLOCKED_PREFIXES):
        return "replaces the scene; use rev_checkout"
    return None


# Object.data can hold any of these (B7 union type). Missing names on this binary are dropped by the Index.
OBJECT_DATA = ("Mesh", "Curve", "SurfaceCurve", "TextCurve", "MetaBall", "Lattice", "Armature", "Camera", "Light",
               "LightProbe", "Speaker", "GreasePencil", "Annotation", "Volume", "PointCloud", "Curves", "Image")
# Base types that Python add-ons subclass without the subclass showing up in bpy.types (CyclesPreferences): an
# unknown attribute on them is only a warning.
OPEN_TYPES = {"AddonPreferences", "PropertyGroup", "Operator", "Macro", "Panel", "Menu", "Header", "UIList",
              "RenderEngine", "Gizmo", "GizmoGroup", "KeyingSetInfo", "AssetShelf", "FileHandler", "NodeTree",
              "NodeCustomGroup", "ShaderNodeCustomGroup", "GeometryNodeCustomGroup", "CompositorNodeCustomGroup"}
# Context members that are not RNA properties of bpy.types.Context (screen context, filled per editor).
_S, _C = "S", "C"
CONTEXT_MEMBERS = {
    "object": (_S, "Object"), "active_object": (_S, "Object"), "edit_object": (_S, "Object"),
    "pose_object": (_S, "Object"), "sculpt_object": (_S, "Object"), "image_paint_object": (_S, "Object"),
    "weight_paint_object": (_S, "Object"), "vertex_paint_object": (_S, "Object"),
    "particle_edit_object": (_S, "Object"),
    "selected_objects": (_C, "Object"), "selected_editable_objects": (_C, "Object"),
    "visible_objects": (_C, "Object"), "selectable_objects": (_C, "Object"), "editable_objects": (_C, "Object"),
    "objects_in_mode": (_C, "Object"), "objects_in_mode_unique_data": (_C, "Object"),
    "active_pose_bone": (_S, "PoseBone"), "selected_pose_bones": (_C, "PoseBone"),
    "visible_pose_bones": (_C, "PoseBone"), "active_bone": (None, None), "selected_bones": (None, None),
    "material": (_S, "Material"), "world": (_S, "World"), "mesh": (_S, "Mesh"), "light": (_S, "Light"),
    "camera": (_S, "Camera"), "texture": (_S, "Texture"), "active_strip": (_S, "Strip"),
    "selected_strips": (_C, "Strip"), "strips": (_C, "Strip"),
}
# Default node names in freshly made trees (material/world `use_nodes`, `nodes.new` defaults).
DEFAULT_NODE_NAMES = {
    "Principled BSDF": "ShaderNodeBsdfPrincipled", "Material Output": "ShaderNodeOutputMaterial",
    "Background": "ShaderNodeBackground", "World Output": "ShaderNodeOutputWorld",
    "Emission": "ShaderNodeEmission", "Image Texture": "ShaderNodeTexImage", "Diffuse BSDF": "ShaderNodeBsdfDiffuse",
    "Principled Volume": "ShaderNodeVolumePrincipled", "Mix Shader": "ShaderNodeMixShader",
    "Group Input": "NodeGroupInput", "Group Output": "NodeGroupOutput",
}
# Exceptions whose handlers mark a try body as compat code.
_GUARD_EXC = {"AttributeError", "KeyError", "LookupError", "ImportError", "ModuleNotFoundError", "TypeError",
              "Exception", "BaseException", "RuntimeError"}
_EXITS = {("sys", "exit"), ("os", "_exit"), ("os", "abort"), ("os", "kill")}


# ----------------------------------------------------------------------------------------------- the index

class Index:
    """Read-only view of the RNA dump. `live` (worker only) answers misses from the running binary, so a stale disk
    cache or a class registered during the session can't produce a false STALE_API:
    live.struct(name) -> struct dict | None, live.op(opid) -> op dict | None, live.node(idname) -> node dict | None,
    live.module(name) -> bool.

    data = {"version", "structs": {name: {"b": base, "p": {prop: [kind, target, extra]}, "f": {fn: [ret, [[param,
    enum_ref], ...]]}, "x": [python attrs]}}, "enums": [[items], ...], "ops": {"mod.op": {"p": {prop: enum_ref}}},
    "types_extra": [...], "struct_common": [...], "coll_common": [...], "nodes": {...}, "modules": {...}}
    kind: "P" pointer (target struct), "C" collection (target elem struct, extra srna), "E" enum (target enum ref,
    -1 unchecked; extra: True when it is a flag set), "V" anything else.
    """

    def __init__(self, data, live=None):
        self.data, self.live = data, live
        self.version = data.get("version", "?")
        self.structs = data.get("structs", {})
        self.enums = data.get("enums", [])
        self.ops = data.get("ops", {})
        self.common = set(data.get("struct_common", ())) | {"bl_rna", "rna_type", "id_data"}
        self.coll_common = set(data.get("coll_common", ())) | {"get", "keys", "values", "items", "find", "foreach_get",
                                                               "foreach_set", "rna_type", "bl_rna", "data",
                                                               "id_data", "path_from_id"}
        self.children = {}
        for n, s in self.structs.items():
            if s.get("b"):
                self.children.setdefault(s["b"], []).append(n)
        self.op_modules = {k.split(".")[0] for k in self.ops}
        self._names, self._deep, self._all = {}, {}, None

    def struct(self, name):
        s = self.structs.get(name)
        if s is None and self.live is not None:
            s = self.live.struct(name)
            if s is not None:
                self.structs[name] = s
                self._names.pop(name, None)
                self._deep.clear()
                self._all = None
        return s

    def refresh(self, names, attr):
        """A miss may be a property registered after the index was built (`bpy.types.Scene.x = bpy.props...` in an
        earlier run_python call): re-read these structs and their bases from the live binary. True if attr exists."""
        if self.live is None:
            return False
        found, todo, seen = False, list(names), set()
        while todo:
            n = todo.pop()
            if not n or n in seen:
                continue
            seen.add(n)
            fresh = self.live.struct(n)
            if fresh is not None:
                self.structs[n] = fresh
                found = found or any(attr in fresh.get(k, ()) for k in ("p", "f", "x"))
                todo.append(fresh.get("b"))
        if found:
            self._names.clear()
            self._deep.clear()
            self._all = None
        return found

    def has_type(self, name):
        return name in self.structs or name in self.data.get("types_extra", ()) or self.struct(name) is not None

    def names(self, name):
        """Own and inherited member names of one struct."""
        if name not in self._names:
            out, n = set(), name
            while n:
                s = self.struct(n)
                if s is None:
                    break
                out |= set(s.get("p", ())) | set(s.get("f", ())) | set(s.get("x", ()))
                n = s.get("b")
            self._names[name] = out
        return self._names[name]

    def deep_names(self, name):
        """Names on the struct or any subclass: a value typed as `Light` may be a SpotLight."""
        if name not in self._deep:
            out, todo = set(self.names(name)), list(self.children.get(name, ()))
            while todo:
                c = todo.pop()
                out |= self.names(c)
                todo += self.children.get(c, ())
            self._deep[name] = out
        return self._deep[name]

    def all_names(self):
        if self._all is None:
            out = set()
            for n in list(self.structs):
                out |= self.names(n)
            self._all = out
        return self._all

    def member(self, name, attr):
        """(kind, info) of attr on struct `name` or its bases: ("P"|"C"|"E"|"V", entry), ("F", entry), ("X", None)."""
        n = name
        while n:
            s = self.struct(n)
            if s is None:
                return None
            if attr in s.get("p", ()):
                e = s["p"][attr]
                return e[0], e
            if attr in s.get("f", ()):
                return "F", s["f"][attr]
            if attr in s.get("x", ()):
                return "X", None
            n = s.get("b")
        return None

    def member_deep(self, name, attr):
        m = self.member(name, attr)
        if m is not None:
            return [(name, m)]
        out, todo = [], list(self.children.get(name, ()))
        while todo:
            c = todo.pop()
            m = self.member(c, attr)
            if m is not None:
                out.append((c, m))
            else:
                todo += self.children.get(c, ())
        return out

    def enum(self, ref):
        return self.enums[ref] if isinstance(ref, int) and 0 <= ref < len(self.enums) else None

    def op(self, opid):
        o = self.ops.get(opid)
        if o is None and self.live is not None:
            o = self.live.op(opid)
            if o is not None:
                self.ops[opid] = o
                self.op_modules.add(opid.split(".")[0])
        return o

    def node(self, idname):
        nodes = self.data.setdefault("nodes", {})
        if idname not in nodes and self.live is not None:
            nodes[idname] = self.live.node(idname)
        return nodes.get(idname)

    def module(self, name):
        mods = self.data.setdefault("modules", {})
        if name not in mods and self.live is not None:
            mods[name] = self.live.module(name)
        return mods.get(name, True)


# ----------------------------------------------------------------------------------------------- the analyzer

def S(*names, strict=True):
    return ("S", frozenset(names), strict)


def _pos(node):
    return node.lineno, node.col_offset


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _lit(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _dym(name, choices):
    return difflib.get_close_matches(str(name), sorted(choices), n=3, cutoff=0.6)


def _problem(code, message, name=None, hint=None, did_you_mean=None, severity="error", stale=True):
    d = {"code": code, "message": message, "severity": severity, "_stale": stale}
    if name is not None:
        d["name"] = name
    if hint:
        d["hint"] = hint["hint"]
        d["removed_in"] = hint["removed_in"]
    if did_you_mean:
        d["did_you_mean"] = did_you_mean
    return d


class _Lint(ast.NodeVisitor):
    def __init__(self, index, tree):
        self.ix = index
        self.tree = tree
        self.env = {}
        self.cache = {}
        self.guards = []
        self.diags = []
        self.done = set()
        self.dynamic_attrs, self.own_ops, self.own_types = set(), set(), set()
        self._prescan()

    # -------------------------------------------------------------------------- pass 1: bindings and aliases

    def _prescan(self):
        counts, imports, sites = {}, {}, []

        def bind(name, site):
            counts[name] = counts.get(name, 0) + 1
            if site is not None:
                sites.append(site)
                imports[name] = imports.get(name, 0) + 1

        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                bind(node.id, None)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bind(node.name, None)
                if isinstance(node, ast.ClassDef):
                    self.own_types.add(node.name)
            elif isinstance(node, ast.arg):
                bind(node.arg, None)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    bind((a.asname or a.name).split(".")[0], ("import", node, a))
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bind(node.name, None)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for n in node.names:
                    counts[n] = counts.get(n, 0) + 2
            elif isinstance(node, ast.Assign):
                for t in node.targets:  # bpy.types.Scene.my_prop = PointerProperty(...) registers my_prop
                    if isinstance(t, ast.Attribute) and ("types." in _dotted(t.value) or (
                            isinstance(t.value, ast.Name) and t.value.id[:1].isupper())):
                        self.dynamic_attrs.add(t.attr)
                    if isinstance(t, ast.Name) and t.id == "bl_idname" and _lit(node.value):
                        self.own_ops.add(_lit(node.value))
                        self.own_types.add(_lit(node.value))
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                bind(node.name, None)
        # typed binding sites: plain `x = expr`, `for x in coll`, `for i, x in enumerate(coll)`, comprehensions
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                sites.append(("assign", node, node.targets[0].id))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                sites.append(("assign", node, node.target.id))
            elif isinstance(node, (ast.For, ast.comprehension)):
                sites.append(("for", node, None))
            elif isinstance(node, ast.NamedExpr):
                sites.append(("walrus", node, node.target.id))
        self.counts, self.import_only = counts, {n for n, c in imports.items() if counts[n] == c}
        sites.sort(key=lambda s: _pos(s[1] if hasattr(s[1], "lineno") else s[1].iter))
        for _ in range(2):  # twice: a function body may use a module-level alias bound further down
            self.cache = {}
            for kind, node, name in sites:
                self._bind_site(kind, node, name)
        self.cache = {}

    def _bind_site(self, kind, node, name):
        if kind == "import":
            a = name
            if isinstance(node, ast.Import):
                target = a.asname or a.name.split(".")[0]
                t = ("M", a.name if a.asname else a.name.split(".")[0])
            else:
                target = a.asname or a.name
                t = self._from_import(node.module or "", a.name)
            if target in self.import_only:
                self.env[target] = t
            return
        if kind in ("assign", "walrus"):
            if self.counts.get(name) == 1:
                self.env[name] = self.typeof(node.value)
            return
        # for loops and comprehensions
        tgt, it = node.target, node.iter
        if isinstance(tgt, ast.Name) and self.counts.get(tgt.id) == 1:
            self.env[tgt.id] = self._elem(self.typeof(it))
        elif isinstance(tgt, ast.Tuple) and len(tgt.elts) == 2 and isinstance(tgt.elts[1], ast.Name) and \
                isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "enumerate" and \
                it.args and self.counts.get(tgt.elts[1].id) == 1:
            self.env[tgt.elts[1].id] = self._elem(self.typeof(it.args[0]))

    def _from_import(self, mod, name):
        if mod == "bpy":
            return self._attr(("M", "bpy"), name)[0]
        if mod == "bpy.types":
            return ("CLS", name)
        return ("MA", mod, name)

    # -------------------------------------------------------------------------- typing

    def _elem(self, t):
        if t is None:
            return None
        if t[0] == "C":
            return t[1]
        if t[0] == "K":
            return S("NodeSocket", strict=False)
        return None

    def typeof(self, node):
        r = self.cache.get(id(node))
        if r is None:
            r = self.cache[id(node)] = self._eval(node)
        return r[0]

    def _eval(self, node):
        """(type, problem)."""
        if isinstance(node, ast.Name):
            if node.id in self.env:
                return self.env[node.id], None
            if node.id == "bpy" and node.id not in self.counts:
                return ("M", "bpy"), None  # the exec namespace pre-binds bpy
            return None, None
        if isinstance(node, ast.Attribute):
            return self._attr(self.typeof(node.value), node.attr)
        if isinstance(node, ast.Subscript):
            return self._subscript(node)
        if isinstance(node, ast.Call):
            return self._call(node)
        if isinstance(node, ast.NamedExpr):
            return self.typeof(node.value), None
        return None, None

    def _structs(self, t):
        """(member structs to check, strict) for a struct-like type, else None."""
        if t[0] == "S":
            return t[1], t[2]
        if t[0] == "N":
            return frozenset([t[1]]), t[2]
        return None

    def _attr(self, t, name):
        ix = self.ix
        if name.startswith("__"):
            return None, None
        if t is None:
            if ix is not None and name in ATTR_HINTS and name not in self.dynamic_attrs and \
                    name not in ix.all_names():
                return None, _problem("STALE_API", f"'{name}' exists on no RNA type in Blender {ix.version}", name,
                                      ATTR_HINTS[name])
            return None, None
        k = t[0]
        if k == "M":
            if t[1] == "bpy":
                return {"data": (S("BlendData"), None), "context": (("CTX",), None), "types": (("TYPES",), None),
                        "ops": (("OPS",), None)}.get(name, (("M", "bpy." + name), None))
            return ("MA", t[1], name), None
        if k == "CTX":
            if name in CONTEXT_MEMBERS:
                kind, target = CONTEXT_MEMBERS[name]
                if kind is None or ix is None or not ix.has_type(target):
                    return None, None
                return (S(target) if kind == _S else ("C", S(target), None)), None
            # RNA Context properties (scene, view_layer, preferences, ...) are typed; the rest of dir(bpy.context)
            # is screen context filled per editor, so it stays untyped
            if ix is not None and ix.member("Context", name) is None and name in ix.data.get("context_members", ()):
                return None, None
            return self._attr(S("Context", strict=False), name)
        if k == "TYPES":
            if ix is None or name in self.own_types or ix.has_type(name):
                return ("CLS", name), None
            hint = TYPE_HINTS.get(name)
            return None, _problem("STALE_API", f"bpy.types.{name} does not exist in Blender {ix.version}", name, hint,
                                  _dym(name, ix.structs))
        if k == "OPS":
            return ("OPM", name), None
        if k == "OPM":
            opid = f"{t[1]}.{name}"
            reason = blocked_reason(opid)
            if reason:
                return ("OP", opid), _problem("BLOCKED_OP", f"bpy.ops.{opid} is blocked: {reason}", opid,
                                              stale=False) | {"hint": BLOCKED_HINT}
            if ix is None or opid in self.own_ops or ix.op(opid) is not None:
                return ("OP", opid), None
            hint = OP_HINTS.get(opid) or OP_HINTS.get(f"{t[1]}.*")  # gpencil.* keeps 7 annotation ops in 5.2
            dym = _dym(opid, ix.ops)
            return None, _problem("STALE_API", f"bpy.ops.{opid} does not exist in Blender {ix.version}", opid, hint,
                                  dym)
        if ix is None:
            return None, None
        if k == "CLS":
            return None, None  # class-level attribute reads (hasattr probes, registration) are not checked
        if k in ("C", "K"):
            srna = t[2] if k == "C" else ("NodeInputs" if t[2] == "inputs" else "NodeOutputs")
            if name in ix.coll_common:
                if name in ("get",):
                    return ("GET", t), None
                return None, None
            if not srna or ix.struct(srna) is None:
                return None, None
            m = ix.member(srna, name)
            if m is not None:
                return (("F", srna, name, t) if m[0] == "F" else self._member_type(m)), None
            hint = ATTR_HINTS.get(name)
            return None, _problem("STALE_API", f"{srna} has no attribute '{name}' in Blender {ix.version}", name, hint,
                                  _dym(name, ix.names(srna) | ix.coll_common))
        st = self._structs(t)
        if st is None:
            return None, None
        structs, strict = st
        if name in ix.common or name in self.dynamic_attrs:
            return None, None
        if t[0] == "N" and name in ("inputs", "outputs"):
            return ("K", t[1], name, t[2]), None
        hits = []
        for s in structs:
            hits += ix.member_deep(s, name)
        if hits:
            if len(structs) == 1 and len(hits) == 1 and hits[0][1][0] == "F":
                return ("F", hits[0][0], name, None), None
            if structs == frozenset(["Object"]) and name == "data":
                return S(*[n for n in OBJECT_DATA if ix.has_type(n)]), None
            types = [self._member_type(m) for _, m in hits]
            ss = frozenset().union(*[x[1] for x in types if x and x[0] == "S"])
            if types and all(x and x[0] == "S" for x in types):
                return ("S", ss, all(x[2] for x in types)), None
            if len(types) == 1:
                return types[0], None
            return None, None
        known = [s for s in structs if ix.struct(s) is not None]
        if not known:
            return None, None
        owner = " | ".join(sorted(known)) if len(known) <= 3 else f"Object.data ({len(known)} types)"
        hint = ATTR_HINTS.get(name)
        if any(s in OPEN_TYPES or self._is_open(s) for s in known) and not hint:
            return None, None  # Python subclasses of these never show up in bpy.types (CyclesPreferences)
        if ix.refresh(known, name):
            return None, None
        dym = _dym(name, set().union(*[ix.deep_names(s) for s in known]))
        return None, _problem("STALE_API", f"{owner} has no attribute '{name}' in Blender {ix.version}", name, hint,
                              dym, severity="error" if strict or hint else "warning")

    def _is_open(self, s):
        n, seen = s, 0
        while n and seen < 50:
            if n in OPEN_TYPES:
                return True
            st = self.ix.struct(n)
            n, seen = (st or {}).get("b"), seen + 1
        return False

    def _member_type(self, m):
        kind, e = m
        if kind == "P":
            return S(e[1]) if e[1] else None
        if kind == "C":
            return ("C", S(e[1]) if e[1] else None, e[2])
        return None

    def _subscript(self, node):
        t = self.typeof(node.value)
        if t is None:
            return None, None
        key = _lit(node.slice)
        if t[0] == "C":
            if key is not None and t[2] == "Nodes" and key in DEFAULT_NODE_NAMES:
                return ("N", DEFAULT_NODE_NAMES[key], False), None
            return t[1], None
        if t[0] == "K":
            return self._socket(t, key)
        return None, None

    def _socket(self, t, key):
        _, idname, side, strong = t
        sock = S("NodeSocket", strict=False)
        if key is None or self.ix is None:
            return sock, None
        info = self.ix.node(idname)
        if not info:
            return sock, None
        names = {n for pair in info.get(side, ()) for n in pair}
        if key in names:
            return sock, None
        hint = SOCKET_HINTS.get(idname, {}).get(key)
        # A hint-table rename is always an error. Otherwise only a node typed by nodes.new(literal) whose sockets
        # are fixed by its type: group, zone, capture, bundle and render-layer nodes build theirs from an
        # interface, items or the scene, so a socket a fresh one lacks proves nothing.
        sev = "error" if hint or (strong and not info.get("dynamic")) else "warning"
        return sock, _problem("STALE_API", f"{idname}.{side} has no socket '{key}' in Blender {self.ix.version}",
                              key, hint, _dym(key, {p[0] for p in info.get(side, ())}), severity=sev)

    def _call(self, node):
        f = node.func
        if isinstance(f, ast.Name) and f.id in ("exit", "quit") and f.id not in self.counts:
            return None, _problem("BLOCKED_OP", f"{f.id}() would end the worker process", f.id,
                                  stale=False) | {"hint": BLOCKED_HINT}
        ft = self.typeof(f)
        if ft is None:
            return None, None
        k = ft[0]
        if k == "MA" and (ft[1], ft[2]) in _EXITS:
            return None, _problem("BLOCKED_OP", f"{ft[1]}.{ft[2]}() would end the worker process",
                                  f"{ft[1]}.{ft[2]}", stale=False) | {"hint": BLOCKED_HINT}
        if k == "OP":
            return None, self._check_op_call(ft[1], node)
        if k == "GET":
            coll = ft[1]
            key = _lit(node.args[0]) if node.args else None
            if coll[0] == "K":
                return self._socket(coll, key)
            if coll[0] == "C" and coll[2] == "Nodes" and key in DEFAULT_NODE_NAMES:
                return ("N", DEFAULT_NODE_NAMES[key], False), None
            return (coll[1] if coll[0] == "C" else None), None
        if k == "F":
            _, owner, fname, coll = ft
            if owner == "Nodes" and fname == "new":
                lit = _lit(node.args[0]) if node.args else next((_lit(kw.value) for kw in node.keywords
                                                                 if kw.arg == "type"), None)
                if lit is not None and self.ix is not None and lit not in self.own_types:
                    if self.ix.node(lit) is None:
                        return S("Node", strict=False), _problem(
                            "STALE_API", f"node type '{lit}' does not exist in Blender {self.ix.version}", lit,
                            NODE_HINTS.get(lit), _dym(lit, [n for n in self.ix.structs if "Node" in n]))
                    return ("N", self.ix.node(lit).get("bl_idname", lit), True), None
            info = self.ix.member(owner, fname) if self.ix else None
            if not info or info[0] != "F":
                return None, None
            ret, params = info[1][0], info[1][1]
            return (S(ret) if ret else None), self._check_args(f"{owner}.{fname}", node, params, positional=True)
        return None, None

    def _check_args(self, what, node, params, positional):
        """RNA function call: unknown keyword names and enum literals (hint-table enums only, live lists can be
        partial)."""
        names = [p[0] for p in params]
        for i, a in enumerate(node.args if positional else ()):
            if i < len(params):
                p = self._enum_problem(what, params[i][0], params[i][1], a, strict=False)
                if p:
                    return p
        for kw in node.keywords:
            if kw.arg is None:
                continue
            if kw.arg not in names:
                return _problem("STALE_API", f"{what}() has no parameter '{kw.arg}' in Blender {self.ix.version}",
                                kw.arg, ATTR_HINTS.get(kw.arg), _dym(kw.arg, names))
            ref = params[names.index(kw.arg)][1]
            p = self._enum_problem(what, kw.arg, ref, kw.value, strict=False)
            if p:
                return p
        return None

    def _enum_problem(self, what, prop, ref, value, strict):
        items = self.ix.enum(ref) if self.ix else None
        if not items:
            return None
        lits = [_lit(value)] if _lit(value) is not None else (
            [_lit(e) for e in value.elts] if isinstance(value, (ast.Set, ast.List, ast.Tuple)) else [])
        for lit in lits:
            if lit is None or lit in items:
                continue
            hint = ENUM_HINTS.get(lit)
            sev = "error" if (strict and len(items) >= 2) or hint else "warning"
            return _problem("STALE_API", f"'{lit}' is not a valid {what} {prop} in Blender {self.ix.version} "
                            f"(valid: {', '.join(items[:12])}{', ...' if len(items) > 12 else ''})", lit, hint,
                            _dym(lit, items), severity=sev)
        return None

    def _check_op_call(self, opid, node):
        if blocked_reason(opid) or self.ix is None or opid in self.own_ops:
            return None
        op = self.ix.op(opid)
        if op is None:
            return None
        props = op["p"]
        for kw in node.keywords:
            if kw.arg is None:
                continue
            if kw.arg not in props:
                hint = KWARG_HINTS.get(f"{opid}:{kw.arg}")
                return _problem("STALE_API", f"bpy.ops.{opid}() has no parameter '{kw.arg}' in Blender "
                                f"{self.ix.version}", kw.arg, hint, _dym(kw.arg, props))
            p = self._enum_problem(f"bpy.ops.{opid}", kw.arg, props[kw.arg], kw.value, strict=True)
            if p:
                return p
        return None

    # -------------------------------------------------------------------------- pass 2: diagnostics with guards

    def _emit(self, node, problem):
        if problem is None or id(node) in self.done:
            return
        self.done.add(id(node))
        p = dict(problem)
        stale = p.pop("_stale")
        sev = p.pop("severity")
        if stale and sev == "error" and self._guarded(p.get("name")):
            sev = "warning"
            p["message"] += " (inside a compat guard: hasattr / try-except / bpy.app.version, so not an error)"
        p["line"], p["col"] = getattr(node, "lineno", None), getattr(node, "col_offset", -1) + 1
        p["severity"] = sev
        self.diags.append(p)

    def _guarded(self, name):
        return any(g == "*" or (name is not None and name in g) for g in self.guards)

    def _check(self, node):
        self.typeof(node)
        self._emit(node, self.cache[id(node)][1])

    def visit_Attribute(self, node):
        self._check(node)
        self.generic_visit(node)

    def visit_Subscript(self, node):
        self._check(node)
        self.generic_visit(node)

    def visit_Call(self, node):
        self._check(node)
        self.generic_visit(node)

    def visit_Raise(self, node):
        e = node.exc
        name = e.func.id if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) else getattr(e, "id", None)
        if name == "SystemExit":
            self._emit(node, _problem("BLOCKED_OP", "raise SystemExit would end the worker process", "SystemExit",
                                      stale=False) | {"hint": BLOCKED_HINT})
        self.generic_visit(node)

    def visit_Assign(self, node):
        for t in node.targets:
            if isinstance(t, ast.Attribute):
                self._enum_assign(t, node.value)
        self.generic_visit(node)

    def _enum_assign(self, target, value):
        """`x.prop = 'LITERAL'` on a typed enum property (render.engine, light.type, ...)."""
        if self.ix is None or _lit(value) is None:
            return
        t = self.typeof(target.value)
        st = self._structs(t) if t else None
        if not st:
            return
        for s in st[0]:
            m = self.ix.member(s, target.attr)
            if m and m[0] == "E":
                items = list(self.ix.enum(m[1][1]) or [])
                if target.attr == "engine":
                    items += self.ix.data.get("render_engines", [])
                lit = _lit(value)
                if items and lit not in items:
                    hint = ENUM_HINTS.get(lit)
                    self._emit(value, _problem(
                        "STALE_API", f"'{lit}' is not a valid {s}.{target.attr} in Blender {self.ix.version} "
                        f"(valid: {', '.join(items[:12])})", lit, hint, _dym(lit, items),
                        severity="error" if hint else "warning"))
                return

    def _guard_names(self, test):
        names = set()
        for n in ast.walk(test):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "hasattr" and \
                    len(n.args) == 2 and _lit(n.args[1]):
                names.add(_lit(n.args[1]))
            elif isinstance(n, ast.Compare) and _lit(n.left) and any(isinstance(o, (ast.In, ast.NotIn))
                                                                     for o in n.ops):
                names.add(_lit(n.left))
            elif isinstance(n, ast.Attribute) and n.attr in ("version", "version_string", "version_file") and \
                    isinstance(n.value, ast.Attribute) and n.value.attr == "app":
                return "*"
        return frozenset(names) if names else None

    def _with_guard(self, g, nodes):
        if g:
            self.guards.append(g)
        for n in nodes:
            self.visit(n)
        if g:
            self.guards.pop()

    def visit_If(self, node):
        self.visit(node.test)
        g = self._guard_names(node.test)
        self._with_guard(g, node.body)
        self._with_guard(g, node.orelse)

    visit_While = visit_If

    def visit_IfExp(self, node):
        self.visit(node.test)
        g = self._guard_names(node.test)
        self._with_guard(g, [node.body, node.orelse])

    def visit_Try(self, node):
        caught = set()
        for h in node.handlers:
            if h.type is None:
                caught.add("BaseException")
            for e in (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type] if h.type else []):
                caught.add(e.id if isinstance(e, ast.Name) else getattr(e, "attr", ""))
        self._with_guard("*" if caught & _GUARD_EXC else None, node.body)
        for n in node.handlers + node.orelse + node.finalbody:
            self.visit(n)

    visit_TryStar = visit_Try

    def visit_With(self, node):
        g = None
        for item in node.items:
            c = item.context_expr
            if isinstance(c, ast.Call) and getattr(c.func, "attr", getattr(c.func, "id", "")) == "suppress":
                g = "*"
            self.visit(item)
        self._with_guard(g, node.body)

    def visit_Import(self, node):
        for a in node.names:
            self._module_check(node, a.name)

    def visit_ImportFrom(self, node):
        if node.module and not node.level:
            self._module_check(node, node.module)

    def _module_check(self, node, name):
        top = name.split(".")[0]
        if top in MODULE_HINTS and self.ix is not None and not self.ix.module(top):
            self._emit(node, _problem("STALE_API", f"module '{top}' does not exist in Blender {self.ix.version}",
                                      top, MODULE_HINTS[top]))


def lint(code, index=None):
    """L0 always; L1/L2 when an Index is given. Errors first by kind (BLOCKED_OP before STALE_API), then by line."""
    try:
        tree = ast.parse(code, "<run_python>", "exec")
    except SyntaxError as e:
        return {"errors": [{"code": "SYNTAX", "message": e.msg, "line": e.lineno, "col": e.offset,
                            "severity": "error"}], "warnings": []}
    v = _Lint(index, tree)
    v.visit(tree)
    errors = [d for d in v.diags if d["severity"] == "error"]
    warnings = [d for d in v.diags if d["severity"] == "warning"]
    for d in v.diags:
        d.pop("severity")
    errors.sort(key=lambda d: (d["code"] != "BLOCKED_OP", d["line"] or 0, d["col"] or 0))
    warnings.sort(key=lambda d: (d["line"] or 0, d["col"] or 0))
    return {"errors": errors, "warnings": warnings}


def runtime_hint(exc_type, message):
    """Map a runtime failure to a hint-table entry (S6 "hinted after failure"): a KeyError on a renamed socket, an
    AttributeError on a removed name, a missing operator, a removed module. Returns (name, hint) or (None, None)."""
    import re
    if exc_type == "KeyError":
        m = re.search(r'key "([^"]+)" not found', message) or re.search(r"'([^']+)'", message)
        if m:
            for table in SOCKET_HINTS.values():
                if m.group(1) in table:
                    return m.group(1), table[m.group(1)]
    if exc_type == "AttributeError":
        for m in re.finditer(r"'([A-Za-z_][\w]*)'", message):
            if m.group(1) in ATTR_HINTS:
                return m.group(1), ATTR_HINTS[m.group(1)]
        m = re.search(r"bpy\.ops\.([\w]+\.[\w]+)", message) or re.search(r"operator \"?([\w]+\.[\w]+)", message)
        if m and (m.group(1) in OP_HINTS or m.group(1).split(".")[0] + ".*" in OP_HINTS):
            return m.group(1), OP_HINTS.get(m.group(1)) or OP_HINTS[m.group(1).split(".")[0] + ".*"]
    if exc_type in ("ModuleNotFoundError", "ImportError"):
        for name, h in MODULE_HINTS.items():
            if f"'{name}'" in message:
                return name, h
    if exc_type in ("TypeError", "RuntimeError"):
        for lit, h in ENUM_HINTS.items():
            if f"'{lit}'" in message or f'"{lit}"' in message:
                return lit, h
        for node, h in NODE_HINTS.items():
            if node in message:
                return node, h
        for k, h in KWARG_HINTS.items():
            if f'"{k.split(":")[1]}"' in message or f"'{k.split(':')[1]}'" in message:
                return k.split(":")[1], h
    return None, None
