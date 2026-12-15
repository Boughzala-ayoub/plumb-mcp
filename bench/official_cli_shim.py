"""Launch the official blender-mcp server with one Windows fix: CLI Blender children get stdin=DEVNULL.

Why: on Windows, the stdio MCP server has a thread blocked in a synchronous ReadFile on its stdin pipe.
upstream's run_blender_cli uses subprocess.run(capture_output=True), so the Blender child inherits that
same pipe as its stdin and blocks during startup until the next MCP message arrives. That message never
comes because the client is waiting for this tool's reply, so every *_for_cli call hits the 120 s timeout.
Phase 0 finding "official_cli stdin deadlock" has the repro. Upstream files are not modified. This shim
only changes the default stdin of subprocess.run in the server process, and the benchmark discloses it.

Run with .venv-official\\Scripts\\python.exe bench\\official_cli_shim.py  (same args as blender-mcp)
"""
import functools
import os
import subprocess
import sys

# Remove bench/ from sys.path so the official server cannot accidentally import anything from bench/.
_bench_dir = os.path.dirname(os.path.abspath(__file__))
if sys.path and os.path.abspath(sys.path[0]) == _bench_dir:
    sys.path.pop(0)

_run = subprocess.run


@functools.wraps(_run)
def _run_no_stdin(*args, **kwargs):
    if "stdin" not in kwargs and "input" not in kwargs:
        kwargs["stdin"] = subprocess.DEVNULL
    return _run(*args, **kwargs)


subprocess.run = _run_no_stdin

import blmcp  # noqa: E402  (after the patch, so blender_cli sees it)

sys.exit(blmcp.main())
