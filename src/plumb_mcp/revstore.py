"""The `<scene>.plumb/` revision repo (PLAN 3.3). Server side, stdlib only.

    refs.json    {"head": "main" | "r0005" (detached), "branches": {"main": "r0007"}}
    log.jsonl    one line per revision: rev, parent, branch, tool, args_digest, summary, diff_stats, ts
    source.json  fingerprint of the source .blend: path, size, mtime_ns, sha256, rev
    revs/rNNNN.blend + revs/rNNNN.json   snapshot (written by the worker) and manifest
    geom/, tmp/

Revision ids are global: the next id is max over every revision + 1, so a commit after a rollback never
reuses the id of a revision that is still addressable.
"""
import hashlib
import json
import os
import re
import time
from pathlib import Path

from .manifest import PlumbError, did_you_mean, not_found

REV_RE = re.compile(r"^r\d{4,}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _write_json(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def fingerprint(path, with_hash=True):
    st = os.stat(path)
    fp = {"path": str(Path(path).resolve()), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    if with_hash:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        fp["sha256"] = h.hexdigest()
    return fp


class RevStore:
    def __init__(self, root, keep_snapshots=None):
        self.root = Path(root)
        self.revs_dir = self.root / "revs"
        self.refs_path = self.root / "refs.json"
        self.log_path = self.root / "log.jsonl"
        self.source_path = self.root / "source.json"
        self.keep = keep_snapshots  # None = keep every snapshot (PLUMB_KEEP_SNAPSHOTS=all)
        self._manifests = {}
        if self.refs_path.exists():
            self.refs = json.loads(self.refs_path.read_text(encoding="utf-8"))
            lines = self.log_path.read_text(encoding="utf-8").splitlines() if self.log_path.exists() else []
            self.entries = [json.loads(l) for l in lines if l.strip()]
        else:
            for d in (self.revs_dir, self.root / "geom", self.root / "tmp"):
                d.mkdir(parents=True, exist_ok=True)
            self.refs = {"head": "main", "branches": {}}
            self.entries = []
            _write_json(self.refs_path, self.refs)
        self.by_rev = {e["rev"]: e for e in self.entries}

    @staticmethod
    def exists(root):
        return (Path(root) / "refs.json").exists()

    # ------------------------------------------------------------------ refs

    def branch(self):
        h = self.refs["head"]
        return None if REV_RE.match(h) else h

    def head_rev(self):
        h = self.refs["head"]
        return h if REV_RE.match(h) else self.refs["branches"].get(h)

    def write_refs(self, refs):
        _write_json(self.refs_path, refs)
        self.refs = refs

    def snapshot_path(self, rev):
        return self.revs_dir / f"{rev}.blend"

    def manifest(self, rev):
        if rev not in self._manifests:
            p = self.revs_dir / f"{rev}.json"
            if not p.exists():
                raise not_found("revision", rev, list(self.by_rev))
            self._manifests[rev] = json.loads(p.read_text(encoding="utf-8"))
        return self._manifests[rev]

    def resolve(self, target):
        if target in (None, "HEAD"):
            rev = self.head_rev()
            if rev is None:
                raise PlumbError("NOT_FOUND", "the repo has no revisions yet")
            return rev
        if target in self.refs["branches"]:
            return self.refs["branches"][target]
        if target in self.by_rev:
            return target
        raise not_found("revision or branch", target, [*self.refs["branches"], *self.by_rev])

    def ancestors(self, rev):
        while rev:
            yield rev
            rev = self.by_rev[rev]["parent"]

    # ------------------------------------------------------------------ commit

    def next_id(self):
        n = max((int(e["rev"][1:]) for e in self.entries), default=0)
        return f"r{n + 1:04d}"

    def begin(self, allow_detached=False):
        """Reserve the next revision id. The caller writes snapshot_path(rev), then calls commit(rev, ...).
        Order: snapshot, manifest, log line, refs, so a crash part way leaves HEAD where it was."""
        if self.branch() is None and not allow_detached:
            raise PlumbError("INVALID_ARGS", f"HEAD is detached at {self.refs['head']}; nothing was committed",
                             hint="rev_checkout(target='HEAD', mode='switch', new_branch='<name>') to keep working here")
        return self.next_id()

    def commit(self, rev, tool, manifest, summary="", diff_stats=None, args=None):
        branch, parent = self.branch(), self.head_rev()
        _write_json(self.revs_dir / f"{rev}.json", manifest)
        self._manifests[rev] = manifest
        digest = hashlib.blake2b(json.dumps(args, sort_keys=True, default=str).encode(), digest_size=8).hexdigest()
        entry = {"rev": rev, "parent": parent, "branch": branch, "tool": tool, "args_digest": digest,
                 "summary": summary, "diff_stats": diff_stats or {}, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
        self.entries.append(entry)
        self.by_rev[rev] = entry
        refs = {"head": self.refs["head"], "branches": dict(self.refs["branches"])}
        if branch is None:
            refs["head"] = rev
        else:
            refs["branches"][branch] = rev
        self.write_refs(refs)
        self.prune()
        return rev

    # ------------------------------------------------------------------ log / checkout

    def log(self, branch=None, all=False, limit=20):
        if all:
            revs = [e["rev"] for e in reversed(self.entries)]
        else:
            tip = self.resolve(branch) if branch else self.head_rev()
            revs = list(self.ancestors(tip)) if tip else []
        return {"head": self.refs["head"], "head_rev": self.head_rev(), "branches": dict(self.refs["branches"]),
                "revs": [{**self.by_rev[r], "snapshot": self.snapshot_path(r).exists()} for r in revs[:limit]]}

    def plan_checkout(self, target, mode, new_branch=None):
        """Validate a checkout. Returns (refs_after, rev, needs_load). Nothing is written: the engine loads
        the snapshot first and writes refs only after the load succeeded."""
        if mode not in ("rollback", "switch"):
            raise PlumbError("INVALID_ARGS", f"mode must be 'rollback' or 'switch', got {mode!r}")
        rev = self.resolve(target)
        refs = {"head": self.refs["head"], "branches": dict(self.refs["branches"])}
        if new_branch is not None:
            if not BRANCH_RE.match(new_branch) or REV_RE.match(new_branch) or new_branch == "HEAD":
                raise PlumbError("INVALID_ARGS", f"bad branch name {new_branch!r}",
                                 hint="letters, digits, '.', '_' and '-'; not of the form r0001")
            if new_branch in refs["branches"]:
                raise PlumbError("INVALID_ARGS", f"branch '{new_branch}' already exists")
            refs["branches"][new_branch] = rev
            refs["head"] = new_branch
        elif mode == "rollback":
            branch = self.branch()
            if branch is None:
                raise PlumbError("INVALID_ARGS", "rollback needs HEAD on a branch; HEAD is detached",
                                 hint="use mode='switch' with a branch name")
            if rev not in set(self.ancestors(refs["branches"][branch])):
                raise PlumbError("INVALID_ARGS", f"{rev} is not on branch '{branch}'",
                                 hint="mode='switch' moves HEAD to any revision without moving a branch tip",
                                 did_you_mean=did_you_mean(target, list(self.ancestors(refs["branches"][branch]))))
            refs["branches"][branch] = rev
        else:
            refs["head"] = target if target in refs["branches"] else rev
        needs_load = rev != self.head_rev()
        if needs_load and not self.snapshot_path(rev).exists():
            raise PlumbError("NOT_FOUND", f"the snapshot of {rev} was pruned (PLUMB_KEEP_SNAPSHOTS={self.keep})",
                             hint="its manifest is still available through rev_log and rev_diff")
        return refs, rev, needs_load

    # ------------------------------------------------------------------ source fingerprint, retention

    def read_source(self):
        return json.loads(self.source_path.read_text(encoding="utf-8")) if self.source_path.exists() else None

    def write_source(self, fp, rev):
        _write_json(self.source_path, {**fp, "rev": rev})

    def prune(self):
        """Delete snapshots more than `keep` commits behind every branch tip (tips and HEAD always stay).
        ponytail: walks every branch's ancestry on each commit, O(revisions); fine for thousands."""
        if self.keep is None:
            return []
        keep = {self.head_rev()}
        for tip in self.refs["branches"].values():
            for i, r in enumerate(self.ancestors(tip)):
                if i > self.keep:
                    break
                keep.add(r)
        pruned = []
        for e in self.entries:
            p = self.snapshot_path(e["rev"])
            if e["rev"] not in keep and p.exists():
                p.unlink()
                pruned.append(e["rev"])
        return pruned
