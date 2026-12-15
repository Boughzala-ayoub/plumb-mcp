# Plumb: build plan

Plumb is an MCP server for Blender. It runs headless, versions every scene edit, and checks its own geometry. It competes with the official Blender Lab MCP server (`projects.blender.org/lab/blender_mcp`) on the work agents actually do: building scenes, catching geometric mistakes, undoing bad edits, and cleaning up messy meshes. It does not compete on GUI integration.

Status: Phase 0 (environment and spikes) has been executed and awaits sign-off. Its measured results are in "Phase 0 findings" at the end of this file. No application code exists yet. Phase 1 starts after Antigravity signs off on Phase 0 and Fable 5.2 does a final check of this file. Every performance statement outside "Phase 0 findings" is a hypothesis for the benchmark to confirm or refute, not a result.

Audience: Claude Fable 5.2 (plan review), Antigravity / Gemini 4 Neon (review and test during the build, and owner of the benchmark's ground truth from Phase 1 on), and whoever builds it solo on the target machine.

### Review resolution (Fable 5.2 audit, verdict "approve with changes")

| Blocker | Resolution | Where |
|---|---|---|
| B1. Commits miss non-geometry edits | `scene_edit` always commits. The mesh hash covers every `mesh.attributes` layer, vertex groups and shape keys. The manifest gains RNA digests for materials, node trees, lights, cameras, world and scene settings. SP13 measured which change signal works in `--background`, and `run_python`'s commit rule follows from it. | 3.3, SP13 |
| B2. `ground_contact` false positives, inexact `clearance` | Support means a minimum distance of at most `contact_mm` to the ground or any other object, measured in both directions. `snap` uses the same rule. Inset-support clean controls were added. `clearance` uses manifold3d `min_gap` only where SP8 confirmed it, and is otherwise labelled an upper bound. | 3.2 `verify`, `snap`; S2; SP8 |
| B3. `apply_transform` corrupts linked duplicates | `data.users` is in the manifest. Shared data is made single-user (or the op errors when `single_user="error"`). Children get parent-inverse compensation, and a negative determinant flips normals. The autofix drops to `review` when data is shared or the object has children. | 3.2 `scene_edit`, `verify` |
| B4. `scene_open` stale overwrite, relative paths after reload | The source `.blend` is fingerprinted (size, mtime, SHA-256), and a mismatch imports a new revision. Path and library handling after a snapshot reload follows what SP2 measured. | 3.2 `scene_open`, 3.3, SP2 |
| B5. Nominal pre-registration | `checker.py`, `gen_fixtures.py` and the hypotheses move to Phase 1, owned by Antigravity. Dev seeds while building, fresh held-out seeds at `bench-v1`. Antigravity writes half the stale corpus without seeing the hint table, and the two halves are scored separately. | 4.2, 6.2 |
| B6. Handicapped official S1 and S3 traces | 12-call idiomatic rows for `official_warm` and `official_cli`. S3 checkpoints are folded into each step's own call. Official traces follow upstream `prompts.yml`: the data API for procedural and batch creation. | 4.2, S1, S3 |
| B7. S6 scoring and L2 lint | "Caught pre-exec" now means an error returned without executing any of the snippet, and whether a mutation preceded each failure is published per snippet. Hint-table names absent from every live RNA struct become errors. Single-assignment alias propagation with union types for `.data`, and node-type inference from `nodes.new(...)`. | 3.2 `run_python`, S6 |
| B8. `checker.py` accuracy | EXACT boolean intersection volume, weld-by-position before `is_manifold` on re-imported GLBs, pixel-centre sampling with a stated tie rule on the 2048² UV raster, and reading `render_thumbnail_to_path`'s returned `filepath` in S5. | 4.2 rule 6, S5 |
| B9. "Less hardware" untested | H9 to H13 cover CPU-seconds, bytes written, peak job memory, idle footprint after worker shutdown, and a 1M-tri single edit. `bench/driver.py` wraps each system in a Job Object. The heavy native path runs in a helper subprocess. `official_gui` gets a footprint-only row. | 1, 3.4, 4.3, 4.5, S7 |
| B10. Benchmark runtime and reproducibility | `--quick` is defined. `--resume` with per-run incremental writes. N = 1 for deterministic S6 and correctness-only `official_cli` rows. The default full run is `--n 5`, with `--n 10` optional. AC power and no-sleep are required and background processes are recorded. The drift gate is `max(15%, 5 ms)`. | 4.5, 6.2 Phase 5 |

The audit's other recommendations (local-space geometry cache, dropping the Workbench tier, safer operator patching, worker hygiene, the packaging import strategy, a directed half-edge hole filler, benchmark and video additions) are folded into the sections they touch.

---

## 0. What I verified before writing this (2026-12-14)

I shallow-cloned the official repo at commit `dbbf836` (2026-09-29, `blender-mcp` 1.0.2, add-on 1.0.0) and read the code. Several claims in the original brief don't hold, and the plan is built on what the code shows instead.

| Assumption in the brief | What the code shows | Effect on this plan |
|---|---|---|
| Stateful work needs GUI Blender plus a manual add-on install | `addon/blender_mcp_addon/cli.py` registers `blender --background file.blend --command blender_mcp --port N`, a warm headless TCP server. Upstream's own tests run every tool in this mode after a scripted `extension build` plus `extension install-file --enable`. | The primary official baseline is warm headless (`official_warm`). The cold `_for_cli` path is a second baseline. Plumb's edge is no add-on install plus auto-spawn, not "headless vs GUI". |
| Raw code exec with no sandbox | `weak_sandbox.py` blocks `sys.exit` and four operators (`wm.quit_blender`, `wm.read_factory_settings`, `wm.read_factory_userpref`, `wm.read_userpref`). Its docstring says it "isn't really a sandbox". | We describe it as a weak sandbox. Plumb's guarded exec isn't a security boundary either, and we say so. |
| "Stock Blender LTS" works with the official server | The add-on manifest sets `blender_version_min = "5.1.0"`. | Blender 4.5 LTS is ruled out. Both systems run on one pinned binary, Blender 5.2.5 (`blender-5.2.5-windows-x64.zip`, 405,726,688 bytes, released 24-Nov-2026). 5.2.0 shipped 14-Jul-2026 and 5.2.5 shipped two weeks after 5.3.0 (10-Nov-2026), and Phase 0 confirmed 5.2 is the LTS line: the binary's banner reads `Blender 5.2.5 LTS`, and so does the title of the developer release notes. |
| `*_for_cli` tools cover cold-process use | True, but only 6 tools have a CLI variant: `execute_blender_code_for_cli` and the 5 `get_blendfile_summary_*_for_cli`. Each call runs `blender --background <file> --python-expr` with a 120 s timeout. Before spawning, it probes the warm add-on socket to sync unsaved changes. | The official CLI baseline has to do stateful work by saving the .blend inside each call. Section 4 explains the probe-delay accounting. Phase 0 found these tools deadlock on Windows over stdio as shipped, and 4.1 describes the disclosed workaround. |
| The 26 listed tools, screenshots and viewport jumps included, form the comparison set | In background mode the 3 screenshot tools and 4 `jump_to_*` tools return errors (upstream tests assert this). Upstream's tests set Cycles to CPU and assert `render_thumbnail_to_path` and `render_viewport_to_path` produce valid PNGs in background mode too. Upstream's headless-display helper (`tests/utils/blender_headless.py`) only has a Wayland backend, and nothing for win32. | Those 7 GUI tools go in the capability matrix only. Nothing times them. |

Other facts checked on this machine:

- All native wheels Plumb needs exist prebuilt for cp311 / win_amd64. I downloaded them without installing: `manifold3d 4.0.0`, `fast-simplification 0.2.0`, `xatlas 0.0.11`, `embreex 4.4.0.post1`, `rtree 1.4.1`, `psutil 7.2.2`, `nvidia-ml-py 13.620.70`, `mcp 1.30.0` (newest 1.x; newest overall is 2.3.0).
- `imageio-ffmpeg 0.6.0` is installed globally and bundles `ffmpeg-win-x86_64-v7.1.exe`. The `.venv` resolved imageio-ffmpeg 0.8.2, which bundles ffmpeg 9.0.2, and `doctor.py` encodes a test clip with it.
- `numpy 2.4.6`, `scipy 1.17.1` and `Pillow 12.2.0` are installed globally. Plumb still uses its own venv.
- NVML sees the RTX 3050 Laptop GPU: 4096 MiB total, about 560 MiB in use at idle, driver 592.00.
- Upstream isolates Blender config with `HOME=<tmp>`. That only works on Linux. On Windows we use `BLENDER_USER_RESOURCES=<tmp>`, the same variable upstream's own passthrough backend sets. SP11 confirmed it isolates completely.

---

## 1. Identity and value proposition

**Name.** Plumb. A plumb line tells you whether something is true vertical. Plumb tells an agent whether its scene is right. The distribution is `plumb-mcp`, the import package is `plumb_mcp` (the name `plumb` is already taken on PyPI by an unrelated package; `plumb-mcp` is free), and the entry point is `plumb-mcp`.

**One line.** Plumb is a headless Blender MCP server that versions every edit, checks geometry with numbers instead of screenshots, and does light mesh work without starting Blender.

**Positioning against the official server.**

| | Official Blender Lab MCP | Plumb |
|---|---|---|
| Setup | Build and install the extension, enable it, run Blender with `--online-mode`, start the bridge (GUI button or `--command blender_mcp`) | Point `PLUMB_BLENDER` at `blender.exe`. Plumb spawns and manages a warm background worker itself. |
| State | One live Blender session. No history. | Every mutating call is a transaction with a revision id, a diff, rollback and branches. |
| Checking work | Screenshots in GUI mode, or agent-written `bpy` | `verify` returns numeric findings (gaps in mm, overlap volume, non-manifold edge counts, UV overlap ratio), each with a ready-to-run fix op |
| Code exec | Raw `exec` inside a weak sandbox | Lint against the live RNA of the running Blender, a `poll()` guard on operators, automatic rollback on failure, and a timeout that kills and restores the worker |
| Mesh cleanup | Agent-written `bpy` | Native pipeline (repair, decimate, UV, export) that never starts Blender |
| Docs | Bundled RST API docs and user manual, full-text search | `bpy_lookup` introspects the running binary, so answers always match the exact version. No manual search (a gap we accept). |
| GUI viewport | Screenshots, viewport jumps | None. This is a deliberate gap. |

**Where the work runs.**

```
MCP client  <== stdio ==>  plumb-mcp server (Python 3.11 venv; mcp + stdlib only)
                             |  revision log/diff, manifest queries, Tier 0 verify, routing
                             |  one Windows Job Object holds both children (kill-on-close)
                             |
                             |-- native helper, own process, lazy spawn, idle shutdown
                             |     python -m plumb_mcp.native   (JSON lines over its stdin/stdout)
                             |     numpy, scipy, trimesh, manifold3d, fast-simplification,
                             |     xatlas, embreex
                             |     Tier 1 verify, mesh_process, CPU contact sheets
                             |
                             '-- warm worker, one process, lazy spawn, idle shutdown, auto-respawn
                                   blender.exe --background --factory-startup
                                     --python src/plumb_mcp/worker/main.py
                                   env: PLUMB_WORKER_TOKEN, BLENDER_USER_RESOURCES=<plumb-owned>
                                   JSON lines over 127.0.0.1:<ephemeral>
                                   scene edits, guarded exec, snapshots, geometry export,
                                   live-RNA lint and lookup, Cycles renders
```

The rule for the boundary: anything that needs `bpy` data or Blender's renderers goes to the worker. Array and file work goes to the native helper. The server itself only routes calls, keeps the revision log and reads manifests, so its idle footprint stays small and a segfault in a native wheel kills the helper, not the MCP session. The helper respawns on the next call that needs it and reports `NATIVE_CRASHED` for the call that died. Native tools on files never start Blender at all. Native verification of a scene needs one worker call to export geometry the first time, and after that it reads a local-space cache. The cache section in 3.3 has the exact rule.

Both children run with a Plumb-owned `BLENDER_USER_RESOURCES` (`%LOCALAPPDATA%\plumb\blender_user`), so Plumb never reads or writes the user's own Blender profile.

---

## 2. Tech stack decision

### 2.1 Language and runtime

- **Server:** CPython 3.11 at `C:\Python311\python.exe`, in a project venv `.venv`.
- **MCP SDK:** `mcp` 1.x with FastMCP, pinned to the exact same version the official server resolves to in its own venv: 1.30.0, the newest 1.x, asserted in both venvs by the setup scripts. Upstream pins `mcp[cli]>=1.2.0,<2`. Using one SDK version on both sides removes SDK overhead as a variable in the benchmark. A 2.x port is out of scope.
- **Worker:** the Python bundled with Blender 5.2.5 (version recorded by SP10), stdlib plus `bpy` plus Blender's bundled numpy only. Two pure-stdlib modules, `plumb_mcp/manifest.py` and `plumb_mcp/lint.py`, are shared between server and worker.
  - **Import strategy inside Blender.** The worker never puts `src/`, the venv's `site-packages` or the installed wheel's parent directory on `sys.path`. Once Plumb is installed as a wheel, that directory also holds cp311 `.pyd` files (numpy, manifold3d and others) that Blender's interpreter must never see. The server passes the absolute directory of the `plumb_mcp` package to the worker in `PLUMB_PKG_DIR`. The worker loads `manifest.py` and `lint.py` with `importlib.util.spec_from_file_location` under the synthetic names `_plumb_shared.manifest` and `_plumb_shared.lint`, registers them in `sys.modules`, and imports nothing else from the package. A Blender test asserts that no module whose `__file__` sits under the venv is loaded in the worker.
  - Shared code must run on both 3.11 and Blender's interpreter. It uses no syntax newer than 3.11 and no stdlib API that Blender's newer interpreter removed.
- **License:** GPL-3.0-or-later. The worker imports `bpy`, upstream is GPL-3.0-or-later (so we can adapt their isolated-install test recipe and the `_op_create_function` operator-blocking technique, with attribution), and every native dependency is MIT, Apache-2.0 or BSD.

### 2.2 Native fast path: prebuilt wheels, no Rust crate in v1

I considered three options.

| Option | Build risk on this machine | Speed we'd get | Verdict |
|---|---|---|---|
| A. Rust/PyO3 crate via maturin | Low-ish (rustc, cargo and MSVC are installed), but every reviewer has to reproduce a maturin build, and we'd be writing BVH, QEM decimation and UV packing ourselves | Same order as the C++ libraries below, after weeks of work | No |
| B. Prebuilt C++ wheels: manifold3d, fast-simplification, xatlas, embreex, rtree, plus numpy/scipy | None. All of them are verified as cp311 win_amd64 wheels. `pip install` takes seconds. | Real compiled kernels: Manifold boolean/volume/Clipper2 2D unions, quadric decimation, xatlas packing, Embree ray casting, libspatialindex | **Yes** |
| C. B plus a small crate for hot loops we write ourselves | Same as A, but only for the hot loops | Only where profiling says so | Deferred, with a trigger |

The deciding fact: every heavy kernel Plumb needs already ships compiled in a wheel. A Rust crate only pays off for loops we write ourselves in numpy. **Trigger for option C:** a numpy kernel in Plumb's own code (not inside a wheel) shows a p50 of 50 ms or more on the 120k-triangle S2 scene and accounts for over half of its tool's latency. Then we add `native/` as a maturin crate built as an abi3-py311 wheel. Likely candidates are the UV overlap computation and the mesh hash. Until then, no crate.

### 2.3 Dependencies

`.venv` (Plumb), installed in Phase 0 and frozen to `requirements.lock`:

| Package | Why | Fallback if Phase 0 import or smoke op fails |
|---|---|---|
| `mcp` (same version as the official venv) | MCP server and test client | none needed |
| `numpy`, `scipy` | arrays, `cKDTree` for symmetry, Hausdorff, sampling | none |
| `trimesh` | load/export glb/obj/ply/stl, repair helpers, ray API front end | none (pure Python) |
| `manifold3d` | certified manifold check, intersection volume, `CrossSection` 2D union for UV overlap | inside-test via Embree ray parity for interpenetration, numpy grid raster for UV overlap |
| `fast-simplification` | quadric decimation | Decimate modifier in the worker |
| `xatlas` | UV unwrap and pack | `smart_project` in the worker |
| `embreex` | ray casting for contact sheets and support detection. trimesh silently falls back to its slow pure-numpy ray engine when embreex fails to load, so the helper asserts `trimesh.ray.has_embree` at start and reports the engine in `status`. | trimesh `ray_triangle` with contact sheets capped at 256 px, reported as degraded |
| `rtree` | needed by trimesh proximity queries for clearance | sampled `cKDTree` distance with the sampling error reported |
| `psutil` | process-tree memory and teardown checks | none |
| `nvidia-ml-py` | VRAM guard and VRAM sampling | treat VRAM as unknown and always render Cycles on CPU |
| `Pillow` | image composition | none |
| extras `[bench]`: `matplotlib`, `imageio-ffmpeg` | charts and video | ffmpeg via `winget install Gyan.FFmpeg` |
| extras `[dev]`: `pytest` | tests | none |

`.venv-official`: the official `mcp/` package installed from the clone at `dbbf836` (`docutils`, `mcp[cli]`, `pyyaml`), nothing else.

Phase 0 doesn't stop at a download. It imports each wheel against the installed numpy and runs one tiny real operation per wheel. A wheel that imports but can't run its smoke op gets its fallback, and Phase 0 records that.

Heavy native imports live only in the native helper, which spawns on first use. A server that only edits scenes never pays for trimesh, scipy or Embree. S7 measures the footprint before first use, after it, and after the helper's idle shutdown.

---

## 3. MCP tools and agent protocol

Thirteen tools. The official server has 26, mostly because of `_for_cli` duplicates and GUI navigation. Plumb doesn't need `_for_cli` copies because it starts and keeps its own worker.

### 3.1 Response envelope (every tool)

```json
{
  "ok": true,
  "rev": "r0007",
  "branch": "main",
  "ran_on": "native | worker",
  "ms": 12.4,
  "result": { },
  "diff": { "added": [], "removed": [], "changed": { "Chair.002": { "location": [[0,1,0],[0,1.2,0]] } }, "truncated": false },
  "findings": [],
  "warnings": []
}
```

Errors:

```json
{
  "ok": false,
  "error": {
    "code": "STALE_API",
    "message": "Mesh.use_auto_smooth does not exist in Blender 5.2.5",
    "hint": "Removed in 4.1. Use scene_edit {op: 'shade', mode: 'auto', angle_deg: 30} or add the 'Smooth by Angle' modifier.",
    "did_you_mean": ["use_mirror_x", "use_paint_mask"],
    "line": 3
  },
  "rolled_back_to": "r0006"
}
```

Error codes: `NOT_FOUND`, `INVALID_ARGS`, `SYNTAX`, `STALE_API`, `POLL_FAILED`, `BLOCKED_OP`, `EXEC_ERROR`, `TIMEOUT`, `WORKER_CRASHED`, `NATIVE_CRASHED`, `NATIVE_UNAVAILABLE`, `STALE_FINDING`, `SHARED_DATA`. (`VRAM_LOW` is emitted as a warning with automatic `cpu_fallback`, per Risk #4, rather than failing the render.) Every `NOT_FOUND` on an object or datablock name includes `did_you_mean` from `difflib`.

Big payloads such as geometry and images go to files under `.plumb/tmp/` and the response carries the path. The one exception is an optional inline thumbnail, capped by `max_inline_px`.

### 3.2 The tools

| # | Tool | Runs on | Mutates | Purpose |
|---|---|---|---|---|
| 1 | `scene_open` | worker | creates r0001 | Open a .blend, import a file, or start empty. Creates or resumes the revision repo. |
| 2 | `scene_query` | native (manifest cache) or worker | no | Objects, one object in detail, datablocks, missing files, linked libraries, path info, materials, cameras and lights |
| 3 | `scene_edit` | worker | yes, atomic batch | Declarative ops, with no `bpy.ops` context traps |
| 4 | `run_python` | worker | yes, atomic | Escape hatch: lint, poll guard, exec, diff, rollback on failure. `dry_run` lints only. |
| 5 | `verify` | server (Tier 0) and native helper (Tier 1) | only with `autofix` | Numeric findings with fix ops |
| 6 | `render_views` | native helper (contact sheet) or worker (Cycles) | no | Diagnostic and beauty renders |
| 7 | `mesh_process` | native helper | only with `add_to_scene` | Repair, decimate, UV, export |
| 8 | `scene_save` | worker | no | Write .blend, glb, gltf, fbx, obj, usd or stl to a path |
| 9 | `rev_log` | server | no | History, branches, per-revision summary |
| 10 | `rev_diff` | server | no | Diff of any two revisions or branches |
| 11 | `rev_checkout` | worker (file load) or server (branch pointer only) | moves HEAD | Roll back, switch branch, create branch |
| 12 | `bpy_lookup` | worker | no | Exact RNA and operator docs for the running binary, plus fuzzy search |
| 13 | `status` | server | no | Versions, worker and helper PIDs and RSS, uptime, restarts, VRAM, ray engine, repo path |

The MCP input schemas stay flat enough for every mainstream client: no `$ref` cycles, no `oneOf` nesting deeper than the `scene_edit` op union, and every op's fields listed at the top level of its variant. Phase 3 dumps the `tools/list` schemas and checks them against what Claude Code, Claude Desktop and the MCP Inspector accept. If a client rejects the discriminated union, `scene_edit` falls back to one flat op object with an `op` enum and all fields optional, validated server-side.

#### `scene_open`
Input: `{ "path"?: str, "new"?: bool = false, "import"?: str }`. A `.blend` path opens the file. `import` loads glb, gltf, fbx, obj, usd, stl or ply into an empty scene.
Output: `{ rev, branch, blend_path, repo_path, blender_version, counts: { objects, meshes, materials, tris }, external_change?: { imported_as, previous_head } }`.
The revision repo lives next to the file as `<name>.plumb/`, or in `%LOCALAPPDATA%\plumb\scratch\<id>.plumb\` for new scenes.

**Resuming an existing repo (B4).** The repo keeps `source.json = { path, size, mtime_ns, sha256, rev }`, written whenever Plumb imports the source file or `scene_save` writes to it.
- When `scene_open` finds a repo, it stats the source `.blend`. If size and `mtime_ns` both match `source.json`, it resumes at HEAD with no hashing.
- If either differs, it hashes the file. A matching SHA-256 (only the mtime moved) updates `source.json` and resumes.
- A different SHA-256 means someone edited the file outside Plumb. Plumb opens the file from disk, commits it as a new revision on the current branch (tool `external_change`, parent = old HEAD), and returns `external_change` plus a warning. HEAD's earlier state stays one `rev_checkout` away.
- Plumb never writes to the source `.blend` except through an explicit `scene_save` to that path. Resuming never overwrites it.

**Paths after a snapshot reload (B4).** Snapshots sit two directories below the source file, so `//` paths and linked libraries need explicit handling. SP2 measured the behaviour, and the rule is in "Phase 0 findings" (SP2). In short:
- Snapshots are written with `save_as_mainfile(copy=True, relative_remap=True)`, so the `//` paths stored in the snapshot are rewritten relative to `revs/` and resolve after a reload.
- After any reload `bpy.data.filepath` is the snapshot path. The worker keeps the logical path (the source `.blend`) separately. `scene_query path` returns both, and `scene_save` with no path writes to the logical path with `relative_remap=True`, which restores `//` paths relative to the source directory.
- Inside `run_python`, `bpy.data.filepath` is the snapshot path. The agent instructions say so and point to `scene_query path`.

#### `scene_query`
Input: `{ "section": "objects" | "object" | "datablocks" | "missing_files" | "libraries" | "path" | "materials" | "cameras_lights", "names"?: [str], "fields"?: [str], "limit"?: int = 200 }`.
`objects` and `object` come from the cached manifest of HEAD and need no worker round trip. The other sections call the worker.
This one tool covers the official `get_objects_summary`, `get_object_detail_summary` and four of the five `get_blendfile_summary_*` tools. We drop `usage_guess` and list it as a gap.

#### `scene_edit`
Input: `{ "ops": [Op, ...], "verify"?: 0 | 1 }`. The whole batch commits as one revision, or none of it does. A successful `scene_edit` always commits, even when the manifest diff comes back empty, because some edits (a node-socket value, a scene setting nobody digests yet) can slip past the manifest. The revision then carries `diff: {}` and the note `no manifest-visible change`. Ops are a pydantic discriminated union on `"op"`, so the MCP input schema shows every op and field to the model up front.

| Op | Fields | Implementation |
|---|---|---|
| `add` | `kind` (cube, uv_sphere, ico_sphere, cylinder, cone, plane, grid, torus, monkey, empty, camera, light), `name`, `size` or `dims`, `location`, `rotation_deg`, `scale`, `collection`, kind-specific params | `bmesh.ops.create_*` plus the data API. Torus is the one exception and calls its built-in operator with a context override. |
| `import` | `path`, `name`, `location`, `scale_to_m`? | glTF/OBJ/FBX/USD/STL/PLY importers, with poll checked first |
| `transform` | `names`, `location` / `rotation_deg` / `scale` (absolute) or `translate` / `rotate_deg` / `scale_by` (relative), `space` | data API |
| `apply_transform` | `names`, `location`, `rotation`, `scale`, `single_user` (`make` default, or `error`) | Matrix baked into mesh data with `Mesh.transform`, no operator. Rules (B3): (1) `Mesh.transform` changes every user of the datablock, so when `data.users > 1` the op first gives the object its own copy of the data (`single_user="make"`), or fails with `SHARED_DATA` naming the other users (`single_user="error"`). (2) Children keep their world transform: each child's `matrix_parent_inverse` is premultiplied by the applied matrix. (3) A negative determinant flips normals with `Mesh.flip_normals()` after the transform. (4) Then `matrix_basis` is reset for the applied channels. A Blender test checks all four against `bpy.ops.object.transform_apply` on the same fixture. |
| `delete`, `duplicate`, `rename` | `names`, plus `count` and `offset` for duplicate | data API, linked or full copy |
| `parent` | `child`, `parent`, `keep_transform` | data API |
| `material` | `names`, `material`, `base_color`, `metallic`, `roughness`, `emission_color`, `emission_strength`, `alpha` | Principled BSDF node, sockets looked up through a version-aware name table |
| `modifier` | `name`, `action` (add, apply, remove), `type`, `props` | `props` keys checked against the modifier's RNA before anything is set. Apply uses the path SP14 confirmed: `bpy.ops.object.modifier_apply` inside `context.temp_override(object=..., active_object=..., selected_objects=[...])`. Blender refuses that operator for meshes with shape keys and for multi-user data (SP14), so shape-key meshes fall back to the evaluated-mesh copy, and multi-user data follows the `single_user` rule of `apply_transform`. |
| `shade` | `names`, `mode` (flat, smooth, auto), `angle_deg` | Smooth and flat set `shade_smooth()` / `shade_flat()` on the mesh. Auto calls `Mesh.set_sharp_from_angle(angle=...)` plus smooth shading, which SP14 confirmed works in `--background` with no operator. |
| `recalc_normals`, `merge_by_distance` | `names`, `outside` / `distance` | `bmesh.ops` |
| `symmetrize` | `names`, `axis`, `direction` (`+to-` or `-to+`) | `bmesh.ops.symmetrize` |
| `set_origin` | `names`, `to` (geometry_center, bounds_bottom, world_origin) | data API |
| `snap` | `names`, `onto` (ground, or an object name), `gap_mm` = 0 | Moves the object straight down by the smallest vertical gap between it and the target, minus `gap_mm`. The gap is the shortest downward Embree ray from every vertex of the object (not only the lowest ones) onto the target, together with the ground plane when `onto=ground`. A tabletop on inset legs therefore snaps onto the leg tops. This is the same support rule `verify` uses. |
| `align`, `distribute` | `names`, `axis`, `spacing` | data API |

Every op resolves names first, so a typo fails before anything changes. Ops never depend on selection, active object or mode, which is how they avoid the `poll()` failures raw `bpy.ops` hits in background.

#### `run_python`
Input: `{ "code": str, "dry_run"?: bool = false, "timeout_s"?: int = 30 }`.
Same contract as the official tool: assign a JSON-serialisable dict to `result`. Values that can't be serialised fall back to `repr`.
Steps:

1. **L0, parse.** A `SyntaxError` returns line and column.
2. **L1, hint table.** Pure Python in `plumb_mcp/lint.py`. It's a list of known removals and renames, each with `removed_in`, `replacement` and an example. Each entry has a test that runs it on the pinned binary. An entry only fires when L2 confirms the name is missing, so it can't misfire on a version where the old name still works. The starting list below gets checked on 5.2.5 before an entry ships, and any I've misremembered get dropped:
   - `Mesh.use_auto_smooth` and `auto_smooth_angle` (removed 4.1)
   - `bpy.ops.export_scene.obj` and `import_scene.obj` (replaced by `wm.obj_export` and `wm.obj_import` in 4.0)
   - The `bgl` module (use `gpu`)
   - Principled BSDF socket renames from 4.0: `Specular` became `Specular IOR Level`, `Subsurface` became `Subsurface Weight`, `Emission` became `Emission Color`, `Clearcoat` became `Coat Weight`, `Sheen` became `Sheen Weight`, `Transmission` became `Transmission Weight`
   - `Mesh.calc_normals()`
   - `Material.shadow_method` and `blend_method` changes from EEVEE Next
   - Render engine identifiers
   - `vertex_colors` (use `color_attributes`)
   - The grease pencil v3 rename
3. **L2, live resolution.** The worker walks every statically resolvable chain against the running binary:
   - `bpy.ops.<mod>.<op>(...)`: the operator exists, each kwarg is a real property, and enum literals are valid
   - `bpy.types.X`: the type exists
   - `bpy.data.<collection>`: the collection exists
   - `bpy.context.scene.<...>`: each attribute along the path exists
   - **Alias propagation (B7).** A name bound exactly once in the snippet (`ob = bpy.context.object`, `me = ob.data`, `for m in bpy.data.materials:`) carries the RNA type of its right-hand side, so later `ob.foo` gets checked too. Names bound more than once, or bound from anything the resolver can't type, stay untyped. Polymorphic pointers get a union type: `Object.data` is the union of every ID type an object can hold (Mesh, Curve, Light, Camera, and the rest). An attribute access on a union is an error only if the name is absent from every member.
   - **Node-type inference (B7).** `n = tree.nodes.new("ShaderNodeBsdfPrincipled")` gives `n` that node type. `n.inputs["Specular"]` and `n.outputs[...]` with string literals are checked against the live socket names, which the worker gets by creating the node in a throwaway tree once per type and caching them. Socket lookups the resolver can't type (for example `node.inputs[name]` with a variable) aren't checked before exec. If one fails at runtime with a `KeyError`, the error is matched against the hint table and scored in S6 as "hinted after failure", never as "caught pre-exec".
   - **Hint-table names (B7).** If a name appears in the L1 hint table and in no RNA struct of the live index, it's an error before exec, even when the root type is unknown. A deprecated name the running binary no longer has anywhere can't be valid.
   - Any other attribute name that appears in no RNA struct and isn't a Python builtin gets a warning, not an error, because the root object's type is unknown.

   The name index is built once per worker start, takes about 20k names, and is cached on disk per Blender version.
4. **L3, runtime guards during exec.**
   - **Operator patching.** At worker start, before anything is patched, the worker captures the operator callables it uses itself (snapshot save and load, importers, `modifier_apply`, torus) into a private table. Then it patches `bpy.ops._op_create_function`, the same technique upstream's weak sandbox uses, so only snippet code goes through the guard and Plumb's own persistence never trips its own block list. Each guarded operator call checks `poll()` first. A failing poll raises `POLL_FAILED` with the current mode, the active object, the selection count, the fact that no area exists in background, and the matching `scene_edit` op or data-API equivalent. If `poll()` passes but Blender itself raises its `Operator bpy.ops.x.poll() failed, context is incorrect` `RuntimeError`, that also maps to `POLL_FAILED`.
   - **Blocked:** upstream's 4 operators (`wm.quit_blender`, `wm.read_factory_settings`, `wm.read_factory_userpref`, `wm.read_userpref`) plus `sys.exit`, `os._exit`, the persistence operators `wm.open_mainfile`, `wm.save_mainfile`, `wm.save_as_mainfile`, `wm.revert_mainfile`, every `wm.recover_*` operator, `wm.read_homefile` and `wm.save_userpref`. Plumb owns persistence, so the hints point to `scene_save` and `rev_checkout`.
   - stdout and stderr are captured.
   - A watchdog enforces `timeout_s`. If it fires, the server kills the worker through its Job Object, respawns it, and reloads the HEAD snapshot.
5. **Post-exec.**
   - Checks for NaN or inf transforms and zero-scale objects.
   - Computes a manifest diff.
   - Commits a new revision when the manifest diff is non-empty or the change signal SP13 picked reports a change (see "Commit rule" in 3.3).
   - Any exception after a partial mutation reloads HEAD and returns `rolled_back_to`. The scene is never left half-changed.

**What rollback covers.** Rollback restores blend-file state only, meaning everything a `.blend` snapshot holds. It doesn't undo files the snippet wrote to disk, changes to `sys.path`, `os.environ` or the working directory, imported modules, registered handlers or classes, or anything sent over the network. The tool description says so.

This isn't a security sandbox. The worker binds to 127.0.0.1 only and demands a random token per spawn, which keeps other local processes out. It doesn't stop a malicious agent. The README has to say so.

#### `verify`
Input:

```json
{ "tier": 1, "checks": ["all"], "objects": null,
  "ground_z": 0.0,
  "budgets": { "tris_total": 200000, "tris_per_object": 50000 },
  "tolerances": { "contact_mm": 1.0, "clearance_mm": 0.0, "penetration_mm": 0.5, "symmetry_mm": 1.0, "uv_overlap": 0.005 },
  "symmetry": { "Statue": "x" },
  "autofix": false, "autofix_ids": [] }
```

Checks:

| Tier | Check | Method (native) | Default fix op | Safety |
|---|---|---|---|---|
| 0 | `unapplied_scale`, `negative_scale` | manifest transforms | `apply_transform` | safe, but `review` when `data.users > 1` or the object has children (B3) |
| 0 | `nan_transform`, `empty_mesh`, `missing_material` | manifest | none | none |
| 0 | `tri_budget` | manifest evaluated tri counts | `modifier add DECIMATE` with the computed ratio | review |
| 0 | `aabb_ground` | manifest world AABB | (Tier 1 refines it) | none |
| 1 | `ground_contact` (floating, sinking) | **Support rule (B2):** an object is supported when its minimum distance to the ground plane or to any other object is at most `contact_mm`. Distances are measured in both directions: A's vertices against B's surface and B's vertices against A's surface, so a tabletop resting on inset legs counts as supported through the leg tops. With SP8's `min_gap` available, manifold pairs use it instead, which also catches edge-to-edge contact. An unsupported object is `floating`. Its gap is the shortest downward Embree ray from any of its vertices onto another object or the ground, the same rule `snap` uses. Lowest vertex below the ground by more than `penetration_mm` is `sinking`. | `transform translate z = -gap` (floating) or `+depth` (sinking) | safe |
| 1 | `interpenetration` | sort-and-sweep AABB broadphase, then manifold3d intersection volume per candidate pair. Non-manifold meshes fall back to an Embree inside test on surface samples. The depth estimate is the smallest extent of the intersection's AABB. | `transform translate` along that axis by depth plus 0.5 mm | review |
| 1 | `clearance` | Minimum distance for pairs within the margin. manifold3d `min_gap` where both meshes are manifold and SP8 confirmed the call, which is exact. Otherwise bidirectional vertex-to-surface distance (trimesh proximity, rtree), which misses edge-to-edge closest pairs and is therefore an upper bound on the true gap. Each finding says which: `"measure": {"gap_mm": 3.1, "exact": false}`. | translate | review |
| 1 | `manifold` | numpy edge-face incidence: boundary edges (1 face), non-manifold edges (more than 2), and winding conflicts. manifold3d construction certifies the result. | `scene_edit recalc_normals` or `mesh_process {object} steps=[fill_holes]` | safe / review |
| 1 | `normals` | signed volume below 0 means inverted. Winding conflicts mean inconsistent normals. | `recalc_normals outside=true` | safe |
| 1 | `degenerate`, `loose_parts` | face area below epsilon, connected components | `merge_by_distance`, delete debris | safe / review |
| 1 | `symmetry` (only objects named in the `symmetry` map) | mirror surface samples, `cKDTree` distance: max, mean, and the worst point | none. `scene_edit symmetrize` exists, but the verifier can't tell which side is the intended one, so the finding names both directions and the agent picks. | none |
| 1 | `uv` | missing UVs, out-of-[0,1] ratio, and overlap ratio = (sum of triangle areas minus union area) / sum, with the union from manifold3d `CrossSection` | `mesh_process {object} steps=[uv_unwrap]` | review |

Finding format:

```json
{ "id": "r0007:F3", "check": "interpenetration", "severity": "error",
  "objects": ["Chair.002", "Table"],
  "measure": { "volume_cm3": 41.2, "depth_mm": 18.7, "axis": "-y" },
  "threshold": { "penetration_mm": 0.5 },
  "message": "Chair.002 penetrates Table by 18.7 mm along -Y",
  "where": { "world_point": [0.41, -0.22, 0.73] },
  "fix": { "tool": "scene_edit", "args": { "ops": [ { "op": "transform", "names": ["Chair.002"], "translate": [0, -0.0192, 0] } ] } },
  "fix_safety": "review" }
```

`fix` is a literal tool call, `{tool, args}`, where `tool` is `scene_edit` or `mesh_process`, so the agent can pass it straight back. `autofix: true` applies every `safe` fix, plus any `review` fixes whose ids appear in `autofix_ids`, as a single revision, then verifies again and returns the before and after findings.

Finding ids carry the revision they were measured on (`r0007:F3`). `autofix_ids` must name findings from the current HEAD. Ids from any other revision fail with `STALE_FINDING` and the hint "re-run verify", because a fix measured on r0006 can be wrong on r0007.

#### `render_views`
Input: `{ "kind": "contact_sheet" | "final" | "turntable", "views": ["front","right","top","iso"], "passes": ["depth","normal","id","wire","clay"], "size": 384, "samples": 32, "frames": 48, "overlay_findings": true, "inline": false, "max_inline_px": 768 }`. A view can also be `{ azimuth_deg, elevation_deg, distance }`. Framing comes from the scene bounds automatically.

- `contact_sheet` runs in the native helper on the CPU and never starts Blender once geometry is cached. SP6 measured 239 ms for 4 views × 512² on 122,880 tris.
  - Embree casts one ray per pixel. The depth pass comes from hit distance, the normal pass from face normals, and the id pass from a hashed palette per object.
  - Clay is two-light Lambert.
  - Wire comes from barycentric distance to the nearest edge at the hit point, so it needs no second raster pass.
  - `overlay_findings` draws a marker and the measured number (for example "18.7 mm") at each finding's `world_point`.
- `final` and `turntable` (Tier 3) use Cycles in the worker, with OptiX and denoising behind the VRAM guard in section 7, or Cycles CPU when the guard says no. The worker enables the OptiX devices itself on every spawn, because `--factory-startup` leaves Cycles on `NONE`.
- **No Workbench tier.** The contact sheet covers diagnostics and Cycles covers beauty renders, so a Workbench tier would only add the GPU-context dependency of a headless OpenGL/Vulkan render. SP4 found Workbench does render in `--background` on this machine (1,116 ms for the first 320 px frame), so it stays available if a later need shows up.

Output: `{ path, inline_image?, grid: [rows, cols], views: [camera params], device, ms, vram_delta_mb }`.

#### `mesh_process`
Input: `{ "source": "C:/in/statue.glb" | { "object": "Statue" }, "steps": ["weld","clean","debris","fix_normals","fill_holes","manifold_check","decimate","manifold_check","uv_unwrap"], "target_tris": 20000, "export": { "path": "C:/out/statue.glb" }, "add_to_scene": { "name": "Statue", "location": [0,0,0] } }`.
Every step is optional and reports before and after stats plus its own time. Steps:

1. `weld` merges vertices within 1e-5 of the bbox diagonal.
2. `clean` removes degenerate faces, duplicate faces and unreferenced vertices.
3. `debris` drops components smaller than 1% of the largest component's area.
4. `fix_normals` makes winding consistent and points normals outward by signed volume.
5. `fill_holes` is a directed half-edge filler, about 60 lines of numpy and ours. SP12 proved it on a damaged 326k-tri closed mesh in 130 ms.
   - Boundary half-edges are the ones with no twin. The next boundary half-edge after `a→b` is found by rotating around `b` through the faces of that half-edge's own fan, which handles multi-face holes from adjacent deletions, not only the triangles and quads `trimesh.repair.fill_holes` covers.
   - Two holes that touch at a single vertex come out of that walk as one figure-8. The walk gets split into simple cycles wherever it revisits a vertex. Without the split, the centroid fan creates an edge shared by 4 faces, and SP12 caught exactly that.
   - Loops of 3 get one triangle. Longer loops get a fan around a new centroid vertex. Fill faces use the reversed boundary half-edges, so winding stays consistent.
   - Fallback: export to the worker and run `bmesh.ops.holes_fill`.
6. `manifold_check` certifies the mesh with manifold3d **and** a numpy edge-incidence count: every undirected edge in exactly 2 faces, and every directed half-edge unique. manifold3d alone isn't enough. SP12 showed it returns "No error" for a mesh with one 4-face edge, because it pairs half-edges without requiring the edge to be manifold. manifold3d 4.0 also raises `ManifoldError` on non-manifold input instead of returning a status (SP8), so the check catches the exception.
7. `decimate` runs fast-simplification quadric decimation to `target_tris`.
8. `manifold_check` runs again, because decimation can create non-manifold edges. On failure the pipeline reruns `weld`, `clean` and `fill_holes` once. If the mesh is still not manifold, it falls back to the Decimate modifier in the worker and reports which path it took.
9. `uv_unwrap` runs xatlas. Phase 0 found that xatlas 0.0.11 crashes the whole process with an access violation on an 81,920-tri closed sphere, whatever the dtype or API entry point and even with a 200 MB thread stack. It unwraps 20,480 tris in 2.6 s. The step only ever runs in the native helper, so a crash costs that call (`NATIVE_CRASHED`) and not the session. Input above `PLUMB_XATLAS_MAX_TRIS` (default 20,000 until Phase 2 bisects the real limit) goes to `smart_project` in the worker instead, and the step reports which path it took.

Repair always runs before decimation, because decimating triangle soup fails.

Output stats: tris, verts, components, boundary_edges, nonmanifold_edges, watertight, volume, bbox, Hausdorff distance to the input (sampled, symmetric, `cKDTree`), uv_overlap_ratio, and per-step ms.
A file source with no `add_to_scene` never touches Blender. `add_to_scene` hands an `.npz` to the worker, which builds the mesh with `foreach_set` in one transaction. An `{object}` source exports that object's evaluated mesh, processes it natively, and writes the result back over the object's mesh data as one revision (unless only `export` is given).

#### `rev_log`, `rev_diff`, `rev_checkout`
- `rev_log { branch?, all?: false, limit?: 20 }` returns `{ head, branches: {name: rev}, revs: [{ rev, parent, branch, tool, summary, ts, diff_stats, verify_errors }] }`.
- `rev_diff { a, b = "HEAD", detail?: false }` diffs two stored manifests natively.
- `rev_checkout { target, mode: "rollback" | "switch", new_branch? }`. The mode is required, so an agent never moves a branch tip by accident:
  - `rollback`: `target` must be a revision on the current branch. The branch tip moves back to it. Later revisions stay addressable by id through `rev_log all=true` and are never deleted by a rollback.
  - `switch`: `target` is a branch name or any revision. HEAD moves there and no branch tip changes. A bare revision id leaves HEAD detached, and the next commit fails with `INVALID_ARGS` until the agent passes `new_branch`.
  - `new_branch` with `target = "HEAD"` only writes a pointer to `refs.json`. That's the O(1) branch create, with no file load.
  - Any checkout that changes the scene loads one `.blend`. SP2 measured 5.5 to 10.6 ms for a small scene and SP3 20.5 ms for 1M tris on a warm file cache. S3 measures it in context.

#### `bpy_lookup`
Input: `{ "query": str, "limit"?: 10 }`.

- `bpy.ops.mesh.primitive_cube_add` returns the description and the parameters, with types, defaults and enum items.
- `bpy.types.Mesh` returns its properties and functions.
- `node:ShaderNodeBsdfPrincipled` creates the node in a throwaway node tree and lists its real socket names.
- Free text runs a fuzzy search over the cached RNA index.

Answers come from the running binary, so they can't go stale. It replaces `get_python_api_docs` and `search_api_docs`. We don't replace `search_manual_docs`.

#### `status`
Returns server version, Blender path and version, worker PID, alive flag, uptime, RSS and restart count, the last 20 call latencies, repo path and HEAD, and NVML free VRAM.

### 3.3 Revisions, transactions and the geometry cache

```
<scene>.plumb/
  refs.json            {"head": "main", "branches": {"main": "r0007", "dark": "r0005"}}
  log.jsonl            one line per revision: rev, parent, branch, tool, args digest, summary, diff stats, ts
  source.json          fingerprint of the source .blend (path, size, mtime_ns, sha256, rev), see scene_open
  revs/r0007.blend     snapshot (save_as_mainfile copy=True, compress=False, relative_remap=True)
  revs/r0007.json      manifest
  geom/<key>.npz       evaluated LOCAL-space geometry: V float32, F int32, UV float32
  tmp/
```

- **Manifest (B1).** The worker computes it after every mutation.
  - **Per object:** name, type, data name, `data.users` (B3), parent and `matrix_parent_inverse`, collections, `matrix_world`, world AABB, evaluated vert, face and tri counts, material slots, visibility flags, custom properties, a modifier-stack signature (type, name, and an RNA digest of each modifier's properties), a constraint signature, and the data hash below.
  - **Mesh data hash:** BLAKE2b over every layer in `mesh.attributes` (name, domain, data type, raw values through `foreach_get`). That covers positions, the edge and corner topology, UV maps, `sharp_edge`, `sharp_face`, `material_index`, color attributes and any custom attribute. Vertex-group names and weights are added (a Python loop over `vertices[].groups`, only on meshes that have groups), and so is every shape key (name, value, mute, relative key, vertex group, and `co` through `foreach_get`).
  - **Datablock digests:** one RNA digest per material, node group, light, camera, world and scene. The digest walks the struct's `bl_rna.properties`. It records scalar values, follows pointers to other IDs by name only, and for node trees records every node (type, name, properties, input `default_value`s) and every link. Scene settings include render, Cycles, view, unit and frame-range settings plus the active camera. The same walker produces the modifier and constraint signatures.
  - **Cost (SP3):** hashing every attribute layer is 1.3 ms on the 70-object room but 239 ms on a 1M-tri mesh, where the snapshot save itself is only 15.6 ms. Hashing dominates commit cost on large meshes.
  - **Ceiling and upgrade path:** every mesh is rehashed on every commit. The upgrade, done in Phase 4 if the 1M-tri row (H13) shows it matters, is to rehash only meshes that the depsgraph handler reported with `is_updated_geometry` since the last commit. SP13 showed the handler reports those reliably once the worker calls `view_layer.update()`.
- **Commit rule (B1, decided by SP13).**
  - Read-only calls never commit.
  - A successful `scene_edit` always commits.
  - A successful `run_python` commits when the manifest diff is non-empty, or when `depsgraph_update_post` reported any ID update after the worker forces `view_layer.update()`. SP13 needs both signals, because each covers what the other misses:

    | Edit (SP13) | depsgraph signal after `view_layer.update()` | manifest digest |
    |---|---|---|
    | transform, mesh vertex, material node value, light, world color, frame range, vertex-group weight, `sharp_edge` attribute | yes | yes |
    | `scene.cycles.samples` (render setting), custom property | **no** | yes |

    `bpy.data.is_dirty` never changed for any of the 10 edit types in `--background`, so Plumb doesn't use it. Without `view_layer.update()`, the depsgraph handler never fired either.
  - Residual risk: an edit that touches a datablock the digest doesn't cover and doesn't tag the depsgraph (a Text datablock, say) produces no commit. Such a call returns a warning that nothing was committed, and `scene_edit` is the documented way to change scene state.
  - A commit writes the snapshot, the manifest and one log line, then advances the branch.
- **Atomicity.** Failure after partial mutation reloads the HEAD snapshot. Lint failures happen before exec, so there's nothing to roll back.
- **Undo stack (SP1).** In-memory undo works in `--background` once an undo step has been pushed. One `ed.undo()` restored a mesh vertex, an object location, a material node value and a scene setting together in 4.0 ms. `ed.undo.poll()` returns `False` even then, so the call has to bypass the poll guard. The snapshot reload stays the rollback mechanism, because it's what every test exercises and it measured only 5 to 20 ms in SP2 and SP3. `ed.undo_push` before each `run_python` plus `ed.undo()` on failure is a Phase 4 optimization, adopted only if a Blender test shows identical manifests to the snapshot path across the whole S6 corpus.
- **Snapshot retention.** Every revision keeps its `.blend` by default.
  - **Ceiling:** one full .blend per commit. SP3 measured 0.85 MB for the 70-object room and 32.6 MB for a 1M-tri mesh, so a 200-commit session on a 1M-tri scene would write about 6.5 GB. There's 97 GB free.
  - **Policy:** `PLUMB_KEEP_SNAPSHOTS` (default `all`) can be set to an integer N. Plumb then deletes snapshot files of revisions that are more than N commits behind every branch tip, and aren't a branch tip themselves. Their manifests and log lines stay, so `rev_log` and `rev_diff` still work, and `rev_checkout` to one of them returns `NOT_FOUND` with a hint.
  - **Upgrade path:** keep every Kth commit as a full snapshot and replay the `scene_edit` op log in between, which works because ops are deterministic.
- **Geometry cache, local space.** The key is BLAKE2b of (mesh data hash, modifier signature). It adds the `matrix_world` of every object a modifier or constraint references (Boolean, Shrinkwrap, Array with an object offset, and similar) only when such references exist.
  - The cache stores evaluated geometry in object-local space. The native helper applies `matrix_world` from the manifest in numpy.
  - A pure transform, which includes most `autofix` fixes, changes no key, so re-verifying after it never calls the worker.
  - `verify` and `contact_sheet` ask the worker to export only objects whose key isn't cached yet.

### 3.4 Worker protocol

1. Spawn: `blender.exe --background --factory-startup --python-exit-code 1 --python src\plumb_mcp\worker\main.py -- --parent-pid <pid>`.
   - The auth token goes in the environment (`PLUMB_WORKER_TOKEN`, 32 hex), never in argv, where any local process can read it from the command line.
   - The environment also carries `PLUMB_PKG_DIR` (section 2.1) and a Plumb-owned `BLENDER_USER_RESOURCES`.
   - **stdin is `DEVNULL`.** Phase 0 found that a child which inherits the stdio MCP server's stdin blocks at startup, because the server's reader thread has a synchronous `ReadFile` pending on that same pipe. That's the bug that breaks upstream's `_for_cli` tools on Windows (see "Phase 0 findings"). stdout and stderr are new pipes.
   - Always launch `blender.exe`, never `blender-launcher.exe`, so the PID we hold is the real process.
2. The new process is assigned to the server's Windows Job Object right after spawn. The job has `KILL_ON_JOB_CLOSE` and a per-process commit cap (`PLUMB_WORKER_MEM_MB`, default 3072). SP9 proved both: closing the job kills Blender in 18 ms, and with a 1024 MB cap a 1,500 MB allocation fails with `MemoryError` while the process survives. The cap limits commit charge, not RSS, so it was tested with an OptiX render inside it: peak commit 1,639 MB under the 3,072 MB cap (SP5). This takes about 60 lines of `ctypes` in `winjob.py`. `scripts/doctor.py` already holds the proven version. The native helper goes into the same job.
3. The worker enables Cycles devices once per spawn: `compute_device_type = "OPTIX"`, `refresh_devices()`, `use = True` on OptiX devices only. `--factory-startup` leaves Cycles on `NONE`, so without this every Cycles render runs on the CPU.
4. The worker binds `127.0.0.1:0` and prints `PLUMB_WORKER_READY {"port": N, "pid": P, "blender": "5.2.5"}` with `flush=True`. The client reads stdout until it sees that line, with a 60 s timeout.
5. Background threads drain stdout and stderr into a 200-line ring buffer. A blocked pipe buffer would deadlock Blender on Windows.
6. Framing is one JSON object per line: `{"id", "token", "method", "params"}` in, and `{"id", "ok", "result" | "error", "ms", "stdout"}` out. SP2 ran this shape of blocking loop on Blender's main thread, called `open_mainfile` inside a request, and kept serving afterwards, with 0.1 to 0.3 ms round trips for `ping`.
7. There's one authenticated connection, and an asyncio lock serialises calls because `bpy` is single-threaded. The worker exits on EOF or on a bad token.
8. Methods: `ping`, `open`, `query`, `edit`, `exec`, `lint_resolve`, `snapshot`, `load_snapshot`, `export_geometry`, `import_geometry`, `lookup`, `render`, `save_as`.
9. The worker spawns on the first call that needs Blender. `PLUMB_PREWARM=1` (off by default) spawns it in the background at server start instead. The benchmark uses the default, so native-only calls really never start Blender, and cold-start numbers are measured from server launch either way.
10. After `PLUMB_IDLE_S` (default 900) with no calls, the worker shuts down, and so does the native helper. Each respawns on the next call that needs it. The benchmark sets `PLUMB_IDLE_S=30` for the idle-footprint row (S7) and says so.
11. On respawn, the worker reloads the HEAD snapshot.

**Native helper protocol.** `python -m plumb_mcp.native`, spawned by the server with its own new stdin and stdout pipes, speaks the same JSON-lines framing over them. Geometry moves as `.npz` paths, never inline. If the helper exits mid-call (a segfault in a wheel, such as the xatlas crash Phase 0 found), the server returns `NATIVE_CRASHED` with the last 50 stderr lines and respawns the helper on the next call.

### 3.5 Agent instructions (sent at MCP initialize, under 300 words)

> Use `scene_edit` for standard modelling and layout. `run_python` is the escape hatch. Its rollback restores the scene only, not files you write or modules you import, and inside it `bpy.data.filepath` is a snapshot path (use `scene_query path`). Every mutating call returns `rev` and `diff`, so you rarely need to re-query. Run `verify` with tier 1 before you say a scene is done, and apply its `fix` ops or use `autofix` with ids from the latest `verify`. To undo, `rev_checkout mode=rollback` to an earlier revision. To try a variant, `rev_checkout` with `new_branch`. Use `bpy_lookup` before writing unfamiliar `bpy`. Images are for humans, so prefer numeric findings.

### 3.6 How the official 26 tools map to Plumb

| Official | Plumb |
|---|---|
| `execute_blender_code` | `run_python` |
| `execute_blender_code_for_cli` | `scene_open(path)` then `run_python`. The worker is warm, so no CLI variant is needed. |
| `get_objects_summary`, `get_object_detail_summary` | `scene_query objects` / `object` |
| `get_blendfile_summary_{datablocks,missing_files,of_linked_libraries,path_info}` (+ 4 `_for_cli`) | `scene_query datablocks / missing_files / libraries / path` |
| `get_blendfile_summary_usage_guess` (+ `_for_cli`) | not provided |
| `get_python_api_docs`, `search_api_docs` | `bpy_lookup`, live and exact to the version |
| `search_manual_docs` | not provided |
| `get_screenshot_of_{area,window}_as_image`, `get_screenshot_of_window_as_json` | not provided (GUI). `render_views` is the headless substitute. |
| `jump_to_*` (4) | not provided (GUI) |
| `render_thumbnail_to_path`, `render_viewport_to_path` | `render_views kind=final` (Cycles; there's no Workbench or viewport tier) |

---

## 4. Head-to-head benchmark

### 4.1 Systems under test

All three run on the same machine, the same `blender.exe` (5.2.5, SHA-256 checked), the same `mcp` SDK version, and the same client driver (`bench/driver.py`, MCP over stdio). Each runs in its best documented configuration.

| Id | What | Launch |
|---|---|---|
| `plumb` | Plumb, warm worker auto-spawned | `.venv\Scripts\plumb-mcp` with `PLUMB_BLENDER=<blender.exe>` |
| `official_warm` | Official `blender-mcp` stdio server plus the add-on in warm headless mode. This is the primary baseline. | Isolated `BLENDER_USER_RESOURCES=<iso>`. `blender.exe --command extension build --source-dir=third_party\blender_mcp\addon\blender_mcp_addon --output-dir=<iso>\build`, then `blender.exe --online-mode --background --factory-startup --command extension install-file <zip> --repo user_default --enable`, then `blender.exe --online-mode --background <scene.blend> --command blender_mcp --port 9876`, then `.venv-official\Scripts\blender-mcp` with `BLENDER_MCP_HOST=127.0.0.1`, `BLENDER_MCP_PORT=9876`, `BLENDER_PATH=<blender.exe>` |
| `official_cli` | The same official server with no add-on running. Only `*_for_cli` tools. | `.venv-official\Scripts\python bench\official_cli_shim.py` with `BLENDER_PATH`, `BLENDER_MCP_HOST=127.0.0.1`, a `BLENDER_MCP_PORT` nothing listens on, and the same isolated `BLENDER_USER_RESOURCES`, so the Blenders it spawns load the same clean profile as `official_warm` and never the user's own |
| `official_gui` | Capability check plus one footprint-only row, never timed | GUI Blender with the add-on in its documented default setup (GUI launch, bridge autostart). It's run once by hand to confirm the screenshot and jump tools work on Windows, and the driver records its idle process-tree RSS and commit 30 s after the port opens. |

**The `official_cli` shim, disclosed.** As shipped at `dbbf836`, every `*_for_cli` call deadlocks on Windows when the server runs over stdio, which is how every MCP client launches it. The Phase 0 smoke test reproduces it: no reply after 20 s, and upstream's own 120 s timeout is what finally ends the call. The cause: upstream's `run_blender_cli` calls `subprocess.run(capture_output=True)` without `stdin`, so Blender inherits the server's stdin pipe, and Windows blocks Blender's startup on that pipe while the server's reader thread has a synchronous read pending on it. `bench/official_cli_shim.py` changes one thing. It runs the unmodified upstream server after making `subprocess.run` default to `stdin=DEVNULL`. No upstream file is touched. COMPARISON.md and the video name the shim, the capability matrix lists "`_for_cli` on Windows over stdio: hangs as shipped", and a bug report with the repro is drafted for upstream (filing it is the user's call). `test_official_cli_as_shipped_deadlocks` fails the day upstream fixes it, and the shim gets dropped then.

**`BLENDER_MCP_HOST`.** Upstream opens an `AF_INET` socket, so `localhost` can only ever resolve to `127.0.0.1` and there's no IPv6 fallback to avoid. SP7 confirmed it: `getaddrinfo("localhost", AF_INET)` returns only `127.0.0.1`, and refused connects cost the same on both names. We still set `BLENDER_MCP_HOST=127.0.0.1` so no name lookup is involved, and we don't claim it changes the timing.

**Probe-delay accounting for `official_cli`.** Before spawning Blender, `execute_blender_code_for_cli` tries to connect to the add-on socket. SP7 measured what that costs when nothing listens: a refused connect takes **about 2,030 ms median** (2,010 to 2,055 ms over 20 samples) on this machine, on `127.0.0.1` and on `localhost` alike, because Windows retries the SYN after a reset. COMPARISON.md reports `official_cli` twice: raw, and with that delay subtracted per call. Readers get both numbers. Every driver run re-measures the delay and records it in `provenance.probe_delay_ms`.

### 4.2 Fairness rules

1. **Pre-registration, with independent authorship (B5).**
   - Antigravity (Reviewer/Tester) owns the ground truth from Phase 1, before most of Plumb exists: `bench/checker.py`, `tests/fixtures/gen_fixtures.py`, the ground-truth JSON schema, and `bench/HYPOTHESES.md` (H1 to H13 below, with their exact metrics and verdict rules). The builder may read them but doesn't edit them. Changes go through Antigravity.
   - **Seeds.** While building, everyone uses the dev seeds 1 to 9. At `bench-v1` tag time Antigravity draws fresh held-out seeds, which nobody has built or tuned against, and the official benchmark uses only those. Results on dev seeds may appear in an appendix, labelled as such.
   - **Stale corpus.** `bench/stale_corpus.json` has two halves of 25 snippets each (20 failing plus 5 controls). Half A is written by the builder. Half B is written by Antigravity without seeing `lint.py`'s hint table. S6 reports both halves separately, so a hint table tuned to its own corpus shows up as a gap between them.
   - Scenario traces, official `bpy` strings (`bench/official_bpy/*.py`), the corpus, ground truth and `checker.py` get committed and tagged `bench-v1`. Antigravity signs off on them before the first full run. Every result records the tag. If a trace changes after results exist, it gets a new tag and every system is rerun.
2. **Idiomatic official traces (B6).** Official traces use official tools wherever one exists. Everything else goes through `execute_blender_code` written the way upstream's `prompts.yml` recommends. Under "Object Types & Creation" it says: "Operators for standard primitives - handle defaults and collection linking. Data API for procedural/batch creation - avoids side effects (selection changes, etc.)." So the 24 books, the chair parts and every other batch use the data API in one call, and single standard primitives may use operators with mode, active object and selection set explicitly. There are no `bpy.ops` loops for batch work. Each official call returns the state the next step needs inside its own `result` dict, the way a competent agent would. The reviewer checks that each official `bpy` string is a reasonable best effort and not a strawman.
3. **The official CLI path does stateful work legitimately.** Each step opens the file, runs the code, saves, and returns.
4. **Capability and speed stay separate.** If a system lacks a feature, the result is "N/A" or "needs custom bpy". It never counts as a timing win. The capability matrix is its own table.
5. **Like-for-like races only.** When output types differ, as in S5, both times appear under the label "different outputs", not as a speed ratio.
6. **Correctness comes from an independent checker (B8).** `bench/checker.py`, owned by Antigravity, imports nothing from `plumb_mcp`. It opens each system's final saved output in a fresh Blender process and uses different algorithms from Plumb's verifier, which never grades Plumb.
   - **Interpenetration:** the volume of a Boolean modifier `INTERSECT` with `solver='EXACT'` between copies of the two objects, measured with `bmesh.calc_volume()` on the evaluated result. A pair fails above 0.1 cm³. `BVHTree.overlap` isn't used, because it reports touching faces as overlaps and misses full containment.
   - **Manifold and watertight:** re-imported GLBs are welded by position first (`bmesh.ops.remove_doubles`, 1e-6 m, on a copy), because both xatlas and the glTF exporter split vertices along UV seams and the raw import is never manifold. Then `BMEdge.is_manifold` on every edge, and the signed volume from `calc_volume(signed=True)` for orientation.
   - **UV overlap:** a 2048² raster over [0,1]². Pixel (i, j) is sampled at its centre ((i + 0.5)/2048, (j + 0.5)/2048). A triangle covers a pixel when the centre is inside it or on an edge that passes the top-left tie rule, so a centre on an edge shared by two triangles counts once. Overlap ratio = pixels covered at least twice / pixels covered at least once.
   - **Hausdorff:** symmetric, on 50k area-weighted surface samples per mesh, with `scipy.spatial.cKDTree`.
   - **S5 images:** the checker reads the path each `render_thumbnail_to_path` call returns in `filepath`, which upstream writes to `bpy.app.tempdir/blender_mcp/<basename>`, clamped to 320 px on the long side. The driver copies each file out before that Blender exits, because Blender deletes its temp dir on exit. The Phase 0 smoke test already does this.
7. **Cold numbers include everything.** Plumb's cold numbers include spawning the worker. Official warm cold-start includes launching Blender, loading the add-on and opening the port.
8. **One Blender at a time.** No two Blender instances run at once, except where S8 needs it. Before each run the driver checks for at least 3 GB of free RAM and kills only the PIDs it launched.
9. **Randomised interleaving.** For each repetition, the system order is shuffled with a fixed seed (default 1234). Before the first repetition there's one untimed Blender launch so both sides start with a warm OS file cache. "Cold" in this report means a fresh process with a warm file cache. We say that wherever cold numbers appear.
10. **Raw data ships with the results.** That includes every sample, every call log, every failure and its error text, and pip freezes of both venvs.
11. **Losses get reported.** COMPARISON.md has a "Where the official server wins or ties" section, and it appears in the video too.

### 4.3 Hypotheses (pre-registered, direction included, may be refuted)

| Id | Hypothesis | Why |
|---|---|---|
| H1 | Plumb is at least 5× faster than `official_cli` on S1 wall time | `official_cli` starts Blender on every call |
| H2 | On the S1 equal-call trace, Plumb and `official_warm` land within ±25% of each other | Same transport and same Blender. Plumb's manifest and diff work adds overhead. A gap this small is neutral, not a win. |
| H3 | `official_warm` has a lower peak process-tree RSS than Plumb on S2 and S4 | Plumb runs Blender plus a native helper holding numpy, scipy, trimesh and Embree. We expect to lose this. |
| H4 | Plumb leaves the scene intact after 100% of failing S6 snippets, and `official_warm` leaves it intact on fewer. `official_cli` is intact by construction (a failing snippet never reaches its save), and gets credit for it. | Rollback versus raw exec in a live session |
| H5 | Plumb catches at least 90% of S6 stale or removed API snippets before execution, under the strict definition in S6, with 0 false positives on the 10 valid controls. Reported separately for corpus half A (builder) and half B (Antigravity, written blind to the hint table). | Live-RNA lint |
| H6 | The native S4 pipeline beats the official `bpy` pipeline on wall time | Uncertain. Blender's Decimate is also compiled C, and the result could go either way. |
| H7 | Plumb's S2 recall is 100% at the planted magnitudes, with 0 false positives on the 5 clean controls, inset-support shapes included | Exact numeric checks, bidirectional support rule |
| H8 | Plumb recovers from a worker kill in under 5 s with zero state lost since the last commit | Respawn plus snapshot |
| H9 | Idle footprint: once `PLUMB_IDLE_S` has expired and the worker and native helper have exited, Plumb's process tree (the server alone) uses less than 25% of the RSS and of the commit of `official_warm`'s idle tree (`blender-mcp` plus its always-on Blender) | Lazy, idle-terminated children versus a Blender that runs all the time |
| H10 | CPU-seconds (job user plus kernel time) on S1a: Plumb uses at most 0.2× `official_cli`'s and at most 1.25× `official_warm`'s | One warm Blender versus one Blender per call. Plumb's hashing and snapshots cost CPU, hence the 1.25× allowance. |
| H11 | Bytes written on S1a: Plumb writes more than `official_warm` (expected loss: one `.blend` snapshot per commit) and within ±50% of `official_cli`, which also saves on every call | Snapshot-per-commit overhead, disclosed rather than hidden |
| H12 | Peak job commit on S4: Plumb's native path needs less than half of the official `bpy` pipeline's | No Blender process, and no 400k-tri import into Blender's data structures |
| H13 | One `scene_edit transform` on a 1M-tri scene takes Plumb at least 3× as long as the equivalent `execute_blender_code` on `official_warm` (expected loss) | SP3: 239 ms to hash every attribute layer plus 16 ms to save the snapshot, on every commit |

### 4.4 Scenarios

Fixtures come from `tests/fixtures/gen_fixtures.py`, which Antigravity owns from Phase 1 (rule 1). It's seeded, generates everything procedurally (no third-party assets, so no license problems), and writes ground-truth JSON next to each fixture. Development uses seeds 1 to 9, and the official run uses held-out seeds drawn at `bench-v1`.

**S1. Parametric room assembly.**
- Builds a reading room of about 70 objects: a 6×4 m floor, a table (top plus 4 legs), 4 chairs of 6 parts each, a bookshelf (frame plus 4 shelves), 24 books with seeded sizes, a lamp, a camera and a sun. That takes 12 steps.
- **S1a, equal structure.** Each system makes 12 mutation calls plus 12 state queries, 24 calls in all.
  - Plumb uses `scene_edit` and `scene_query`.
  - `official_warm` uses `execute_blender_code` and `get_objects_summary`.
  - `official_cli` uses `execute_blender_code_for_cli` and saves inside each call. Queries go through the same tool, because `get_objects_summary` has no CLI variant.
- Plumb's object queries in S1a come from the manifest cache. The work isn't hidden: each `scene_edit` call pays for computing the manifest before it returns, and that time is in its latency. COMPARISON.md states this next to the S1a table.
- **S1b, idiomatic, 12 calls per system (B6).** Every system makes exactly the 12 mutation calls and nothing else. Each gets its own row and the same chart, so the idiomatic comparison is like-for-like.
  - Plumb reads the state it needs from each envelope's `diff`.
  - `official_warm`: each `execute_blender_code` call builds its step with the data API (`prompts.yml`) and returns the names, world AABBs and counts the next step needs in its own `result`.
  - `official_cli`: the same code through `execute_blender_code_for_cli`, which also saves the file inside the call and returns the same `result`.
- The checker verifies the object count, each part's world AABB to within 1 mm of the spec, no chair penetrating the table, and everything resting on the floor.

**S2. Defect detection and correction loop.**
- There are 9 defect scenes: one per class plus one with all 8 combined, about 120k tris. There are also 5 clean controls. Two of them exist to catch false `floating` findings (B2): a tabletop resting on four legs inset 80 mm from its edges, and a 1.2 m wide box on a 0.3 m pedestal. In both, the lowest vertices of the supported object hang in the air and only the inner faces touch. The classes and their planted magnitudes:
  - floating, 30 mm gap
  - interpenetration, 20 mm
  - unapplied scale (2, 2, 0.5)
  - inverted normals on a whole mesh
  - a non-manifold hole of 6 deleted faces
  - asymmetry, one side displaced 15 mm on an X-symmetric mesh
  - UV overlap, two islands stacked with 30% overlap
  - a 60k-triangle object against a per-object budget of 20k
- Each fixture's ground-truth JSON lists which objects are meant to be symmetric and on which axis. Plumb's trace passes that list as `verify`'s `symmetry` map, because the symmetry check only runs on declared objects. An agent would get the same information from the task description.
- Plumb runs: `scene_open`, `verify tier=1`, `verify autofix` (passing the review fix ids its findings return), `verify` again, `scene_save`.
- The official server has no built-in detection, so that row reads N/A.
- A separate, clearly labelled row times `bench/official_bpy/s2_checks.py`. It's about 150 lines of `bpy` we wrote, the kind a competent agent would write, run through `execute_blender_code`. It covers 4 of the 8 classes: floating (`ray_cast`), interpenetration (`BVHTree.overlap`, the tool an agent would reach for, even though the checker doesn't trust it, see rule 6), unapplied scale, and non-manifold edges (`bmesh`). It then fixes what it found with the parameters it measured. It isn't an upstream feature, and the label says so.
- Metrics:
  - per-class precision and recall against ground truth
  - wall time until the checker says clean. Asymmetry is detect-only: it counts toward recall but is left out of the "clean" criterion for every system, since no tool can know which side was intended.
  - number of calls
  - image pixels sent to the agent
  - collateral damage: any non-defect object that moved more than 0.1 mm

**S3. Rollback and branch recovery.**
- The script:
  1. Run S1 steps 1 to 10, one revision each.
  2. Step 11 is destructive: a boolean that wrecks the table, and all chairs deleted.
  3. Recover the state after step 8.
  4. Branch `dark` and change the materials there.
  5. Diff `main` against `dark`.
  6. Switch back to `main`.
- Plumb uses `rev_checkout`, `rev_checkout new_branch`, `scene_edit` and `rev_diff`.
- `official_warm` follows the manual equivalent an agent would use. Each step's own `execute_blender_code` call ends with `save_as_mainfile(copy=True)` to a numbered checkpoint (B6), so checkpoints cost no extra calls. Recovery is one `execute_blender_code` call that runs `open_mainfile` on the step-8 checkpoint and returns the restored object summary in its `result`. The diff compares the summaries those step calls already returned, client-side. The driver counts every call.
- If `open_mainfile` inside the background add-on breaks the official bridge, we report what happened as observed.
- `official_cli` already writes one file per step, so recovery means picking the right file. We credit that.
- The checker requires the restored state to match the step-8 reference manifest exactly: the same object set, transforms within 1e-6, and identical mesh hashes.
- Metrics: recovery ms, calls, exact-restore pass or fail, and bytes of checkpoint disk.

**S4. Cleaning messy AI-style meshes.**
- There are 3 fixtures: a 400k-triangle "statue", a 250k torus-knot, and a 150k hard-surface assembly. Each is written as GLB triangle soup with these planted problems:
  - no shared vertices
  - 2% of faces flipped
  - 0.5% of faces deleted, leaving holes
  - 1% duplicate faces
  - 200 degenerate slivers
  - 30 debris islands
- Each one keeps its clean source for comparison.
- The target spec:
  - debris removed: no component smaller than 1% of the largest component's area (the hard-surface fixture is generated as one connected, boolean-unioned body, so this rule means the same thing for all three)
  - watertight
  - outward normals
  - at most 20k tris
  - UVs inside [0,1] with overlap under 1%
  - symmetric sampled Hausdorff distance to the clean source at most 1% of the bbox diagonal
  - GLB output
- Each fixture is also written as binary PLY, the other format AI mesh generators commonly emit. The PLY variant gets its own rows, so import cost isn't hidden inside one format.
- Plumb does it in one `mesh_process` call that never starts Blender.
- Both official modes use `execute_blender_code` or the CLI variant with `bench/official_bpy/s4_cleanup.py`, about 60 lines. It imports the glTF or PLY, merges by distance first (separating loose parts on unwelded soup would make every triangle its own part), separates loose parts and deletes those under the 1% area threshold, joins the rest, makes normals consistent, fills holes (`mesh.fill_holes`, sides=0), applies a collapse Decimate with ratio = target / current, runs smart UV project, and exports glTF. This is the same step order as Plumb's pipeline.
- **Per-step timings.** The official script records `time.perf_counter()` around each step and returns the timings in `result`. Plumb's `mesh_process` reports per-step ms already. COMPARISON.md shows both breakdowns side by side.
- **CLI timeout.** `execute_blender_code_for_cli` has a fixed 120 s timeout. Phase 5 first runs the official script once through `official_warm` on the 400k statue and checks that the per-step total, plus Blender start and the probe delay, fits within 120 s. If it doesn't, the `official_cli` S4 row is reported as "times out at 120 s (upstream limit)" with the warm per-step breakdown. It's not dropped and not counted as a Plumb speed win.
- Metrics: wall time, per-step time, peak process-tree RSS, peak job commit (H12), each component of the spec checked independently, and output tri count.

**S5. Diagnostic multi-view images.**
- The scene is the 120k-tri S2 combined defect scene, with 4 views.
- Plumb makes two calls:
  - `render_views contact_sheet`: 5 passes at 512 px, CPU only, with findings overlaid
  - `render_views final`: 4 Cycles views at 320 px, the same size the official thumbnail clamps to
- `official_warm` makes one `execute_blender_code` call that sets Cycles to CPU (as upstream's own test does), then per view one `execute_blender_code` call to place the camera and one `render_thumbnail_to_path` call. Those give beauty images only. The driver reads each returned `filepath` and copies the PNG out before Blender exits (rule 6).
- Upstream's thumbnail code lowers samples for `BLENDER_EEVEE_NEXT`, an engine id that no longer exists in 5.2 (SP4 found the static enum is just `BLENDER_EEVEE`). An EEVEE scene would therefore render the thumbnail at full scene samples. S5 uses Cycles, where the sample override does apply, and the report notes the EEVEE gap.
- These are different outputs, so the comparison is time, VRAM delta and bytes sent to the agent side by side, with no speed ratio.
- Correctness: the checker confirms image size and pass count, and that each ground-truth defect gets a marker inside the frame in at least one view.

**S6. Stale API and context-error corpus.**
- `bench/stale_corpus.json` has 50 snippets: 40 failing and 10 valid controls, split into half A (builder) and half B (Antigravity, written without seeing the hint table). Each half is scored on its own (rule 1).
- The failing categories:
  - removed attributes
  - renamed operators
  - renamed node sockets
  - poll and context failures (edit-mode operators with no active object, `view3d.*` in background)
  - partial-failure mutations (three objects created, then an exception on line 4)
  - blocked operators
- Each entry carries the expected error on 5.2.5, `fix_tokens` (the correct replacement API), and a modern equivalent.
- `tests/blender/test_stale_corpus.py` keeps the corpus honest. On raw 5.2.5, each failing snippet must fail as documented and its modern equivalent must succeed. A snippet that works on 5.2.5 can't count as stale.
- Every snippet runs against a fresh copy of the same reference scene.
- Scoring per snippet (B7):
  - **Caught pre-exec:** the system returned the error without executing any statement of the snippet. Only a lint or resolve stage can earn it. An error raised during execution doesn't count, even when nothing had changed yet.
  - **Hinted after failure:** the snippet ran and failed, and the returned error still names the fix (for example a runtime `KeyError` on a renamed socket that Plumb maps to its hint). It counts toward "hint correct" but never toward "caught pre-exec".
  - **Hint correct:** the error text contains a `fix_tokens` entry.
  - **Mutation before failure:** published per snippet for every system, and measured, not inferred: the manifest right before the failing statement against the manifest before the snippet. This is what makes "scene intact" meaningful for the partial-failure category.
  - **Scene intact:** the manifest after the failure equals the one before. Each system saves the scene its own way and the checker reads the file.
  - Time to the error.
- On the controls we measure the false-positive rate. S6 is deterministic, so it runs N = 1 per system (4.5).

**S7. Cold and warm latency and memory.**
- **Probe that reaches Blender on every system.** The datablock summary: Plumb `scene_query section=datablocks` (always a worker round trip), official warm `get_blendfile_summary_datablocks`, official CLI `get_blendfile_summary_datablocks_for_cli`. The three return the same kind of answer, so this is the like-for-like latency probe.
- **Identical-code exec probe.** The same snippet, `result = {"n": len(bpy.data.objects)}`, through Plumb `run_python`, `official_warm` `execute_blender_code` and `official_cli` `execute_blender_code_for_cli`, 200 times each (50 for `official_cli`). It isolates per-call exec overhead (lint, guard and commit check against raw exec) from tool design.
- **Cold start.** N fresh launches per system (4.5), timed from process spawn to the first successful datablock probe. Plumb's number includes the worker spawn. Official warm includes the Blender launch, the add-on load, waiting for the port, starting `blender-mcp` and `initialize`. Official CLI covers `blender-mcp` plus the first `_for_cli` call.
- **Warm trivial call.** 200 datablock probes on the 70-object scene, reporting p50, p95 and p99.
- **Plumb cached read, own row.** 200 `scene_query section=objects` calls, served from the cached HEAD manifest with no Blender round trip. Labelled as a cache read and never put in a ratio against the official probes.
- **Warm medium call.** 50 calls that each add 10 objects.
- **1M-tri single edit (H13).** One `transform` on the only object of a 1M-tri scene: Plumb `scene_edit` against `execute_blender_code` on `official_warm`. Plumb's row is broken down into hash, snapshot and manifest time, so the cost of versioning is visible.
- **Idle footprint (H9).** Process-tree RSS, USS and commit at three points: 30 s after the last call while everything is still warm, after Plumb's first native call (helper alive), and after `PLUMB_IDLE_S=30` has expired, once the worker and the helper have exited. The benchmark sets that short timeout and says so, because the default is 900 s. `official_warm` is measured at the same moments, and `official_gui` gets its footprint-only row (4.1).
- **Native only.** `mesh_process` on a file, asserting that no `blender.exe` was ever spawned.

**S8. Robustness and teardown.**
- **(a) Worker killed mid-session.** After S1 step 6, the driver kills `blender.exe` with `TerminateProcess`, then continues from step 7.
  - Plumb should respawn and reload HEAD on its own.
  - `official_warm` gets the ConnectionError, and the driver then relaunches Blender as a user would. We report how much state survived.
  - `official_cli` loses nothing, because it saves every call.
  - Metrics: recovery ms and the fraction of state recovered, as judged by the checker.
- **(b) Client crash.** The driver kills the MCP server process during a 20 s call, then counts orphan `blender.exe` (and Plumb native-helper) processes after 5 s and again after 60 s, since a child that outlives its parent may exit late on its own.
  - Plumb should leave none, thanks to the Job Object.
  - For `official_cli`, a `subprocess.run` child can outlive its parent on Windows, so we count.
  - For `official_warm`, Blender is user-launched by design, so N/A.
- **(c) Infinite loop.** Each system runs `while True: pass`.
  - Plumb should hit its `timeout_s`, kill, respawn and restore.
  - For the official server we record time to error, which upstream's socket timeout puts at 300 s, and the state afterwards.
  - N = 1, with the driver capped at 330 s.

### 4.5 Metrics and measurement

| Metric | How |
|---|---|
| Wall time per scenario | `time.perf_counter` in the driver, from first call to final checker-ready save |
| Per-call latency (p50, p95, p99) | driver timestamps around each MCP `call_tool` |
| Cold start | spawn to first successful response |
| Peak process-tree RSS (MB) | `bench/sampler.py` samples psutil at 10 Hz. It sums working-set RSS over every process the driver launched and all their descendants. DLLs shared between processes count twice, and the report says so. |
| Peak and idle USS (MB) | psutil `memory_full_info().uss` at 2 Hz. It's slower to collect but avoids double counting. |
| VRAM (MB) | NVML device-used minus a baseline taken right before each run. Windows WDDM usually reports per-process VRAM as N/A, which is why we use the device delta. Other apps can add noise, and the report says so. |
| Tool calls, error returns, retries | from the call log of the scripted traces. Retries only exist where a trace scripts a correction after an error. |
| Bytes and image pixels to the agent | summed over every MCP content block returned |
| Correctness score | fraction of the scenario's ground-truth assertions that `checker.py` passes, from 0 to 1 |
| Orphans, recovery ms, state recovered | S8 |
| CPU-seconds (H10) | `bench/driver.py` puts each system in its own Windows Job Object before it runs anything (B9). The MCP server is created with `CREATE_SUSPENDED`, assigned to the job, then resumed, so every Blender it starts later (including each short-lived `official_cli` Blender) is inside the job from birth. Total user plus kernel time comes from `JobObjectBasicAndIoAccountingInformation` at the end of the scenario. For `official_warm`, the driver-launched Blender goes in the same job as `blender-mcp`. |
| Peak job commit (H12) | `PeakJobMemoryUsed` from `JobObjectExtendedLimitInformation`: the kernel's own peak, so it catches peaks that a 10 Hz sampler misses between samples. SP5 and SP9 proved the readout. |
| Bytes written (H11) | Two numbers. The job's `WriteTransferCount` counts every write the processes made (files, pipes and sockets alike), and the sum of the sizes of files created or grown under the scenario's output and repo directories counts disk only. Plumb's `.blend` snapshots are disclosed as their own line. |

Statistics and runtime (B10):
- **Default full run: `--n 5`.** Timed scenarios get N = 5 repetitions per (scenario, system), cold start N = 5. `--n 10` is supported and documented, but it isn't the default.
- **N = 1 where repetition adds nothing:** S6 for all systems (deterministic snippets), S2 detection precision and recall on all 14 fixtures (deterministic, while S2 timing still runs N times on the combined scene), `official_cli` rows that are correctness-only (S3 recovery, S8a), and S8c.
- **`--quick`:** N = 3, cold start N = 3, S4 on the statue fixture only (GLB and PLY), 50 instead of 200 warm probes, and no S8c, which alone is two 300 s hangs. Every output of a quick run is labelled `quick`.
- **`--resume`:** every completed (scenario, system, repetition) appends one JSON line to `bench/results/<run_id>/raw/runs.jsonl` as soon as it finishes. `--resume <run_id>` skips keys already present, so a crash or reboot costs one repetition, not the run.
- **Runtime estimate (from Phase 0 measurements, refined by the first `--quick`):** a 2 s probe plus about 0.8 s of Blender per `official_cli` call (SP7, smoke test) dominates. Full `--n 5` is about 90 min, of which S4 is about 35 min. `--quick` is about 20 min. Phase 5 therefore fits one full run plus the two-run reproducibility check (about 2 h 10 min) in a day.
- **Machine state, checked and recorded before each run:** AC power required (`GetSystemPowerStatus().ACLineStatus == 1`, or the run refuses to start), sleep blocked with `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)` for the whole run, the active power plan, at least 3 GB free RAM, and the top 15 processes by CPU and RSS at start and end, saved to `env/`.
- We report the median, p95, and every raw sample.
- Ratios are reported as a ratio of medians, with a 95% bootstrap CI (10,000 resamples, numpy).
- **Reproducibility gate:** two `--quick --seed 7` runs agree when, for every wall-time and latency metric, the medians differ by at most `max(15% of the larger median, 5 ms)`. The absolute floor stops sub-10 ms metrics, where a 2 ms jitter is already 20%, from failing the gate on noise. Correctness scores must match exactly.

**Optional LLM-in-the-loop run.** `bench/agent_run.py` needs `ANTHROPIC_API_KEY` and takes the model from `BENCH_AGENT_MODEL`, defaulting to `claude-sonnet-5-5`. It gives S1, S2 and S6 as natural-language tasks to a real model, 5 times per system. It reports tool calls, retries, screenshot pixels requested, tokens, and the checker score. Results carry the label "stochastic, LLM-in-the-loop" and stay in a separate section from the scripted numbers. Without a key, it's skipped and marked as not run.

### 4.6 Outputs

```
bench/results/<run_id>/
  benchmark_results.json
  COMPARISON.md
  raw/runs.jsonl                        one line per finished (scenario, system, repetition); --resume reads it
  raw/<scenario>_<system>_calls.csv     every call: t_start, ms, tool, ok, bytes, pixels
  raw/<scenario>_<system>_mem.csv       sampler time series
  charts/*.png                          matplotlib, 1920x1080 and 1200x675 variants
  artifacts/                            contact sheets, renders, output meshes, saved .blend files
  env/                                  pip freeze for both venvs, doctor.json, spikes.json, powercfg, AC/sleep state,
                                        top processes at start and end, nvidia-smi
```

`benchmark_results.json` skeleton:

```json
{
  "schema": 1,
  "run_id": "2026-12-20T14-03-11Z_ab12cd",
  "provenance": {
    "machine": { "cpu": "i7-12650H", "ram_gb": 16, "gpu": "RTX 3050 Laptop 4GB", "driver": "592.00", "os": "Windows 11 Home 10.0.26300" },
    "blender": { "version": "5.2.5", "sha256": "...", "path": "..." },
    "plumb": { "git_sha": "...", "dirty": false },
    "official": { "repo": "https://projects.blender.org/lab/blender_mcp", "commit": "dbbf836", "blender_mcp_version": "1.0.2" },
    "mcp_sdk": "1.30.0",
    "traces_tag": "bench-v1",
    "free_ram_mb_at_start": 4700,
    "ac_power": true,
    "official_cli_shim": "bench/official_cli_shim.py (stdin=DEVNULL)",
    "probe_delay_ms": { "median": 0, "samples": [] },
    "checker_passed": true
  },
  "config": { "n": 5, "n_cold": 5, "quick": false, "seed": 1234, "order": "randomized-interleaved", "plumb_idle_s": 30 },
  "scenarios": [
    { "id": "S1a", "title": "Room assembly, equal-call trace",
      "systems": {
        "plumb":         { "wall_s": { "median": 0, "p95": 0, "samples": [] }, "call_ms": { "p50": 0, "p95": 0, "p99": 0 },
                           "peak_rss_mb": {}, "peak_uss_mb": {}, "vram_delta_mb": {}, "tool_calls": 24, "error_returns": 0,
                           "bytes_to_agent": 0, "pixels_to_agent": 0, "correctness": { "score": 1.0, "assertions": {} } },
        "official_warm": { },
        "official_cli":  { "probe_adjusted": { } }
      },
      "ratios": { "official_warm/plumb": { "median_ratio": 0, "ci95": [0, 0] } },
      "notes": [] }
  ],
  "capability_matrix": [ { "capability": "Spatial verification", "plumb": "yes", "official": "no (custom bpy)", "note": "" } ],
  "hypotheses": [ { "id": "H1", "result": "supported | refuted | inconclusive", "evidence": "S1a wall_s" } ],
  "artifacts": { "contact_sheets": [], "renders": [], "meshes": [ { "path": "", "blake2b": "" } ], "charts": [] }
}
```

`bench/report.py` generates `COMPARISON.md` from the JSON alone. It contains:
- the environment block
- the fairness rules
- one table per scenario: system, median, p95, peak RSS, correctness, notes
- the hypotheses with their verdicts
- the capability matrix
- "Where the official server wins or ties"
- caveats: cold means a warm file cache, RSS double-counts shared DLLs, VRAM is a device delta, and the CLI probe delay
- links to the raw files

Charts follow the `dataviz` skill when they get built:
- horizontal bars of medians with p95 whiskers
- a log axis for latency, labelled as log
- one fixed colour per system across every chart

---

## 5. Demo video

`demo/build_demo_video.py` builds an 85 to 90 second, 1920×1080, 30 fps H.264 MP4 at `demo/out/plumb_vs_official.mp4`.

**Hard rules.**
- The script refuses to run unless `bench/results/<run_id>/benchmark_results.json` exists, has `provenance.checker_passed == true`, and every artifact hash listed in it matches the file on disk.
- Every number in the video comes out of the JSON through one helper, `num(json_path, fmt)`. The script also writes `demo/out/video_sources.json`, which maps each segment to the JSON paths and artifact files it used, so a reviewer can audit every frame.
- Chart frames carry a footer: `source: benchmark_results.json, run <run_id>, N=<n>, Blender 5.2.5`.
- Animated races say their playback speed on screen, for example "playback 6× real time", and bar lengths stay proportional to measured medians.

**Storyboard.**

| Time (s) | Segment | Source |
|---|---|---|
| 0 to 5 | Title: "Plumb vs Blender Lab MCP. Same laptop, same Blender 5.2.5." Machine spec line. | `provenance` |
| 5 to 13 | Three lanes: official CLI (cold Blender per call), official warm (add-on bridge), Plumb (daemon, native helper, warm worker) | static diagram drawn with PIL |
| 13 to 26 | S1 race: three bars filling in scaled time, then median and 95% CI labels. S1b's three idiomatic 12-call bars follow. | `S1a`, `S1b` |
| 26 to 39 | S2: combined-defect contact sheet with red markers and measured values, a crossfade to the post-autofix sheet, and a precision/recall table that includes the official custom-`bpy` row | S2 artifacts and metrics |
| 39 to 47 | S3: revision graph with the destructive step 11, rollback to r8, the `dark` branch, and the diff text | S3 |
| 47 to 59 | S4: messy input as clay plus wire, then **both systems' cleaned meshes** as side-by-side 48-frame Cycles turntables, with stats per system (tris, watertight, Hausdorff, time) | S4 plus `render_assets.py` output |
| 59 to 70 | S6 scoreboard: caught pre-exec, correct hint, scene intact, halves A and B. Two real error messages side by side for the same snippet, held 6 s so they can be read. | S6 |
| 70 to 78 | S7 latency (log axis) and memory charts, idle footprint included. The segments where the official server wins get labels saying so. | S7 |
| 78 to 88 | Capability matrix, the `official_cli` shim disclosure, the three main caveats, repo URL, run id. Held 10 s. | `capability_matrix`, caveats |

**How it's built.**
- Matplotlib (Agg backend) draws the charts. Pillow composes frames at 1920×1080, using the DejaVu Sans that matplotlib bundles (`font_manager.findfont("DejaVu Sans")`, verified present by `doctor.py`), so no system font is needed. Body text is at least 36 px tall and titles at least 56 px.
- Frames go to `imageio_ffmpeg.write_frames(path, (1920, 1080), fps=30, codec="libx264", quality=None, output_params=["-crf", "18", "-preset", "slow", "-movflags", "+faststart"], pix_fmt_out="yuv420p")`, so 2,600 PNGs never hit the disk and nobody writes the ffmpeg command line by hand. `doctor.py` already ran `write_frames` and `count_frames_and_secs` on this machine.
- ffmpeg comes from `imageio_ffmpeg.get_ffmpeg_exe()` (9.0.2 bundled in the `.venv`, verified). The fallback is `winget install Gyan.FFmpeg`.
- The script also exports one still PNG per segment, taken from the middle frame, to `demo/out/stills/`, so a reviewer can audit text and numbers without scrubbing the video.
- `bench/render_assets.py` runs after the benchmark and renders turntables of **both** systems' S4 output meshes with Plumb's own Tier 3 (Cycles, OptiX, 32 samples plus denoise, 960×540, 48 frames), so neither side gets a better camera, light or material. It renders one throwaway frame first to load the OptiX kernels (SP5: 1,338 ms for the first frame against 1,168 ms warm with cached kernels, and 2,330 ms the first time ever on this machine). Each frame's metadata records the BLAKE2b of the mesh it rendered, and the video script checks that hash against `artifacts.meshes`.
- Validation lives in `tests/unit/test_video.py`, which runs against a fixture results JSON:
  - `imageio_ffmpeg.count_frames_and_secs` must report 60 to 90 s
  - frames must be 1920×1080
  - the script must exit non-zero when `checker_passed` is false or an artifact hash doesn't match

---

## 6. Repository layout, phases, acceptance, tests

### 6.1 Layout

```
plumb-mcp/                          (this workspace)
  PLAN.md
  README.md
  LICENSE                           GPL-3.0-or-later
  pyproject.toml                    package plumb_mcp, script plumb-mcp, extras [bench], [dev]
  requirements.lock                 pip freeze of .venv after Phase 0
  requirements-official.lock        pip freeze of .venv-official after Phase 0
  .gitignore                        third_party/, .plumb_phase0/, bench/results/*/artifacts, .venv*, *.plumb/
  scripts/
    setup.ps1                       Blender download + SHA-256, venvs, wheels, calls doctor
    setup_official.ps1              clone @dbbf836, .venv-official, extension build + isolated install
    doctor.py                       environment check + a real smoke op per wheel -> doctor.json;
                                    --spikes [--only SPn,...] runs SP1..SP14 -> spikes.json
    spikes_blender.py               the Blender-side half of the spikes (one Blender per spike)
  src/plumb_mcp/
    __init__.py                     empty on purpose (imported inside Blender)
    __main__.py                     python -m plumb_mcp -> server
    server.py                       FastMCP app, 13 tools, envelope, error mapping, instructions
    worker_client.py                spawn/respawn of worker and native helper, READY handshake, JSON lines,
                                    timeouts, idle shutdown, stdout drain, stdin=DEVNULL
    winjob.py                       ctypes Job Object: kill-on-close, memory cap, accounting (from doctor.py)
    revstore.py                     refs.json, log.jsonl, snapshots, checkout/branch semantics
    manifest.py                     manifest diff, stdlib only, shared with worker
    lint.py                         AST lint L0/L1 + hint table, stdlib only, shared with worker
    native/                         runs only in the native helper process (python -m plumb_mcp.native)
      __main__.py                   JSON-lines loop over stdin/stdout
      geom.py                       local-space npz cache, sampling, broadphase, manifold3d/trimesh wrappers
      verify.py                     Tier 1 checks -> findings + fix ops + autofix plan
      meshproc.py                   mesh_process pipeline, half-edge hole filler
      views.py                      Embree contact sheets, findings overlay
    tier0.py                        Tier 0 checks on manifests (server side, stdlib only)
    worker/
      main.py                       blocking TCP loop, auth, dispatch, watchdog hooks
      ops.py                        scene_edit ops (data API, bmesh)
      introspect.py                 manifest dump, geometry export/import, scene_query sections, RNA index, bpy_lookup
      guarded.py                    run_python: L2 resolver, ops proxy (poll guard, blocked ops), capture
      render.py                     Cycles final and turntable, OptiX device setup, VRAM guard
  tests/
    conftest.py                     markers unit/blender/e2e/official, Blender discovery, tmp repos
    fixtures/gen_fixtures.py        seeded defect scenes, messy meshes, ground-truth JSON
    unit/                           no Blender: manifest, revstore, lint (fake resolver), verify, meshproc, views, winjob, video
    blender/                        real headless Blender: protocol, ops, rev round trip, guarded exec, stale corpus, crash recovery, orphans, VRAM guard
    e2e/test_stdio.py               spawn plumb-mcp over stdio, call all 13 tools, validate envelopes
    official/test_official_smoke.py official server works on this machine in warm and CLI mode (shim),
                                    and the as-shipped CLI deadlock is still there
  bench/
    run.py                          --scenarios --systems --n --seed --quick --resume
    driver.py                       MCP stdio client, call log, timing, per-system Job Object accounting,
                                    AC/sleep/background-process checks
    systems.py                      launch/teardown for plumb, official_warm, official_cli
    sampler.py                      psutil tree RSS/USS + NVML
    scenarios.py                    S1..S8 traces per system + ground truth (split only if it passes 800 lines)
    official_bpy/                   reviewable bpy strings used by official traces
    official_cli_shim.py            disclosed stdin=DEVNULL launcher for the official CLI path (Phase 0)
    stale_corpus.json               half A (builder) + half B (Antigravity, blind to the hint table)
    HYPOTHESES.md                   H1..H13 with metrics and verdict rules (Antigravity, Phase 1)
    checker.py                      independent correctness checks, imports nothing from plumb_mcp (Antigravity)
    report.py                       JSON -> COMPARISON.md + charts
    render_assets.py                post-run Tier 3 turntables, hash-linked
    agent_run.py                    optional LLM-in-the-loop
    results/phase0_spikes.json      Phase 0 spike results, tracked
    results/<run_id>/
  demo/
    build_demo_video.py
  third_party/blender_mcp/          gitignored clone @ dbbf836
```

Blender lives outside the repo, at `%LOCALAPPDATA%\plumb\blender\blender-5.2.5-windows-x64\blender.exe`. Plumb finds it through `PLUMB_BLENDER` first and that default path second.

### 6.2 Phases

Estimates assume one person working full days. Each phase ends at a Reviewer gate. Antigravity runs the acceptance commands, and the next phase starts only after they pass.

**Phase 0. Environment and spikes. Done 2026-12-14, awaiting sign-off.**
- Tasks, all done:
  - `scripts/setup.ps1`: downloads `blender-5.2.5-windows-x64.zip`, checks it against `blender-5.2.5.sha256` from download.blender.org, extracts it to `%LOCALAPPDATA%\plumb\blender\`, creates `.venv`, installs `-e .[bench,dev]`, and freezes `requirements.lock`.
  - `scripts/setup_official.ps1`: fetches upstream at the full commit `dbbf836ad4b1025f14a2b3b504c43903f39e0b04` and asserts it, creates `.venv-official` with the same `mcp==1.30.0`, freezes `requirements-official.lock`, builds the extension, and installs it into `third_party/blender_user` through `BLENDER_USER_RESOURCES`.
  - `scripts/doctor.py` (+ `scripts/spikes_blender.py`): a real smoke op per wheel, including the Embree ray engine assertion, the LTS check, and `--spikes` for SP1 to SP14. Each Blender spike runs in its own process with a timeout, `--only` reruns single spikes, `spikes.json` is written after every spike, and the run ends by asserting zero orphan `blender.exe`.
  - `tests/official/test_official_smoke.py` and `bench/official_cli_shim.py`.
- Spikes: SP1 undo in `--background`. SP2 `open_mainfile` in a blocking TCP loop, plus `//` paths and linked libraries across snapshot reloads. SP3 save, load and hash cost at 70 objects and 1M tris. SP4 background render on each engine. SP5 + SP9 Cycles OptiX and CPU inside a Job Object with a 3 GB cap, VRAM delta, cap enforcement and kill-on-close. SP6 Embree 4 × 512² on 122,880 tris. SP7 refused-connect delay. SP8 manifold3d 4.0 API. SP10 Blender's Python and numpy. SP11 `BLENDER_USER_RESOURCES` isolation. SP12 directed half-edge hole filling before and after decimation. SP13 change signals in `--background`. SP14 `modifier_apply` under `temp_override` and `set_sharp_from_angle`.
- Acceptance, all met (results and decisions in "Phase 0 findings"):
  - `doctor.py --spikes` exits 0: every wheel ok, every spike ok, no orphans.
  - `pytest -m official` passes, 3 tests: `official_warm` (`get_objects_summary`, Cycles CPU `render_thumbnail_to_path` producing a valid 320 px PNG), `official_cli` through the shim, and a test that the as-shipped `_for_cli` path still deadlocks.
  - Each spike has a recorded decision.

**Phase 1. Core engine and warm worker, plus the benchmark's ground truth (2 days).**
- Builder tasks: `winjob`, `worker_client`, `worker/main`, `worker/ops`, `worker/introspect` (manifest with the B1 digests, query sections), `revstore` (including `source.json`, `rev_checkout` modes and snapshot retention), `manifest`, and the `scene_open`, `scene_query`, `scene_edit`, `scene_save` and `rev_*` logic as plain Python functions. No MCP yet.
- Antigravity tasks, in parallel (B5): `tests/fixtures/gen_fixtures.py` (every S1, S2, S4 and S6 fixture with ground-truth JSON, dev seeds 1 to 9), `bench/checker.py` to the B8 spec, `bench/HYPOTHESES.md`, and corpus half B. The builder uses them and doesn't edit them.
- Acceptance (`pytest -m "unit or blender"`):
  - The 70-object room builds in one `scene_edit` batch and passes `checker.py`.
  - A revision round trip restores the manifest and hashes exactly.
  - Each of the 10 SP13 edit types, applied through `run_python`, produces a commit, and a read-only `run_python` produces none.
  - `apply_transform` on a linked duplicate, a parented object and a negative-scale object matches `bpy.ops.object.transform_apply` on the same fixture (B3).
  - `scene_open` on a repo whose source `.blend` changed on disk imports a new revision and never overwrites the file (B4). A snapshot reload keeps a `//` image path and a linked library resolving (SP2).
  - No module from the venv is loaded inside the worker (2.1).
  - A branch create touches only `refs.json`.
  - Killing the worker mid-session leads to recovery on the next call, back at HEAD. The time is recorded, with a target under 5 s.
  - Killing the server leaves 0 `blender.exe` processes within 5 s.
  - Warm `ping` p50 is recorded. The target is under 15 ms, but it isn't a gate.

**Phase 2. Native path, Tier 0/1 verifier, mesh pipeline, contact sheets (2 days).**
- Tasks: the native helper (`native/`), `tier0`, `export_geometry` and `import_geometry`, the local-space geometry cache, and the xatlas size limit bisected on S4's decimated outputs.
- Acceptance:
  - On every defect fixture: 100% recall at the planted magnitudes and 0 false positives on the 5 clean controls, the two inset-support controls included.
  - A pure-transform autofix followed by `verify` makes no worker call (local-space cache).
  - Killing the native helper mid-call returns `NATIVE_CRASHED`, the next native call succeeds, and the MCP session survives.
  - `autofix` on the S2 combined scene passes `checker.py` (asymmetry excluded, as in S2) with no collateral movement over 0.1 mm.
  - `mesh_process` meets the S4 target spec on all 3 fixtures.
  - Tier 1 `verify` on the 120k-tri scene takes 2 s or less on a warm cache.
  - The contact sheet renders all 5 passes.

**Phase 3. MCP server, linter, guarded exec, lookup, render tiers (2 days).**
- Tasks: `server.py` with all 13 tools, `lint.py` plus `worker/guarded.py`, the RNA index and `bpy_lookup`, `worker/render.py` with the VRAM guard, and the agent instructions.
- Acceptance:
  - `pytest -m e2e` calls all 13 tools over stdio, and every envelope validates.
  - The stale corpus through `run_python`: at least 90% caught before exec (strict S6 definition) in the removed and renamed categories, 100% scene intact on every failing snippet, and 0 false positives on the 10 controls. Halves A and B are reported separately.
  - The `tools/list` schemas load in Claude Code, Claude Desktop and the MCP Inspector (3.2).
  - With NVML free memory forced to 200 MB, a Tier 3 render falls back to CPU and says so.
  - `bpy_lookup("node:ShaderNodeBsdfPrincipled")` returns the live 5.2.5 socket names.

**Phase 4. Full test suite and hardening (1 day).**
- Tasks: cover the error paths for every error code, Windows teardown edge cases (a worker hung in a render, a worker that ignores EOF), and 300 mixed calls in a row with no RSS growth over 20%. Optionally, a 5.3.1 smoke run.
- Acceptance: the whole suite is green twice in a row, and Antigravity's review findings are closed.

**Phase 5. Head-to-head benchmark (1.5 days).**
- Tasks:
  1. Write the traces, the official `bpy` strings, corpus half A, `report.py`, and the driver's Job Object accounting. `checker.py`, the fixtures and the hypotheses already exist from Phase 1.
  2. Antigravity reviews them for fairness.
  3. Antigravity draws the held-out seeds, then `bench-v1` gets tagged.
  4. Run the full benchmark with `--n 5` (about 90 min, with `--resume` if interrupted).
  5. Run the reproducibility check: two `--quick --seed 7` runs (about 20 min each).
- Acceptance:
  - `benchmark_results.json` validates against its schema, with `checker_passed` true.
  - `COMPARISON.md` is generated.
  - The two `--quick` runs pass the drift gate in 4.5: every wall-time and latency median within `max(15%, 5 ms)`, and identical correctness scores.
  - Every hypothesis, H1 to H13, has a verdict.

**Phase 6. Demo video (0.5 to 1 day).**
- Tasks: `render_assets.py` and `build_demo_video.py`.
- Acceptance:
  - The MP4 is 60 to 90 s at 1920×1080 in H.264.
  - `video_sources.json` covers every segment, and `demo/out/stills/` has one PNG per segment.
  - The script refuses a tampered results file.
  - A human watches it once at full size, checking that text is readable and that charts match COMPARISON.md.

Total: about 10 working days.

### 6.3 Test strategy for the Reviewer and Tester

| Layer | Marker | Needs | Runtime target | Covers |
|---|---|---|---|---|
| Unit | `unit` | nothing | under 30 s | manifest diff, revstore refs and log, lint L0/L1 with a fake resolver, verify math on synthetic arrays, meshproc steps, contact sheet pixels on a known cube, Job Object (with a dummy child process), video script guards |
| Blender | `blender` | `PLUMB_BLENDER` | 2 to 5 min, serial | worker protocol and auth, every `scene_edit` op, rev round trip, guarded exec and rollback, stale corpus validity on raw 5.2.5, crash recovery, orphan count, VRAM guard path, geometry export and import |
| End to end | `e2e` | Blender | about 1 min | real MCP stdio session with all 13 tools, envelope schema, error codes |
| Official | `official` | Blender plus `third_party/` | about 35 s (measured) | the official server works on this machine in warm mode and in CLI mode through the disclosed shim, and the as-shipped CLI deadlock still reproduces. If the first two fail, the benchmark is blocked. A failure doesn't count as a win. |
| Phase 0 spikes | none (script) | Blender, `third_party/` | about 75 s (measured) | `scripts/doctor.py --spikes`, rerunnable per spike with `--only` |
| Benchmark reproducibility | none (script) | everything | about 40 min | `bench/run.py --quick --seed 7` twice, then `bench/report.py --compare A B` (gate: `max(15%, 5 ms)`) |

Commands (PowerShell):

```powershell
.\.venv\Scripts\python -m pytest -m unit -q
$env:PLUMB_BLENDER = "$env:LOCALAPPDATA\plumb\blender\blender-5.2.5-windows-x64\blender.exe"
.\.venv\Scripts\python -m pytest -m blender -q
.\.venv\Scripts\python -m pytest -m e2e -q
.\.venv\Scripts\python -m pytest -m official -q
.\.venv\Scripts\python bench\run.py --quick --seed 7 --out bench\results\quickA
.\.venv\Scripts\python bench\run.py --quick --seed 7 --out bench\results\quickB
.\.venv\Scripts\python bench\report.py --compare bench\results\quickA bench\results\quickB
```

Things the Reviewer should check by hand:
- Read every official `bpy` string and ask whether a competent agent would write it.
- Open five raw call CSVs and make sure the medians in COMPARISON.md match them.
- Rerun one scenario independently.
- Confirm `checker.py` imports nothing from `plumb_mcp`.
- Watch the video against COMPARISON.md.

---

## 7. Risk register

| # | Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|---|
| 1 | Zombie `blender.exe` after a server crash or a killed test on Windows | High without a fix | RAM leak, port conflicts, skewed benchmark numbers | Job Object with `KILL_ON_JOB_CLOSE`. The worker also exits on socket EOF. The driver kills only PIDs it launched and records them. We never spawn `blender-launcher.exe`. Tests assert 0 orphans. |
| 2 | Pipe-buffer deadlock when Blender writes a lot to stdout | Medium | The worker hangs | Background drain threads with a ring buffer. After the one READY handshake line, protocol data never goes over stdout. |
| 3 | RAM pressure (4.0 to 4.6 GB free) | Medium | OOM or swapping skews timings | One worker per server. Job commit cap at 3072 MB by default (`PLUMB_WORKER_MEM_MB` is the knob). SP5 measured a 1,639 MB peak for a 122,880-tri OptiX render, so the cap leaves headroom. Systems run one at a time. The benchmark requires at least 3 GB free. Geometry moves as `.npz`, never JSON. Native libraries live only in the helper, which exits when idle. |
| 4 | VRAM out of memory with only 4 GB | Medium for Tier 3 | Failed renders, driver resets | Tiers 0, 1 and contact sheets never use the GPU. Before Tier 3, NVML free memory is compared with an estimate: tris × 200 B + textures + framebuffer + 512 MB margin. If short, it drops resolution, then falls back to Cycles on CPU, and the response reports `VRAM_LOW`. GPU renders are capped at 2048². A CUDA or OptiX out-of-memory error gets one retry on CPU. |
| 5 | Blender API drift across 5.1, 5.2 and 5.3 | Medium | Broken ops or false lint hits | Ops use the data API and bmesh. The linter checks the live RNA. Every hint-table entry has a test on the pinned binary. Socket names come from a version-aware table that `bpy_lookup` tests. Phase 4 includes a 5.3.1 smoke run. |
| 6 | Undo doesn't work in `--background` | Likely | None, because the design doesn't depend on it | Rollback reloads snapshot files. SP1 only decides whether in-memory undo becomes an optimization. |
| 7 | `open_mainfile` inside the worker loop invalidates Python references | Medium | Crash after rollback | The worker holds no `bpy` references between requests. SP2 and a Blender test cover it. |
| 8 | The official baseline is misconfigured on Windows, because upstream isolates with `HOME`, which is Linux-only | Retired | An unfair or invalid comparison | SP11 showed `BLENDER_USER_RESOURCES` isolates the install completely: `%APPDATA%\Blender Foundation` never came into existence, and the extension loads without `--factory-startup`. The `official` smoke test still gates the benchmark. |
| 8b | The official `_for_cli` tools deadlock on Windows over stdio as shipped | Certain (measured) | `official_cli` can't run at all as shipped | The disclosed `stdin=DEVNULL` shim (4.1), a test that tracks the upstream bug, and the capability-matrix line. Plumb's own worker spawn uses `stdin=DEVNULL` for the same reason. |
| 9 | The Windows refused-connect delay inflates `official_cli` | Certain (SP7: 2,030 ms per call) | Accusations of a rigged benchmark | Re-measured in every run, with raw and adjusted numbers side by side. `BLENDER_MCP_HOST=127.0.0.1` is set but, as SP7 showed, doesn't change the delay, and we say so. |
| 10 | A native wheel breaks against numpy 2.4.6 or later | Low | A missing feature | Phase 0 runs an import and a smoke op per wheel, with a named fallback for each (section 2.3). `requirements.lock` pins what works. |
| 11 | Readers suspect the benchmark is biased | Certain | Credibility | Pre-registered traces and hypotheses, Reviewer sign-off, an independent checker, raw data, published losses, and the probe-adjusted CLI numbers. |
| 12 | MCP SDK version skew between the two systems | Low | Transport overhead differs | The same `mcp` version goes in both venvs and is recorded in provenance. |
| 13 | `run_python` hangs the worker | Medium | Session lost | A per-call timeout, then kill, respawn and reload HEAD, returning `TIMEOUT` with `rolled_back_to`. |
| 14 | Snapshot disk growth and commit cost on big meshes | Medium (SP3: 32.6 MB and 239 ms of hashing per commit at 1M tris) | Slow commits on large scenes | `PLUMB_KEEP_SNAPSHOTS` retention (3.3). Read-only `run_python` calls don't commit. The depsgraph dirty set limits rehashing to changed meshes (Phase 4, if H13 shows it matters). Every Kth commit as a keyframe plus op replay is written down and deferred. |
| 15 | `run_python` is arbitrary code | Certain | Local code execution | Bind to 127.0.0.1 only, a token per spawn, and documented "not a sandbox" behaviour, same as upstream. |
| 16 | Windows Defender scanning makes the first launch slow | Medium | Noise in cold-start numbers | One untimed warm-up launch first. Cold is defined as a warm file cache. |
| 17 | ffmpeg is missing or fails | Low (already present) | No video | `imageio-ffmpeg` 0.8.2 bundles ffmpeg 9.0.2 and `doctor.py` encodes a clip with it, with `winget install Gyan.FFmpeg` as the fallback. |
| 18 | GPL obligations | Certain | Licensing | GPL-3.0-or-later for the whole repo. All dependencies are GPL-compatible. Adapted upstream code keeps its attribution. |
| 19 | Embree ray-cast throughput falls short, or trimesh silently loses Embree | Low (SP6: 238 ms for 4 × 512² on 122,880 tris) | Slow contact sheets | The helper asserts the Embree engine at start and `status` reports it. Fallback: trimesh's numpy ray engine at 256 px, labelled degraded. If our numpy code is the bottleneck, the Rust trigger in 2.2 applies. |
| 20 | A native wheel segfaults (Phase 0: xatlas 0.0.11 on an 81,920-tri sphere) | Measured | Without isolation, the MCP session dies | Native work runs only in the helper process (`NATIVE_CRASHED`, respawn). xatlas input is capped at `PLUMB_XATLAS_MAX_TRIS`, with `smart_project` in the worker above it. |
| 21 | manifold3d's status passes a mesh that isn't edge-manifold | Measured (SP12) | False "watertight" results | Certification is manifold3d status plus a numpy edge-incidence count. The independent checker uses bmesh `is_manifold`. |

---

## 8. Deliberately out of scope for v1

- **GUI attach mode** (driving a user's open Blender session). The official server already does this well. Add it if users ask to watch edits live.
- **Manual-docs search and `usage_guess`.** These are listed as gaps.
- **Multiple workers or parallel calls.** `bpy` is single-threaded and RAM is tight. Add when someone shows a workload that needs it.
- **A Rust crate.** It waits on the trigger in 2.2.
- **Moving to MCP SDK 2.x.** That waits until the official server moves too, so the benchmark stays like-for-like.

---

## Phase 0 findings

Measured on 2026-12-14 on the target laptop (i7-12650H, 16 GB, RTX 3050 Laptop 4 GB, driver 592.00, Windows 11 Home 10.0.26300, on AC power). The numbers come from one clean `scripts/doctor.py --spikes` run (exit 0, all 13 spike groups ok, 0 orphan `blender.exe`, about 75 s). The raw JSON is in `bench/results/phase0_spikes.json`, and any number below can be checked against it. Rerun with `.venv\Scripts\python scripts\doctor.py --spikes`, or one spike with `--only SP7`. File-system timings are on a warm OS file cache. The tracked JSON replaces machine paths with `<repo>` and `~`. Its SP7 entry comes from a later `--only SP7` rerun, so its `ran_at` differs from the other spikes. Both setup scripts were rerun on the provisioned tree afterwards and reproduced byte-identical lock files.

### Environment

| Item | Result |
|---|---|
| Blender | `blender-5.2.5-windows-x64.zip`, SHA-256 `1fad54a676c3bb08fdcb5a2ae1eaaf02f8c492af02bd5ca292bcdbb28b6bb29a`, matching download.blender.org's `blender-5.2.5.sha256`. Extracted to `%LOCALAPPDATA%\plumb\blender\blender-5.2.5-windows-x64\`. The pin is recorded next to it in `blender-5.2.5-windows-x64.json`. |
| LTS status | **5.2 is LTS.** The binary's banner reads `Blender 5.2.5 LTS`, and the developer release notes page (https://developer.blender.org/docs/release_notes/5.2/) is titled "Blender 5.2 LTS Release Notes". www.blender.org/download/lts/ returns HTTP 403 to scripted clients (urllib and curl alike), so `doctor.py` checks the developer page instead. |
| Blender's Python (SP10) | **3.13.13**, with bundled numpy **2.3.4**. Shared modules must run on 3.11 and 3.13, which is why section 2.1 loads them by file path and never exposes the venv's cp311 wheels to Blender. |
| `.venv` | Python 3.11.0. 56 packages in `requirements.lock`: mcp 1.30.0, numpy 2.4.6, scipy 1.17.1, trimesh 5.2.5, manifold3d 4.0.0, fast-simplification 0.2.0, xatlas 0.0.11, embreex 4.4.0.post1, rtree 1.4.1, psutil 7.2.2, nvidia-ml-py 13.620.70, Pillow 13.0.0, matplotlib 3.11.2, imageio-ffmpeg 0.8.2 (bundles ffmpeg 9.0.2, not the global 7.1), pytest 9.2.0. |
| Wheel smoke ops | All 15 pass a real operation, not just an import: cKDTree query, box volume, **Embree engine asserted** (`trimesh.ray.has_embree` and `type(mesh.ray).__module__ == "trimesh.ray.ray_pyembree"`, plus a hit), manifold3d cube volume 1.0, quadric decimation 5,120 → 510 faces, an xatlas unwrap, an rtree query, an NVML device read, a Pillow PNG, a matplotlib Agg chart with DejaVu Sans found, an `imageio_ffmpeg.write_frames` 10-frame MP4 read back as 1.0 s, and FastMCP. |
| `.venv-official` | `mcp==1.30.0` (asserted the same as Plumb's) plus `blender-mcp` 1.0.2 from the clone, frozen in `requirements-official.lock`. Upstream is at `dbbf836ad4b1025f14a2b3b504c43903f39e0b04`, still upstream HEAD today, and asserted with `rev-parse`. |
| Official extension | `extension build` gives `mcp-1.0.0.zip` (18,157 bytes), installed with `--enable` into `third_party/blender_user` through `BLENDER_USER_RESOURCES`. |

### Spike results and decisions

| Spike | Measured | Decision |
|---|---|---|
| SP1 undo in `--background` | Works once an undo step has been pushed. One `ed.undo()` restored a vertex position, an object location, a material node value and `scene.frame_end` together in **4.0 ms**. `ed.undo.poll()` returns `False` both before and after the push, yet the call succeeds. Python references are stale after undo and must be looked up again. | Rollback stays snapshot reload, which SP2 and SP3 put at 5 to 20 ms. Undo becomes a Phase 4 optimization only if it matches the snapshot path on the full S6 corpus (3.3). Plumb's own undo calls bypass the poll guard. |
| SP2 `open_mainfile` in a blocking TCP loop, and paths | A blocking accept/readline loop on Blender's main thread served `open_mainfile` and kept serving: `ping` round trips of 0.2 ms after each reload, file loads 5.5 to 10.6 ms. **`relative_remap=True` snapshot:** stored paths become `//..\..\tex\checker.png` and `//..\..\lib\lib.blend`, both resolve after reload, and the linked object loads. **`relative_remap=False` snapshot:** the image file is missing and the library is missing after reload. **Save from a reloaded snapshot back next to the source with `relative_remap=True`:** the paths come back as `//tex\checker.png` and `//lib\lib.blend`, and everything resolves. After a reload, `bpy.data.filepath` is the snapshot path. | Snapshots use `copy=True, compress=False, relative_remap=True`, and `scene_save` uses `relative_remap=True`. The worker tracks the logical path itself (3.2 `scene_open`). The JSON-lines loop design is confirmed. |
| SP3 save, load and hash cost | 70-object room (840 tris): snapshot save median **5.5 ms** (the first save in a process takes 58 ms), 0.85 MB, load 8.2 ms, hashing every attribute layer 1.3 ms. 1M-tri grid (1,002,528 tris): save median **15.6 ms**, 32.6 MB, load 20.5 ms, hashing **239 ms**. | On big meshes the hash, not the save, dominates commit cost. That gives H13 (an expected loss), the dirty-set upgrade path, and the retention policy (3.3). |
| SP4 background render (320 px, 122,880 tris) | Workbench 1,116 ms (first frame, includes GPU context setup), Cycles CPU at 16 samples 484 ms, EEVEE 360 ms with warm shaders. The first EEVEE render ever on this machine took 11.8 s, compiling shaders. The static engine enum lists only `BLENDER_EEVEE`, and Cycles registers at runtime. Upstream's thumbnail code checks for `BLENDER_EEVEE_NEXT`, which doesn't exist in 5.2. The official `render_thumbnail_to_path` works in `--background` (smoke test: 393 ms, valid 320 px PNG). | The Workbench tier is dropped anyway, as decided in the review, and Workbench stays available. S5 uses Cycles on both sides. The EEVEE sample-override gap is noted in S5. |
| SP5 + SP9 Cycles in a Job Object (512², 32 samples, OIDN denoise, 122,880 tris, 3,072 MB cap) | **OptiX:** the GPU was really used (device readback `GPU`, OptiX device `use=True`). Renders took 1,338 ms first and 1,168 ms warm, with a **VRAM delta of 637 MB** and **peak commit 1,639 MB**, under the cap. The first OptiX render ever on this machine took 2,330 ms before kernels were cached. **CPU:** 1,806 / 1,685 ms, peak commit 759 MB, 49.8 CPU-s against OptiX's 21.0. **Cap:** with a 1,024 MB cap a 1,500 MB allocation raised `MemoryError` while the process survived, and 300 MB succeeded. **Kill-on-close:** Blender exited **18 ms** after the job handle closed. | The Job Object design holds (3.4 step 2), and the doctor's ctypes code becomes `winjob.py`. The worker enables OptiX on every spawn. Tier 3 defaults to OptiX behind the VRAM guard, and the default 3,072 MB cap stays. `render_assets.py` renders one throwaway frame to warm the kernels. |
| SP6 Embree | 4 views × 512² rays on 122,880 tris: **237.5 ms** in total (117 ms for the first view, which includes the BVH build, then about 40 ms per view). | Native contact sheets are cheap, and the Rust trigger isn't hit. |
| SP7 refused-connect delay | Upstream's exact call (`AF_INET`, 300 s timeout, `connect`) to a closed port: **2,032 ms median** on `127.0.0.1` (2,016 to 2,055) and **2,026 ms** on `localhost` (2,010 to 2,047), 10 samples each, all refused. The full doctor run gave 2,030 and 2,039 ms, so the delay is stable to within 15 ms. `getaddrinfo("localhost", AF_INET)` gives only `127.0.0.1`, while the unrestricted lookup gives `::1` first. | `official_cli` pays about 2 s per call before Blender even starts, and the report shows raw and probe-adjusted rows. `BLENDER_MCP_HOST=127.0.0.1` doesn't change this, and section 4.1 now says so. |
| SP8 manifold3d 4.0 API | Working calls, all verified: `Manifold(Mesh(vert_properties=float32[n,3], tri_verts=uint32[m,3]))`, `.volume()`, `.status()` (returns "No error"), `(a ^ b).volume()` = 0.5 intersection, `Manifold.batch_boolean([a, b], OpType.Intersect)`, `(a + b).volume()` = 1.5, **`a.min_gap(b, search_length)` = 0.30000001** (it returns `search_length` when the gap is larger and 0.0 when the meshes overlap), `CrossSection([poly, ...]).area()`, `CrossSection.batch_boolean(..., OpType.Add)`, `CrossSection.non_zero(...)` and `CrossSection.even_odd(...)` (there's no `FillRule` enum), `.to_mesh().tri_verts`. **Non-manifold input raises `ManifoldError: Not manifold`** at construction, so there's no status to read. Positive-rule `CrossSection` drops clockwise contours (area 0). UV overlap of an 80,000-tri grid computes as 0.0 in 62 ms, and the same grid stacked twice (160,000 tris) as 0.5 in 134 ms. | `clearance` and the support rule use exact `min_gap` on manifold pairs (B2). UV overlap normalises triangles to counter-clockwise, then takes `CrossSection(tris).area()`. Every manifold3d construction is wrapped for `ManifoldError`. |
| SP10 Blender's Python | See Environment. | Section 2.1's import strategy. |
| SP11 `BLENDER_USER_RESOURCES` isolation | A fresh install into a temp dir: `%APPDATA%\Blender Foundation` didn't exist before or after (`null` both times), `bpy.utils.resource_path('USER')` pointed at the temp dir, the dir got `config/userpref.blend` and the extension, and the extension came up enabled without `--factory-startup`. `setup_official.ps1` gave the same result. | Risk 8 is retired. Every official process and every Plumb worker runs with its own `BLENDER_USER_RESOURCES`. |
| SP12 directed half-edge hole filling | Input: a 327,680-tri displaced closed sphere (manifold, genus 0). Damage: 1,482 faces deleted (0.45%) as 40 multi-face holes plus 2 single-triangle holes that **touch at one vertex**, leaving 606 boundary edges, and manifold3d raises. **First version:** the touching holes came out as one figure-8 walk, the centroid fan made one edge shared by 4 faces, and **manifold3d still reported "No error"**. **After splitting walks into simple cycles:** 41 walks → 42 loops (the two 3-loops separate), 0 broken loops, filled in **130 ms**, 0 boundary edges, 0 non-manifold edges, 0 duplicate half-edges, manifold3d "No error, genus 0". Decimating to 20,000 tris with fast-simplification afterwards (321 ms) kept it manifold, genus 0. Decimating the *damaged* mesh first left 21 boundary edges, which the filler closed (7 loops) to manifold, genus 0. | The native filler ships, with the simple-cycle split (3.2 `mesh_process`), so `bmesh.ops.holes_fill` isn't needed. Certification is manifold3d plus numpy edge incidence (risk 21). The pipeline order stays repair, then decimate. |
| SP13 change signals in `--background` | 10 edit types, each with and without `view_layer.update()`. `bpy.data.is_dirty` **never** became true. `depsgraph_update_post` fired **only after `view_layer.update()`**, for 8 of 10 (transform, mesh vertex, material node value, light energy, world color, `frame_end`, vertex-group weight, the `sharp_edge` attribute) with the right ID types. It **never** fired for `scene.cycles.samples` or a custom property. | The commit rule in 3.3: manifest digests (covering render settings and custom properties) OR the depsgraph signal after a forced update. `scene_edit` always commits. `is_dirty` is never used. |
| SP14 operators and shading | `modifier_apply` under `context.temp_override(object=, active_object=, selected_objects=)`: `poll()` True, a Bevel applied (8 → 56 verts, no modifiers left). Blender refuses it for **shape keys** ("Modifier cannot be applied to a mesh with shape keys") and **multi-user data** ("Modifiers cannot be applied to multi-user data"). `Mesh.set_sharp_from_angle(angle=)` exists and works headless (120 sharp edges at 10°, 0 at 30° on an icosphere), as do `Mesh.shade_smooth()`, `Mesh.transform` and `Mesh.flip_normals`. | `modifier apply` uses the operator under `temp_override`. On shape-key meshes it falls back to the evaluated-mesh copy, and multi-user data follows the same `single_user` rule as `apply_transform` (B3). `shade auto` uses `set_sharp_from_angle`, with no operator. |

### Findings outside the spike list

1. **Upstream `_for_cli` deadlock on Windows.** As shipped, `execute_blender_code_for_cli` never returns when the official server runs over stdio. The smoke test saw no reply in 20 s, and upstream's 120 s timeout is what ends the call. A minimal repro in plain Python: a child with a thread blocked reading its stdin pipe spawns Blender with inherited stdin, and Blender hangs for the full 15 s timeout. With `stdin=DEVNULL` it finishes in 0.62 s. Same environment, same file and same code outside MCP: 0.6 s. Through the disclosed shim, the call takes **2,833 ms** in the smoke test, which is the 2,030 ms probe plus about 0.8 s of Blender. Decisions: the shim (4.1), risk 8b, and `stdin=DEVNULL` on every Plumb child process (3.4).
2. **xatlas 0.0.11 segfaults** (Windows access violation) on an 81,920-tri closed sphere. The crash doesn't depend on dtype (float64/int64 or float32/uint32), on the API (`parametrize` or `Atlas.add_mesh` + `generate`), or on stack size (a 200 MB thread stack doesn't help). 20,480 tris unwrap fine in 2.6 s. Decisions: native work isolated in a helper process (B9 and risk 20), `PLUMB_XATLAS_MAX_TRIS` = 20,000 until Phase 2 bisects the limit, and `smart_project` above it.
3. **The official smoke test passes on Windows.** `official_warm`: `get_objects_summary` 11 to 29 ms, and `render_thumbnail_to_path` with Cycles CPU 377 to 393 ms, producing a valid 320 px PNG in `bpy.app.tempdir\blender_mcp\` that the test copies out before Blender exits. `official_cli` passes through the shim. No orphan `blender.exe` after any of the three tests, including after the as-shipped hang, because the mcp client's job object takes the hung Blender down with the server.
4. **`%APPDATA%\Blender Foundation` still doesn't exist** after all of Phase 0. Nothing here touched the user's Blender profile.
5. **mcp's stdio client passes only a safe subset of the environment** (on Windows: `APPDATA`, `HOMEDRIVE`, `HOMEPATH`, `LOCALAPPDATA`, `PATH`, `PATHEXT`, `PROCESSOR_ARCHITECTURE`, `SYSTEMDRIVE`, `SYSTEMROOT`, `TEMP`, `USERNAME`, `USERPROFILE`). So `bench/driver.py` passes every `BLENDER_*` and `PLUMB_*` variable explicitly, as the smoke test does.

### Open items for later phases (none block Phase 1)

- Done in Phase 2, see "Phase 2 findings": bisect the xatlas crash size on S4's real decimated outputs and set `PLUMB_XATLAS_MAX_TRIS` from it.
- Decide undo-based rollback against snapshot reload on the full S6 corpus (Phase 4).
- Check that the `tools/list` schemas load in Claude Code, Claude Desktop and the MCP Inspector (Phase 3).
- The `official_gui` footprint row and the manual GUI capability check need a desktop session (Phase 5).
- Committing: the workspace is a fresh `git init` with nothing committed yet. Provenance needs a git SHA, so the first commit should land before Phase 1 starts.

## Phase 2 findings

Measured on 2026-12-14 on the same laptop, dev seed 1 fixtures from `gen_fixtures.py`. Raw numbers are in `bench/results/phase2_timings.json` and `bench/results/phase2_xatlas_bisect.json`.

| Item | Measured | Decision |
|---|---|---|
| xatlas crash size | No crash on S4's real meshes. The statue and the torus knot unwrap at every size from 20k to 140k tris (xatlas takes 1.7 s at 20k, 9 s at 60k, 48 s at 140k). The hard-surface mesh unwraps at its full repaired 126,674 tris. The pipeline's actual outputs (20,000, 20,000 and 2,206 tris) unwrap in 1.6 s, 1.5 s and 45 ms. The Phase 0 input still crashes: trimesh's regular 81,920-tri icosphere dies with 0xC0000005 within 1 s, while the same sphere decimated to 20k, 40k and 60k unwraps. | The crash depends on the input, not the size, so no cap makes xatlas safe. The pre-UV mesh is on disk before xatlas runs, and a crash falls back to `smart_project` in the worker (tested on that icosphere: 4.2 s in all). `PLUMB_XATLAS_MAX_TRIS` defaults to 60,000, chosen for time. |
| Hole filling | SP12's centroid fan cut through the solid on S4 hard_surface: 8 of its 33 holes (12 to 15 boundary vertices, 5 to 21 cm across, spanning rims and creases) ended 10 to 29 mm off the true surface. A Steiner-free minimum-area triangulation of each loop brings the worst one to 0.8 mm and is better on the statue and torus knot too. | `fill_holes` keeps SP12's walk and simple-cycle split, then triangulates each loop by minimum area. Existing mesh edges are barred as diagonals and near-zero-area triangles are penalised. A loop with no valid triangulation gets the centroid fan (none did on S4). |
| Quadric decimation | fast-simplification's default `agg=7` ended on 3 duplicate faces on both the statue and the torus knot at 20k, and it is coarser: 4.3 mm against 0.6 mm true deviation on the torus. On the hard-surface mesh (long CSG slivers) it stalls at about 90k tris for any target. | `decimate` tries `agg=3`, then `agg=7`, and keeps the first result without edge defects. A watertight input first goes through manifold3d `simplify` at 1e-6 of the bbox diagonal, which brings the hard-surface mesh from 126,674 to about 2,200 tris without moving its surface. |
| S4 results | Exact point-to-surface Hausdorff against the clean source: statue 0.34 mm, torus knot 0.67 mm, hard surface 0.31 mm (limits 16.1, 18.9 and 10.3 mm). All three are watertight and outward, have no debris, hold 20,000 tris or fewer, and have 0.0 UV overlap. No Blender process starts. Wall time: 8.8 s, 6.5 s, 3.6 s (statue PLY 8.9 s). | `checker.check_s4` passes the statue (GLB and PLY) and the torus knot. On hard_surface every assertion passes except `hausdorff_within_1pct`, see the next row. |
| `checker.py` Hausdorff on hard_surface | `checker.py` matches 50k samples to 50k samples, which adds the sample spacing to the distance. The clean hard-surface mesh against itself reads 12.37 mm, above that fixture's 10.33 mm limit, so no output can pass this assertion. Plumb's output reads 11.96 mm on it with a true distance of 0.31 mm. | For Antigravity to fix in `checker.py` (closest point on the surface instead of nearest sample). The S4 test asserts the exact distance for all three fixtures and allows an xfail only when that holds and this is the one failing assertion. `mesh_process` reports its own Hausdorff point-to-surface for the same reason. |
| Clean fixtures' UVs | The UV spheres and icospheres in the S2 fixtures have a UV map whose triangles all sit on one point. `checker.py`'s raster skips zero-area triangles. | The `uv` check ignores zero-area UV triangles too, so collapsed UVs are not a finding. A missing UV map still is. |
| Symmetry on coarse meshes | Blender's 320-tri icosphere is not mirror-symmetric about X. Mirrored samples land up to 4.1 mm from its surface (0.7 mm mean). The planted 15 mm defect reads 16.8 mm max, 5.7 mm mean. | `symmetry` gates on the mean deviation against `symmetry_mm` and reports max, mean and p95. The clean control's 0.7 mm mean sits close to the 1.0 mm default, and a small local asymmetry can hide under the mean. |
| Native verify speed | Tier 1 `verify` on `defect_combined` (118,100 tris, 14 objects): 554 ms with an empty geometry cache (14 exports in one worker call, helper already running), 112 ms warm (p50 of 5). The first call that also spawns the helper took 1.46 s in a smoke run. | The 2.0 s gate holds with room to spare, and the Rust trigger in 2.2 is not hit. |
