"""Lazy lifecycle manager for child MCP stdio servers.

A child process is spawned on first activation, handshaked with
``initialize`` / ``notifications/initialized`` / paginated ``tools/list``, and
torn down again on deactivation. One daemon reader thread per child routes
responses back to the waiting caller by JSON-RPC id.
"""

from __future__ import annotations

import os
import queue
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

try:  # pragma: no cover - the package always ships __version__
    from . import __version__
except ImportError:  # pragma: no cover
    __version__ = "5.0.0-dev"

from .jsonrpc import (
    INTERNAL_ERROR,
    METHOD_NOT_FOUND,
    error_response,
    read_message,
    write_message,
)

PROTOCOL_VERSION = "2025-06-18"
HANDSHAKE_TIMEOUT = 30.0
RESTART_BACKOFF = (0.5, 2.0)
TERM_GRACE = 3.0
MAX_PAGES = 100
STATE_ENV = "OC_MCP_STATE"

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class ChildError(Exception):
    """A child server could not be started, reached or talked to."""


class UnsupportedServer(Exception):
    """The server spec cannot be served by the stdio proxy."""


def _safe_name(name):
    return _SAFE_NAME.sub("_", str(name)) or "child"


def default_state_dir():
    """Mirror the CLI: $OC_MCP_STATE > $XDG_STATE_HOME/oc-mcp > ~/.local/state/oc-mcp."""
    override = os.environ.get(STATE_ENV)
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "oc-mcp"
    return Path.home() / ".local" / "state" / "oc-mcp"


class Child:
    """One spawned MCP stdio server: process, transport state, tools."""

    def __init__(self, name: str, spec: dict):
        self.name: str = name
        self.spec: dict = spec
        self.proc: subprocess.Popen | None = None
        self.pid: int | None = None
        self.tools: list[dict] = []
        self.started_at: float = time.time()
        self.last_error: str | None = None
        self.restarts: int = 0
        self.stderr_path: Path | None = None
        self.reader: threading.Thread | None = None
        self.pending: dict[int, queue.Queue] = {}
        self.pending_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self._next: int = 0
        self._id_lock = threading.Lock()

    @property
    def dead(self):
        proc = self.proc
        return proc is None or proc.poll() is not None

    def exit_code(self):
        proc = self.proc
        if proc is None:
            return None
        try:
            return proc.poll()
        except OSError:  # pragma: no cover - defensive
            return None

    def next_id(self):
        with self._id_lock:
            self._next += 1
            return self._next

    def send(self, payload):
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise ChildError("%s: child is not running" % self.name)
        with self.write_lock:
            try:
                write_message(proc.stdin, payload)
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise ChildError("%s: write failed: %s" % (self.name, exc)) from exc

    def notify(self, method, params=None):
        self.send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method, params=None, timeout=HANDSHAKE_TIMEOUT):
        msg_id = self.next_id()
        waiter = queue.Queue(maxsize=1)
        with self.pending_lock:
            self.pending[msg_id] = waiter
        try:
            self.send(
                {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}
            )
            try:
                reply = waiter.get(timeout=timeout)
            except queue.Empty:
                raise ChildError(
                    "%s: timeout waiting for %s after %.0fs"
                    % (self.name, method, timeout)
                ) from None
        finally:
            with self.pending_lock:
                self.pending.pop(msg_id, None)
        if not isinstance(reply, dict):
            raise ChildError("%s: invalid %s response" % (self.name, method))
        error = reply.get("error")
        if error:
            detail = error.get("message") if isinstance(error, dict) else error
            raise ChildError("%s: %s failed: %s" % (self.name, method, detail))
        result = reply.get("result")
        return result if isinstance(result, dict) else {}


class ChildManager:
    """Owns the pool of lazily spawned child MCP servers."""

    def __init__(
        self,
        servers,
        log=None,
        state_dir=None,
        max_children=8,
        call_timeout=120.0,
    ):
        self._servers = {
            str(name): dict(spec or {}) for name, spec in (servers or {}).items()
        }
        self._log = log if callable(log) else None
        self.state_dir = (
            Path(state_dir).expanduser()
            if state_dir is not None
            else default_state_dir()
        )
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.max_children = int(max_children)
        self.call_timeout = float(call_timeout)
        self._children = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ pool

    def names(self):
        return sorted(self._servers)

    def is_active(self, name):
        with self._lock:
            return str(name) in self._children

    def children(self) -> dict[str, Child]:
        """Shallow copy of the live pool: {name: Child}. Read-only callers only."""
        return dict(self._children)

    def activate(self, name):
        name = str(name)
        with self._lock:
            child = self._children.get(name)
            if child is not None:
                return child
            spec = self._servers.get(name)
            if spec is None:
                raise ChildError("unknown server: %s" % name)
            if spec.get("url"):
                raise UnsupportedServer(
                    "remote MCP over HTTP is not supported yet: %s" % name
                )
            if len(self._children) >= self.max_children:
                raise ChildError(
                    "max_children reached (%d); deactivate one" % self.max_children
                )
            child = self._start(name, spec)
            self._children[name] = child
            self._emit(
                "activate %s pid=%s tools=%d" % (name, child.pid, len(child.tools))
            )
            return child

    def deactivate(self, name, force=False):
        name = str(name)
        with self._lock:
            child = self._children.pop(name, None)
        if child is None:
            return False
        how = self._stop(child, force=force)
        self._emit("deactivate %s pid=%s how=%s" % (name, child.pid, how))
        return True

    def deactivate_all(self):
        for name in list(self._children):
            self.deactivate(name)

    def close(self):
        self.deactivate_all()

    # ------------------------------------------------------------------ calls

    def call(self, name, tool, args, timeout=None):
        name = str(name)
        tool = str(tool)
        arguments = args if isinstance(args, dict) else {}
        wait = self.call_timeout if timeout is None else float(timeout)
        with self._lock:
            child = self._children.get(name)
        if child is None:
            raise ChildError("server is not active: %s" % name)
        if child.dead:
            child = self._restart(name, child, "dead-before-call")
        try:
            return self._call_once(child, tool, arguments, wait)
        except ChildError:
            if not child.dead:
                raise
            child = self._restart(name, child, "died-during-call")
            self._emit("retry %s tool=%s" % (name, tool))
            return self._call_once(child, tool, arguments, wait)

    def _call_once(self, child, tool, args, timeout):
        result = child.request(
            "tools/call", {"name": tool, "arguments": args}, timeout=timeout
        )
        self._emit(
            "call %s tool=%s isError=%s"
            % (child.name, tool, bool(result.get("isError")))
        )
        return result

    def _restart(self, name, old, reason):
        with self._lock:
            current = self._children.get(name)
            if current is not None and current is not old:
                return current
            self._children.pop(name, None)
            old.last_error = reason
            self._stop(old, force=True)
            spec = self._servers.get(name)
            if spec is None:
                raise ChildError("unknown server: %s" % name)
            last = None
            for attempt, delay in enumerate(RESTART_BACKOFF, 1):
                time.sleep(delay)
                self._emit(
                    "restart %s reason=%s attempt=%d sleep=%.1f"
                    % (name, reason, attempt, delay)
                )
                try:
                    child = self._start(name, spec)
                except ChildError as exc:
                    last = exc
                    self._emit(
                        "restart-failed %s attempt=%d error=%s" % (name, attempt, exc)
                    )
                    continue
                child.restarts = old.restarts + 1
                self._children[name] = child
                return child
            raise ChildError("%s: restart failed: %s" % (name, last))

    # ------------------------------------------------------------- lifecycle

    def _start(self, name, spec):
        child = self._spawn(name, spec)
        try:
            info = self._handshake(child)
        except BaseException as exc:
            child.last_error = str(exc)
            self._stop(child, force=True)
            self._emit("failed %s error=%s" % (name, exc))
            if isinstance(exc, ChildError):
                raise
            raise ChildError("%s: handshake failed: %s" % (name, exc)) from exc
        self._emit(
            "handshake %s server=%s tools=%d"
            % (
                name,
                (info.get("serverInfo") or {}).get("name", "?"),
                len(child.tools),
            )
        )
        return child

    def _spawn(self, name, spec):
        command = spec.get("command") or []
        if not command:
            raise ChildError("server has no command: %s" % name)
        env = dict(os.environ)
        env.update(spec.get("env") or {})
        log_path = self.state_dir / ("child-%s.log" % _safe_name(name))
        try:
            stderr = open(log_path, "ab", buffering=0)
        except OSError as exc:
            raise ChildError("%s: cannot open stderr log: %s" % (name, exc)) from exc
        try:
            proc = subprocess.Popen(
                list(command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                env=env,
                cwd=spec.get("cwd") or None,
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            raise ChildError("%s: spawn failed: %s" % (name, exc)) from exc
        finally:
            stderr.close()
        child = Child(name, spec)
        child.proc = proc
        child.pid = proc.pid
        child.started_at = time.time()
        child.stderr_path = log_path
        thread = threading.Thread(
            target=self._read_loop,
            args=(child,),
            name="oc-mcp-child-%s" % _safe_name(name),
            daemon=True,
        )
        child.reader = thread
        thread.start()
        self._emit("spawn %s pid=%s" % (name, proc.pid))
        return child

    def _handshake(self, child):
        info = child.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "oc-mcp-proxy", "version": __version__},
            },
            timeout=HANDSHAKE_TIMEOUT,
        )
        child.notify("notifications/initialized", {})
        tools = []
        cursor = None
        for page in range(MAX_PAGES):
            params = {} if cursor is None else {"cursor": cursor}
            data = child.request("tools/list", params, timeout=HANDSHAKE_TIMEOUT)
            items = data.get("tools")
            if isinstance(items, list):
                tools.extend(item for item in items if isinstance(item, dict))
            cursor = data.get("nextCursor")
            if not cursor:
                break
        else:
            self._emit("paginate-limit %s pages=%d" % (child.name, MAX_PAGES))
        child.tools = tools
        return info

    def _stop(self, child, force=False):
        proc = child.proc
        if proc is None:
            return "none"
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if force:
            _signal_group(proc, signal.SIGKILL)
            _reap(proc, 5.0)
            self._close_stdout(child)
            return "kill"
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=TERM_GRACE)
            how = "term"
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            _reap(proc, 5.0)
            how = "kill"
        self._close_stdout(child)
        return how

    @staticmethod
    def _close_stdout(child):
        stream = getattr(child.proc, "stdout", None)
        if stream is not None:
            try:
                stream.close()
            except OSError:  # pragma: no cover - defensive
                pass

    # ----------------------------------------------------------------- reader

    def _read_loop(self, child):
        stream = child.proc.stdout
        try:
            while True:
                message = read_message(stream)
                if message is None:
                    break
                if "method" in message:
                    self._handle_from_child(child, message)
                    continue
                self._deliver(child, message)
        except Exception as exc:  # transport is broken; stop the reader
            child.last_error = "reader: %s" % exc
            self._emit("read-error %s error=%s" % (child.name, exc))
        finally:
            self._wake_pending(child)
            self._emit("exit %s code=%s" % (child.name, child.exit_code()))

    def _deliver(self, child, message):
        msg_id = message.get("id")
        if msg_id is None:
            self._emit("drop %s kind=response-no-id" % child.name)
            return
        with child.pending_lock:
            waiter = child.pending.pop(msg_id, None)
        if waiter is None:
            self._emit("orphan %s id=%s" % (child.name, msg_id))
            return
        waiter.put(message)

    def _handle_from_child(self, child, message):
        method = message.get("method")
        msg_id = message.get("id")
        if msg_id is None:
            self._emit("notification %s method=%s" % (child.name, method))
            return
        reply = error_response(
            msg_id, METHOD_NOT_FOUND, "method not supported by oc-mcp proxy: %s" % method
        )
        try:
            child.send(reply)
        except ChildError as exc:
            self._emit("reply-failed %s method=%s error=%s" % (child.name, method, exc))
        self._emit("child-request %s method=%s" % (child.name, method))

    def _wake_pending(self, child):
        with child.pending_lock:
            waiters = list(child.pending.values())
            child.pending.clear()
        for waiter in waiters:
            waiter.put(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "error": {"code": INTERNAL_ERROR, "message": "child exited"},
                }
            )

    # --------------------------------------------------------------- overview

    def list_tools(self):
        with self._lock:
            items = [(name, self._children[name]) for name in sorted(self._children)]
        out = []
        for name, child in items:
            for tool in child.tools:
                tool_name = tool.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    continue
                namespaced = dict(tool)
                namespaced["name"] = "%s__%s" % (name, tool_name)
                out.append(namespaced)
        return out

    def status(self):
        now = time.time()
        with self._lock:
            active = dict(self._children)
        rows = []
        for name in self.names():
            child = active.get(name)
            if child is None:
                rows.append(
                    {
                        "name": name,
                        "active": False,
                        "pid": None,
                        "tools": 0,
                        "tool_names": [],
                        "uptime": None,
                        "last_error": None,
                        "restarts": 0,
                    }
                )
                continue
            rows.append(
                {
                    "name": name,
                    "active": True,
                    "pid": child.pid,
                    "tools": len(child.tools),
                    "tool_names": [
                        tool.get("name") for tool in child.tools if tool.get("name")
                    ],
                    "uptime": round(now - child.started_at, 3),
                    "last_error": child.last_error,
                    "restarts": child.restarts,
                }
            )
        return rows

    # ---------------------------------------------------------------- logging

    def _emit(self, line):
        log = self._log
        if log is None:
            return
        try:
            log(line)
        except Exception:  # pragma: no cover - a logger must never break the pool
            pass


def _signal_group(proc, sig):
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def _reap(proc, timeout):
    try:
        proc.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        pass
