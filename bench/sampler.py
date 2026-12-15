"""Process-tree memory, VRAM and disk sampling, plus the machine-state checks every run records (PLAN 4.5).

- RSS: working set summed over the root PIDs and all their descendants, 10 Hz. Shared DLLs count once per
  process, so the sum over-counts; the report says so.
- USS and commit (psutil `private`, the process commit charge on Windows): same tree, 2 Hz (slower to read).
- VRAM: NVML device-used minus the baseline taken when sampling starts (WDDM gives no per-process number).
- Disk: bytes of files created or grown under the scenario's output and repo directories.
"""
import contextlib
import ctypes
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import psutil

MB = 2**20


def tree(roots):
    """Live psutil.Process objects for the root PIDs and every descendant, without duplicates."""
    seen, out = set(), []
    for pid in roots:
        try:
            p = psutil.Process(pid)
            procs = [p] + p.children(recursive=True)
        except psutil.Error:
            continue
        for q in procs:
            if q.pid not in seen:
                seen.add(q.pid)
                out.append(q)
    return out


def footprint(roots):
    """One-shot {rss_mb, uss_mb, commit_mb, procs, names} of a process tree (S7 idle rows)."""
    rss = uss = commit = 0
    names = []
    for p in tree(roots):
        try:
            mi = p.memory_full_info()
            rss, uss, commit = rss + mi.rss, uss + mi.uss, commit + getattr(mi, "private", 0)
            names.append(p.name())
        except psutil.Error:
            pass
    return {"rss_mb": round(rss / MB, 1), "uss_mb": round(uss / MB, 1), "commit_mb": round(commit / MB, 1),
            "procs": len(names), "names": sorted(names)}


_NV = {}


def vram_used_mb():
    if "h" not in _NV:
        try:
            import pynvml
            pynvml.nvmlInit()
            _NV["m"], _NV["h"] = pynvml, pynvml.nvmlDeviceGetHandleByIndex(0)
        except Exception:
            _NV["h"] = None
    if _NV["h"] is None:
        return None
    return _NV["m"].nvmlDeviceGetMemoryInfo(_NV["h"]).used / MB


class Sampler:
    """Background sampler of a process tree. `roots` is a callable so a relaunched Blender is picked up."""

    def __init__(self, roots, hz=10, uss_every=5):
        self.roots, self.dt, self.uss_every = roots, 1.0 / hz, uss_every
        self.rows, self._stop = [], threading.Event()
        self.peak = {"rss_mb": 0.0, "uss_mb": 0.0, "commit_mb": 0.0, "vram_delta_mb": None, "blender_procs": 0}
        self.blender_pids = set()

    def __enter__(self):
        self.t0 = time.perf_counter()
        self.vram0 = vram_used_mb()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join()

    def _run(self):
        k = 0
        while not self._stop.is_set():
            t = time.perf_counter()
            procs = tree(self.roots())
            rss, uss, commit, nb = 0, None, None, 0
            full = k % self.uss_every == 0
            if full:
                uss = commit = 0
            for p in procs:
                try:
                    if p.name().lower() == "blender.exe":
                        nb += 1
                        self.blender_pids.add(p.pid)
                    if full:
                        mi = p.memory_full_info()
                        uss, commit = uss + mi.uss, commit + getattr(mi, "private", 0)
                        rss += mi.rss
                    else:
                        rss += p.memory_info().rss
                except psutil.Error:
                    pass
            v = vram_used_mb()
            vd = round(v - self.vram0, 1) if v is not None and self.vram0 is not None else None
            row = {"t_s": round(t - self.t0, 3), "rss_mb": round(rss / MB, 1),
                   "uss_mb": round(uss / MB, 1) if uss is not None else None,
                   "commit_mb": round(commit / MB, 1) if commit is not None else None,
                   "vram_delta_mb": vd, "procs": len(procs), "blender_procs": nb}
            self.rows.append(row)
            for key in ("rss_mb", "uss_mb", "commit_mb", "vram_delta_mb", "blender_procs"):
                if row[key] is not None:
                    self.peak[key] = max(self.peak[key] or 0, row[key])
            k += 1
            self._stop.wait(max(0.0, self.dt - (time.perf_counter() - t)))


class DiskWatch:
    """Bytes written to files under `dirs` while the run is live, polled at 10 Hz.

    Blender writes every save to `x.blend@` and renames it, so a .blend appears whole: each new (size, mtime) of a
    .blend counts its full size, and a file saved in place 12 times counts 12 times. Other files count their growth.
    The `@` temp files and `.blendN` backups (renames, not writes) are skipped, and so are the driver's own copies
    made inside `untracked()`.
    ponytail: a .blend rewritten twice inside one 100 ms poll counts once; ETW file-I/O tracing would be exact.
    """

    SKIP = re.compile(r"(@|\.blend\d+)$")

    def __init__(self, dirs, interval=0.1):
        self.dirs = [Path(d) for d in dirs]
        self.seen, self.written = self._scan(), 0
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._thread = threading.Thread(target=self._run, args=(interval,), daemon=True)
        self._thread.start()

    def _scan(self):
        out = {}
        for d in self.dirs:
            for root, _, files in os.walk(d):
                for f in files:
                    if not self.SKIP.search(f):
                        p = os.path.normpath(os.path.join(root, f))
                        with contextlib.suppress(OSError):
                            st = os.stat(p)
                            out[p] = (st.st_size, st.st_mtime_ns)
        return out

    def _poll(self):
        with self._lock:
            for p, (size, mtime) in self._scan().items():
                old = self.seen.get(p)
                if old != (size, mtime):
                    self.written += size if p.endswith(".blend") or old is None else max(0, size - old[0])
                    self.seen[p] = (size, mtime)

    @contextlib.contextmanager
    def untracked(self, path):
        """The benchmark driver writes `path` inside this block (a fixture copy, a reset): not the system's write."""
        with self._lock:
            yield
            st = os.stat(path)
            self.seen[os.path.normpath(str(path))] = (st.st_size, st.st_mtime_ns)

    def _run(self, interval):
        while not self._stop.wait(interval):
            self._poll()

    def delta(self):
        """Stop polling and return the bytes written since construction."""
        self._stop.set()
        self._thread.join(5)
        self._poll()
        return self.written


# --------------------------------------------------------------------------- machine state (PLAN 4.5, B10)

class _PowerStatus(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
                ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


def power_status():
    s = _PowerStatus()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s))
    return {"ac_power": s.ACLineStatus == 1, "ac_line_status": s.ACLineStatus,
            "battery_percent": s.BatteryLifePercent}


_ES_CONTINUOUS, _ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


def block_sleep(on=True):
    """SetThreadExecutionState for the calling thread: keep the system awake until block_sleep(False)."""
    flags = _ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if on else 0)
    return bool(ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint32(flags)))


def power_plan():
    try:
        return subprocess.run(["powercfg", "/getactivescheme"], capture_output=True, encoding="oem",
                              errors="replace", timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return f"unavailable: {e}"


def free_ram_mb():
    return round(psutil.virtual_memory().available / MB)


def top_processes(n=15):
    procs = list(psutil.process_iter(["pid", "name", "memory_info"]))
    for p in procs:
        try:
            p.cpu_percent(None)
        except psutil.Error:
            pass
    time.sleep(1.0)
    rows = []
    for p in procs:
        try:
            rows.append({"pid": p.pid, "name": p.info["name"], "cpu_pct": p.cpu_percent(None),
                         "rss_mb": round(p.info["memory_info"].rss / MB, 1) if p.info["memory_info"] else None})
        except psutil.Error:
            pass
    return {"by_cpu": sorted(rows, key=lambda r: -(r["cpu_pct"] or 0))[:n],
            "by_rss": sorted(rows, key=lambda r: -(r["rss_mb"] or 0))[:n]}


if __name__ == "__main__":  # DiskWatch self-check: python bench/sampler.py
    import shutil
    import tempfile
    d = Path(tempfile.mkdtemp())
    src = d.parent / f"{d.name}_src.blend"
    src.write_bytes(b"s" * 5000)
    (d / "pre.txt").write_text("x" * 50)
    w = DiskWatch([d])
    with w.untracked(d / "a.blend"):  # the driver's copy: 0
        shutil.copy(src, d / "a.blend")
    time.sleep(0.25)
    for _ in range(3):  # three Blender-style in-place saves (write a.blend@, back up, rename): 3 x 1000
        (d / "a.blend@").write_bytes(b"b" * 1000)
        os.replace(d / "a.blend", d / "a.blend1")
        os.replace(d / "a.blend@", d / "a.blend")
        time.sleep(0.25)
    with open(d / "pre.txt", "a") as f:  # growth only: 30
        f.write("y" * 30)
    (d / "new.json").write_text("z" * 200)  # new file: 200
    got = w.delta()
    shutil.rmtree(d)
    src.unlink()
    assert got == 3000 + 30 + 200, got
    print("DiskWatch self-check ok:", got)
