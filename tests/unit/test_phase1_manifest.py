import pytest

from plumb_mcp import manifest as M

pytestmark = pytest.mark.unit


def obj(**kw):
    base = {"type": "MESH", "data": "Cube", "location": [0, 0, 0], "rotation_deg": [0, 0, 0], "scale": [1, 1, 1],
            "matrix_world": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
            "aabb": [[-1, -1, -1], [1, 1, 1]], "tris": 12, "data_hash": "aa", "modifiers": [], "verts": 8}
    return {**base, **kw}


def man(objects=None, **blocks):
    return {"schema": 1, "objects": objects or {}, "datablocks": blocks}


def test_identical_manifests_diff_empty():
    a = man({"A": obj()}, materials={"M": "d1"})
    assert M.diff(a, a) == {}
    assert M.diff_stats({}) == {"added": 0, "removed": 0, "changed": 0, "datablocks": 0}


def test_added_removed_changed_and_implied_fields():
    a = man({"A": obj(), "B": obj()})
    moved = obj(location=[0, 1.2, 0], matrix_world=[[1, 0, 0, 0], [0, 1, 0, 1.2], [0, 0, 1, 0], [0, 0, 0, 1]],
                 aabb=[[-1, 0.2, -1], [1, 2.2, 1]])
    b = man({"A": moved, "C": obj()})
    d = M.diff(a, b)
    assert d["added"] == ["C"] and d["removed"] == ["B"]
    # matrix_world and aabb follow from location, so only location is reported
    assert d["changed"] == {"A": {"location": [[0, 0, 0], [0, 1.2, 0]]}}
    assert M.diff_stats(d) == {"added": 1, "removed": 1, "changed": 1, "datablocks": 0}


def test_shear_only_change_still_reports_matrix_world():
    sheared = obj(matrix_world=[[1, 0.5, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
    d = M.diff(man({"A": obj()}), man({"A": sheared}))
    assert set(d["changed"]["A"]) == {"matrix_world"}


def test_datablock_and_scene_digests():
    a = man({}, materials={"M": "1", "Old": "x"}, scenes={"Scene": "s1"})
    b = man({}, materials={"M": "2", "New": "y"}, scenes={"Scene": "s2"}, lights={"L": "z"})
    d = M.diff(a, b)
    assert d["datablocks"] == {"materials": {"added": ["New"], "removed": ["Old"], "changed": ["M"]},
                               "scenes": {"changed": ["Scene"]}, "lights": {"added": ["L"]}}
    assert M.diff_stats(d)["datablocks"] == 5


def test_truncation():
    a = man({f"O{i:03d}": obj() for i in range(30)})
    b = man({f"O{i:03d}": obj(data_hash="bb") for i in range(30)})
    d = M.diff(a, b, limit=10)
    assert d["truncated"] and len(d["changed"]) == 10 and d["changed_total"] == 30
    assert M.diff_stats(d)["changed"] == 30
    assert not M.diff(a, b, limit=None)["truncated"]


def test_counts():
    m = man({"A": obj(), "B": obj(), "C": obj(data="Other", tris=2), "Cam": obj(type="CAMERA", data="c", tris=0)},
            materials={"M": "1"})
    assert M.counts(m) == {"objects": 4, "meshes": 2, "materials": 1, "tris": 26}


def test_error_round_trip_and_did_you_mean():
    e = M.not_found("object", "Chiar", ["Chair", "Table", "Lamp"], op_index=2)
    d = e.to_dict()
    assert d["code"] == "NOT_FOUND" and d["did_you_mean"] == ["Chair"] and d["op_index"] == 2
    back = M.PlumbError.from_dict(d)
    assert back.code == "NOT_FOUND" and back.extra["did_you_mean"] == ["Chair"]

