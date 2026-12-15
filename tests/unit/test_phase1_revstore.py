import json

import pytest

from plumb_mcp.manifest import PlumbError
from plumb_mcp.revstore import RevStore, fingerprint

pytestmark = pytest.mark.unit


def commit(store, tag, tool="scene_edit", allow_detached=False):
    rev = store.begin(allow_detached)
    store.snapshot_path(rev).write_text(f"blend {tag}")
    store.commit(rev, tool, {"objects": {tag: {}}, "datablocks": {}}, summary=tag)
    return rev


def files(root):
    return {p.relative_to(root).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_layout_and_linear_commits(tmp_path):
    s = RevStore(tmp_path / "scene.plumb")
    for d in ("revs", "geom", "tmp"):
        assert (s.root / d).is_dir()
    assert s.head_rev() is None and s.branch() == "main"
    r1, r2, r3 = (commit(s, t) for t in "abc")
    assert (r1, r2, r3) == ("r0001", "r0002", "r0003")
    assert s.refs == {"head": "main", "branches": {"main": "r0003"}}
    assert [e["parent"] for e in s.entries] == [None, "r0001", "r0002"]
    again = RevStore(s.root)  # everything is on disk
    assert again.head_rev() == "r0003" and again.manifest("r0002")["objects"] == {"b": {}}
    log = again.log()
    assert [r["rev"] for r in log["revs"]] == ["r0003", "r0002", "r0001"] and log["revs"][0]["snapshot"]


def test_rollback_keeps_later_revs_and_never_reuses_ids(tmp_path):
    s = RevStore(tmp_path / "x.plumb")
    r1, r2, r3 = (commit(s, t) for t in "abc")
    refs, rev, load = s.plan_checkout(r1, "rollback")
    assert (rev, load) == (r1, True)
    s.write_refs(refs)
    assert s.head_rev() == r1
    r4 = commit(s, "d")
    assert r4 == "r0004", "a commit after rollback must not reuse r0002/r0003"
    assert s.snapshot_path(r3).read_text() == "blend c"
    assert [r["rev"] for r in s.log()["revs"]] == ["r0004", "r0001"]
    assert [r["rev"] for r in s.log(all=True)["revs"]] == ["r0004", "r0003", "r0002", "r0001"]


def test_rollback_rejects_rev_off_branch_and_bad_mode(tmp_path):
    s = RevStore(tmp_path / "x.plumb")
    r1, r2 = commit(s, "a"), commit(s, "b")
    s.write_refs(s.plan_checkout(r1, "rollback")[0])
    commit(s, "c")
    with pytest.raises(PlumbError) as e:
        s.plan_checkout(r2, "rollback")
    assert e.value.code == "INVALID_ARGS" and "not on branch" in e.value.message
    with pytest.raises(PlumbError) as e:
        s.plan_checkout(r1, "reset")
    assert e.value.code == "INVALID_ARGS"
    with pytest.raises(PlumbError) as e:
        s.plan_checkout("r9999", "switch")
    assert e.value.code == "NOT_FOUND"


def test_new_branch_at_head_touches_only_refs(tmp_path):
    s = RevStore(tmp_path / "x.plumb")
    commit(s, "a"), commit(s, "b")
    before = files(s.root)
    refs, rev, load = s.plan_checkout("HEAD", "switch", new_branch="dark")
    assert load is False and rev == "r0002"
    s.write_refs(refs)
    after = files(s.root)
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    assert changed == {"refs.json"}
    assert json.loads((s.root / "refs.json").read_text()) == {"head": "dark",
                                                               "branches": {"dark": "r0002", "main": "r0002"}}
    r3 = commit(s, "c")
    assert s.refs["branches"] == {"dark": r3, "main": "r0002"} and s.by_rev[r3]["branch"] == "dark"


def test_switch_branch_and_detached_head(tmp_path):
    s = RevStore(tmp_path / "x.plumb")
    r1, r2 = commit(s, "a"), commit(s, "b")
    s.write_refs(s.plan_checkout("HEAD", "switch", new_branch="alt")[0])
    r3 = commit(s, "c")
    refs, rev, load = s.plan_checkout("main", "switch")
    assert (refs["head"], rev, load) == ("main", r2, True)
    s.write_refs(refs)
    refs, rev, load = s.plan_checkout(r1, "switch")
    s.write_refs(refs)
    assert s.branch() is None and s.head_rev() == r1
    with pytest.raises(PlumbError) as e:
        s.begin()
    assert e.value.code == "INVALID_ARGS" and "detached" in e.value.message
    r4 = commit(s, "ext", tool="external_change", allow_detached=True)
    assert s.refs["head"] == r4 and s.by_rev[r4]["parent"] == r1
    assert s.refs["branches"] == {"main": r2, "alt": r3}


@pytest.mark.parametrize("name", ["r0001", "HEAD", "", "bad name", "main"])
def test_bad_branch_names(tmp_path, name):
    s = RevStore(tmp_path / "x.plumb")
    commit(s, "a")
    with pytest.raises(PlumbError):
        s.plan_checkout("HEAD", "switch", new_branch=name)


def test_retention_prunes_old_snapshots_but_keeps_manifests(tmp_path):
    s = RevStore(tmp_path / "x.plumb", keep_snapshots=2)
    revs = [commit(s, t) for t in "abcdef"]
    have = [r for r in revs if s.snapshot_path(r).exists()]
    assert have == revs[-3:], "tip plus 2 behind it"
    assert s.manifest(revs[0])["objects"] == {"a": {}}
    assert not s.log(all=True)["revs"][-1]["snapshot"]
    with pytest.raises(PlumbError) as e:
        s.plan_checkout(revs[0], "rollback")
    assert e.value.code == "NOT_FOUND" and "pruned" in e.value.message
    # a branch tip is never pruned, however far behind main it falls
    s2 = RevStore(tmp_path / "y.plumb", keep_snapshots=1)
    commit(s2, "a")
    s2.write_refs(s2.plan_checkout("HEAD", "switch", new_branch="keep")[0])
    s2.write_refs(s2.plan_checkout("main", "switch")[0])
    for t in "bcde":
        commit(s2, t)
    assert s2.snapshot_path(s2.refs["branches"]["keep"]).exists()


def test_source_fingerprint(tmp_path):
    f = tmp_path / "scene.blend"
    f.write_bytes(b"x" * 100)
    s = RevStore(tmp_path / "scene.plumb")
    assert s.read_source() is None
    fp = fingerprint(f)
    s.write_source(fp, "r0001")
    got = s.read_source()
    assert got["size"] == 100 and got["rev"] == "r0001" and len(got["sha256"]) == 64
    assert "sha256" not in fingerprint(f, with_hash=False)
