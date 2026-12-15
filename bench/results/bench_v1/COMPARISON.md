# Plumb vs the official Blender Lab MCP server: 2026-12-15T01-11-57Z_c965b2

## Environment

- Run `2026-12-15T01-11-57Z_c965b2` (full), traces `bench-v1`, N = 5, cold N = 5, order randomized-interleaved (seed 20261215), fixture seed 4207
- Machine: 12th Gen Intel(R) Core(TM) i7-12650H (10 cores / 16 threads), 15.6 GB RAM, NVIDIA GeForce RTX 3050 Laptop GPU (4096 MiB, driver 592.00), Windows 11 CoreSingleLanguage 10.0.26300
- Blender 5.2.5 LTS (SHA-256 `f926b97f1431b9af…`)
- Plumb `b7f0dbf23a` (dirty tree); official blender-mcp 1.0.2 at `dbbf836` (https://projects.blender.org/lab/blender_mcp); mcp SDK 1.30.0
- official_cli runs through bench/official_cli_shim.py (stdin=DEVNULL); refused-connect probe delay measured this run: 2,050 ms median (2,053, 2,044, 2,050, 2,055, 2,047)
- AC power yes, power plan `Performance`, free RAM at start 3,896 MB, untimed warm-up launch 626 ms
- Independent checker passed: **yes**; orphan processes across all runs: **0**

## Fairness rules

1. Ground truth, `bench/checker.py`, fixtures and `bench/HYPOTHESES.md` are owned by Antigravity; the builder
   doesn't edit them. Official runs use held-out seeds drawn at `bench-v1`.
2. Official traces use official tools where one exists, and `execute_blender_code` written the way upstream's
   `prompts.yml` recommends (data API for batch work, structured `result`), never `bpy.ops` loops.
3. `official_cli` does stateful work legitimately: each call opens the file, runs, saves, returns.
4. A missing capability is N/A or "custom bpy", never a speed win.
5. Different outputs (S5) are shown side by side with no ratio.
6. Correctness comes from the independent checker, which imports nothing from `plumb_mcp`.
7. Cold numbers include everything (Plumb's worker spawn; the official Blender launch, add-on and port).
8. One Blender at a time; at least 3 GB free RAM; the driver kills only what it launched.
9. System order shuffled per repetition with a fixed seed; one untimed Blender launch first.
10. Raw data ships: every call, every memory sample, every failure.
11. Losses are reported: see "Where the official server wins or ties".

## Hypotheses

| Id | Verdict | Evidence | Values | Rule |
|---|---|---|---|---|
| H1 | **supported** | `S1a.systems.official_cli.wall_s.median / S1a.systems.plumb.wall_s.median` | {"raw": {"median_ratio": 158.0938, "ci95": [149.2906, 163.8841], "n": [5, 5]}, "probe_adjusted": {"median_ratio": 38.1815, "ci95": [36.0555, 39.8141], "n": [5, 5]}} | supported if raw median ratio >= 5.0 and CI lower bound > 1.0 |
| H2 | **refuted** | `S1a.systems.plumb.wall_s.median / S1a.systems.official_warm.wall_s.median` | {"ratio": 0.7276595744680852} | supported if 0.75 <= r <= 1.25 |
| H3 | **supported** | `S2.systems.<sys>.peak_rss_mb.median` | {"plumb": 487.6, "official_warm": 321.5} | supported (expected loss) if official_warm < plumb |
| H4 | **supported** | `S6.systems.<sys>.scene_intact_rate` | {"plumb": 1.0, "official_warm": 0.7692, "official_cli": 1.0} | supported if plumb == 1.0 and official_warm < 1.0 (and official_cli == 1.0) |
| H5 | **supported** | `S6.halves.{A,B}.caught_pre_exec_rate, control_false_positive_rate` | {"A": {"caught_pre_exec_rate": 1.0, "control_false_positive_rate": 0.0}, "B": {"caught_pre_exec_rate": 1.0, "control_false_positive_rate": 0.0}} | supported if >= 0.90 and FP == 0 on both halves |
| H6 | **refuted** | `S4.<mesh>.glb.systems.{plumb,official_warm}.wall_s.median` | {"statue": {"ratio_warm_over_plumb": {"median_ratio": 0.8994, "ci95": [0.8923, 0.9177], "n": [5, 5]}, "plumb_passed": true, "official_passed": true}, "torus_knot": {"ratio_warm_over_plumb": {"median_ratio": 0.7069, "ci95 | supported if Plumb is faster on all 3 GLB meshes with the CI excluding 1.0 and Plumb passing spec |
| H7 | **supported** | `S2.systems.plumb.recall, clean_control_false_positives` | {"recall": 1.0, "clean_fp": 0} | supported if recall == 1.0 and clean-control FP == 0 |
| H8 | **supported** | `S8a.systems.plumb.recovery_ms.median, state_recovered` | {"recovery_ms": 669.9, "state_recovered": 1.0} | supported if recovery < 5000 ms and state_recovered == 1.0 |
| H9 | **refuted** | `S7.idle_after_shutdown.{rss_mb,commit_mb}` | {"rss_ratio": 0.2738, "commit_ratio": 0.1593} | supported if both ratios < 0.25 |
| H10 | **refuted** | `S1a.systems.<sys>.cpu_seconds.median` | {"plumb": 1.969, "official_cli": 15.469, "official_warm": 1.406} | supported if plumb/cli <= 0.20 and plumb/warm <= 1.25 |
| H11 | **refuted** | `S1a.systems.<sys>.disk_bytes_written.median` | {"plumb": 10932761.0, "official_cli": 1228195.0, "official_warm": 117222.0} | supported (expected loss vs warm) if plumb > warm and 0.5*cli <= plumb <= 1.5*cli |
| H12 | **refuted** | `S4.<mesh>.glb.systems.<sys>.peak_job_commit_mb.median` | {"statue": {"ratio": 1.3159, "plumb_blender_spawned": false}, "torus_knot": {"ratio": 1.6557, "plumb_blender_spawned": false}, "hard_surface": {"ratio": 2.3314, "plumb_blender_spawned": false}} | supported if plumb/official_warm < 0.50 on all 3 GLB meshes and no Blender spawned by Plumb |
| H13 | **supported** | `S7.edit_1m_tri.plumb.wall_ms.median / official_warm.wall_ms.median` | {"ratio": 20.8408, "plumb": 320.302, "official_warm": 15.369} | supported (expected loss) if ratio >= 3.0 |

## S1a: Room assembly, equal-call trace (12 mutations + 12 queries)

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness |
|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 0.410 s | 0.432 s | 24 | 0 | 296 | 316 | 1.97 | 10.4 | 10.6 | 1.00 |
| official_warm | 0.564 s | 0.611 s | 24 | 0 | 278 | 304 | 1.41 | 0.112 | 0.349 | 1.00 |
| official_cli | 64.9 s | 65.3 s | 24 | 0 | 262 | 305 | 15.5 | 1.17 | 1.46 | 1.00 |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 15.7 s | 16.1 s |  |  |  |  |  |  |  |  |

- `official_warm/plumb` wall-time ratio of medians: **1.37×** (95% bootstrap CI 1.17–1.51, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **158×** (95% bootstrap CI 149–164, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **38.2×** (95% bootstrap CI 36.1–39.8, n = 5/5)

- Plumb's object queries are served from the manifest cache; each scene_edit pays for computing that manifest before it returns, and that time is inside its latency (PLAN 4.4 S1).
- Checker-ready file: Plumb's commit snapshot (rNNNN.blend, written inside scene_edit), official_warm's save folded into step 12, official_cli's per-call save.

![S1a_wall_1200x675](charts/S1a_wall_1200x675.png)

## S1b: Room assembly, idiomatic trace (12 mutations)

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness |
|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 0.371 s | 0.412 s | 12 | 0 | 296 | 332 | 1.95 | 10.4 | 10.5 | 1.00 |
| official_warm | 0.338 s | 0.387 s | 12 | 0 | 277 | 304 | 1.25 | 0.112 | 0.164 | 1.00 |
| official_cli | 32.8 s | 32.9 s | 12 | 0 | 262 | 305 | 8.53 | 1.17 | 1.26 | 1.00 |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 8.24 s | 8.25 s |  |  |  |  |  |  |  |  |

- `official_warm/plumb` wall-time ratio of medians: **0.910×** (95% bootstrap CI 0.800–1.07, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **88.4×** (95% bootstrap CI 78.7–89.0, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **22.2×** (95% bootstrap CI 19.8–22.3, n = 5/5)

- Exactly 12 mutation calls per system; each official call returns names, world AABBs and the object count in its own result (bench/official_bpy/s1_room.py).

![S1b_wall_1200x675](charts/S1b_wall_1200x675.png)

## S2: Defect detection and correction

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness |
|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 3.90 s | 3.93 s | 3 | 0 | 488 | 1,593 | 8.83 | 23.1 | 23.1 | 1.00 |
| official_warm (custom bpy) | 0.260 s | 0.271 s | 1 | 0 | 322 | 354 | 1.48 | 4.24 | 4.27 | 0.625 (not all passed) |
| official_cli (custom bpy) | 2.91 s | 2.93 s | 1 | 0 | 307 | 353 | 1.61 | 4.24 | 4.27 | 0.625 (not all passed) |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 0.863 s | 0.883 s |  |  |  |  |  |  |  |  |

Official built-in detection: N/A: the official server has no built-in spatial verification. The official rows time bench/official_bpy/s2_checks.py, which covers 4 of the 8 classes, so no speed ratio is formed.

| System | Recall (all classes) | Recall (covered classes) | Precision | Clean-control FPs | Detector |
|---|---|---|---|---|---|
| plumb | 1.00 | – | 1.00 | 0 | built-in (verify) |
| official_warm | 0.556 | 1.00 | 1.00 | 0 | custom bpy (bench/official_bpy/s2_checks.py), not an upstream feature |
| official_cli | 0.556 | 1.00 | 1.00 | 0 | custom bpy (bench/official_bpy/s2_checks.py), not an upstream feature |

| Class | plumb recall / precision | official_warm recall / precision | official_cli recall / precision |
|---|---|---|---|
| ground_contact | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |
| interpenetration | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |
| manifold | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |
| normals | 1.00 / 1.00 | 0.000 / – | 0.000 / – |
| symmetry | 1.00 / 1.00 | 0.000 / – | 0.000 / – |
| tri_budget | 1.00 / 1.00 | 0.000 / – | 0.000 / – |
| unapplied_scale | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |
| uv | 1.00 / 1.00 | 0.000 / – | 0.000 / – |

- Plumb: verify tier=1, verify autofix with the review fix ids, scene_save. Official: one call of bench/official_bpy/s2_checks.py (custom bpy, 4 of 8 classes: ground_contact, interpenetration, unapplied_scale, manifold), labelled as such.
- Detection precision/recall: N = 1 over all S2 fixtures; timing: N repetitions on defect_combined.

![S2_wall_1200x675](charts/S2_wall_1200x675.png)

## S3: Rollback and branch recovery

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness |
|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 0.424 s | 0.446 s | 17 | 0 | 297 | 315 | 1.91 | 10.6 | 10.7 | 1.00 |
| official_warm | 0.535 s | 0.538 s | 14 | 0 | 280 | 308 | 1.55 | 1.14 | 1.23 | 1.00 |
| official_cli | 35.7 s | 35.7 s | 13 | 0 | 265 | 306 | 9.05 | 2.20 | 2.33 | 1.00 |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 9.02 s | 9.02 s |  |  |  |  |  |  |  |  |

| System | Recovery (median) | Checkpoint disk MB | Exact restore (checker) |
|---|---|---|---|
| plumb | 10.2 ms | 9.45 | yes |
| official_warm | 19.8 ms | 1.04 | yes |
| official_cli | 2,726 ms | 1.04 | yes |

- `official_warm/plumb` wall-time ratio of medians: **1.26×** (95% bootstrap CI 1.13–1.30, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **84.1×** (95% bootstrap CI 79.6–86.5, n = 1/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **21.3×** (95% bootstrap CI 20.1–21.9, n = 1/5)

- Official checkpoints are save_as_mainfile(copy=True) folded into each step's own call; the main/dark diff is computed client-side from summaries the calls already returned (0 calls).
- official_cli recovers by opening the step-8 file and saving it as the working file (1 call); it is correctness-only, N = 1.

![S3_wall_1200x675](charts/S3_wall_1200x675.png)

## S4: Messy mesh cleanup

**statue (GLB)**

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness | Out tris | Blender started | Timed out |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 9.33 s | 9.39 s | 1 | 0 | 481 | 1,462 | 15.4 | 15.4 | 15.4 | 1.00 | 20,000 | no | no |
| official_warm | 8.39 s | 8.53 s | 1 | 0 | 1,030 | 1,111 | 15.2 | 1.91 | 1.94 | 1.00 | 19,600 | yes | no |
| official_cli | 11.2 s | 11.3 s | 1 | 0 | 1,020 | 1,111 | 15.2 | 1.91 | 1.93 | 1.00 | 19,600 | yes | no |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 9.13 s | 9.24 s |  |  |  |  |  |  |  |  |  |  |  |

| Step (median ms) | plumb | official_warm | official_cli |
|---|---|---|---|
| clean | 332 | 1,029 | 1,032 |
| debris | 156 | 967 | 958 |
| decimate | 676 | 2,421 | 2,412 |
| export | – | 49.1 | 49.7 |
| fill_holes | 775 | 1,405 | 1,375 |
| fix_normals | 296 | 176 | 172 |
| import | – | 366 | 355 |
| load | 161 | – | – |
| manifold_check | 698 | – | – |
| uv_unwrap | 1,866 | 39.0 | 38.8 |
| weld | 756 | 1,818 | 1,809 |

- `official_warm/plumb` wall-time ratio of medians: **0.899×** (95% bootstrap CI 0.892–0.918, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **1.20×** (95% bootstrap CI 1.18–1.21, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **0.979×** (95% bootstrap CI 0.966–0.994, n = 5/5)

**statue (PLY)**

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness | Out tris | Blender started | Timed out |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 9.26 s | 9.57 s | 1 | 0 | 491 | 1,462 | 16.2 | 15.4 | 15.4 | 1.00 | 20,000 | no | no |
| official_warm | 8.27 s | 8.34 s | 1 | 0 | 1,016 | 1,095 | 14.6 | 1.91 | 1.94 | 1.00 | 19,600 | yes | no |
| official_cli | 11.0 s | 11.1 s | 1 | 0 | 1,003 | 1,091 | 14.4 | 1.91 | 1.93 | 1.00 | 19,600 | yes | no |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 8.96 s | 9.06 s |  |  |  |  |  |  |  |  |  |  |  |

| Step (median ms) | plumb | official_warm | official_cli |
|---|---|---|---|
| clean | 337 | 1,007 | 1,007 |
| debris | 152 | 975 | 955 |
| decimate | 683 | 2,522 | 2,369 |
| export | – | 119 | 122 |
| fill_holes | 777 | 1,382 | 1,397 |
| fix_normals | 298 | 173 | 174 |
| import | – | 191 | 184 |
| load | 178 | – | – |
| manifold_check | 702 | – | – |
| uv_unwrap | 1,882 | 37.2 | 34.1 |
| weld | 763 | 1,815 | 1,817 |

- `official_warm/plumb` wall-time ratio of medians: **0.893×** (95% bootstrap CI 0.861–0.901, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **1.19×** (95% bootstrap CI 1.15–1.20, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **0.968×** (95% bootstrap CI 0.933–0.981, n = 5/5)

**torus_knot (GLB)**

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness | Out tris | Blender started | Timed out |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 6.60 s | 6.68 s | 1 | 0 | 353 | 1,323 | 11.0 | 10.1 | 10.2 | 1.00 | 20,000 | no | no |
| official_warm | 4.67 s | 4.76 s | 1 | 0 | 744 | 799 | 9.47 | 1.91 | 1.94 | 1.00 | 19,600 | yes | no |
| official_cli | 7.41 s | 7.51 s | 1 | 0 | 724 | 801 | 9.28 | 1.91 | 1.94 | 1.00 | 19,600 | yes | no |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 5.36 s | 5.46 s |  |  |  |  |  |  |  |  |  |  |  |

| Step (median ms) | plumb | official_warm | official_cli |
|---|---|---|---|
| clean | 195 | 638 | 632 |
| debris | 90.1 | 538 | 537 |
| decimate | 406 | 1,202 | 1,176 |
| export | – | 47.9 | 49.9 |
| fill_holes | 385 | 698 | 688 |
| fix_normals | 174 | 74.0 | 74.6 |
| import | – | 245 | 244 |
| load | 99.2 | – | – |
| manifold_check | 446 | – | – |
| uv_unwrap | 1,542 | 41.1 | 41.3 |
| weld | 468 | 1,116 | 1,110 |

- `official_warm/plumb` wall-time ratio of medians: **0.707×** (95% bootstrap CI 0.696–0.725, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **1.12×** (95% bootstrap CI 1.11–1.14, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **0.812×** (95% bootstrap CI 0.801–0.831, n = 5/5)

**torus_knot (PLY)**

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness | Out tris | Blender started | Timed out |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 6.60 s | 6.62 s | 1 | 0 | 351 | 1,323 | 10.5 | 10.1 | 10.2 | 1.00 | 20,000 | no | no |
| official_warm | 4.56 s | 4.65 s | 1 | 0 | 731 | 792 | 9.00 | 1.91 | 1.94 | 1.00 | 19,600 | yes | no |
| official_cli | 7.32 s | 7.55 s | 1 | 0 | 719 | 792 | 8.77 | 1.91 | 1.94 | 1.00 | 19,600 | yes | no |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 5.27 s | 5.50 s |  |  |  |  |  |  |  |  |  |  |  |

| Step (median ms) | plumb | official_warm | official_cli |
|---|---|---|---|
| clean | 196 | 629 | 620 |
| debris | 92.9 | 531 | 537 |
| decimate | 402 | 1,190 | 1,177 |
| export | – | 112 | 113 |
| fill_holes | 387 | 685 | 684 |
| fix_normals | 172 | 78.1 | 75.4 |
| import | – | 119 | 115 |
| load | 110 | – | – |
| manifold_check | 447 | – | – |
| uv_unwrap | 1,538 | 43.8 | 45.0 |
| weld | 463 | 1,118 | 1,106 |

- `official_warm/plumb` wall-time ratio of medians: **0.692×** (95% bootstrap CI 0.689–0.708, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **1.11×** (95% bootstrap CI 1.10–1.15, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **0.799×** (95% bootstrap CI 0.792–0.841, n = 5/5)

**hard_surface (GLB)**

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness | Out tris | Blender started | Timed out |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 3.73 s | 3.78 s | 1 | 0 | 374 | 1,341 | 4.56 | 4.54 | 4.56 | 1.00 | 2,202 | no | no |
| official_warm | 2.45 s | 2.51 s | 1 | 0 | 531 | 575 | 5.31 | 0.601 | 0.630 | 1.00 | 19,600 | yes | no |
| official_cli | 5.10 s | 5.18 s | 1 | 0 | 518 | 574 | 5.73 | 0.601 | 0.629 | 1.00 | 19,600 | yes | no |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 3.05 s | 3.13 s |  |  |  |  |  |  |  |  |  |  |  |

| Step (median ms) | plumb | official_warm | official_cli |
|---|---|---|---|
| clean | 107 | 324 | 315 |
| debris | 46.6 | 331 | 331 |
| decimate | 85.3 | 474 | 464 |
| export | – | 43.3 | 45.7 |
| fill_holes | 197 | 324 | 327 |
| fix_normals | 98.3 | 60.7 | 60.3 |
| import | – | 156 | 156 |
| load | 51.9 | – | – |
| manifold_check | 203 | – | – |
| uv_unwrap | 48.0 | 20.8 | 20.3 |
| weld | 268 | 600 | 598 |

- `official_warm/plumb` wall-time ratio of medians: **0.656×** (95% bootstrap CI 0.627–0.679, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **1.37×** (95% bootstrap CI 1.35–1.40, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **0.819×** (95% bootstrap CI 0.805–0.845, n = 5/5)

**hard_surface (PLY)**

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness | Out tris | Blender started | Timed out |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 3.71 s | 3.77 s | 1 | 0 | 377 | 1,332 | 4.42 | 4.54 | 4.56 | 1.00 | 2,202 | no | no |
| official_warm | 2.36 s | 2.42 s | 1 | 0 | 525 | 556 | 5.14 | 0.611 | 0.640 | 1.00 | 19,600 | yes | no |
| official_cli | 5.04 s | 5.18 s | 1 | 0 | 509 | 552 | 4.89 | 0.611 | 0.639 | 1.00 | 19,600 | yes | no |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 2.99 s | 3.13 s |  |  |  |  |  |  |  |  |  |  |  |

| Step (median ms) | plumb | official_warm | official_cli |
|---|---|---|---|
| clean | 107 | 310 | 312 |
| debris | 47.6 | 334 | 329 |
| decimate | 84.3 | 471 | 464 |
| export | – | 107 | 108 |
| fill_holes | 198 | 332 | 321 |
| fix_normals | 99.0 | 64.3 | 61.1 |
| import | – | 57.9 | 58.5 |
| load | 56.6 | – | – |
| manifold_check | 204 | – | – |
| uv_unwrap | 48.6 | 20.8 | 19.9 |
| weld | 263 | 608 | 585 |

- `official_warm/plumb` wall-time ratio of medians: **0.636×** (95% bootstrap CI 0.624–0.658, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **1.36×** (95% bootstrap CI 1.33–1.41, n = 5/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **0.807×** (95% bootstrap CI 0.792–0.853, n = 5/5)

- Both pipelines run the same step order. Official per-step ms come from perf_counter inside the script (bench/official_bpy/s4_cleanup.py); the PLY is imported with glTF axes so outputs line up.

![S4_wall_1200x675](charts/S4_wall_1200x675.png)

## S5: Diagnostic multi-view images (different outputs)

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness |
|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 4.90 s | 5.01 s | 2 | 0 | 938 | 2,751 | 21.1 | 9.98 | 11.4 | 1.00 |
| official_warm | 1.49 s | 1.57 s | 9 | 0 | 473 | 606 | 15.0 | 0.000 | 0.180 | 1.00 |

| System | VRAM delta MB | Bytes to agent | Pixels to agent | Images kept |
|---|---|---|---|---|
| plumb | 624 | 3,143 | 0 | 25 |
| official_warm | 0.000 | 1,313 | 0 | 20 |

- Different outputs: Plumb returns diagnostic passes plus Cycles views, the official thumbnail is a beauty render clamped to 320 px. Times sit side by side; no ratio is formed.
- official_cli: N/A (there is no render_thumbnail_to_path_for_cli).

![S5_wall_1200x675](charts/S5_wall_1200x675.png)

## S6: Stale API and context-error corpus

**Half A**

| Metric | plumb | official_warm | official_cli |
|---|---|---|---|
| Caught pre-exec (stale) | 1.00 | 0.000 | 0.000 |
| Hinted after failure | 0.150 | 0.100 | 0.100 |
| Hint correct | 0.900 | 0.100 | 0.100 |
| Scene intact (failures) | 1.00 | 0.842 | 1.00 |
| Control FP rate | 0.000 | 0.000 | 0.000 |
| Time to error ms | 8.61 | 20.6 | 2,671 |

**Half B**

| Metric | plumb | official_warm | official_cli |
|---|---|---|---|
| Caught pre-exec (stale) | 1.00 | 0.000 | 0.000 |
| Hinted after failure | 0.250 | 0.450 | 0.350 |
| Hint correct | 1.00 | 0.450 | 0.350 |
| Scene intact (failures) | 1.00 | 0.700 | 1.00 |
| Control FP rate | 0.000 | 0.000 | 0.000 |
| Time to error ms | 8.01 | 22.8 | 2,678 |

Mutation before failure (measured), per failing snippet:

| Snippet | plumb | official_warm | official_cli |
|---|---|---|---|
| A01 | no | no | no |
| A02 | no | no | no |
| A03 | no | no | no |
| A04 | no | no | no |
| A05 | no | no | no |
| A06 | no | no | no |
| A07 | no | no | no |
| A08 | no | no | no |
| A09 | no | no | no |
| A10 | no | no | no |
| A11 | no | no | no |
| A12 | no | no | no |
| A13 | no | no | no |
| A14 | no | no | no |
| A15 | no | no | no |
| A16 | yes | yes | yes |
| A17 | yes | yes | yes |
| A18 | yes | yes | yes |
| A19 | no | no | yes |
| A20 | no | no | no |
| b_blk_01 | no | no | no |
| b_blk_02 | no | no | yes |
| b_op_01 | no | no | no |
| b_op_02 | no | no | no |
| b_op_03 | no | no | no |
| b_op_04 | no | no | no |
| b_part_01 | yes | yes | yes |
| b_part_02 | yes | yes | yes |
| b_poll_01 | no | no | no |
| b_poll_02 | no | no | no |
| b_poll_03 | no | no | no |
| b_rem_01 | no | no | no |
| b_rem_02 | no | no | no |
| b_rem_03 | no | no | no |
| b_rem_04 | no | no | no |
| b_rem_05 | no | no | no |
| b_sock_01 | no | yes | yes |
| b_sock_02 | no | yes | yes |
| b_sock_03 | no | yes | yes |
| b_sock_04 | no | yes | yes |

Side by side, `A06` (renamed_op):

- plumb:

```
{"code": "STALE_API", "message": "bpy.ops.export_scene.obj does not exist in Blender 5.2.5 LTS", "caught_pre_exec": true, "stage": "lint", "diagnostics": {"errors": [{"code": "STALE_API", "message": "bpy.ops.export_scene.obj does not exist in Blender 5.2.5 LTS", "name": "export_scene.obj", "hint": "Use bpy.ops.wm.obj_export(filepath=..., export_selected_objects=...), or scene_save with a .obj path.", "removed_in": "4.0", "did_you_mean": ["export_scene.fbx", "export_scene.gltf", "import_scene.fbx"], "line": 4, "col": 1}], "warnings": [], "lint_ms": 17.86}, "line": 4, "col": 1, "hint": "Use bpy.ops.wm.obj_export(filepath=..., export_selected_objects=...), or scene_save with a .obj path.", "removed_in": "4.0", "name": "export_scene.obj", "did_you_mean": ["export_scene.fbx", "export_scene.gltf", "import_scene.fbx"]}
```

- official_warm:

```
"Traceback (most recent call last):\n  File \"<REPO>\\third_party\\blender_user\\extensions\\user_default\\mcp\\mcp_to_blender_server.py\", line 252, in _execute_code\n    exec(code, namespace)\n    ~~~~^^^^^^^^^^^^^^^^^\n  File \"<string>\", line 4, in <module>\nAttributeError: Calling operator \"bpy.ops.export_scene.obj\" error, could not be found\n"
```

- official_cli:

```
Error executing tool execute_blender_code_for_cli: Blender error: Calling operator "bpy.ops.export_scene.obj" error, could not be found
```

Side by side, `A10` (renamed_socket):

- plumb:

```
{"code": "STALE_API", "message": "ShaderNodeBsdfPrincipled.inputs has no socket 'Specular' in Blender 5.2.5 LTS", "caught_pre_exec": true, "stage": "lint", "diagnostics": {"errors": [{"code": "STALE_API", "message": "ShaderNodeBsdfPrincipled.inputs has no socket 'Specular' in Blender 5.2.5 LTS", "name": "Specular", "hint": "Renamed to 'Specular IOR Level'.", "removed_in": "4.0", "did_you_mean": ["Specular Tint", "Specular IOR Level"], "line": 3, "col": 1}], "warnings": [], "lint_ms": 0.49}, "line": 3, "col": 1, "hint": "Renamed to 'Specular IOR Level'.", "removed_in": "4.0", "name": "Specular", "did_you_mean": ["Specular Tint", "Specular IOR Level"]}
```

- official_warm:

```
"Traceback (most recent call last):\n  File \"<REPO>\\third_party\\blender_user\\extensions\\user_default\\mcp\\mcp_to_blender_server.py\", line 252, in _execute_code\n    exec(code, namespace)\n    ~~~~^^^^^^^^^^^^^^^^^\n  File \"<string>\", line 3, in <module>\nKeyError: 'bpy_prop_collection[key]: key \"Specular\" not found'\n"
```

- official_cli:

```
Error executing tool execute_blender_code_for_cli: Blender error: 'bpy_prop_collection[key]: key "Specular" not found'
```

- caught_pre_exec is strict: only a lint stage earns it, and Plumb's claim is corroborated by a sentinel first statement that must not run. Official systems have no pre-exec stage.
- mutation_before_failure is measured: official_warm from its own post-failure state, the others from a raw 5.2.5 pass that saves the scene where the snippet failed (raw/s6_raw_mutation.json).
- official_cli saves inside each call (PLAN 4.2 rule 3), so a failing snippet never reaches its save.

## S7: Cold and warm latency, memory and idle footprint

| System | Cold start ms median (p95) | Datablock probe p50/p95/p99 ms | Exec probe p50/p95/p99 ms | Medium call p50/p95/p99 ms | Cached objects read (own row) | Counts (datablock / exec / cached / medium) |
|---|---|---|---|---|---|---|
| plumb | 1,407 (1,804) | 1.31 / 1.88 / 8.53 | 15.5 / 18.8 / 23.2 | 152 / 328 / 357 | 1.38 / 1.85 / 9.46 | 200 / 200 / 200 / 50 |
| official_warm | 1,454 (1,527) | 15.6 / 34.8 / 42.3 | 13.9 / 30.6 / 37.3 | 16.3 / 29.5 / 36.7 | – | 200 / 200 / 0 / 50 |
| official_cli | 3,527 (3,580) | 2,673 / 2,721 / 2,737 | 2,673 / 2,738 / 2,866 | 2,744 / 2,788 / 2,794 | – | 50 / 50 / 0 / 20 |
| official_cli (probe-adjusted) |  | 623 / 671 / 686 | 622 / 688 / 815 | 693 / 737 / 743 |  |  |

**1M-tri single transform (H13)**

| System | Median ms | p95 ms | Plumb manifest refresh, median ms per part |
|---|---|---|---|
| plumb | 320 | 322 | objects 54.4, mesh hash 246, rna digest 1.21, total 303 |
| official_warm | 15.4 | 16.3 |  |

**Idle footprint (H9)**, process tree RSS / USS / commit MB:

| System | Warm (+20 s) | After a native call | After idle shutdown | Measured at | First call after idle, ms |
|---|---|---|---|---|---|
| plumb | 294 / 184 / 327 | 384 / 240 / 1,386 | 73.5 / 44.7 / 47.3 | 30.4 s | 655 |
| official_warm | 268 / 169 / 297 | 269 / 169 / 297 | 268 / 169 / 297 | 40.0 s | 13.7 |
| official_cli | 74.5 / 49.7 / 52.5 | 74.5 / 49.7 / 52.5 | 74.4 / 49.6 / 52.3 | 40.0 s | 2,715 |

official_gui: N/A in scripted runs: the GUI footprint row needs a hand-launched GUI Blender (PLAN 4.1) and is not collected by run.py

Native-only `mesh_process` on a file: 8,986 ms, worker spawns 0, blender.exe seen 0, zero-Blender assertion **yes**.

- Cold means a fresh process with a warm OS file cache (one untimed Blender launch precedes the run).
- Plumb's cached scene_query objects row is a manifest-cache read and is never put in a ratio.
- official_cli uses 50 datablock and exec probes and 20 medium calls (each costs a Blender start).

![S7_warm_latency_1200x675](charts/S7_warm_latency_1200x675.png)
![S7_cold_start_1200x675](charts/S7_cold_start_1200x675.png)
![S7_idle_rss_1200x675](charts/S7_idle_rss_1200x675.png)
![S7_edit_1m_tri_1200x675](charts/S7_edit_1m_tri_1200x675.png)

## S8a: Blender killed mid-session

| System | Wall median | Wall p95 | Calls | Errors | Peak RSS MB | Peak job commit MB | CPU s | Disk writes MB | Job writes MB | Correctness |
|---|---|---|---|---|---|---|---|---|---|---|
| plumb | 1.07 s | 1.14 s | 13 | 1 | 315 | 347 | 2.56 | 11.2 | 11.3 | 1.00 |
| official_warm | 0.826 s | 2.51 s | 9 | 1 | 271 | 304 | 2.03 | 0.176 | 0.232 | 0.000 (not all passed) |
| official_cli | 32.8 s | 32.8 s | 12 | 0 | 262 | 305 | 8.50 | 1.17 | 1.26 | 1.00 |
| official_cli (probe-adjusted, −2,050 ms per `_for_cli` call) | 8.18 s | 8.18 s |  |  |  |  |  |  |  |  |

| System | Recovery | State recovered (checker) | Observed |
|---|---|---|---|
| plumb | 670 ms | 1.00 | {"code": "WORKER_CRASHED", "message": "worker connection lost during 'edit': [WinError 10054] Une connexion existante a  |
| official_warm | 589 ms | 0.000 | Error executing tool execute_blender_code: Socket error communicating with Blender at 127.0.0.1:56204: [WinError 10054]  |
| official_cli | – | 1.00 | no Blender runs between official_cli calls; nothing to kill |

- `official_warm/plumb` wall-time ratio of medians: **0.769×** (95% bootstrap CI 0.718–2.72, n = 5/5)
- `official_cli/plumb` wall-time ratio of medians: **30.5×** (95% bootstrap CI 28.5–30.6, n = 1/5)
- `official_cli_probe_adjusted/plumb` wall-time ratio of medians: **7.62×** (95% bootstrap CI 7.10–7.64, n = 1/5)

- official_warm: after the kill the driver relaunches Blender on the last saved file, as a user would; the checker grades what survived. official_cli runs no Blender between calls, so nothing is killed.

![S8a_wall_1200x675](charts/S8a_wall_1200x675.png)

## S8b: MCP server killed during a call

| System | Children at kill | Alive after 5 s | Alive after 60 s | Error |
|---|---|---|---|---|
| plumb | 2 | 0 | 0 |  |
| official_warm | N/A: Blender is user-launched by design (PLAN 4.4) |  |  |  |
| official_cli | 1 | 1 | 0 |  |

- Orphans are counted at 5 s and 60 s after the kill, before the outer accounting Job closes.

## S8c: Infinite loop

| System | Time to error | Usable afterwards | Error | After |
|---|---|---|---|---|
| plumb | 33,616 ms | yes |  |  |
| official_warm | 300,025 ms | no |  | McpError: Timed out while waiting for response to ClientRequest. Waited 15.0 seconds. |
| official_cli | 122,076 ms | yes |  |  |

- N = 1, driver cap 330 s; skipped in --quick.

## Capability matrix

| Capability | Plumb | Official |
|---|---|---|
| Spatial verification (floating, interpenetration, normals, manifold, symmetry, UV, budgets) | yes (verify) | no (custom bpy: 4 of 8 classes) |
| Revisions, rollback, branches, diff | yes (rev_*) | manual (save_as_mainfile checkpoints) |
| Stale-API lint before execution | yes (run_python lint) | no |
| Automatic rollback after a failing snippet | yes | no |
| Mesh cleanup without starting Blender | yes (mesh_process, native) | no (custom bpy in Blender) |
| Diagnostic contact sheets (clay/wire/normal/depth/id) | yes | no |
| Beauty renders | yes (Cycles, OptiX with VRAM guard) | thumbnail, 320 px (render_thumbnail_to_path) |
| GUI viewport screenshots, jump to editor tab | no (headless) | yes (GUI mode) |
| Python API docs lookup | yes (bpy_lookup, live RNA) | yes (search_api_docs, get_python_api_docs) |
| Blender manual search | no | yes (search_manual_docs) |
| Worker crash recovery | automatic respawn + reload HEAD | manual relaunch; unsaved state lost |
| Child cleanup when the MCP server dies | Job Object (kill-on-close) | see S8b |
| Idle shutdown of Blender | yes (PLUMB_IDLE_S) | no |
| `_for_cli` tools on Windows over stdio | n/a | hangs as shipped; benchmarked through the disclosed stdin shim |

## Where the official server wins or ties

- S1a: official_warm peak process-tree RSS 278 MB vs Plumb 296 MB
- S1a: official_cli peak process-tree RSS 262 MB vs Plumb 296 MB
- S1b wall time: `official_warm/plumb` = 0.910×, official faster (CI 0.800–1.07)
- S1b: official_warm peak process-tree RSS 277 MB vs Plumb 296 MB
- S1b: official_cli peak process-tree RSS 262 MB vs Plumb 296 MB
- S2: official_warm peak process-tree RSS 322 MB vs Plumb 488 MB
- S2: official_cli peak process-tree RSS 307 MB vs Plumb 488 MB
- S3: official_warm peak process-tree RSS 280 MB vs Plumb 297 MB
- S3: official_cli peak process-tree RSS 265 MB vs Plumb 297 MB
- S4 statue GLB wall time: `official_warm/plumb` = 0.899×, official faster (CI 0.892–0.918)
- S4 statue PLY wall time: `official_warm/plumb` = 0.893×, official faster (CI 0.861–0.901)
- S4 torus_knot GLB wall time: `official_warm/plumb` = 0.707×, official faster (CI 0.696–0.725)
- S4 torus_knot PLY wall time: `official_warm/plumb` = 0.692×, official faster (CI 0.689–0.708)
- S4 hard_surface GLB wall time: `official_warm/plumb` = 0.656×, official faster (CI 0.627–0.679)
- S4 hard_surface PLY wall time: `official_warm/plumb` = 0.636×, official faster (CI 0.624–0.658)
- S5: official_warm peak process-tree RSS 473 MB vs Plumb 938 MB
- S6: official_warm peak process-tree RSS 273 MB vs Plumb 310 MB
- S6: official_cli peak process-tree RSS 254 MB vs Plumb 310 MB
- S7: official_warm peak process-tree RSS 268 MB vs Plumb 290 MB
- S7: official_cli peak process-tree RSS 246 MB vs Plumb 290 MB
- S7 exec_probe_ms: official_warm p50 13.9 ms vs Plumb 15.5 ms
- S7 medium_call_ms: official_warm p50 16.3 ms vs Plumb 152 ms
- S8a wall time: `official_warm/plumb` = 0.769×, official faster (CI 0.718–2.72)
- S8a: official_warm peak process-tree RSS 271 MB vs Plumb 315 MB
- S8a: official_cli peak process-tree RSS 262 MB vs Plumb 315 MB
- H3 (pre-registered expected loss) confirmed: {'plumb': 487.6, 'official_warm': 321.5}
- H13 (pre-registered expected loss) confirmed: {'ratio': 20.8408, 'plumb': 320.302, 'official_warm': 15.369}
- Capability: GUI viewport screenshots, jump to editor tab: official yes (GUI mode), Plumb no (headless)
- Capability: Blender manual search: official yes (search_manual_docs), Plumb no

## Caveats

- Cold means a fresh process with a warm OS file cache.
- Process-tree RSS sums working sets, so DLLs shared between processes count more than once; USS and the kernel's job commit peak are reported next to it.
- VRAM is NVML device-used minus a baseline, not per process (WDDM); other apps add noise.
- Every `_for_cli` call pays a refused-connect probe of about 2,050 ms before Blender starts; official_cli rows appear raw and probe-adjusted.
- Plumb writes a .blend snapshot per commit; disk numbers include them (H11). "Disk writes" polls the run's work directory at 10 Hz: every new or rewritten .blend counts its full size (a file saved in place 12 times counts 12 times), other files count their growth, Blender's `@` temp files and `.blendN` backups are skipped. "Job writes" is the Job Object's WriteTransferCount, every byte written (files, pipes and sockets).
- official_cli runs through the disclosed stdin shim: as shipped, `_for_cli` deadlocks on Windows over stdio.

## Raw data

- [raw/runs.jsonl](raw/runs.jsonl)
- [raw/S1a_plumb_calls.csv](raw/S1a_plumb_calls.csv)
- [raw/S1a_plumb_mem.csv](raw/S1a_plumb_mem.csv)
- [raw/S1a_official_warm_calls.csv](raw/S1a_official_warm_calls.csv)
- [raw/S1a_official_warm_mem.csv](raw/S1a_official_warm_mem.csv)
- [raw/S1a_official_cli_calls.csv](raw/S1a_official_cli_calls.csv)
- [raw/S1a_official_cli_mem.csv](raw/S1a_official_cli_mem.csv)
- [raw/S1b_plumb_calls.csv](raw/S1b_plumb_calls.csv)
- [raw/S1b_plumb_mem.csv](raw/S1b_plumb_mem.csv)
- [raw/S1b_official_warm_calls.csv](raw/S1b_official_warm_calls.csv)
- [raw/S1b_official_warm_mem.csv](raw/S1b_official_warm_mem.csv)
- [raw/S1b_official_cli_calls.csv](raw/S1b_official_cli_calls.csv)
- [raw/S1b_official_cli_mem.csv](raw/S1b_official_cli_mem.csv)
- [raw/S2_plumb_calls.csv](raw/S2_plumb_calls.csv)
- [raw/S2_plumb_mem.csv](raw/S2_plumb_mem.csv)
- [raw/S2_official_warm_calls.csv](raw/S2_official_warm_calls.csv)
- [raw/S2_official_warm_mem.csv](raw/S2_official_warm_mem.csv)
- [raw/S2_official_cli_calls.csv](raw/S2_official_cli_calls.csv)
- [raw/S2_official_cli_mem.csv](raw/S2_official_cli_mem.csv)
- [raw/S3_plumb_calls.csv](raw/S3_plumb_calls.csv)
- [raw/S3_plumb_mem.csv](raw/S3_plumb_mem.csv)
- [raw/S3_official_warm_calls.csv](raw/S3_official_warm_calls.csv)
- [raw/S3_official_warm_mem.csv](raw/S3_official_warm_mem.csv)
- [raw/S3_official_cli_calls.csv](raw/S3_official_cli_calls.csv)
- [raw/S3_official_cli_mem.csv](raw/S3_official_cli_mem.csv)
- [raw/S4_plumb_calls.csv](raw/S4_plumb_calls.csv)
- [raw/S4_plumb_mem.csv](raw/S4_plumb_mem.csv)
- [raw/S4_official_warm_calls.csv](raw/S4_official_warm_calls.csv)
- [raw/S4_official_warm_mem.csv](raw/S4_official_warm_mem.csv)
- [raw/S4_official_cli_calls.csv](raw/S4_official_cli_calls.csv)
- [raw/S4_official_cli_mem.csv](raw/S4_official_cli_mem.csv)
- [raw/S5_plumb_calls.csv](raw/S5_plumb_calls.csv)
- [raw/S5_plumb_mem.csv](raw/S5_plumb_mem.csv)
- [raw/S5_official_warm_calls.csv](raw/S5_official_warm_calls.csv)
- [raw/S5_official_warm_mem.csv](raw/S5_official_warm_mem.csv)
- [raw/S6_plumb_calls.csv](raw/S6_plumb_calls.csv)
- [raw/S6_plumb_mem.csv](raw/S6_plumb_mem.csv)
- [raw/S6_official_warm_calls.csv](raw/S6_official_warm_calls.csv)
- [raw/S6_official_warm_mem.csv](raw/S6_official_warm_mem.csv)
- [raw/S6_official_cli_calls.csv](raw/S6_official_cli_calls.csv)
- [raw/S6_official_cli_mem.csv](raw/S6_official_cli_mem.csv)
- [raw/S7_plumb_calls.csv](raw/S7_plumb_calls.csv)
- [raw/S7_plumb_mem.csv](raw/S7_plumb_mem.csv)
- [raw/S7_official_warm_calls.csv](raw/S7_official_warm_calls.csv)
- [raw/S7_official_warm_mem.csv](raw/S7_official_warm_mem.csv)
- [raw/S7_official_cli_calls.csv](raw/S7_official_cli_calls.csv)
- [raw/S7_official_cli_mem.csv](raw/S7_official_cli_mem.csv)
- [raw/S8a_plumb_calls.csv](raw/S8a_plumb_calls.csv)
- [raw/S8a_plumb_mem.csv](raw/S8a_plumb_mem.csv)
- [raw/S8a_official_warm_calls.csv](raw/S8a_official_warm_calls.csv)
- [raw/S8a_official_warm_mem.csv](raw/S8a_official_warm_mem.csv)
- [raw/S8a_official_cli_calls.csv](raw/S8a_official_cli_calls.csv)
- [raw/S8a_official_cli_mem.csv](raw/S8a_official_cli_mem.csv)
- [raw/S8b_plumb_calls.csv](raw/S8b_plumb_calls.csv)
- [raw/S8b_plumb_mem.csv](raw/S8b_plumb_mem.csv)
- [raw/S8b_official_cli_calls.csv](raw/S8b_official_cli_calls.csv)
- [raw/S8b_official_cli_mem.csv](raw/S8b_official_cli_mem.csv)
- [raw/S8c_plumb_calls.csv](raw/S8c_plumb_calls.csv)
- [raw/S8c_plumb_mem.csv](raw/S8c_plumb_mem.csv)
- [raw/S8c_official_warm_calls.csv](raw/S8c_official_warm_calls.csv)
- [raw/S8c_official_warm_mem.csv](raw/S8c_official_warm_mem.csv)
- [raw/S8c_official_cli_calls.csv](raw/S8c_official_cli_calls.csv)
- [raw/S8c_official_cli_mem.csv](raw/S8c_official_cli_mem.csv)
- [env/](env/) (pip freezes, doctor.json, power state, top processes, nvidia-smi)
