"""B4 (external edits to the source .blend) and SP2 (`//` paths and linked libraries across snapshot reloads),
plus scene_save and the import paths."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from conftest import ok, run_blender

pytestmark = pytest.mark.blender

FIXTURE = r"""
import bpy, bmesh, os, sys
work = sys.argv[sys.argv.index("--") + 1]
os.makedirs(os.path.join(work, "lib"), exist_ok=True)
os.makedirs(os.path.join(work, "tex"), exist_ok=True)
def cube(name):
    me = bpy.data.meshes.new(name); bm = bmesh.new(); bmesh.ops.create_cube(bm, size=1); bm.to_mesh(me); bm.free()
    ob = bpy.data.objects.new(name, me); bpy.context.scene.collection.objects.link(ob); return ob
bpy.ops.wm.read_homefile(use_empty=True)
cube("LibCube")
bpy.ops.wm.save_as_mainfile(filepath=os.path.join(work, "lib", "lib.blend"))
bpy.ops.wm.read_homefile(use_empty=True)
img = bpy.data.images.new("checker.png", 16, 16)
img.filepath_raw = os.path.join(work, "tex", "checker.png"); img.file_format = "PNG"; img.save()
bpy.data.images.remove(img)
scene = os.path.join(work, "scene.blend")
bpy.ops.wm.save_as_mainfile(filepath=scene)  # so `//` has a base
img = bpy.data.images.load(os.path.join(work, "tex", "checker.png"))
img.filepath = bpy.path.relpath(img.filepath)
mat = bpy.data.materials.new("Tex")
mat.use_nodes = True
mat.node_tree.nodes.new("ShaderNodeTexImage").image = img
box = cube("Box"); box.data.materials.append(mat)
with bpy.data.libraries.load(os.path.join(work, "lib", "lib.blend"), link=True, relative=True) as (src, dst):
    dst.objects = ["LibCube"]
for ob in dst.objects:
    bpy.context.scene.collection.objects.link(ob)
bpy.ops.wm.save_as_mainfile(filepath=scene)
"""

EXTERNAL_EDIT = r"""
import bpy, sys
bpy.ops.wm.open_mainfile(filepath=sys.argv[-1])
ob = bpy.data.objects.new("Outside", None)
bpy.context.scene.collection.objects.link(ob)
bpy.ops.wm.save_mainfile()
"""

READBACK = r"""
import bpy, json, os, sys
bpy.ops.wm.open_mainfile(filepath=sys.argv[-1])
img, lib, libcube = bpy.data.images["checker.png"], bpy.data.libraries[0], bpy.data.objects.get("LibCube")
print("PATHS " + json.dumps({"image": img.filepath, "lib": lib.filepath,
      "image_exists": os.path.exists(bpy.path.abspath(img.filepath)),
      "lib_exists": os.path.exists(bpy.path.abspath(lib.filepath)),
      "libcube_verts": len(libcube.data.vertices) if libcube else 0,
      "box_x": round(bpy.data.objects["Box"].location.x, 6)}))
"""

LINKED = """
import bpy
img = bpy.data.images['checker.png']  # size loads the pixels from disk: [0, 0] if the path is broken
ob = bpy.data.objects['LibCube']
result = {'image_loads': list(img.size) == [16, 16], 'linked': ob.library is not None,
          'verts': len(ob.data.vertices), 'filepath': bpy.data.filepath}
"""


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def readback(blender_exe, path):
    out = run_blender(blender_exe, READBACK, path)
    return json.loads(next(l for l in out.splitlines() if l.startswith("PATHS "))[6:])


@pytest.fixture
def scene(tmp_path, blender_exe):
    run_blender(blender_exe, FIXTURE, tmp_path)
    return tmp_path / "scene.blend"


def check_paths_resolve(e):
    path = ok(e.scene_query("path"))["result"]
    rel = {x["name"]: x for x in path["relative_paths"]}
    assert rel["checker.png"]["exists"] and rel["checker.png"]["filepath"].startswith("//")
    assert rel["lib.blend"]["exists"]
    [lib] = ok(e.scene_query("libraries"))["result"]["libraries"]
    assert lib["exists"] and not lib["is_missing"] and lib["linked_ids"] >= 1
    assert ok(e.scene_query("missing_files"))["result"]["missing"] == []
    r = ok(e.exec_python(LINKED))["result"]
    linked = r["result"]
    assert linked["image_loads"] and linked["linked"] and linked["verts"] == 8 and not r["committed"]
    return path


def test_open_keeps_paths_and_libraries_across_reloads(fresh_engine, scene):
    h0, m0 = sha(scene), scene.stat().st_mtime_ns
    e = fresh_engine()
    r = ok(e.scene_open(str(scene)))["result"]
    assert r["rev"] == "r0001" and Path(r["repo_path"]) == scene.with_suffix(".plumb")
    assert r["counts"]["objects"] == 2 and "LibCube" in e.store.manifest("r0001")["objects"]
    path = check_paths_resolve(e)
    assert path["logical_path"] == str(scene)
    assert Path(path["snapshot_path"]) == scene.with_suffix(".plumb") / "revs" / "r0001.blend"
    ok(e.scene_edit([{"op": "transform", "names": ["Box"], "translate": [1, 0, 0]}]))
    ok(e.rev_checkout("r0001", "rollback"))  # snapshot reload
    check_paths_resolve(e)
    e.client.stop()  # respawn reload
    check_paths_resolve(e)
    assert (sha(scene), scene.stat().st_mtime_ns) == (h0, m0), "Plumb must never write the source on open/edit"


def test_external_edit_imports_new_revision(fresh_engine, scene, blender_exe):
    e = fresh_engine()
    ok(e.scene_open(str(scene)))
    ok(e.scene_edit([{"op": "transform", "names": ["Box"], "translate": [0, 1, 0]}]))
    e.close()
    run_blender(blender_exe, EXTERNAL_EDIT, scene)
    h1 = sha(scene)
    e2 = fresh_engine()
    r = ok(e2.scene_open(str(scene)))
    ext = r["result"]["external_change"]
    assert ext["imported_as"] == "r0003" and ext["previous_head"] == "r0002" and ext["diff_stats"]["added"] == 1
    assert r["rev"] == "r0003" and any("changed on disk" in w for w in r["warnings"])
    entry = e2.store.by_rev["r0003"]
    assert entry["tool"] == "external_change" and entry["parent"] == "r0002" and entry["branch"] == "main"
    m = e2.store.manifest("r0003")["objects"]
    assert "Outside" in m and m["Box"]["location"] == [0.0, 0.0, 0.0], "the disk file wins over Plumb's r0002"
    assert sha(scene) == h1, "importing the outside edit must not write the file"
    assert e2.store.read_source()["sha256"] == h1 and e2.store.read_source()["rev"] == "r0003"
    ok(e2.rev_checkout("r0002", "rollback"))  # the previous HEAD is one checkout away
    assert "Outside" not in e2.worker_call("manifest")["manifest"]["objects"]
    e2.close()
    e3 = fresh_engine()
    r = ok(e3.scene_open(str(scene)))
    assert "external_change" not in r["result"] and r["rev"] == "r0002" and len(e3.store.entries) == 3


def test_mtime_only_change_resumes_without_import(fresh_engine, scene):
    e = fresh_engine()
    ok(e.scene_open(str(scene)))
    e.close()
    st = scene.stat()
    os.utime(scene, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    e2 = fresh_engine()
    r = ok(e2.scene_open(str(scene)))
    assert "external_change" not in r["result"] and len(e2.store.entries) == 1
    assert e2.store.read_source()["mtime_ns"] == scene.stat().st_mtime_ns


def test_scene_save_restores_relative_paths(fresh_engine, scene, blender_exe, tmp_path):
    e = fresh_engine()
    ok(e.scene_open(str(scene)))
    ok(e.scene_edit([{"op": "transform", "names": ["Box"], "translate": [2, 0, 0]}]))
    r = ok(e.scene_save())["result"]
    assert r["format"] == "blend" and r["updated_source_fingerprint"]
    back = readback(blender_exe, scene)
    assert back["image"].replace("\\", "/") == "//tex/checker.png" and back["lib"].replace("\\", "/") == "//lib/lib.blend"
    assert back["image_exists"] and back["lib_exists"] and back["libcube_verts"] == 8 and back["box_x"] == 2.0
    other = tmp_path / "elsewhere" / "copy.blend"
    ok(e.scene_save(str(other)))
    back = readback(blender_exe, other)
    assert back["image_exists"] and back["lib_exists"] and back["libcube_verts"] == 8
    e.close()
    e2 = fresh_engine()
    assert "external_change" not in ok(e2.scene_open(str(scene)))["result"], "saving to the source updates source.json"


def test_export_and_import_round_trip(fresh_engine, tmp_path):
    e = fresh_engine()
    ok(e.scene_open(new=True))
    ok(e.scene_edit([{"op": "add", "kind": "cube", "name": "Crate", "dims": [1, 2, 0.5]},
                     {"op": "add", "kind": "uv_sphere", "name": "Ball", "location": [3, 0, 0]}]))
    for ext in ("glb", "obj", "stl"):
        r = ok(e.scene_save(str(tmp_path / f"out.{ext}")))["result"]
        assert r["format"] == ext and r["bytes"] > 0
    r = ok(e.scene_open(**{"import": str(tmp_path / "out.glb")}))
    assert r["result"]["counts"]["objects"] == 2 and r["result"]["blend_path"] is None
    ok(e.scene_open(new=True))
    r = ok(e.scene_edit([{"op": "import", "path": str(tmp_path / "out.obj"), "name": "Imported", "location": [0, 0, 5]},
                         {"op": "add", "kind": "cube", "name": "After"}]))
    res = r["result"]["results"][0]
    assert res["roots"] == ["Imported"] and len(res["objects"]) == 3
    objs = e.store.manifest(r["rev"])["objects"]
    assert objs["Imported"]["location"] == [0.0, 0.0, 5.0] and "After" in objs
    bad = e.scene_edit([{"op": "import", "path": str(tmp_path / "nope.glb")}])
    assert not bad["ok"] and bad["error"]["code"] == "NOT_FOUND"
