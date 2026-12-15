"""Manifest diffing and the shared error type. Pure stdlib, runs on the server (3.11) and inside Blender (3.13).

The worker loads this file by path as `_plumb_shared.manifest` (PLAN 2.1), so it must import nothing from
plumb_mcp and use no syntax or stdlib API outside the 3.11..3.13 intersection.

Manifest schema 1 (built by worker/introspect.py):

    {"schema": 1, "blender": "5.2.5",
     "objects": {name: {"type", "data", "data_users", "local_scale", "geom_external", "parent", "parent_inverse",
                        "collections", "matrix_world", "location", "rotation_deg", "scale", "aabb", "verts", "faces",
                        "tris", "materials", "visible", "props", "vertex_groups", "modifiers", "constraints",
                        "data_hash"}},
     "datablocks": {"materials" | "node_groups" | "lights" | "cameras" | "worlds" | "scenes": {name: digest}}}

Floats are rounded in the worker, so equality here is exact.
"""
import difflib

SCHEMA = 1

# A changed object field is left out of the diff when a field that implies it changed too
# (a move changes matrix_world and aabb; reporting `location` is enough).
_IMPLIED_BY = {
    "matrix_world": ("location", "rotation_deg", "scale"),
    "aabb": ("location", "rotation_deg", "scale", "data_hash", "modifiers", "verts"),
    "local_scale": ("scale",),
}


class PlumbError(Exception):
    """An error with a PLAN 3.1 code. `extra` carries hint, did_you_mean, line, op_index, mutated, ..."""

    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra
        self.rolled_back_to = None

    def to_dict(self):
        return {"code": self.code, "message": self.message, **self.extra}

    @classmethod
    def from_dict(cls, d):
        d = dict(d)
        return cls(d.pop("code", "EXEC_ERROR"), d.pop("message", ""), **d)


def did_you_mean(name, choices, n=3):
    return difflib.get_close_matches(str(name), [str(c) for c in choices], n=n, cutoff=0.5)


def not_found(kind, name, choices, **extra):
    return PlumbError("NOT_FOUND", f"{kind} '{name}' not found", did_you_mean=did_you_mean(name, choices), **extra)


def diff(a, b, limit=200):
    """Diff manifest a -> b. Returns {} when nothing changed, else
    {"added", "removed", "changed": {obj: {field: [old, new]}}, "datablocks": {kind: {added, removed, changed}},
     "truncated", "changed_total"?}. `limit` caps the changed objects listed (None = no cap)."""
    ao, bo = (a or {}).get("objects", {}), (b or {}).get("objects", {})
    added = sorted(set(bo) - set(ao))
    removed = sorted(set(ao) - set(bo))
    changed = {}
    for name in sorted(set(ao) & set(bo)):
        x, y = ao[name], bo[name]
        fields = {k: [x.get(k), y.get(k)] for k in sorted(set(x) | set(y)) if x.get(k) != y.get(k)}
        for k, implied_by in _IMPLIED_BY.items():
            if k in fields and any(i in fields for i in implied_by):
                del fields[k]
        if fields:
            changed[name] = fields
    blocks = {}
    ad, bd = (a or {}).get("datablocks", {}), (b or {}).get("datablocks", {})
    for kind in sorted(set(ad) | set(bd)):
        x, y = ad.get(kind, {}), bd.get(kind, {})
        d = {"added": sorted(set(y) - set(x)), "removed": sorted(set(x) - set(y)),
             "changed": sorted(n for n in set(x) & set(y) if x[n] != y[n])}
        d = {k: v for k, v in d.items() if v}
        if d:
            blocks[kind] = d
    if not (added or removed or changed or blocks):
        return {}
    out = {"added": added, "removed": removed, "changed": changed, "datablocks": blocks, "truncated": False}
    if limit is not None and len(changed) > limit:
        out["changed"] = dict(list(changed.items())[:limit])
        out["truncated"] = True
        out["changed_total"] = len(changed)
    return out


def diff_stats(d):
    if not d:
        return {"added": 0, "removed": 0, "changed": 0, "datablocks": 0}
    return {"added": len(d["added"]), "removed": len(d["removed"]),
            "changed": d.get("changed_total", len(d["changed"])),
            "datablocks": sum(sum(len(v) for v in k.values()) for k in d["datablocks"].values())}


def counts(m):
    objs = m.get("objects", {})
    return {"objects": len(objs),
            "meshes": len({o["data"] for o in objs.values() if o["type"] == "MESH"}),
            "materials": len(m.get("datablocks", {}).get("materials", {})),
            "tris": sum(o.get("tris", 0) for o in objs.values())}
