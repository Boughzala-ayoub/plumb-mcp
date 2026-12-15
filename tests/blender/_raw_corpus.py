"""Runs inside raw Blender 5.2.5 (no Plumb): each corpus snippet, and its modern equivalent, on a fresh load of
the reference scene. Results are rewritten after every step, so a snippet that kills the process leaves a record
with `started` and no `ok`.

blender --background --factory-startup --python _raw_corpus.py -- corpus.json scene.blend out.json [ID,ID]
"""
import contextlib
import io
import json
import os
import sys

import bpy

corpus, blend, out = sys.argv[sys.argv.index("--") + 1:][:3]
ids = set(sys.argv[sys.argv.index("--") + 4].split(",")) if len(sys.argv) > sys.argv.index("--") + 4 else None
res = {}


def save():
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(res, fh)


for s in json.load(open(corpus, encoding="utf-8"))["snippets"]:
    if ids and s["id"] not in ids:
        continue
    for which, src in (("code", s.get("code") or s.get("snippet")),
                       ("modern", s.get("modern") or s.get("modern_equivalent"))):
        if not src:
            continue
        bpy.ops.wm.open_mainfile(filepath=blend, load_ui=False)
        key = f"{s['id']}:{which}"
        res[key] = {"started": True}
        save()
        ns = {"__name__": "__raw__"}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                exec(compile(src, f"<{key}>", "exec"), ns)
            res[key]["ok"] = True
        except Exception as e:
            res[key].update(ok=False, exc=type(e).__name__, msg=str(e)[:300])
        if isinstance(ns.get("path"), str):
            res[key]["path_exists"] = os.path.exists(ns["path"])
        res[key]["filepath"] = bpy.data.filepath
        save()
