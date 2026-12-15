<div align="center">

# Plumb (`plumb-mcp`)

**The autonomous-agent Blender MCP server — headless, self-verifying, stale-API safe, and crash-proof.**

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0--or--later-2ee6a6.svg?style=flat-square)](LICENSE)
[![Blender 5.2.5 LTS](https://img.shields.io/badge/Blender-5.2.5%20LTS-f5792a.svg?style=flat-square)](https://www.blender.org/)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776ab.svg?style=flat-square)](pyproject.toml)
[![Platform: Windows 11](https://img.shields.io/badge/Platform-Windows%2011-0078d4.svg?style=flat-square)](#requirements--platform-notes)
[![MCP Tools: 13](https://img.shields.io/badge/MCP%20Tools-13-38bdf8.svg?style=flat-square)](#all-13-mcp-tools)
[![Tests: 259](https://img.shields.io/badge/Tests-259%20Passing-2ee6a6.svg?style=flat-square)](#development--reproducing-the-benchmark)

<br />

<img src="demo/out/plumb_promo.gif" alt="Plumb vs Official Blender Lab MCP Demo" width="800" />

**[Built with Plumb Showcase](#built-with-plumb)** · **[Watch 1080p Promo Video (45s)](demo/out/plumb_promo.mp4)** · **[Full Benchmark Walkthrough (87s)](demo/out/plumb_vs_official.mp4)** · **[Benchmark Report (`COMPARISON.md`)](bench/results/bench_v1/COMPARISON.md)**

</div>

---

## Built with Plumb

Both hero sculptures below were modeled, shaded, geometrically verified, branched for portable GLB export, and rendered **100% autonomously through Plumb MCP** (zero Blender GUI, zero hand edits) on an RTX 3050 Laptop GPU (4 GB VRAM, Cycles OptiX 1280×720, 64 samples + denoiser).

### Kohaku, First Light *(Plumb v0.1.1)*

> Glazed porcelain & gilded-scale koi with corrugated vermilion fins, curved brass barbels, wire-gold clouds, a hammered gold solar disc, and nine carved waves — **570,098 triangles**, **38 revisions** (`main` + `portable` GLB branch), **0 Tier-1 verification errors**, and all **8 materials preserved** across BVH decimation (`33,868 → 19,500` tris).

<table>
  <tr>
    <td width="50%"><img src="demo/showcase/kohaku_hero.jpg" alt="Kohaku, First Light — Hero Render" /></td>
    <td width="50%"><img src="demo/showcase/kohaku_detail.jpg" alt="Kohaku, First Light — Close-Up Detail" /></td>
  </tr>
</table>

<details>
<summary>View verified 5-pass CPU Embree diagnostic contact sheet (~1 s, 0 VRAM)</summary>
<br />
<img src="demo/showcase/kohaku_contact.jpg" alt="Kohaku, First Light — CPU Embree Contact Sheet" width="900" />
</details>

### The Moonkeeper

> Cloisonné teal-enamel & brass mechanical whale carrying an inlaid constellation above pearled Art-Nouveau waves, interlocking clockwork gears, and a glowing alabaster moon — **432,388 triangles**, **1,627 closed components**, **26 revisions** (`main` + `portable` GLB branch), **0 Tier-1 verification errors** after Plumb caught overlapping trim, floating supports, inconsistent winding, and degenerate triangles.

<table>
  <tr>
    <td width="50%"><img src="demo/showcase/moonkeeper_hero.jpg" alt="The Moonkeeper — Hero Render" /></td>
    <td width="50%"><img src="demo/showcase/moonkeeper_detail.jpg" alt="The Moonkeeper — Close-Up Detail" /></td>
  </tr>
</table>

<details>
<summary>View verified CPU Embree diagnostic contact sheet (~1.2 s, 0 VRAM)</summary>
<br />
<img src="demo/showcase/moonkeeper_contact.jpg" alt="The Moonkeeper — CPU Embree Contact Sheet" width="900" />
</details>

---

## One-Command Install (Windows 11)

Requires **Windows 11**, **Git**, and **Python 3.11** (`winget install Python.Python.3.11`).

```powershell
irm https://raw.githubusercontent.com/Boughzala-ayoub/plumb-mcp/main/install.ps1 | iex
```

<details>
<summary>Prefer inspecting before running? Clone &amp; setup in one line</summary>

```powershell
git clone https://github.com/Boughzala-ayoub/plumb-mcp.git; cd plumb-mcp; powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

</details>

**What the installer does (safely isolated):**
1. Downloads stock **Blender 5.2.5 LTS** from `download.blender.org`, verifies its SHA-256 hash, and unpacks it to `%LOCALAPPDATA%\plumb` (never touches an existing Blender install).
2. Creates a local `.venv`, installs `plumb-mcp`, and runs [`scripts/doctor.py`](scripts/doctor.py) to verify every native geometry library (`manifold3d`, `trimesh`, `embreex`, `fast-simplification`, `xatlas`, `rtree`).
3. Prints your exact copy-paste MCP config for Claude Code, Claude Desktop, and Cursor.

### Connect Your MCP Client

**Claude Code:**
```powershell
claude mcp add plumb -- "$env:USERPROFILE\plumb-mcp\.venv\Scripts\plumb-mcp.exe"
```

**Claude Desktop / Cursor / generic stdio `mcpServers`:**
```json
{
  "mcpServers": {
    "plumb": {
      "command": "C:\\Users\\YOUR_USER\\plumb-mcp\\.venv\\Scripts\\plumb-mcp.exe"
    }
  }
}
```

---

## Why Plumb vs Official Blender Lab MCP?

Plumb is **not** a "10× faster Blender" — both run stock Blender 5.2.5 LTS under the hood. Plumb is built specifically for **autonomous, headless AI agent loops** where LLMs generate scenes, hallucinate old `bpy` APIs, write infinite loops, and need deterministic geometry verification instead of squinting at viewport screenshots.

Every number below comes from our reproducible **`bench-v1`** suite (`N=5`, held-out seed `4207`, `199` runs, `0` failures, verified by an independent Blender `BVHTree` checker with zero imports from `plumb_mcp`). See [`bench/results/bench_v1/COMPARISON.md`](bench/results/bench_v1/COMPARISON.md) for raw data, confidence intervals, and all 13 pre-registered hypotheses (7 supported, 6 refuted).

| Scenario | Plumb MCP | Official Warm (`--command`) | Official CLI (`*_for_cli`*) | Takeaway |
|---|---:|---:|---:|---|
| **S1a — 24-call room build** | **0.41 s** | 0.56 s | 64.9 s raw / 15.7 s adj | **Plumb 158× faster vs CLI** (no manual daemon); **1.37× vs Warm** |
| **S2 — Spatial & mesh verify + autofix** | **100% recall · 0 FP · 1.00 score** | No built-in verifier (custom 4-class script: 55.6% / 0.625) | Same custom script | **Plumb catches & repairs all 8 defect classes** automatically |
| **S6 — 50 stale Blender-API snippets** *(incl. 25 blind)* | **100% pre-exec catch · 100% scene intact · 8.0 ms** | 0% catch · **76.9% intact (23.1% corrupted)** | 0% catch | **Zero partial scene corruption** + exact Blender 5.2 fix hints |
| **S8a — Killed Blender mid-session** | **100% recovered in 670 ms** | **0% recovered** (scene lost) | — | Automatic worker respawn + revision reload |
| **S8c — Infinite `while True:` loop** | **Recovered in 33.6 s** (`usable`) | **Wedged 300 s** (`unusable`) | 122 s | Kills runaway worker cleanly; next tool call succeeds |
| **S8b — Killed client / orphan processes** | **0 orphans** | — | **1 orphan `blender.exe`** | Windows Job Objects (`KILL_ON_JOB_CLOSE`) prevent zombies |
| **S3 — Scene rollback** | **10.2 ms** | 19.8 ms | 2.73 s | Built-in Git-like revision graph (`rev_log`, `rev_diff`, `rev_checkout`) |
| **S4 — 100k-tri statue cleanup (peak RAM)** | **481 MB** (`0` Blender spawned) | 1,030 MB | — | **53% less RAM** via isolated native geometry pipeline |
| **S7 — Idle RAM & datablock queries** | **73.5 MB idle · 1.31 ms query** | 268 MB idle · 15.6 ms query | — | **73% less idle RAM** (auto-shutdown) & **11.9× faster queries** |

<sub>* Upstream Official `*_for_cli` tools deadlock on Windows over stdio as shipped because `subprocess.run` inherits the MCP server's stdin pipe; benchmarked via a disclosed 1-line `stdin=DEVNULL` shim in [`bench/official_cli_shim.py`](bench/official_cli_shim.py).</sub>

### Visual Highlights (Real `bench-v1` Outputs)

<table>
  <tr>
    <td width="50%"><img src="demo/out/promo_stills/03_verify_autofix.png" alt="Spatial verification and autofix" /></td>
    <td width="50%"><img src="demo/out/promo_stills/04_stale_api.png" alt="Live-RNA stale Blender API guard" /></td>
  </tr>
  <tr>
    <td width="50%"><img src="demo/out/promo_stills/05_reliability.png" alt="Crash, loop, and orphan resilience" /></td>
    <td width="50%"><img src="demo/out/promo_stills/06_footprint_turntable.png" alt="Zero-Blender mesh cleanup and Cycles turntable" /></td>
  </tr>
</table>

### Honest Tradeoffs: When Official Blender Lab MCP Still Wins

We disclose every benchmark loss openly so you pick the right tool for your workflow:

- **Interactive Blender GUI copilot:** Official connects to an open Blender desktop window for live viewport screenshots, camera navigation, and bundled Blender manual search. Plumb is headless-only.
- **Single rapid edits on 1M-triangle meshes & disk writes:** Official Warm takes **15.4 ms** vs Plumb **320 ms** (Plumb hashes mesh buffers for deterministic revision snapshots) and writes **0.11 MB** vs **10.4 MB** on S1b.
- **Fast `smart_project` UV unwrapping:** On S4 mesh cleanup, Official Warm finished faster on wall time (`8.39 s` vs `9.33 s` on `statue`) because Blender's `smart_project` takes ~39 ms vs `xatlas` ~1.87 s — even though Plumb's native weld/decimate/fill-holes stages are 2–6× faster and use 53% less peak RAM.

**Rule of thumb:** Use **Official** when collaborating live inside Blender Desktop; use **Plumb** for unattended, autonomous, self-verifying 3D agent pipelines.

---

## What a Closed-Loop Agent Session Looks Like

Instead of asking a VLM to guess whether a box is floating from a noisy render, Plumb measures exact geometry and emits safe fix ops:

```json
// 1. Agent places a 1m cube 20 mm too high
{"tool": "scene_edit", "ops": [{"op": "add", "kind": "cube", "name": "Box", "size": 1, "location": [0, 0, 0.52]}]}

// 2. Agent calls `verify` -> exact numeric finding + ready-to-apply fix
{
  "check": "ground_contact",
  "severity": "error",
  "message": "Box floats 20.0 mm above ground",
  "fix": {"tool": "scene_edit", "args": {"ops": [{"op": "transform", "names": ["Box"], "translate": [0, 0, -0.02]}]}},
  "fix_safety": "safe",
  "id": "r0002:F4c8a91e0b2"
}

// 3. `verify(autofix=true)` applies safe fixes as revision r0003.
//    Need to undo? `rev_checkout(target="r0002", mode="rollback")` restores it in ~10 ms.
```

---

## All 13 MCP Tools

| Category | Tool | What It Does |
|---|---|---|
| **Scene** | `scene_open` | Open a `.blend`, start clean (`new: true`), or import GLB/GLTF/FBX/OBJ/USD/STL/PLY |
| | `scene_query` | Inspect objects, transforms, materials, datablocks, libraries, or missing files (~1.3 ms) |
| | `scene_edit` | Declarative atomic scene edits without `bpy.ops` context traps (all-or-nothing revision) |
| | `scene_save` | Export or save `.blend`, GLB/GLTF, FBX, OBJ, USD, STL, or PLY |
| **Guarded Scripting** | `run_python` | Run `bpy` in the warm Blender 5.2 worker — pre-linted against live RNA, rolled back on error |
| | `bpy_lookup` | Query exact live Blender 5.2 docs for operators, RNA types, sockets, and enums |
| **Verify & Render** | `verify` | Tier-0/1 geometric checks (floating, collisions, normals, manifold, scale, UVs, budgets) + `autofix` |
| | `render_views` | Fast CPU Embree diagnostic contact sheets (clay/wire/normal/depth/ID) or Cycles OptiX renders |
| | `mesh_process` | Zero-Blender native mesh repair, weld, decimate, fill holes, UV unwrap, and export |
| **Versioning** | `rev_log` | View revision history, branches, diff stats, and verification status |
| | `rev_diff` | Diff any two revisions or branches from stored manifests |
| | `rev_checkout` | Roll back (`rollback`) or branch/switch (`switch`) in ~10 ms |
| **Health** | `status` | Worker/helper PIDs, RSS, VRAM, uptime, restarts, and current revision `HEAD` |

---

## Architecture

```mermaid
flowchart LR
    Agent["MCP Client\n(Claude / Cursor / Codex)"] <-- "stdio JSON-RPC" --> Server["plumb-mcp Server\n(Pure Python, ~73 MB idle)"]
    Server -- "Live-RNA Lint\n& Guarded Ops" --> Worker["Warm Headless Blender 5.2.5\n(Auto-spawn / Auto-idle / Cycles OptiX)"]
    Server -- "Zero-Blender\nMesh & Verify" --> Helper["Isolated Native Helper\n(Manifold3D / Embree / Trimesh / xatlas)"]
    Server <--> Store[("Content-Addressed\n.plumb Revision Store")]
    Worker -. "Windows Job Object\n(KILL_ON_JOB_CLOSE + 3 GB cap)" .-> OS["Zero Orphan Processes"]
    Helper -. "Windows Job Object" .-> OS
```

---

## Development & Reproducing the Benchmark

```powershell
# Run the full automated test suite (242 tests: unit, Blender, E2E stdio, hardening, video)
.\.venv\Scripts\python -m pytest

# Run the head-to-head benchmark vs Official Blender Lab MCP
powershell -ExecutionPolicy Bypass -File scripts\setup_official.ps1
.\.venv\Scripts\python bench\run.py --n 5 --fixture-seed 4207 --seed 20261215 --out bench\results\my_run
.\.venv\Scripts\python bench\report.py bench\results\my_run

# Regenerate turntables, 87s walkthrough video, and 45s promo video
.\.venv\Scripts\python bench\render_assets.py --results bench\results\my_run
.\.venv\Scripts\python demo\build_demo_video.py --results bench\results\my_run --out demo\out\plumb_vs_official.mp4
.\.venv\Scripts\python demo\build_promo_video.py --results bench\results\my_run --out demo\out\plumb_promo.mp4
```

---

## Requirements & Platform Notes

- **Tested target:** Windows 11, Python 3.11, stock Blender 5.2.5 LTS.
- **GPU:** Optional NVIDIA RTX GPU accelerates Cycles OptiX final renders; without one, Plumb falls back cleanly to CPU. Diagnostic Embree contact sheets and native mesh processing run on CPU.
- **Process safety:** Uses Windows Job Objects (`winjob.py`) to cap commit memory and guarantee zero lingering `blender.exe` orphans if the MCP client exits or crashes.

---

## License

Licensed under the **GNU General Public License v3.0 or later** ([`LICENSE`](LICENSE)).
