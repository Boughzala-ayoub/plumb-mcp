"""Plumb environment check (doctor.json) and Phase 0 spikes (spikes.json).

    .venv\\Scripts\\python scripts\\doctor.py                 # environment + a real smoke op per wheel
    .venv\\Scripts\\python scripts\\doctor.py --spikes        # + SP1..SP14
    .venv\\Scripts\\python scripts\\doctor.py --spikes --only SP7,SP12

On Linux and macOS: .venv/bin/python scripts/doctor.py. The spikes are Phase 0's Windows + NVIDIA record and only run
there.

Scratch goes to .plumb_phase0/ (gitignored). The spike JSON is also copied to bench/results/phase0_spikes.json
so reviewers can audit PLAN.md "Phase 0 findings" against it. Every Blender runs with stdin=DEVNULL, a
Plumb-owned BLENDER_USER_RESOURCES, and is killed on timeout; the run ends by asserting zero orphans.
"""
import argparse
import ctypes
import importlib.metadata as md
import io
import json
import os
import pathlib
import platform
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from ctypes import wintypes

from plumb_mcp.paths import default_blender_path, plumb_home

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORK = ROOT / ".plumb_phase0"
PUBLISHED = ROOT / "bench" / "results" / "phase0_spikes.json"
BLENDER = pathlib.Path(os.environ.get("PLUMB_BLENDER") or default_blender_path())
USER_RES = WORK / "blender_user"
SPIKE_PY = ROOT / "scripts" / "spikes_blender.py"
OUR_BLENDERS = []  # every Blender PID this run started


def timed(fn, *a, **k):
    t = time.perf_counter()
    v = fn(*a, **k)
    return v, (time.perf_counter() - t) * 1000


def attempt(fn):
    try:
        return {"ok": True, "value": fn()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# --------------------------------------------------------------------------- Windows Job Object (spike only;
# Phase 1's src/plumb_mcp/winjob.py is written from what this proves)

class _IO(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _ExtLimit(ctypes.Structure):
    _fields_ = [("Basic", _BasicLimit), ("Io", _IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("PeriodUser", ctypes.c_int64), ("PeriodKernel", ctypes.c_int64), ("PageFaults", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD), ("ActiveProcesses", wintypes.DWORD),
                ("TerminatedProcesses", wintypes.DWORD)]


class _AccountingIO(ctypes.Structure):
    _fields_ = [("Basic", _Accounting), ("Io", _IO)]


class Job:
    KILL_ON_CLOSE, PROCESS_MEMORY = 0x2000, 0x100

    def __init__(self, mem_mb=None):
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.CreateJobObjectW.restype = wintypes.HANDLE
        self.h = self.k32.CreateJobObjectW(None, None)
        info = _ExtLimit()
        info.Basic.LimitFlags = self.KILL_ON_CLOSE | (self.PROCESS_MEMORY if mem_mb else 0)
        info.ProcessMemoryLimit = int(mem_mb or 0) * 2**20
        if not self.k32.SetInformationJobObject(wintypes.HANDLE(self.h), 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())

    def assign(self, popen):
        if not self.k32.AssignProcessToJobObject(wintypes.HANDLE(self.h), wintypes.HANDLE(int(popen._handle))):
            raise ctypes.WinError(ctypes.get_last_error())

    def stats(self):
        ext, acc = _ExtLimit(), _AccountingIO()
        self.k32.QueryInformationJobObject(wintypes.HANDLE(self.h), 9, ctypes.byref(ext), ctypes.sizeof(ext), None)
        self.k32.QueryInformationJobObject(wintypes.HANDLE(self.h), 8, ctypes.byref(acc), ctypes.sizeof(acc), None)
        return {"peak_process_commit_mb": round(ext.PeakProcessMemoryUsed / 2**20, 1),
                "peak_job_commit_mb": round(ext.PeakJobMemoryUsed / 2**20, 1),
                "cpu_user_s": acc.Basic.TotalUserTime / 1e7, "cpu_kernel_s": acc.Basic.TotalKernelTime / 1e7,
                "io_write_bytes": acc.Io.WriteBytes, "io_read_bytes": acc.Io.ReadBytes,
                "processes_total": acc.Basic.TotalProcesses}

    def close(self):
        self.k32.CloseHandle(wintypes.HANDLE(self.h))


# --------------------------------------------------------------------------- Blender runner

def blender_env():
    return {**os.environ, "BLENDER_USER_RESOURCES": str(USER_RES)}


def blender_popen(args, job=None):
    p = subprocess.Popen([str(BLENDER), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=blender_env(), text=True, encoding="utf-8", errors="replace")
    OUR_BLENDERS.append(p.pid)
    if job:
        job.assign(p)
    return p


def run_spike(name, *args, timeout=900, job=None):
    work = WORK / name.lower()
    p = blender_popen(["--background", "--factory-startup", "--python-exit-code", "1",
                       "--python", str(SPIKE_PY), "--", name, str(work), *map(str, args)], job=job)
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, _ = p.communicate()
        return {"ok": False, "error": f"timeout after {timeout} s", "tail": out[-1500:]}
    for line in out.splitlines():
        if line.startswith("SPIKE_RESULT "):
            return json.loads(line[len("SPIKE_RESULT "):])
    return {"ok": False, "error": f"no SPIKE_RESULT (exit {p.returncode})", "tail": out[-1500:]}


# --------------------------------------------------------------------------- doctor

def wheel_smoke():
    import numpy as np
    r = {}

    def check(pkg, fn):
        try:
            r[pkg] = {"version": md.version(pkg), **attempt(fn)}
        except md.PackageNotFoundError:
            r[pkg] = {"version": None, "ok": False, "error": "not installed"}

    check("numpy", lambda: float((np.eye(3) @ np.arange(3.0)).sum()))

    def scipy_op():
        from scipy.spatial import cKDTree
        return float(cKDTree(np.random.default_rng(0).random((1000, 3))).query([0.5, 0.5, 0.5])[0])
    check("scipy", scipy_op)

    def trimesh_op():
        import trimesh
        b = trimesh.creation.box()
        return {"volume": float(b.volume), "watertight": bool(b.is_watertight)}
    check("trimesh", trimesh_op)

    def embree_op():
        import trimesh
        import trimesh.ray.ray_pyembree  # noqa: F401  (raises if embreex is broken)
        m = trimesh.creation.box()
        engine = type(m.ray).__module__
        assert trimesh.ray.has_embree and engine == "trimesh.ray.ray_pyembree", f"ray engine is {engine}"
        hit = m.ray.intersects_first([[0, 0, 5]], [[0, 0, -1]])
        assert hit[0] >= 0
        return {"has_embree": True, "engine": engine, "face_hit": int(hit[0])}
    check("embreex", embree_op)
    if r["embreex"]["version"] is None:  # broken is an error, absent is not
        r["embreex"].update(ok=True, optional="not installed: contact sheets use trimesh's slower ray caster")

    def manifold_op():
        import manifold3d as m3
        return float(m3.Manifold.cube((1, 1, 1)).volume())
    check("manifold3d", manifold_op)

    def fs_op():
        import fast_simplification
        import trimesh
        s = trimesh.creation.icosphere(4)
        v, f = fast_simplification.simplify(s.vertices, s.faces, target_reduction=0.9)
        return {"faces_in": len(s.faces), "faces_out": len(f)}
    check("fast-simplification", fs_op)

    def xatlas_op():
        import trimesh
        import xatlas
        s = trimesh.creation.icosphere(2)
        vmap, idx, uvs = xatlas.parametrize(s.vertices, s.faces)
        assert 0 <= uvs.min() and uvs.max() <= 1
        return {"uv_verts": len(uvs)}
    check("xatlas", xatlas_op)

    def rtree_op():
        from rtree import index
        ix = index.Index()
        ix.insert(1, (0, 0, 1, 1))
        return list(ix.intersection((0.5, 0.5, 0.6, 0.6)))
    check("rtree", rtree_op)

    def psutil_op():
        import psutil
        return round(psutil.Process().memory_info().rss / 2**20, 1)
    check("psutil", psutil_op)

    def nvml_op():
        import pynvml
        pynvml.nvmlInit()
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        return {"gpu": pynvml.nvmlDeviceGetName(h), "total_mb": mem.total // 2**20, "used_mb": mem.used // 2**20,
                "driver": pynvml.nvmlSystemGetDriverVersion()}
    check("nvidia-ml-py", nvml_op)
    if not r["nvidia-ml-py"]["ok"]:
        r["nvidia-ml-py"].update(ok=True, optional="no NVIDIA GPU or driver: Cycles renders on "
                                                   + ("Metal" if sys.platform == "darwin" else "CPU"))

    def pil_op():
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(buf, "PNG")
        return len(buf.getvalue())
    check("pillow", pil_op)

    def mpl_op():
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import font_manager
        fig = plt.figure()
        plt.bar([0, 1], [1, 2])
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        dejavu = font_manager.findfont("DejaVu Sans")
        return {"png_bytes": len(buf.getvalue()), "dejavu": dejavu, "dejavu_exists": os.path.exists(dejavu)}
    check("matplotlib", mpl_op)

    def ffmpeg_op():
        import imageio_ffmpeg
        out = WORK / "ffmpeg_smoke.mp4"
        w = imageio_ffmpeg.write_frames(str(out), (64, 64), fps=10, macro_block_size=16)
        w.send(None)
        for i in range(10):
            w.send(np.full((64, 64, 3), i * 20, np.uint8).tobytes())
        w.close()
        frames, secs = imageio_ffmpeg.count_frames_and_secs(str(out))
        return {"exe": imageio_ffmpeg.get_ffmpeg_exe(), "ffmpeg": imageio_ffmpeg.get_ffmpeg_version(),
                "frames": frames, "secs": secs}
    check("imageio-ffmpeg", ffmpeg_op)

    def mcp_op():
        from mcp.server.fastmcp import FastMCP
        FastMCP("doctor")
        assert md.version("mcp") == "1.30.0"
        return "FastMCP ok"
    check("mcp", mcp_op)
    check("pytest", lambda: __import__("pytest").__version__)
    return r


def lts_check(banner):
    # www.blender.org/download/lts/ answers 403 to scripted clients, so read the developer release notes.
    url = "https://developer.blender.org/docs/release_notes/5.2/"
    r = {"banner_says_lts": " LTS " in f" {banner} ", "source": url}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
        r["release_notes_title_says_lts"] = "Blender 5.2 LTS Release Notes" in html
    except Exception as e:
        r["release_notes_error"] = f"{type(e).__name__}: {e}"
    return r


def doctor():
    WORK.mkdir(exist_ok=True)
    d = {"python": sys.version, "platform": platform.platform(), "venv": sys.prefix}
    d["blender"] = {"exe": str(BLENDER), "exists": BLENDER.exists()}
    pin = next(iter(sorted((plumb_home() / "blender").glob("blender-5.2.5-*.json"))), None)  # setup's SHA-256 record
    if pin and BLENDER == default_blender_path():
        d["blender"]["pin"] = json.loads(pin.read_text(encoding="utf-8-sig"))
    v = attempt(lambda: subprocess.run([str(BLENDER), "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                       text=True, timeout=120, env=blender_env()))
    banner = v["value"].stdout.splitlines()[0] if v["ok"] and v["value"].stdout else ""
    if not banner:
        d["blender"]["error"] = v["value"].stderr[-1000:] if v["ok"] else v["error"]
    d["blender"]["banner"] = banner
    d["blender"]["lts"] = lts_check(banner)
    d["wheels"] = wheel_smoke()
    d["ok"] = d["blender"]["exists"] and "5.2.5" in banner and all(w["ok"] for w in d["wheels"].values())
    (WORK / "doctor.json").write_text(json.dumps(d, indent=2, default=repr))
    return d


# --------------------------------------------------------------------------- native spikes

def sp6_embree():
    import numpy as np
    import trimesh
    parts = [trimesh.creation.icosphere(6)] + [trimesh.creation.icosphere(5, 0.5).apply_translation((x, 0, 0)) for x in (2, -2)]
    m = trimesh.util.concatenate(parts)
    assert type(m.ray).__module__ == "trimesh.ray.ray_pyembree"
    n = 512
    lo, hi = m.bounds
    span = (hi - lo).max() * 0.6
    c = m.bounds.mean(axis=0)
    u = np.linspace(-span, span, n)
    gu, gv = [a.ravel() for a in np.meshgrid(u, u)]
    views = {"front": (1, 0, 2, [0, -1, 0]), "right": (1, 1, 2, [1, 0, 0]), "top": (0, 1, 2, [0, 0, 1]),
             "iso": None}
    total, per, hits = 0.0, {}, {}
    for name, spec in views.items():
        if spec is None:
            d = np.array([-1, 1, -1]) / np.sqrt(3)
            a = np.cross(d, [0, 0, 1]); a /= np.linalg.norm(a)
            b = np.cross(a, d)
            origins = c - d * 10 + gu[:, None] * a + gv[:, None] * b
            dirs = np.tile(d, (len(gu), 1))
        else:
            i, j, k, back = spec
            dirn = -np.array(back, float)
            origins = np.tile(c - dirn * 10, (len(gu), 1)).astype(float)
            axes = [ax for ax in range(3) if dirn[ax] == 0]
            origins[:, axes[0]] += gu
            origins[:, axes[1]] += gv
            dirs = np.tile(dirn, (len(gu), 1))
        (locs, ray_idx, tri_idx), ms = timed(m.ray.intersects_location, origins, dirs, multiple_hits=False)
        per[name] = round(ms, 1)
        hits[name] = int(len(ray_idx))
        total += ms
    return {"tris": len(m.faces), "rays_per_view": n * n, "ms_per_view": per, "hits_per_view": hits,
            "total_ms_4_views": round(total, 1), "engine": type(m.ray).__module__}


def sp7_refused_connect(n=10):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed after this block

    def connect_ms(host):
        # exactly upstream's blmcp.tools_helpers.connection.send_code: AF_INET socket, 300 s timeout, connect()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(300.0)
            t = time.perf_counter()
            try:
                sock.connect((host, port))
                res = "connected"
            except ConnectionRefusedError:
                res = "refused"
            return (time.perf_counter() - t) * 1000, res

    r = {"port": port}
    for host in ("127.0.0.1", "localhost"):
        samples = [connect_ms(host) for _ in range(n)]
        ms = [s[0] for s in samples]
        r[host] = {"median_ms": round(statistics.median(ms), 1), "min_ms": round(min(ms), 1),
                   "max_ms": round(max(ms), 1), "outcomes": sorted({s[1] for s in samples})}
    r["getaddrinfo_localhost_AF_INET"] = sorted({a[4][0] for a in socket.getaddrinfo("localhost", port, socket.AF_INET)})
    r["getaddrinfo_localhost_any"] = [a[4][0] for a in socket.getaddrinfo("localhost", port)]
    return r


def sp8_manifold_api():
    import manifold3d as m3
    import numpy as np
    import trimesh
    r = {"version": md.version("manifold3d"),
         "module": sorted(n for n in dir(m3) if not n.startswith("_")),
         "Manifold": sorted(n for n in dir(m3.Manifold) if not n.startswith("_")),
         "CrossSection": sorted(n for n in dir(m3.CrossSection) if not n.startswith("_")),
         "Mesh": sorted(n for n in dir(m3.Mesh) if not n.startswith("_"))}
    box = trimesh.creation.box()

    def from_arrays(tm):
        return m3.Manifold(m3.Mesh(vert_properties=np.asarray(tm.vertices, np.float32),
                                   tri_verts=np.asarray(tm.faces, np.uint32)))
    calls = {}
    calls["Manifold(Mesh(vert_properties=f32[n,3], tri_verts=u32[m,3])).volume()"] = attempt(lambda: from_arrays(box).volume())
    a = from_arrays(box)
    b = from_arrays(box.copy().apply_translation((0.5, 0, 0)))
    far = from_arrays(box.copy().apply_translation((1.3, 0, 0)))
    calls["status() on closed box"] = attempt(lambda: str(a.status()))
    open_box = trimesh.Trimesh(box.vertices, box.faces[:-2], process=False)
    calls["status() on open box"] = attempt(lambda: str(from_arrays(open_box).status()))
    calls["(a ^ b).volume()  [intersection, expect 0.5]"] = attempt(lambda: (a ^ b).volume())
    calls["Manifold.batch_boolean([a, b], OpType.Intersect).volume()"] = attempt(
        lambda: m3.Manifold.batch_boolean([a, b], m3.OpType.Intersect).volume())
    calls["(a + b).volume()  [union, expect 1.5]"] = attempt(lambda: (a + b).volume())
    calls["a.min_gap(far, 1.0)  [expect 0.3]"] = attempt(lambda: a.min_gap(far, 1.0))
    calls["a.min_gap(far, 0.1)  [beyond search length]"] = attempt(lambda: a.min_gap(far, 0.1))
    calls["a.min_gap(b, 1.0)  [overlapping]"] = attempt(lambda: a.min_gap(b, 1.0))
    sq = [[0, 0], [1, 0], [1, 1], [0, 1]]
    sq2 = [[0.5, 0], [1.5, 0], [1.5, 1], [0.5, 1]]
    calls["CrossSection([poly]).area()"] = attempt(lambda: m3.CrossSection([sq]).area())
    calls["CrossSection.batch_boolean([s1, s2], OpType.Add).area()  [expect 1.5]"] = attempt(
        lambda: m3.CrossSection.batch_boolean([m3.CrossSection([sq]), m3.CrossSection([sq2])], m3.OpType.Add).area())
    calls["(s1 + s2).area()"] = attempt(lambda: (m3.CrossSection([sq]) + m3.CrossSection([sq2])).area())
    tri = lambda o: [[o, 0], [o + 1, 0], [o, 1]]  # noqa: E731
    calls["CrossSection([tri, tri]).area()  [positive rule = union of CCW tris, expect 0.875]"] = attempt(
        lambda: m3.CrossSection([tri(0), tri(0.5)]).area())
    calls["CrossSection.non_zero([tri, tri]).area()  [expect 0.875]"] = attempt(
        lambda: m3.CrossSection.non_zero([tri(0), tri(0.5)]).area())
    calls["CrossSection([CW tri]).area()  [positive rule drops CW, expect 0]"] = attempt(
        lambda: m3.CrossSection([tri(0)[::-1]]).area())

    def uv_union(stack):
        # 200x200 quad grid over [0,1]^2 = 80,000 UV tris with no overlap; stacked twice -> overlap ratio 0.5.
        g = np.linspace(0, 1, 201)
        P = np.stack(np.meshgrid(g, g), -1).reshape(-1, 2)
        k = (np.arange(200)[:, None] * 201 + np.arange(200)[None, :]).ravel()
        T = np.concatenate([np.stack([k, k + 1, k + 202], 1), np.stack([k, k + 202, k + 201], 1)])
        t = np.concatenate([P[T]] * stack)
        area2 = (t[:, 1, 0] - t[:, 0, 0]) * (t[:, 2, 1] - t[:, 0, 1]) - (t[:, 2, 0] - t[:, 0, 0]) * (t[:, 1, 1] - t[:, 0, 1])
        t[area2 < 0] = t[area2 < 0][:, ::-1]  # normalise to CCW so the positive rule is a plain union
        tsum = 0.5 * np.abs(area2).sum()
        cs, ms = timed(m3.CrossSection, list(t))
        union = cs.area()
        return {"tris": len(t), "sum_area": float(tsum), "union_area": float(union),
                "overlap_ratio": round(float((tsum - union) / tsum), 6), "union_ms": round(ms, 1)}
    calls["UV overlap: 80,000-tri grid, no overlap (expect 0)"] = attempt(lambda: uv_union(1))
    calls["UV overlap: same grid stacked twice, 160,000 tris (expect 0.5)"] = attempt(lambda: uv_union(2))

    calls["Manifold.to_mesh().tri_verts.shape"] = attempt(lambda: list(np.asarray(a.to_mesh().tri_verts).shape))
    r["calls"] = calls
    return r


def sp12_hole_fill():
    """Directed half-edge hole filler on a damaged ~330k-tri closed 'statue', before and after decimation."""
    import fast_simplification
    import manifold3d as m3
    import numpy as np
    import trimesh

    def edge_stats(F):
        d = np.concatenate([F[:, [0, 1]], F[:, [1, 2]], F[:, [2, 0]]])
        _, cnt = np.unique(np.sort(d, axis=1), axis=0, return_counts=True)
        _, dcnt = np.unique(d, axis=0, return_counts=True)
        return {"boundary_edges": int((cnt == 1).sum()), "nonmanifold_edges": int((cnt > 2).sum()),
                "duplicate_half_edges": int((dcnt > 1).sum())}

    def certify(V, F):
        # SP8: manifold3d 4.0 raises ManifoldError on non-manifold input instead of returning a status
        try:
            m = m3.Manifold(m3.Mesh(vert_properties=np.asarray(V, np.float32), tri_verts=np.asarray(F, np.uint32)))
            return str(m.status()) + f", genus {m.genus()}"
        except m3.ManifoldError as e:
            return f"ManifoldError: {e}"

    def fill_holes(V, F):
        """Boundary half-edges have no twin. The next boundary half-edge after h=(a->b) is found by rotating
        around b through the faces of h's own fan, so holes that touch at one vertex stay separate loops.
        Loops of 3 get one triangle; longer loops get a fan around a new centroid vertex."""
        F = np.asarray(F, np.int64)
        src, dst = F.reshape(-1), F[:, [1, 2, 0]].reshape(-1)
        nv = int(F.max()) + 1
        key = src * nv + dst
        order = np.argsort(key)
        skey = key[order]
        tkey = dst * nv + src
        pos = np.minimum(np.searchsorted(skey, tkey), len(skey) - 1)
        twin = np.where(skey[pos] == tkey, order[pos], -1)
        nxt = lambda h: h - h % 3 + (h % 3 + 1) % 3  # noqa: E731
        seen = np.zeros(len(src), bool)
        loops, broken = [], 0
        for h0 in np.flatnonzero(twin < 0):
            if seen[h0]:
                continue
            loop, h = [], h0
            while True:
                seen[h] = True
                loop.append(h)
                g = nxt(h)
                while twin[g] >= 0:
                    g = nxt(twin[g])
                h = g
                if h == h0:
                    break
                if seen[h]:
                    broken += 1
                    break
            loops.append(loop)

        def simple_cycles(walk):
            # Two holes that touch at one vertex come out of the walk as one figure-8 that visits the
            # vertex twice. Split the closed walk wherever it returns to a vertex, so each hole is its own loop.
            out, stack, at = [], [], {}
            for h in walk:
                at.setdefault(int(src[h]), len(stack))
                stack.append(h)
                d = int(dst[h])
                if d in at:
                    i = at[d]
                    cyc = stack[i:]
                    del stack[i:]
                    for hh in cyc:
                        if at.get(int(src[hh]), -1) >= i:
                            del at[int(src[hh])]
                    out.append(cyc)
            return out
        walks = len(loops)
        loops = [c for w in loops for c in simple_cycles(w)]
        newV, newF = [V], [F]
        nextv = len(V)
        for loop in loops:
            u, w = src[loop], dst[loop]  # boundary half-edges u->w; fill faces use w->u
            if len(loop) == 3:
                newF.append(np.array([[u[2], u[1], u[0]]]))
            else:
                newV.append(V[u].mean(axis=0, keepdims=True))
                newF.append(np.column_stack([w, u, np.full(len(u), nextv)]))
                nextv += 1
        sizes = [len(l) for l in loops]
        return (np.vstack(newV), np.vstack(newF),
                {"walks": walks, "loops": len(loops), "broken_loops": broken, "loop_size_max": max(sizes, default=0),
                 "loops_of_3": sum(1 for s in sizes if s == 3)})

    rng = np.random.default_rng(12)
    s = trimesh.creation.icosphere(subdivisions=7)
    V = s.vertices * (1 + 0.15 * np.sin(3 * s.vertices[:, [0]]) * np.cos(2 * s.vertices[:, [1]])
                      + 0.1 * np.sin(5 * s.vertices[:, [2]]))
    F = s.faces.copy()
    r = {"input": {"tris": len(F), **edge_stats(F), "manifold3d": certify(V, F)}}

    # damage: 40 multi-face holes (a face plus its neighbours' neighbours) and one pinch pair
    tm = trimesh.Trimesh(V, F, process=False)
    adj = tm.face_neighborhood
    nbr = [[] for _ in range(len(F))]
    for a_, b_ in adj:
        nbr[a_].append(b_)
        nbr[b_].append(a_)
    kill = set()
    for seed in rng.choice(len(F), 40, replace=False):
        ring = {seed, *nbr[seed]}
        for f in list(ring):
            ring.update(nbr[f])
        kill |= ring
    # pinch: two faces of one vertex fan that share only that vertex (holes touching at a single vertex)
    v = int(F[rng.integers(len(F))][0])
    fan = [f for f in np.flatnonzero((F == v).any(axis=1)) if f not in kill and not any(n in kill for n in nbr[f])]
    fan_sorted = sorted(fan, key=lambda f: np.arctan2(*(V[F[f]].mean(0) - V[v])[:2]))
    pinch = [fan_sorted[0], fan_sorted[len(fan_sorted) // 2]]
    kill |= set(pinch)
    keep = np.ones(len(F), bool)
    keep[list(kill)] = False
    Fd = F[keep]
    r["damaged"] = {"tris": len(Fd), "deleted": int((~keep).sum()), "deleted_pct": round(100 * (~keep).mean(), 2),
                    "pinch_vertex_fan": len(fan_sorted), **edge_stats(Fd), "manifold3d": certify(V, Fd)}

    (Vf, Ff, info), ms = timed(fill_holes, V, Fd)
    r["filled"] = {"ms": round(ms, 1), **info, "tris": len(Ff), **edge_stats(Ff), "manifold3d": certify(Vf, Ff)}

    def decimate(V_, F_, target=20000):
        return fast_simplification.simplify(np.asarray(V_, np.float32), np.asarray(F_, np.int32),
                                            target_reduction=1 - target / len(F_))
    (Vs, Fs), ms = timed(decimate, Vf, Ff)
    r["filled_then_decimated"] = {"ms": round(ms, 1), "tris": len(Fs), **edge_stats(Fs), "manifold3d": certify(Vs, Fs)}
    (Vs2, Fs2), ms = timed(decimate, V, Fd)
    st = {"ms": round(ms, 1), "tris": len(Fs2), **edge_stats(Fs2), "manifold3d": certify(Vs2, Fs2)}
    (Vs3, Fs3, info3), ms3 = timed(fill_holes, Vs2, Fs2)
    st["then_filled"] = {"ms": round(ms3, 1), **info3, **edge_stats(Fs3), "manifold3d": certify(Vs3, Fs3)}
    r["decimated_damaged_then_filled"] = st
    return r


# --------------------------------------------------------------------------- Blender-side orchestration

def sp2():
    fx = run_spike("SP2_fixture", timeout=180)
    if not fx.get("ok"):
        return fx
    work = WORK / "sp2_loop"
    work.mkdir(parents=True, exist_ok=True)
    port_file = work / "port.txt"
    port_file.unlink(missing_ok=True)
    p = blender_popen(["--background", "--factory-startup", "--python", str(SPIKE_PY), "--",
                       "SP2_loop", str(work), str(port_file)])
    deadline = time.time() + 60
    while not port_file.exists() or not port_file.read_text().strip():
        assert p.poll() is None and time.time() < deadline, "SP2 loop Blender died or never bound"
        time.sleep(0.1)
    port = int(port_file.read_text())
    scene = fx["scene"]
    revs = pathlib.Path(scene).parent / "scene.plumb" / "revs"
    steps = [("ping", {}), ("open", {"path": scene}),
             ("snapshot", {"path": str(revs / "r0001.blend"), "remap": True}),
             ("snapshot", {"path": str(revs / "r0001_noremap.blend"), "remap": False}),
             ("open", {"path": str(revs / "r0001.blend")}), ("ping", {}),
             # scene_save from a reloaded snapshot back next to the source: // paths must come back as //tex
             ("snapshot", {"path": str(pathlib.Path(scene).with_name("scene_saved.blend")), "remap": True}),
             ("open", {"path": str(revs / "r0001_noremap.blend")}), ("ping", {}),
             ("open", {"path": str(pathlib.Path(scene).with_name("scene_saved.blend"))}),
             ("open", {"path": scene}), ("paths", {})]
    revs.mkdir(parents=True, exist_ok=True)
    log = []
    with socket.create_connection(("127.0.0.1", port), timeout=120) as c:
        f = c.makefile("r", encoding="utf-8")
        for m, a in steps:
            t = time.perf_counter()
            c.sendall((json.dumps({"method": m, "args": a}) + "\n").encode())
            resp = json.loads(f.readline())
            log.append({"req": m, "args": {k: (pathlib.Path(v).name if k == "path" else v) for k, v in a.items()},
                        "rtt_ms": round((time.perf_counter() - t) * 1000, 1), **resp})
        c.sendall(b'{"method": "quit"}\n')
        f.readline()
    p.wait(timeout=60)
    return {"ok": all(s["ok"] for s in log), "fixture": fx, "steps": log}


def sp5_sp9():
    import pynvml
    pynvml.nvmlInit()
    gpu = pynvml.nvmlDeviceGetHandleByIndex(0)
    used = lambda: pynvml.nvmlDeviceGetMemoryInfo(gpu).used / 2**20  # noqa: E731
    r = {}
    for dev in ("OPTIX", "CPU"):
        job = Job(mem_mb=3072)
        base, peak, stop = used(), [0.0], threading.Event()

        def sample():
            while not stop.is_set():
                peak[0] = max(peak[0], used())
                time.sleep(0.1)
        th = threading.Thread(target=sample, daemon=True)
        th.start()
        t = time.perf_counter()
        res = run_spike("SP5", dev if dev != "CPU" else "NONE", job=job, timeout=900)
        stop.set()
        th.join()
        r[dev] = {**res, "wall_s": round(time.perf_counter() - t, 1), "vram_baseline_mb": round(base),
                  "vram_peak_delta_mb": round(peak[0] - base), "job": job.stats(), "job_cap_mb": 3072}
        job.close()
    # SP9: the cap bites, and closing the job kills its processes
    job = Job(mem_mb=1024)
    r["cap_1024mb_alloc_1500mb"] = {**run_spike("ALLOC", 1500, job=job, timeout=120), "job": job.stats()}
    job.close()
    job = Job(mem_mb=1024)
    r["cap_1024mb_alloc_300mb"] = run_spike("ALLOC", 300, job=job, timeout=120)
    job.close()
    job = Job()
    p = blender_popen(["--background", "--factory-startup", "--python-expr", "import time; time.sleep(120)"], job=job)
    time.sleep(3)
    t = time.perf_counter()
    job.close()
    try:
        p.wait(timeout=10)
        r["kill_on_job_close"] = {"exited": True, "ms": round((time.perf_counter() - t) * 1000, 1)}
    except subprocess.TimeoutExpired:
        p.kill()
        r["kill_on_job_close"] = {"exited": False}
    return r


def sp11():
    import zipfile  # noqa: F401
    zips = sorted((ROOT / "third_party" / "build").glob("mcp-*.zip"))
    if not zips:
        return {"ok": False, "error": "run scripts/setup_official.ps1 first"}
    appdata = pathlib.Path(os.environ["APPDATA"]) / "Blender Foundation"
    before = sorted(str(p) for p in appdata.rglob("*")) if appdata.exists() else None
    iso = WORK / "sp11_user"
    env = {**os.environ, "BLENDER_USER_RESOURCES": str(iso)}
    p = subprocess.run([str(BLENDER), "--online-mode", "--background", "--factory-startup", "--command", "extension",
                        "install-file", str(zips[0]), "--repo", "user_default", "--enable"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=300)
    q = subprocess.run([str(BLENDER), "--background", "--python-expr",
                        "import bpy, addon_utils; print('USERRES', bpy.utils.resource_path('USER')); "
                        "print('ENABLED', 'bl_ext.user_default.mcp' in bpy.context.preferences.addons)"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=300)
    after = sorted(str(p) for p in appdata.rglob("*")) if appdata.exists() else None
    lines = dict(l.split(" ", 1) for l in q.stdout.splitlines() if l.startswith(("USERRES", "ENABLED")))
    return {"ok": p.returncode == 0 and before == after and lines.get("ENABLED") == "True",
            "install_exit": p.returncode, "appdata_blender_foundation_before": before,
            "appdata_blender_foundation_after": after, "resource_path_user": lines.get("USERRES"),
            "extension_enabled_without_factory_startup": lines.get("ENABLED"),
            "iso_has_userpref": (iso / "config" / "userpref.blend").exists(),
            "iso_has_extension": (iso / "extensions" / "user_default" / "mcp" / "__init__.py").exists()}


SPIKES = {
    "SP1": lambda: run_spike("SP1"),
    "SP2": sp2,
    "SP3": lambda: run_spike("SP3", timeout=900),
    "SP4": lambda: run_spike("SP4", timeout=900),
    "SP5+SP9": sp5_sp9,
    "SP6": sp6_embree,
    "SP7": sp7_refused_connect,
    "SP8": sp8_manifold_api,
    "SP10": lambda: run_spike("SP10"),
    "SP11": sp11,
    "SP12": sp12_hole_fill,
    "SP13": lambda: run_spike("SP13"),
    "SP14": lambda: run_spike("SP14"),
}


def run_spikes(only):
    path = WORK / "spikes.json"
    results = json.loads(path.read_text()) if path.exists() else {}
    for name, fn in SPIKES.items():
        if only and name not in only:
            continue
        print(f"[{time.strftime('%H:%M:%S')}] {name} ...", flush=True)
        t = time.perf_counter()
        try:
            res = fn()
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {e}", "tb": traceback.format_exc()[-1500:]}
        res = res if isinstance(res, dict) else {"value": res}
        res.setdefault("ok", True)
        res["spike_wall_s"] = round(time.perf_counter() - t, 1)
        res["ran_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        results[name] = res
        path.write_text(json.dumps(results, indent=2, default=repr))
        print(f"    ok={res['ok']} ({res['spike_wall_s']} s)", flush=True)
    publish(results)
    return results


def publish(results):
    # The tracked copy must not carry the machine's absolute paths (they include the user name).
    text = json.dumps(results, indent=2, default=repr)
    for real, alias in ((ROOT, "<repo>"), (pathlib.Path.home(), "~")):
        text = text.replace(json.dumps(str(real))[1:-1], alias).replace(real.as_posix(), alias)
    PUBLISHED.parent.mkdir(parents=True, exist_ok=True)
    PUBLISHED.write_text(text)


def orphans():
    import psutil
    return [pid for pid in OUR_BLENDERS if psutil.pid_exists(pid)
            and psutil.Process(pid).name().lower().startswith("blender")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spikes", action="store_true")
    ap.add_argument("--only", default="", help="comma list, e.g. SP7,SP12")
    a = ap.parse_args()
    if a.spikes and sys.platform != "win32":
        ap.error("the Phase 0 spikes need Windows Job Objects and an NVIDIA GPU")
    WORK.mkdir(exist_ok=True)
    d = doctor()
    print(json.dumps({"ok": d["ok"], "blender": d["blender"]["banner"], "lts": d["blender"]["lts"],
                      "wheels": {k: v["ok"] for k, v in d["wheels"].items()}}, indent=1))
    for k, v in d["wheels"].items():
        if "optional" in v:
            print(f"{k}: {v['optional']}")
    if "error" in d["blender"]:
        print(f"Blender FAILED ({BLENDER}): {d['blender']['error']}")
    bad = [k for k, v in d["wheels"].items() if not v["ok"]]
    if bad:
        print("wheel smoke FAILED:", {k: d["wheels"][k].get("error") for k in bad})
    ok = d["ok"]
    if a.spikes:
        res = run_spikes({s.strip() for s in a.only.split(",") if s.strip()})
        ok = ok and all(v.get("ok") for v in res.values())
    left = orphans()
    print("orphan Blender processes from this run:", left)
    sys.exit(0 if ok and not left else 1)


if __name__ == "__main__":
    main()
