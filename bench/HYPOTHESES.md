# Plumb vs Official Blender Lab MCP — Pre-Registered Hypotheses

**Author:** Antigravity (Independent Reviewer & Tester)
**Status:** Pre-registered in Phase 1 (before benchmark traces or full engine exist)
**Applies to:** Tag `bench-v1` (held-out seeds drawn at tag time; dev seeds `1..9` used during build only)

Every hypothesis below specifies its exact direction, measured metric(s), system(s) compared, and deterministic verdict rule (`supported`, `refuted`, or `inconclusive`). Expected losses (`H3`, `H11`, `H13`) are pre-registered explicitly and will be published verbatim in `COMPARISON.md` and the demo video.

---

## Latency, Throughput & Workflow Efficiency

| ID | Statement | Primary Metric(s) | Verdict Rule |
|---|---|---|---|
| **H1** | Plumb is at least **5× faster** than `official_cli` on S1a wall time (raw; also reported probe-adjusted). | `S1a.systems.official_cli.wall_s.median / S1a.systems.plumb.wall_s.median` (and `probe_adjusted`) | **Supported** if raw median ratio $\ge 5.0$ AND 95% bootstrap CI lower bound $> 1.0$. Probe-adjusted ratio reported alongside. |
| **H2** | On the S1a equal-call trace, Plumb and `official_warm` land within **±25%** of each other (neutral parity, not a speed win). | `r = S1a.systems.plumb.wall_s.median / S1a.systems.official_warm.wall_s.median` | **Supported** if $0.75 \le r \le 1.25$; **Refuted** if $r < 0.75$ (Plumb faster) or $r > 1.25$ (Plumb slower). |
| **H6** | Plumb's native zero-Blender S4 pipeline beats the official `bpy` pipeline on wall time across all 3 meshes (GLB & PLY variants evaluated separately). | `S4.<mesh>.<fmt>.systems.plumb.wall_s.median` vs `official_warm.wall_s.median` (where both pass `checker.py` spec) | **Supported** if Plumb's median wall time is lower on all 3 GLB meshes AND CI excludes 1.0; **Refuted** if `official_warm` is faster on any mesh or Plumb fails spec; **Inconclusive** if 95% CI spans 1.0 on any mesh. PLY results reported alongside. |

## Correctness, Safety & Verification Quality

| ID | Statement | Primary Metric(s) | Verdict Rule |
|---|---|---|---|
| **H4** | Plumb leaves the scene intact after **100%** of failing S6 snippets; `official_warm` leaves it intact on strictly fewer; `official_cli` is intact by construction (100%). | `S6.systems.<sys>.scene_intact_rate` (fraction of failing snippets whose post-failure manifest equals pre-snippet manifest, checked by `checker.py`) | **Supported** if `plumb == 1.0` AND `official_warm < 1.0` (and `official_cli == 1.0`). |
| **H5** | Plumb catches at least **90%** of S6 stale/removed API snippets **pre-execution** (strict definition: error returned without executing any statement), with **0% false positives** on valid controls. Reported separately for **Half A** (builder) and **Half B** (Antigravity, sealed until `bench-v1`). | `S6.halves.{A,B}.caught_pre_exec_rate` (removed/renamed categories) and `control_false_positive_rate` | **Supported** if `caught_pre_exec_rate >= 0.90` on BOTH Half A and Half B AND `control_false_positive_rate == 0.0` on both halves. Partial support (e.g., A passes, B fails) is recorded as **Refuted** with the gap disclosed. |
| **H7** | Plumb's S2 verifier achieves **100% recall** at planted magnitudes across all 8 defect classes + combined scene, and **0 false positives** across all 5 clean controls (including both inset-support controls) plus catches floated inset-support and floating-group defects. | `S2.systems.plumb.recall`, `S2.systems.plumb.clean_control_false_positives` | **Supported** if `recall == 1.0` AND `clean_control_false_positives == 0`. |
| **H8** | Plumb automatically recovers from a mid-session `TerminateProcess` kill of `blender.exe` in **under 5.0 s** with **100% state recovery** since last commit. | `S8a.systems.plumb.recovery_ms.median`, `S8a.systems.plumb.state_recovered` | **Supported** if `recovery_ms.median < 5000.0` AND `state_recovered == 1.0`. |

## Hardware Resource Footprint (Wins & Expected Losses)

| ID | Statement | Primary Metric(s) | Verdict Rule |
|---|---|---|---|
| **H3** *(expected loss)* | `official_warm` has lower peak process-tree RSS than Plumb on active Blender+native scenarios (S2 and S4-in-scene, or S2 where Plumb loads Blender + native helper). | `peak_rss_mb.median` on S2 (and S1a warm) | **Supported** (expected loss confirmed) if `official_warm.peak_rss_mb.median < plumb.peak_rss_mb.median` on S2. |
| **H9** *(win)* | Idle footprint after `PLUMB_IDLE_S=30` expiration (worker and native helper exited): Plumb's server-only process tree uses **< 25%** of both RSS and commit of `official_warm`'s idle tree (`blender-mcp` + resident Blender). Also reported alongside `official_gui` idle footprint and first-call post-idle wake latency. | `S7.idle_after_shutdown.plumb.{rss_mb,commit_mb} / official_warm.{rss_mb,commit_mb}` | **Supported** if BOTH RSS ratio $< 0.25$ AND commit ratio $< 0.25$. |
| **H10** *(win vs CLI / neutral vs warm)* | Total Job Object CPU-seconds (user + kernel, launch-to-teardown window) on S1a: Plumb uses **≤ 0.20×** of `official_cli` and **≤ 1.25×** of `official_warm`. | `S1a.systems.<sys>.cpu_seconds.median` | **Supported** if `plumb / official_cli <= 0.20` AND `plumb / official_warm <= 1.25`. |
| **H11** *(expected loss vs warm)* | Disk bytes written on S1a: Plumb writes **more** than `official_warm` (snapshot per commit) and within **±50%** of `official_cli` (which saves per call). | `S1a.systems.<sys>.disk_bytes_written.median` (plus Job `WriteTransferCount` disclosed) | **Supported** if `plumb > official_warm` AND `0.5 * official_cli <= plumb <= 1.5 * official_cli`. |
| **H12** *(win)* | Peak Windows Job Object commit (`PeakJobMemoryUsed`) on S4 file cleanup: Plumb's native zero-Blender path uses **< 50%** of the official `bpy` pipeline's peak job commit (when Plumb stays native without triggering Blender `smart_project` fallback). | `S4.<mesh>.<fmt>.systems.plumb.peak_job_commit_mb.median / official_warm.peak_job_commit_mb.median` | **Supported** if ratio $< 0.50$ across all 3 GLB meshes AND no Blender process spawned during Plumb S4. |
| **H13** *(expected loss)* | Single `transform` edit on a 1M-triangle scene: Plumb takes **≥ 3.0×** as long as `official_warm` `execute_blender_code`, due to full attribute hashing + snapshot write per commit. | `S7.edit_1m_tri.plumb.wall_ms.median / official_warm.wall_ms.median` | **Supported** (expected loss confirmed) if ratio $\ge 3.0$. Breakdown of hash / snapshot / manifest ms reported. |

---

## Global Statistical & Integrity Gates

- **Bootstrap CI:** Ratio of medians with 10,000 resamples (`numpy`, fixed seed).
- **Reproducibility gate (`--quick --seed 7`, run twice):** Every wall-time and per-call latency median must agree within `max(15% of larger median, 5.0 ms)`, and every correctness score must be identical (`0.0` drift).
- **Independence gate:** `bench/checker.py` must import zero modules from `plumb_mcp` (verified statically by AST check in tests).
- **Honest N/A rule:** Unsupported capabilities (e.g., official built-in spatial verification, Plumb GUI viewport screenshots) are marked `N/A` and never converted into speed ratios.
