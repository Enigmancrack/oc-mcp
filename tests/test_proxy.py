#!/usr/bin/env python3
"""Unit tests for the oc-mcp v5 proxy core (stdlib only, no pytest).

    python3 tests/test_proxy.py        # last line "OK <cases>", exit 0/1

Everything runs against ``tests/fake_server.py`` (tools: echo, boom, slow).
The proxy is driven as a real subprocess (``python3 -m ocmcp.proxy``) with
cwd = repo root and ``OC_MCP_STATE`` / ``OC_MCP_SERVERS`` pointing into a
mkdtemp directory, so nothing under ~/.config or ~/.local is touched.
"""

from __future__ import annotations

import io
import itertools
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
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FAKE = REPO / "tests" / "fake_server.py"

# ---------------------------------------------------------------- test sandbox
# Set before importing ocmcp: every module reads the environment lazily, but the
# guard must be visible to every child process as well.
STATE = Path(tempfile.mkdtemp(prefix="ocmcp-t4-state-"))
CONF = Path(tempfile.mkdtemp(prefix="ocmcp-t4-conf-"))
SERVERS_FILE = CONF / "servers.json"
SERVERS_FILE.write_text(
    json.dumps(
        {
            "fake": {
                "command": [
                    sys.executable,
                    str(FAKE),
                    "--name",
                    "fake",
                    "--tools",
                    "echo,boom,slow",
                ]
            }
        }
    )
    + "\n",
    encoding="utf-8",
)
os.environ["OC_MCP_TEST_GUARD"] = "1"
os.environ["OC_MCP_STATE"] = str(STATE)
os.environ["OC_MCP_SERVERS"] = str(SERVERS_FILE)

sys.path.insert(0, str(REPO))

from ocmcp import jsonrpc  # noqa: E402
from ocmcp.children import ChildManager  # noqa: E402
from ocmcp.discovery import load_servers  # noqa: E402
from ocmcp.meta import META_NAMES, META_TOOLS  # noqa: E402

PROTOCOL = "2025-06-18"
INIT_PARAMS = {
    "protocolVersion": PROTOCOL,
    "capabilities": {},
    "clientInfo": {"name": "t4-tests", "version": "0.0.1"},
}


# ---------------------------------------------------------------------- helpers


class Ctx:
    """Counts passing checks; every check is a hard assert."""

    def __init__(self):
        self.checks = 0

    def check(self, cond, msg=""):
        if not cond:
            raise AssertionError(msg or "check failed")
        self.checks += 1


def text_of(result):
    """Join the text blocks of an MCP CallToolResult."""
    assert isinstance(result, dict), "not a result: %r" % (result,)
    chunks = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            chunks.append(item["text"])
    return "\n".join(chunks)


def pids_of(status_text):
    return [int(value) for value in re.findall(r"pid=(\d+)", status_text)]


def proc_state(pid):
    try:
        data = Path("/proc/%d/stat" % pid).read_text()
    except OSError:
        return None
    return data.rsplit(")", 1)[1].split()[0]


def pid_alive(pid):
    """True while *pid* is a live (non-zombie) process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - not expected here
        pass
    return proc_state(pid) not in (None, "Z")


def wait_gone(pid, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


def kill_group(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


class Client:
    """Line-oriented JSON-RPC client over the proxy's stdio pipes."""

    _files = itertools.count(1)

    def __init__(self, timeout=15.0):
        self.timeout = timeout
        self.notifications = []
        self._queue = queue.Queue()
        self._next_id = 0
        self._err_path = STATE / ("proxy-%02d.err" % next(self._files))
        self._err = open(str(self._err_path), "ab", buffering=0)
        env = dict(os.environ)
        env["OC_MCP_TEST_GUARD"] = "1"
        env["OC_MCP_STATE"] = str(STATE)
        env["OC_MCP_SERVERS"] = str(SERVERS_FILE)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ocmcp.proxy",
                "--servers",
                str(SERVERS_FILE),
                "--call-timeout",
                "10",
            ],
            cwd=str(REPO),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._err,
            env=env,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        self.proc = proc
        self.stdin = proc.stdin
        self.stdout = proc.stdout
        self._thread = threading.Thread(
            target=self._pump, name="t4-proxy-stdout", daemon=True
        )
        self._thread.start()

    # ----------------------------------------------------------------- transport

    def _pump(self):
        try:
            for raw in self.stdout:
                self._queue.put(raw)
        except Exception:  # pragma: no cover - stream torn down in teardown
            pass
        finally:
            self._queue.put(b"")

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
            raise AssertionError("proxy stdin closed: %s" % exc) from exc
        return msg

    def recv(self, timeout=None):
        """Next response, collecting notifications on the way."""
        deadline = time.time() + (self.timeout if timeout is None else timeout)
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise TimeoutError("no message from proxy within the deadline")
            try:
                raw = self._queue.get(timeout=left)
            except queue.Empty:
                raise TimeoutError("no message from proxy within the deadline") from None
            if not raw:
                raise EOFError("proxy closed stdout (rc=%s)" % self.proc.poll())
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            msg = json.loads(line)
            if isinstance(msg, dict) and "id" not in msg and "method" in msg:
                self.notifications.append(msg)
                continue
            return msg

    def request(self, method, params=None, timeout=None):
        self._next_id += 1
        msg_id = self._next_id
        self.send(method, params, msg_id)
        while True:
            msg = self.recv(timeout)
            if msg.get("id") == msg_id:
                return msg

    def initialize(self):
        resp = self.request("initialize", INIT_PARAMS)
        assert "result" in resp, resp
        return resp["result"]

    def tools(self):
        return self.request("tools/list")["result"]["tools"]

    def call_tool(self, name, arguments=None, timeout=20.0):
        resp = self.request(
            "tools/call", {"name": name, "arguments": arguments or {}}, timeout
        )
        assert "result" in resp, resp
        return resp["result"]

    def drain(self, timeout=0.6):
        """Collect pending notifications without requiring any."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.recv(min(0.2, max(0.01, deadline - time.time())))
            except TimeoutError:
                return
            except EOFError:
                return

    # ------------------------------------------------------------------ teardown

    def close_stdin(self):
        try:
            self.stdin.close()
        except (OSError, ValueError):
            pass

    def wait(self, timeout=10.0):
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(self.proc)
            return self.proc.wait(timeout=5.0)

    def close(self):
        try:
            if self.proc.poll() is None:
                self.close_stdin()
                try:
                    self.proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    kill_group(self.proc)
                    self.proc.wait(timeout=5.0)
        finally:
            for stream in (self.stdout, self.stdin):
                try:
                    if stream is not None:
                        stream.close()
                except (OSError, ValueError):
                    pass
            try:
                self._err.close()
            except OSError:  # pragma: no cover
                pass


def spec_for_fake():
    return {
        "fake": {
            "command": [
                sys.executable,
                str(FAKE),
                "--name",
                "fake",
                "--tools",
                "echo,boom,slow",
            ]
        }
    }


# ------------------------------------------------------------------------ cases


def case_framing(ctx):
    """1. jsonrpc framing: blank lines, parse errors, size cap."""
    stream = io.BytesIO(
        b"\n   \n{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"ping\"}\r\n\n"
    )
    msg = jsonrpc.read_message(stream)
    ctx.check(msg == {"jsonrpc": "2.0", "id": 1, "method": "ping"}, msg)
    ctx.check(jsonrpc.read_message(stream) is None, "EOF must return None")

    for payload, label in (
        (b"this is not json\n", "garbage"),
        (b'"a bare string"\n', "non-object"),
        (b"[1, 2, 3]\n", "array"),
        (b'{"x": "\xff"}\n', "invalid utf-8"),
    ):
        try:
            jsonrpc.read_message(io.BytesIO(payload))
        except jsonrpc.JsonRpcParseError:
            ctx.check(True)
        else:
            ctx.check(False, "%s must raise JsonRpcParseError" % label)

    over = b'{"x":"' + b"a" * jsonrpc.MAX_MESSAGE_BYTES + b'"}\n'
    try:
        jsonrpc.read_message(io.BytesIO(over))
    except jsonrpc.JsonRpcTooLarge:
        ctx.check(True)
    else:
        ctx.check(False, "over-cap message must raise JsonRpcTooLarge")

    prefix, suffix = b'{"x":"', b'"}'
    pad = jsonrpc.MAX_MESSAGE_BYTES - len(prefix) - len(suffix)
    at_cap = prefix + b"a" * pad + suffix
    ctx.check(len(at_cap) == jsonrpc.MAX_MESSAGE_BYTES, len(at_cap))
    ctx.check(
        jsonrpc.read_message(io.BytesIO(at_cap + b"\n")) == {"x": "a" * pad},
        "a message exactly at the cap must still be accepted",
    )

    sink = io.StringIO()
    jsonrpc.write_message(sink, {"jsonrpc": "2.0", "id": 2, "result": {}})
    written = sink.getvalue()
    ctx.check(written.endswith("\n") and written.count("\n") == 1, repr(written))
    ctx.check(json.loads(written)["id"] == 2)
    ctx.check(
        jsonrpc.error_response(7, jsonrpc.METHOD_NOT_FOUND, "nope")
        == {
            "jsonrpc": "2.0",
            "id": 7,
            "error": {"code": -32601, "message": "nope"},
        }
    )


def case_discovery(ctx):
    """2. normalisation: string command -> ["sh","-c",...], opencode.json import."""
    with tempfile.TemporaryDirectory(prefix="ocmcp-t4-disc-") as tmp:
        plain = Path(tmp) / "servers.json"
        plain.write_text(
            json.dumps(
                {
                    "shell": "run --flag x",
                    "listed": {
                        "command": ["/bin/echo", "hi"],
                        "env": {"TOKEN": 42},
                        "cwd": "/tmp",
                    },
                }
            ),
            encoding="utf-8",
        )
        servers = load_servers(plain)
        ctx.check(
            servers["shell"]["command"] == ["sh", "-c", "run --flag x"],
            servers["shell"]["command"],
        )
        ctx.check(servers["listed"]["command"] == ["/bin/echo", "hi"])
        ctx.check(servers["listed"]["env"] == {"TOKEN": "42"})
        ctx.check(servers["listed"]["cwd"] == "/tmp")
        ctx.check(servers["listed"]["url"] is None)

        opencode = Path(tmp) / "opencode.json"
        opencode.write_text(
            json.dumps(
                {
                    "mcp": {
                        "servers": {
                            "shellserver": {
                                "command": "run me",
                                "environment": {"K": "v"},
                            },
                            "listserver": {"command": ["/bin/cat", "-"]},
                            "off": {"command": "never", "enabled": False},
                            "gone": {"command": "never", "disabled": True},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        imported = load_servers(opencode)
        ctx.check(imported["shellserver"]["command"] == ["sh", "-c", "run me"])
        ctx.check(imported["shellserver"]["env"] == {"K": "v"})
        ctx.check(imported["listserver"]["command"] == ["/bin/cat", "-"])
        ctx.check("off" not in imported, "enabled:false must be skipped")
        ctx.check("gone" not in imported, "disabled:true must be skipped")

        empty = Path(tmp) / "absent.json"
        try:
            load_servers(empty)
        except FileNotFoundError:
            ctx.check(True)
        else:
            ctx.check(False, "an explicit missing path must raise")


def case_lifecycle(ctx):
    """3. activate/deactivate: namespaced tools appear then vanish."""
    manager = ChildManager(spec_for_fake(), state_dir=STATE / "manager", call_timeout=10)
    try:
        manager.activate("fake")
        names = [tool["name"] for tool in manager.list_tools()]
        ctx.check("fake__echo" in names, names)
        ctx.check("fake__boom" in names, names)
        ctx.check("fake__slow" in names, names)
        ctx.check(manager.is_active("fake"))
        ctx.check(manager.deactivate("fake") is True)
        ctx.check(manager.list_tools() == [], "tools must vanish on deactivate")
        ctx.check(not manager.is_active("fake"))
    finally:
        manager.close()

    client = Client()
    try:
        info = client.initialize()
        ctx.check(info["serverInfo"]["name"] == "oc-mcp")
        ctx.check(
            info["serverInfo"]["version"] == __import__("ocmcp").__version__,
            info["serverInfo"]["version"],
        )
        ctx.check(info["capabilities"]["tools"]["listChanged"] is True)

        baseline = [tool["name"] for tool in client.tools()]
        ctx.check(len(baseline) == 6, baseline)
        ctx.check(baseline == list(META_NAMES), baseline)
        ctx.check(not any(name.startswith("fake__") for name in baseline))

        activated = client.call_tool("mcp_activate", {"server": "fake"})
        ctx.check(activated.get("isError") is False, activated)
        ctx.check("fake__echo" in text_of(activated), text_of(activated))
        ctx.check("pid=" in text_of(activated), text_of(activated))

        client.drain()
        live = {tool["name"]: tool for tool in client.tools()}
        ctx.check("fake__echo" in live, sorted(live))
        ctx.check(len(live) == 9, sorted(live))
        ctx.check(live["fake__echo"]["description"].startswith("[fake] "))
        ctx.check(isinstance(live["fake__echo"]["inputSchema"], dict))

        deactivated = client.call_tool("mcp_deactivate", {"server": "fake"})
        ctx.check(deactivated.get("isError") is False, deactivated)
        ctx.check("fake" in text_of(deactivated))
        client.drain()
        after = [tool["name"] for tool in client.tools()]
        ctx.check(len(after) == 6, after)
        ctx.check(not any(name.startswith("fake__") for name in after), after)
    finally:
        client.close()


def case_call_fallback(ctx):
    """4. mcp_call returns the result without any list_changed consumed."""
    client = Client()
    try:
        client.initialize()
        ctx.check([tool["name"] for tool in client.tools()][:1] == ["mcp_list"])
        ctx.check(client.notifications == [], "nothing may be pushed yet")

        result = client.call_tool(
            "mcp_call",
            {"server": "fake", "tool": "echo", "arguments": {"text": "fallback-hello"}},
        )
        ctx.check(
            client.notifications == [],
            "the result must arrive before any list_changed notification",
        )
        ctx.check(result.get("isError") is False, result)
        ctx.check("fallback-hello" in text_of(result), text_of(result))
        ctx.check("activated fake" in text_of(result), text_of(result))

        client.drain()
        ctx.check(
            any(
                msg.get("method") == "notifications/tools/list_changed"
                for msg in client.notifications
            ),
            client.notifications,
        )
        names = [tool["name"] for tool in client.tools()]
        ctx.check("fake__echo" in names, names)
    finally:
        client.close()


def case_unknown_tool(ctx):
    """5. unknown namespaced tool -> isError, proxy still alive."""
    client = Client()
    try:
        client.initialize()
        client.call_tool("mcp_activate", {"server": "fake"})

        unknown = client.call_tool("fake__nope")
        ctx.check(unknown.get("isError") is True, unknown)
        ctx.check("nope" in text_of(unknown), text_of(unknown))

        ghost = client.call_tool("ghost__echo")
        ctx.check(ghost.get("isError") is True, ghost)
        ctx.check("mcp_search" in text_of(ghost), text_of(ghost))

        pong = client.request("ping")
        ctx.check(pong.get("result") == {}, pong)
        ctx.check(client.proc.poll() is None, "proxy died after an unknown tool")

        still = {tool["name"] for tool in client.tools()}
        ctx.check("fake__echo" in still, sorted(still))
    finally:
        client.close()


def case_child_crash(ctx):
    """6. child crash mid-flight -> one restart, retried call succeeds."""
    client = Client()
    try:
        client.initialize()
        client.call_tool("mcp_activate", {"server": "fake"})
        first = pids_of(text_of(client.call_tool("mcp_status")))
        ctx.check(len(first) == 1, first)
        victim = first[0]
        ctx.check(pid_alive(victim))

        os.kill(victim, signal.SIGKILL)
        ctx.check(wait_gone(victim, 5.0), "child pid %d never disappeared" % victim)

        retried = client.call_tool("fake__echo", {"text": "after-crash"}, timeout=25.0)
        ctx.check(retried.get("isError") is False, retried)
        ctx.check("after-crash" in text_of(retried), text_of(retried))

        status_text = text_of(client.call_tool("mcp_status"))
        second = pids_of(status_text)
        ctx.check(len(second) == 1, status_text)
        ctx.check(second[0] != victim, "the child must be a new process")
        ctx.check("restarts=1" in status_text, status_text)
        ctx.check(client.proc.poll() is None)
    finally:
        client.close()


def case_eof_cleanup(ctx):
    """7. deactivate_all on EOF leaves no child process behind."""
    client = Client()
    pid = None
    try:
        client.initialize()
        client.call_tool("mcp_activate", {"server": "fake"})
        found = pids_of(text_of(client.call_tool("mcp_status")))
        ctx.check(len(found) == 1, found)
        pid = found[0]
        ctx.check(pid_alive(pid), "child should be running before EOF")

        client.close_stdin()
        rc = client.wait(10.0)
        ctx.check(rc == 0, "proxy exit code %r" % (rc,))
        ctx.check(wait_gone(pid, 5.0), "child pid %d survived EOF" % pid)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            ctx.check(True)
        else:
            ctx.check(False, "os.kill(%d, 0) still succeeds" % pid)
        ctx.check(proc_state(pid) is None, "leftover /proc entry for %d" % pid)
    finally:
        client.close()
        if pid is not None and pid_alive(pid):  # pragma: no cover - safety net
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def case_meta_budget(ctx):
    """8. meta-tool token budget: json.dumps(META_TOOLS) < 4000 chars."""
    payload = json.dumps(META_TOOLS)
    ctx.check(len(payload) < 4000, "META_TOOLS is %d chars" % len(payload))
    ctx.check(len(META_TOOLS) == 6, len(META_TOOLS))
    ctx.check([tool["name"] for tool in META_TOOLS] == list(META_NAMES))
    ctx.check(
        all(
            isinstance(tool.get("description"), str) and tool["description"]
            for tool in META_TOOLS
        )
    )
    ctx.check(
        all(
            isinstance(tool.get("inputSchema"), dict)
            and tool["inputSchema"].get("type") == "object"
            for tool in META_TOOLS
        )
    )


CASES = (
    ("jsonrpc framing", case_framing),
    ("discovery normalisation", case_discovery),
    ("activate/deactivate lifecycle", case_lifecycle),
    ("mcp_call fallback", case_call_fallback),
    ("unknown namespaced tool", case_unknown_tool),
    ("child crash restart", case_child_crash),
    ("EOF leaves no child", case_eof_cleanup),
    ("meta tool budget", case_meta_budget),
)


def main():
    ctx = Ctx()
    failures = []
    for name, func in CASES:
        started = time.time()
        try:
            func(ctx)
        except Exception:
            failures.append(name)
            print("FAIL %s" % name)
            traceback.print_exc()
        else:
            print("PASS %s (%.2fs)" % (name, time.time() - started))
    total = len(CASES)
    if failures:
        print("FAILED %d/%d cases: %s" % (len(failures), total, ", ".join(failures)))
        print("state dir kept for inspection: %s" % STATE)
        return 1
    shutil.rmtree(CONF, ignore_errors=True)
    shutil.rmtree(STATE, ignore_errors=True)
    print("checks: %d" % ctx.checks)
    print("OK %d" % total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
