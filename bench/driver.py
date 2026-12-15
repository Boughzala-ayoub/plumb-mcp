"""The one MCP client every system is driven through (PLAN 4.1): the mcp SDK's ClientSession over stdio.

We own the stdio transport instead of using `mcp.client.stdio.stdio_client`, for one reason: the server process
has to sit inside the system's accounting Job Object from its first instruction (PLAN 4.5, B9). It is created
with CREATE_SUSPENDED, assigned to the job, then resumed. Venv `.exe` launchers start the real interpreter as a
child, and that child is born inside the job. The framing is the SDK's own: one JSON-RPC message per line, the
same `model_dump_json(by_alias=True, exclude_none=True)` stdio_client writes, the same default environment
(`get_default_environment()`) plus the explicit variables each system needs.

Scenario code is synchronous: each Session runs its asyncio loop in a background thread and `call()` blocks.
Every call is logged: t_start, ms, tool, ok, bytes and image pixels of the content blocks returned.
"""
import asyncio
import base64
import collections
import json
import struct
import subprocess
import threading
import time
from datetime import timedelta

import anyio
import mcp.types as types
import psutil
from mcp import ClientSession
from mcp.client.stdio import get_default_environment
from mcp.shared.message import SessionMessage

CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000


def png_pixels(b64):
    """Width x height from a base64 PNG's IHDR (no image decode)."""
    head = base64.b64decode(b64[:64] + "=" * (-len(b64[:64]) % 4))
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return 0
    w, h = struct.unpack(">II", head[16:24])
    return w * h


def spawn_in_job(cmd, job, env=None, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                 cwd=None):
    """Popen suspended, assign to `job`, resume: no instruction (and no child) runs outside the job."""
    proc = subprocess.Popen(cmd, stdin=stdin, stdout=stdout, stderr=stderr, env=env, cwd=cwd,
                            creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW)
    try:
        job.assign(proc)
    finally:
        psutil.Process(proc.pid).resume()
    return proc


def drain(pipe, ring):
    for raw in iter(pipe.readline, b""):
        ring.append(raw.decode("utf-8", "replace").rstrip())
    pipe.close()


class Session:
    """One MCP stdio session to one server process inside `job`."""

    def __init__(self, cmd, env, job, init_timeout_s=120):
        self.cmd, self.env, self.job, self.init_timeout_s = list(cmd), dict(env), job, init_timeout_s
        self.stderr = collections.deque(maxlen=300)
        self.proc = self.loop = self.session = None

    # ------------------------------------------------------------------ lifecycle

    def open(self):
        env = {**get_default_environment(), **self.env}
        self.proc = spawn_in_job(self.cmd, self.job, env=env, stdin=subprocess.PIPE)
        threading.Thread(target=drain, args=(self.proc.stderr, self.stderr), daemon=True).start()
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._error = None
        self._thread = threading.Thread(target=self.loop.run_until_complete, args=(self._main(),), daemon=True)
        self._thread.start()
        if not self._ready.wait(self.init_timeout_s) or self._error:
            raise RuntimeError(f"MCP initialize failed for {self.cmd[0]}: {self._error!r}\n"
                               + "\n".join(list(self.stderr)[-30:]))
        return self

    async def _main(self):
        r_send, r_recv = anyio.create_memory_object_stream(0)
        w_send, w_recv = anyio.create_memory_object_stream(0)
        self._closing = anyio.Event()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(self._reader, r_send)
                tg.start_soon(self._writer, w_recv)
                async with ClientSession(r_recv, w_send) as s:
                    self.init = await s.initialize()
                    self.session = s
                    self._ready.set()
                    await self._closing.wait()
                tg.cancel_scope.cancel()
        except BaseException as e:  # noqa: BLE001 - surfaced to open() / close()
            self._error = e
            self._ready.set()

    async def _reader(self, send):
        async with send:
            while True:
                line = await anyio.to_thread.run_sync(self.proc.stdout.readline, abandon_on_cancel=True)
                if not line:
                    return
                try:
                    msg = types.JSONRPCMessage.model_validate_json(line)
                except Exception as e:  # noqa: BLE001 - the SDK forwards parse errors the same way
                    await send.send(e)
                    continue
                await send.send(SessionMessage(msg))

    async def _writer(self, recv):
        async with recv:
            async for m in recv:
                data = (m.message.model_dump_json(by_alias=True, exclude_none=True) + "\n").encode()
                try:
                    self.proc.stdin.write(data)
                    self.proc.stdin.flush()
                except OSError:
                    return

    def close(self, wait_s=10):
        """Close the session, then stdin (the MCP stdio shutdown), then wait; kill if the server lingers."""
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(self._closing.set)
            self._thread.join(10)
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(wait_s)
            except subprocess.TimeoutExpired:
                for p in [psutil.Process(self.proc.pid)] + psutil.Process(self.proc.pid).children(recursive=True):
                    try:
                        p.kill()
                    except psutil.Error:
                        pass

    # ------------------------------------------------------------------ calls

    def call(self, tool, args, timeout_s=None):
        """Blocking tool call. Returns (CallToolResult or None, error text or None, ms)."""
        rt = timedelta(seconds=timeout_s) if timeout_s else None
        fut = asyncio.run_coroutine_threadsafe(self.session.call_tool(tool, args, read_timeout_seconds=rt), self.loop)
        t = time.perf_counter()
        try:
            res = fut.result((timeout_s + 30) if timeout_s else None)
            return res, None, (time.perf_counter() - t) * 1000
        except Exception as e:  # noqa: BLE001 - transport loss, timeouts: recorded as a failed call
            fut.cancel()
            return None, f"{type(e).__name__}: {e}", (time.perf_counter() - t) * 1000


class Call(dict):
    """One logged call: tool, tag, t_start (s since the system's t0), ms, ok, bytes, pixels, payload, error."""

    @property
    def ok(self):
        return self["ok"]


def make_call(tool, tag, t_start, res, transport_err, ms):
    text, nbytes, pixels, is_error = "", 0, 0, True
    if res is not None:
        is_error = bool(res.isError)
        for c in res.content:
            if c.type == "text":
                text += c.text
                nbytes += len(c.text.encode())
            elif c.type == "image":
                nbytes += len(c.data)
                pixels += png_pixels(c.data)
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = text
    ok = (res is not None and not is_error and not (isinstance(payload, dict) and (
        payload.get("status") == "error" or payload.get("ok") is False)))
    err = transport_err
    if not ok and err is None:
        if isinstance(payload, dict):
            err = json.dumps(payload.get("error") or payload.get("message") or payload)
        else:
            err = text
    return Call(tool=tool, tag=tag, t_start=round(t_start, 4), ms=round(ms, 3), ok=ok, bytes=nbytes,
                pixels=pixels, payload=payload, error=err)


CSV_FIELDS = ("rep", "tag", "tool", "t_start", "ms", "ok", "bytes", "pixels")
