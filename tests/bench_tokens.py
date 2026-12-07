#!/usr/bin/env python3
"""Token accounting for the oc-mcp v5 gateway (chars/4 heuristic, stdlib only).

    python3 tests/bench_tokens.py       # prints the numbers, exit 0
                                        # exit 1 if the proxy errors, a list is
                                        # empty, or the payloads stop matching

Measures two payloads exactly as a client receives them:

  (a) the six meta-tool definitions the proxy advertises
      (``ocmcp.meta.META_TOOLS``), projected to ``name`` / ``description`` /
      ``inputSchema`` — the keys ``ProxyServer._tools()`` copies through;
  (b) the tool list a client sees with 12 servers active: a temp
      ``servers.json`` repeats ``tests/fake_server.py`` 12 times under distinct
      names, the real proxy is driven over stdio exactly like
      ``tests/test_proxy.py`` does, every child is activated via
      ``mcp_activate`` and the merged ``tools/list`` array is serialised and
      counted.

Both numbers count the same fragment — the ``tools`` array of the ``tools/list``
result, i.e. exactly what the payload spends on tool definitions. The
``{"tools": ...}`` envelope is 11 bytes and identical on both sides, so it is
left out of both counts rather than inflating them. After activation the
benchmark asserts that the first six entries of the live list equal (a) byte for
byte: if the proxy ever changes the meta-tools, the two numbers cannot silently
drift apart.

Chars per token = 4 (the usual rough heuristic for JSON payloads; no tokenizer,
no network, no third-party package). Nothing is written under ``~/.config`` or
``~/.local``: the servers file, the state dir, ``HOME``, ``XDG_CONFIG_HOME`` and
``XDG_STATE_HOME`` of the proxy and its children all live in a
``tempfile.mkdtemp()`` tree that is removed afterwards. Every child is killed
with ``SIGKILL`` on the way out, including the error path.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FAKE = REPO / "tests" / "fake_server.py"
SERVER_COUNT = 12
TOOLS_PER_SERVER = 3
CHARS_PER_TOKEN = 4
META_KEYS = ("name", "description", "inputSchema")
PROTOCOL = "2025-06-18"

sys.path.insert(0, str(REPO))

from ocmcp.meta import META_NAMES, META_TOOLS  # noqa: E402


class BenchError(RuntimeError):
    """Anything that would make the printed numbers meaningless."""


def tokens(chars: int) -> int:
    return int(round(chars / float(CHARS_PER_TOKEN)))


def json_chars(obj) -> int:
    """Wire size of *obj* in the encoding the proxy writes."""
    return len(json.dumps(obj, ensure_ascii=False))


def meta_result() -> list:
    """The six meta-tool definitions as they appear in ``tools/list``.

    ``ProxyServer._tools()`` starts from ``dict(tool)`` for every META_TOOLS
    entry, so name+description+inputSchema is the entire payload; projecting it
    here makes that a checked guarantee instead of an incidental one.
    """
    tools = []
    for tool in META_TOOLS:
        missing = [key for key in META_KEYS if key not in tool]
        if missing:
            raise BenchError("meta-tool %r lacks %s" % (tool.get("name"), missing))
        tools.append({key: tool[key] for key in META_KEYS})
    return tools


def kill_group(proc) -> None:
    """SIGKILL the proxy's whole session group; children may ignore SIGTERM."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:  # pragma: no cover - already gone
            pass


def result_text(result) -> str:
    if not isinstance(result, dict):
        raise BenchError("tool call returned a non-object: %r" % (result,))
    chunks = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            chunks.append(item["text"])
    return "\n".join(chunks)


class ProxyClient:
    """Minimal line-oriented JSON-RPC client for ``python3 -m ocmcp.proxy``."""

    def __init__(self, servers_path: Path, state_dir: Path, max_children: int):
        root = servers_path.parent
        env = dict(os.environ)
        env.update({
            # every config/state lookup inside ocmcp keys off these
            "HOME": str(root),
            "XDG_CONFIG_HOME": str(root / "xdg-config"),
            "XDG_STATE_HOME": str(root / "xdg-state"),
            "OC_MCP_TEST_GUARD": "1",
            "OC_MCP_STATE": str(state_dir),
            "OC_MCP_SERVERS": str(servers_path),
        })
        self._queue: "queue.Queue[bytes]" = queue.Queue()
        self._next_id = 0
        self._child_pids: "list[int]" = []
        self._err = tempfile.TemporaryFile(mode="w+b")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ocmcp.proxy",
                "--servers",
                str(servers_path),
                "--max-children",
                str(max_children),
                "--call-timeout",
                "30",
            ],
            cwd=str(REPO),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._err,
            env=env,
            start_new_session=True,
        )
        if self.proc.stdin is None or self.proc.stdout is None:  # pragma: no cover
            raise BenchError("could not open proxy pipes")
        self.stdin = self.proc.stdin
        self.stdout = self.proc.stdout
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    # ------------------------------------------------------------- transport

    def _pump(self):
        try:
            for raw in self.stdout:
                self._queue.put(raw)
        finally:
            self._queue.put(b"")

    def stderr_text(self) -> str:
        try:
            self._err.seek(0)
            return self._err.read().decode("utf-8", "replace").strip()
        except (OSError, ValueError):  # pragma: no cover
            return ""

    def send(self, method, params=None, msg_id=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if msg_id is not None:
            msg["id"] = msg_id
        try:
            self.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
            self.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            raise BenchError("proxy stdin closed during %s: %s" % (method, exc)) from exc

    def request(self, method, params=None, timeout=60.0):
        self._next_id += 1
        msg_id = self._next_id
        self.send(method, params, msg_id)
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise BenchError(
                    "no response to %s within %.0fs (proxy stderr: %s)"
                    % (method, timeout, self.stderr_text() or "<empty>")
                )
            try:
                raw = self._queue.get(timeout=left)
            except queue.Empty:
                raise BenchError("no response to %s within %.0fs" % (method, timeout))
            if not raw:
                raise BenchError(
                    "proxy closed stdout during %s (rc=%s, stderr: %s)"
                    % (method, self.proc.poll(), self.stderr_text() or "<empty>")
                )
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as exc:  # pragma: no cover - the proxy is strict
                raise BenchError("proxy emitted non-JSON: %r" % line) from exc
            if not isinstance(msg, dict) or "id" not in msg:
                continue  # a notification (list_changed) is not our answer
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise BenchError(
                        "%s failed: %s" % (method, json.dumps(msg["error"]))
                    )
                if "result" not in msg:  # pragma: no cover - defensive
                    raise BenchError("%s returned neither result nor error" % method)
                return msg

    # ------------------------------------------------------------------ calls

    def initialize(self):
        return self.request("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "bench-tokens", "version": "1"},
        })["result"]

    def call_tool(self, name, arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})["result"]

    def tools_result(self) -> dict:
        return self.request("tools/list")["result"]

    def activate(self, name) -> str:
        result = self.call_tool("mcp_activate", {"server": name})
        text = result_text(result)
        if result.get("isError"):
            raise BenchError("mcp_activate %s failed: %s" % (name, text))
        if not text.startswith(("activated:", "already active:")):
            raise BenchError("mcp_activate %s: unexpected reply %r" % (name, text))
        return text

    def child_pids(self) -> "list[int]":
        text = result_text(self.call_tool("mcp_status", {}))
        return [int(value) for value in re.findall(r"pid=(\d+)", text)]

    # --------------------------------------------------------------- teardown

    def close(self):
        for pid in self._child_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            self.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            kill_group(self.proc)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover
                pass
        kill_group(self.proc)  # no stray grandchildren on the error path
        for stream in (self.stdout, self.stdin):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass
        try:
            self._err.close()
        except (OSError, ValueError):  # pragma: no cover
            pass


def build_servers_file(root: Path) -> Path:
    servers = {}
    for index in range(1, SERVER_COUNT + 1):
        name = "fake%02d" % index
        servers[name] = {
            "command": [
                sys.executable,
                str(FAKE),
                "--name",
                name,
                "--tools",
                "echo,boom,slow",
            ]
        }
    path = root / "servers.json"
    path.write_text(
        json.dumps(servers, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


def measure_aggregated(root: Path):
    """Return (tools/list result, live child count) with all 12 servers active."""
    servers_path = build_servers_file(root)
    state = root / "state"
    names = sorted(json.loads(servers_path.read_text(encoding="utf-8")))
    if len(names) != SERVER_COUNT:  # pragma: no cover - build_servers_file is fixed
        raise BenchError("expected %d servers, built %d" % (SERVER_COUNT, len(names)))

    client = ProxyClient(servers_path, state, SERVER_COUNT)
    try:
        client.initialize()
        for name in names:
            client.activate(name)
        result = client.tools_result()
        client._child_pids = client.child_pids()
        children = len(client._child_pids)
        if children != SERVER_COUNT:
            raise BenchError(
                "only %d of %d children are running; the count would be too low"
                % (children, SERVER_COUNT)
            )
        return result, children
    finally:
        client.close()


def main() -> int:
    reconfigure = getattr(sys.stdout, "reconfigure", None)  # keep ≈ and × printable
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):  # pragma: no cover
            pass

    root = Path(tempfile.mkdtemp(prefix="oc-mcp-bench-"))
    try:
        meta_payload = meta_result()
        if not meta_payload:
            raise BenchError("the meta-tool list is empty")
        meta_bytes = json_chars(meta_payload)
        meta_tokens = tokens(meta_bytes)
        if meta_tokens <= 0:
            raise BenchError("meta-tool token count is zero (%d bytes)" % meta_bytes)

        aggregated, children = measure_aggregated(root)
        agg_tools = aggregated.get("tools")
        if not isinstance(agg_tools, list) or not agg_tools:
            raise BenchError("the aggregated tools/list is empty: %r" % (aggregated,))
        expected = len(META_NAMES) + SERVER_COUNT * TOOLS_PER_SERVER
        if len(agg_tools) != expected:
            raise BenchError(
                "tools/list has %d tools, expected %d (%d meta + %d servers x %d)"
                % (len(agg_tools), expected, len(META_NAMES), SERVER_COUNT,
                   TOOLS_PER_SERVER)
            )
        # (a) must be exactly what the live proxy put in front of (b)
        if agg_tools[:len(META_NAMES)] != meta_payload:
            raise BenchError(
                "the proxy no longer emits the meta-tools from ocmcp.meta.META_TOOLS; "
                "the (a) number would be stale"
            )

        agg_bytes = json_chars(agg_tools)
        agg_tokens = tokens(agg_bytes)
        if agg_tokens <= 0:  # pragma: no cover - guarded above
            raise BenchError("aggregated token count is zero")
        ratio = agg_tokens / float(meta_tokens)

        print("payload (a): %d JSON bytes for %d meta-tools"
              % (meta_bytes, len(meta_payload)))
        print("payload (b): %d JSON bytes for %d tools (%d meta + %d servers x %d), "
              "%d live children"
              % (agg_bytes, len(agg_tools), len(META_NAMES), SERVER_COUNT,
                 TOOLS_PER_SERVER, children))
        print("ratio: %.2fx more context for %d aggregated servers than for the "
              "gateway alone (%.1f× rounded, the figure the measured line quotes); "
              "chars/token = %d"
              % (ratio, SERVER_COUNT, ratio, CHARS_PER_TOKEN))
        print("measured on %s: 6 meta-tools ≈ %d tokens vs ≈ %d for %d servers "
              "(%.1f×), chars/4 heuristic"
              % (date.today().isoformat(), meta_tokens, agg_tokens, SERVER_COUNT,
                 ratio))
        return 0
    except BenchError as exc:
        print("bench_tokens: FAILED: %s" % exc, file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - any crash must be a non-zero exit
        print("bench_tokens: FAILED: %s: %s" % (type(exc).__name__, exc),
              file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
