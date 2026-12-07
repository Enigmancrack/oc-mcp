#!/usr/bin/env python3
"""Minimal MCP stdio server used by tests/test_proxy.py.

argv: --name X --tools echo,boom,slow

Speaks newline-delimited JSON-RPC 2.0 on stdin/stdout (one object per line),
answers ``initialize``, ``tools/list`` and ``tools/call``, never replies to
notifications, and exits 0 on stdin EOF or SIGTERM.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time

PROTOCOL_VERSION = "2025-06-18"


def _schema(tool):
    if tool == "echo":
        return {"type": "object", "properties": {"text": {"type": "string"}}}
    return {"type": "object", "properties": {}}


def _tool(tool):
    return {
        "name": tool,
        "description": "%s tool of the fake server" % tool,
        "inputSchema": _schema(tool),
    }


def _reply(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(msg_id, result):
    _reply({"jsonrpc": "2.0", "id": msg_id, "result": result})


def _error(msg_id, code, message):
    _reply({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


def _call(name, arguments, tools):
    if name not in tools:
        return {
            "content": [{"type": "text", "text": "unknown tool: %s" % name}],
            "isError": True,
        }
    if name == "echo":
        return {
            "content": [{"type": "text", "text": str(arguments.get("text", ""))}],
            "isError": False,
        }
    if name == "boom":
        return {"content": [{"type": "text", "text": "boom"}], "isError": True}
    time.sleep(30)  # "slow": tests may list it but never call it
    return {"content": [{"type": "text", "text": "slow done"}], "isError": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description="fake MCP stdio server for tests")
    parser.add_argument("--name", default="fake")
    parser.add_argument("--tools", default="echo,boom,slow")
    cfg = parser.parse_args(argv)
    tools = [item.strip() for item in cfg.tools.split(",") if item.strip()]

    def on_term(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    for raw in sys.stdin.buffer:
        if not raw or not raw.strip():
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            _error(None, -32700, "invalid JSON")
            continue
        if not isinstance(msg, dict):
            _error(None, -32600, "message must be an object")
            continue
        method = msg.get("method")
        msg_id = msg.get("id")
        if method is None or msg_id is None:  # a response or a notification
            continue
        params = msg.get("params")
        params = params if isinstance(params, dict) else {}
        if method == "initialize":
            version = params.get("protocolVersion")
            _result(
                msg_id,
                {
                    "protocolVersion": (
                        version
                        if isinstance(version, str) and version
                        else PROTOCOL_VERSION
                    ),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": cfg.name, "version": "0.0.1"},
                },
            )
        elif method == "tools/list":
            _result(msg_id, {"tools": [_tool(name) for name in tools]})
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            arguments = arguments if isinstance(arguments, dict) else {}
            _result(msg_id, _call(name, arguments, tools))
        elif method == "ping":
            _result(msg_id, {})
        elif method == "resources/list":
            _result(msg_id, {"resources": []})
        elif method == "prompts/list":
            _result(msg_id, {"prompts": []})
        else:
            _error(msg_id, -32601, "method not found: %s" % method)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
