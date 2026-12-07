"""A single stdio MCP server that fronts N child servers lazily.

The client only ever sees six meta-tools. A child process is spawned the first
time ``mcp_activate`` names it; afterwards its tools are listed as
``<server>__<tool>`` and calls are routed through :class:`ChildManager`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JsonRpcParseError,
    JsonRpcTooLarge,
    error_response,
    read_message,
    result_response,
    write_message,
)
from .meta import META_NAMES, META_TOOLS
from .meta import handle as meta_handle

PROTOCOL_VERSION = "2025-06-18"
PASSTHROUGH_TIMEOUT = 30.0

_WORKFLOW = (
    "No server tools are loaded yet; the tool list holds only 6 meta-tools.",
    "Call mcp_search with the task, then mcp_activate to load the server it returns.",
    "Its tools then appear as <server>__<tool>; mcp_call does both steps in one call.",
)


class _MethodNotFound(Exception):
    pass


class _InvalidParams(Exception):
    pass


class _Passthrough(Exception):
    pass


def _text_result(text, is_error=False):
    return {"content": [{"type": "text", "text": str(text)}], "isError": bool(is_error)}


def _as_call_result(result):
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return {
            "content": result["content"],
            "isError": bool(result.get("isError")),
        }
    return _text_result(json.dumps(result, ensure_ascii=False))


def _split_name(value, names):
    """Return (server, rest) for ``<server>__<rest>``; longest server name wins."""
    for name in sorted(names, key=len, reverse=True):
        prefix = name + "__"
        if value.startswith(prefix):
            return name, value[len(prefix) :]
    return None, value


class ProxyServer:
    """JSON-RPC dispatcher in front of a :class:`ChildManager`."""

    def __init__(self, manager, server_instructions="", settings=None, suggest_fn=None):
        self.manager = manager
        self.server_instructions = str(server_instructions or "")
        self.settings = dict(settings or {})
        self.suggest_fn = suggest_fn
        self._pending = []

    # ------------------------------------------------------------- entry point

    def handle_request(self, msg):
        """Return a full JSON-RPC response, or None for notifications."""
        if not isinstance(msg, dict):
            return error_response(None, INVALID_REQUEST, "message must be an object")
        method = msg.get("method")
        if not isinstance(method, str):
            msg_id = msg.get("id")
            if msg_id is None:
                return None
            return error_response(msg_id, INVALID_REQUEST, "missing method")
        if method.startswith("notifications/") or "id" not in msg:
            return None
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}
        msg_id = msg.get("id")
        try:
            result = self._dispatch(method, params)
        except _MethodNotFound:
            return error_response(
                msg_id, METHOD_NOT_FOUND, "method not found: %s" % method
            )
        except _InvalidParams as exc:
            return error_response(msg_id, INVALID_PARAMS, str(exc))
        except _Passthrough as exc:
            return error_response(msg_id, INTERNAL_ERROR, str(exc))
        except Exception as exc:
            return error_response(
                msg_id, INTERNAL_ERROR, "%s failed: %s" % (method, exc)
            )
        if result is None:
            return None
        return result_response(msg_id, result)

    def take_notifications(self):
        """Drain queued server-initiated notifications (list_changed)."""
        pending, self._pending = self._pending, []
        return pending

    # ----------------------------------------------------------------- dispatch

    def _dispatch(self, method, params):
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._tools()}
        if method == "tools/call":
            return self._tools_call(params)
        if method == "resources/list":
            return {"resources": self._resources_list()}
        if method == "resources/read":
            return self._resources_read(params)
        if method == "prompts/list":
            return {"prompts": self._prompts_list()}
        if method == "prompts/get":
            return self._prompts_get(params)
        raise _MethodNotFound(method)

    def _initialize(self, params):
        version = params.get("protocolVersion")
        if not isinstance(version, str) or not version:
            version = PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {
                "tools": {"listChanged": True},
                "resources": {"listChanged": True},
                "prompts": {"listChanged": True},
            },
            "serverInfo": {"name": "oc-mcp", "version": __version__},
            "instructions": self.instructions(),
        }

    def instructions(self):
        lines = []
        extra = self.server_instructions.strip()
        if extra:
            lines.extend(
                line.strip() for line in extra.splitlines() if line.strip()
            )  # at most 2 lines below
            lines = lines[:2]
        lines.extend(_WORKFLOW)
        names = ", ".join(self.manager.names())
        if names:
            lines.append("Configured servers: " + names[:600])
        return "\n".join(lines[:6])

    # -------------------------------------------------------------------- tools

    def _tools(self):
        tools = [dict(tool) for tool in META_TOOLS]
        try:
            child_tools = self.manager.list_tools()
        except Exception:
            child_tools = []
        for tool in child_tools:
            if not isinstance(tool, dict):
                continue
            full = tool.get("name")
            if not isinstance(full, str) or "__" not in full:
                continue
            server = full.partition("__")[0]
            item = dict(tool)
            description = tool.get("description")
            description = description.strip() if isinstance(description, str) else ""
            item["description"] = ("[%s] %s" % (server, description)).strip()
            schema = item.get("inputSchema")
            if not isinstance(schema, dict):
                schema = {"type": "object"}
            item["inputSchema"] = schema
            tools.append(item)
        return tools

    def _tools_call(self, params):
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _InvalidParams("tools/call requires a tool name")
        args = params.get("arguments")
        if not isinstance(args, dict):
            args = {}
        if name in META_NAMES:
            before = self._active_names()
            result = meta_handle(
                name,
                args,
                self.manager,
                self.settings,
                suggest_fn=self.suggest_fn,
            )
            if self._active_names() != before:
                self._pending.append(
                    {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
                )
            return result
        active = self._active_names()
        server, tool = _split_name(name, active)
        if server is not None:
            try:
                return _as_call_result(self.manager.call(server, tool, args))
            except Exception as exc:
                return _text_result("%s failed: %s" % (name, exc), True)
        configured = []
        try:
            configured = self.manager.names()
        except Exception:
            configured = []
        server, tool = _split_name(name, configured)
        if server is not None:
            return _text_result(
                "server %s is not active; call mcp_activate with server=%s, "
                "then call %s again" % (server, server, name),
                True,
            )
        return _text_result(
            "unknown tool %r: call mcp_search with the task, then mcp_activate "
            "<server>; tools/list shows the active tool names" % name,
            True,
        )

    # ---------------------------------------------------------------- resources

    def _active_names(self):
        try:
            names = self.manager.names()
        except Exception:
            return []
        return [name for name in names if self.manager.is_active(name)]

    def _active_pairs(self):
        """(name, child) for every live child; children.py owns the pool."""
        pool = self.manager.children()
        if not isinstance(pool, dict):
            return []
        out = []
        for name in sorted(pool):
            child = pool[name]
            if getattr(child, "dead", True):
                continue
            out.append((name, child))
        return out

    def _child(self, name):
        for child_name, child in self._active_pairs():
            if child_name == name:
                return child
        return None

    def _request(self, child, method, params):
        timeout = getattr(self.manager, "call_timeout", PASSTHROUGH_TIMEOUT)
        try:
            timeout = float(timeout)
        except (TypeError, ValueError):
            timeout = PASSTHROUGH_TIMEOUT
        return child.request(method, params, timeout=min(timeout, PASSTHROUGH_TIMEOUT))

    def _resources_list(self):
        items = []
        for server, child in self._active_pairs():
            try:
                data = self._request(child, "resources/list", {})
            except Exception:
                continue
            resources = data.get("resources") if isinstance(data, dict) else None
            for resource in resources or []:
                if not isinstance(resource, dict):
                    continue
                uri = resource.get("uri")
                if not isinstance(uri, str) or not uri:
                    continue
                item = dict(resource)
                item["uri"] = "%s__%s" % (server, uri)
                if isinstance(resource.get("name"), str):
                    item["name"] = "%s__%s" % (server, resource["name"])
                items.append(item)
        items.sort(key=lambda item: item["uri"])
        return items

    def _resources_read(self, params):
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise _InvalidParams("resources/read requires a uri")
        server, raw = _split_name(uri, self._active_names())
        if server is None:
            raise _InvalidParams(
                "unknown resource %r: use a uri from resources/list" % uri
            )
        child = self._child(server)
        if child is None:
            raise _InvalidParams("server %s is not active" % server)
        try:
            data = self._request(child, "resources/read", {"uri": raw})
        except Exception as exc:
            raise _Passthrough("resources/read %s failed: %s" % (uri, exc)) from exc
        if not isinstance(data, dict):
            return {}
        out = dict(data)
        contents = out.get("contents")
        if isinstance(contents, list):
            out["contents"] = [self._reprefix(item, server) for item in contents]
        return out

    @staticmethod
    def _reprefix(item, server):
        if isinstance(item, dict):
            uri = item.get("uri")
            if isinstance(uri, str) and uri and not uri.startswith(server + "__"):
                out = dict(item)
                out["uri"] = "%s__%s" % (server, uri)
                return out
        return item

    # ------------------------------------------------------------------ prompts

    def _prompts_list(self):
        items = []
        for server, child in self._active_pairs():
            try:
                data = self._request(child, "prompts/list", {})
            except Exception:
                continue
            prompts = data.get("prompts") if isinstance(data, dict) else None
            for prompt in prompts or []:
                if not isinstance(prompt, dict):
                    continue
                name = prompt.get("name")
                if not isinstance(name, str) or not name:
                    continue
                item = dict(prompt)
                item["name"] = "%s__%s" % (server, name)
                items.append(item)
        items.sort(key=lambda item: item["name"])
        return items

    def _prompts_get(self, params):
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _InvalidParams("prompts/get requires a name")
        server, raw = _split_name(name, self._active_names())
        if server is None:
            raise _InvalidParams(
                "unknown prompt %r: use a name from prompts/list" % name
            )
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        child = self._child(server)
        if child is None:
            raise _InvalidParams("server %s is not active" % server)
        try:
            data = self._request(
                child, "prompts/get", {"name": raw, "arguments": arguments}
            )
        except Exception as exc:
            raise _Passthrough("prompts/get %s failed: %s" % (name, exc)) from exc
        out = dict(data) if isinstance(data, dict) else {}
        out["name"] = name
        return out


# ---------------------------------------------------------------------- wiring


def _debug_log():
    def log(line):
        try:
            sys.stderr.write("oc-mcp proxy: %s\n" % line)
            sys.stderr.flush()
        except Exception:
            pass

    return log


def build_server(servers_path=None, max_children=8, call_timeout=120.0, state_dir=None,
                 suggest_fn=None):
    """Discovery -> ChildManager -> ProxyServer in one step.

    ``suggest_fn`` is the caller's ranking function (the CLI's intent-aware
    ``suggest``); without it ``mcp_search`` degrades to plain name matching.
    """
    from .children import ChildManager
    from .discovery import load_servers

    servers = load_servers(servers_path)
    manager = ChildManager(
        servers,
        log=_debug_log() if os.environ.get("OC_MCP_DEBUG") else None,
        state_dir=state_dir,
        max_children=max_children,
        call_timeout=call_timeout,
    )
    return ProxyServer(manager, server_instructions="", suggest_fn=suggest_fn)


def _flush_notifications(server, stdout, notify):
    for message in server.take_notifications():
        if callable(notify):
            try:
                notify(message.get("method"), message.get("params") or {})
                continue
            except Exception:
                pass
        try:
            write_message(stdout, message)
        except Exception:
            pass


def serve(server=None, stdin=None, stdout=None, notify=None):
    """Read-handle-write loop; EOF closes every child. Never dies on bad input."""
    if server is None:
        server = build_server()
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    try:
        while True:
            try:
                msg = read_message(stdin)
            except (JsonRpcParseError, JsonRpcTooLarge) as exc:
                write_message(stdout, error_response(None, PARSE_ERROR, str(exc)))
                continue
            if msg is None:
                break
            response = None
            try:
                response = server.handle_request(msg)
            except Exception as exc:
                msg_id = msg.get("id") if isinstance(msg, dict) else None
                if msg_id is not None:
                    response = error_response(
                        msg_id, INTERNAL_ERROR, "internal error: %s" % exc
                    )
            if response is not None:
                write_message(stdout, response)
            _flush_notifications(server, stdout, notify)
    finally:
        try:
            server.manager.close()
        except Exception:
            pass
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="oc-mcp proxy", description="lazily front child MCP servers on stdio"
    )
    parser.add_argument("--servers", metavar="PATH", default=None,
                        help="servers.json to use instead of discovery")
    parser.add_argument("--max-children", type=int, default=8, metavar="N",
                        help="cap on simultaneously active servers (default 8)")
    parser.add_argument("--call-timeout", type=float, default=120.0, metavar="SEC",
                        help="per-tool timeout in seconds (default 120)")
    args = parser.parse_args(argv)
    server = build_server(args.servers, args.max_children, args.call_timeout)
    return serve(server)


if __name__ == "__main__":
    raise SystemExit(main())
