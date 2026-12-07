"""The six meta-tools the client sees instead of every child server's tools.

Workflow the descriptions teach the model: ``mcp_search`` to find a server,
``mcp_activate`` to load it, then call its tools as ``<server>__<tool>``.
``mcp_call`` is the one-step fallback for clients that ignore
``notifications/tools/list_changed``.
"""

from __future__ import annotations

import json
import re

META_NAMES = (
    "mcp_list",
    "mcp_search",
    "mcp_activate",
    "mcp_deactivate",
    "mcp_status",
    "mcp_call",
)

META_TOOLS = [
    {
        "name": "mcp_list",
        "description": (
            "List configured MCP servers, whether each one is running, and how many "
            "tools it has. Start here. Inactive servers cost no RAM and no context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "active_only": {
                    "type": "boolean",
                    "description": "show only servers that are currently running",
                }
            },
        },
    },
    {
        "name": "mcp_search",
        "description": (
            "Rank configured servers for a task. Workflow: mcp_search -> "
            "mcp_activate -> call the tools it exposes as <server>__<tool>."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "the task in natural language, e.g. 'open a pull request'",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "mcp_activate",
        "description": (
            "Start one server and expose its tools as <server>__<tool>. Must be called "
            "before those tools can be used; the tool list changes right after this call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "server name from mcp_list or mcp_search",
                }
            },
            "required": ["server"],
        },
    },
    {
        "name": "mcp_deactivate",
        "description": (
            "Stop one server, remove its tools from the list and free its RAM. "
            "Use it when the task is finished."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "server name to stop"}
            },
            "required": ["server"],
        },
    },
    {
        "name": "mcp_status",
        "description": (
            "Runtime detail for every configured server: state, pid, uptime, tool "
            "count, restarts and the last error."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mcp_call",
        "description": (
            "Call a tool of an inactive server in one step; it activates the server "
            "implicitly. Use this fallback when the client does not refresh the tool "
            "list after activation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "server name"},
                "tool": {
                    "type": "string",
                    "description": "tool name as the server reports it, without the prefix",
                },
                "arguments": {
                    "type": "object",
                    "description": "tool arguments object, {} when the tool takes none",
                },
            },
            "required": ["server", "tool", "arguments"],
        },
    },
]

_WORD = re.compile(r"[^\w]+", re.UNICODE)


# --------------------------------------------------------------------- helpers


def _text(text, is_error=False):
    return {"content": [{"type": "text", "text": str(text)}], "isError": bool(is_error)}


def _error(text):
    return _text(text, True)


def _flatten(result):
    """Turn a child CallToolResult into plain text blocks."""
    if not isinstance(result, dict):
        return [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
    items = result.get("content")
    if not isinstance(items, list):
        return [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
    out = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "text":
            out.append({"type": "text", "text": str(item.get("text", ""))})
        else:
            out.append({"type": "text", "text": json.dumps(item, ensure_ascii=False)})
    return out or [{"type": "text", "text": ""}]


def _child_result(result):
    if not isinstance(result, dict):
        return _text(json.dumps(result, ensure_ascii=False))
    return {"content": _flatten(result), "isError": bool(result.get("isError"))}


def _rows(manager):
    try:
        return manager.status()
    except Exception:
        return []


def _tokens(text):
    return [part for part in _WORD.split(str(text).lower()) if part]


def _command_text(manager, name):
    servers = getattr(manager, "_servers", None)
    if not isinstance(servers, dict):
        return ""
    spec = servers.get(name)
    if not isinstance(spec, dict):
        return ""
    command = spec.get("command") or []
    if isinstance(command, (list, tuple)):
        command = " ".join(str(part) for part in command)
    return str(command)


def _tool_names_by_server(manager):
    grouped = {}
    try:
        tools = manager.list_tools()
    except Exception:
        tools = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        full = tool.get("name")
        if not isinstance(full, str) or "__" not in full:
            continue
        server, _, tool_name = full.partition("__")
        grouped.setdefault(server, []).append(tool_name)
    return grouped


def _normalise_suggestions(raw):
    """Accept [(name, score)], [{"server"/"name": ...}] or [str] from suggest_fn."""
    rows = []
    for item in raw or []:
        name = score = None
        if isinstance(item, dict):
            name = item.get("server") or item.get("name")
            score = item.get("score") or item.get("match")
        elif isinstance(item, (list, tuple)):
            if item:
                name = item[0]
            if len(item) > 1:
                score = item[1]
        else:
            name = item
        if not isinstance(name, str) or not name:
            continue
        if isinstance(score, (int, float, str)):
            try:
                score = int(score)
            except (TypeError, ValueError):
                score = 0
        else:
            score = 0
        rows.append((name, score))
    return rows


# ------------------------------------------------------------------- handlers


def _list(args, manager, settings, suggest_fn):
    active_only = bool(args.get("active_only"))
    rows = _rows(manager)
    if not rows:
        return _text("no servers configured")
    lines = []
    active = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        is_active = bool(row.get("active"))
        if is_active:
            active += 1
        if active_only and not is_active:
            continue
        state = "active" if is_active else "inactive"
        line = "- %s: %s, tools=%s" % (row.get("name"), state, row.get("tools", 0))
        pid = row.get("pid")
        if is_active and pid:
            line += ", pid=%s" % pid
        lines.append(line)
    header = "%d configured, %d active" % (len(rows), active)
    if active_only and not lines:
        return _text(header + "\nnothing is active; mcp_search then mcp_activate")
    return _text(header + "\n" + "\n".join(lines))


def _search(args, manager, settings, suggest_fn):
    query = str(args.get("query") or "").strip()
    if not query:
        return _error("mcp_search needs a non-empty query")
    rows = _rows(manager)
    active = {
        row.get("name") for row in rows if isinstance(row, dict) and row.get("active")
    }
    if callable(suggest_fn):
        try:
            picks = _normalise_suggestions(suggest_fn(query, top=5))
        except TypeError:
            picks = _normalise_suggestions(suggest_fn(query))
        if picks:
            lines = []
            for name, score in picks[:5]:
                state = "active" if name in active else "inactive"
                lines.append("- %s (match %d, %s)" % (name, score, state))
            return _text(
                "servers for %r:\n%s\nnext: mcp_activate <server>"
                % (query, "\n".join(lines))
            )
    words = _tokens(query)
    grouped = _tool_names_by_server(manager)
    scored = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name"))
        low_name = name.lower()
        tools = [str(tool).lower() for tool in grouped.get(name, [])]
        command = _command_text(manager, name).lower()
        score = 0
        if query.lower() in low_name:
            score += 10
        for word in words:
            if word in low_name:
                score += 3
            if any(word in tool for tool in tools):
                score += 2
            if word in command:
                score += 1
        if score:
            scored.append((score, name, name in active))
    if not scored:
        return _text(
            "no server matched %r; call mcp_list to see all configured servers" % query
        )
    scored.sort(key=lambda item: (-item[0], item[1]))
    lines = []
    for score, name, is_active in scored[:5]:
        state = "active" if is_active else "inactive"
        lines.append("- %s (score %d, %s)" % (name, score, state))
    return _text(
        "servers for %r:\n%s\nnext: mcp_activate <server>" % (query, "\n".join(lines))
    )


def _activate(args, manager, settings, suggest_fn):
    server = str(args.get("server") or "").strip()
    if not server:
        return _error("mcp_activate needs a server name")
    was_active = manager.is_active(server)
    child = manager.activate(server)
    tools = []
    for tool in getattr(child, "tools", []) or []:
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            tools.append("%s__%s" % (server, tool["name"]))
    lines = ["%s %s" % ("already active:" if was_active else "activated:", server)]
    pid = getattr(child, "pid", None)
    if pid:
        lines.append("pid=%s, tools=%d" % (pid, len(tools)))
    if tools:
        shown = ", ".join(tools[:20])
        if len(tools) > 20:
            shown += ", ..."
        lines.append("call them as: " + shown)
    else:
        lines.append("server exposes no tools")
    return _text("\n".join(lines))


def _deactivate(args, manager, settings, suggest_fn):
    server = str(args.get("server") or "").strip()
    if not server:
        return _error("mcp_deactivate needs a server name")
    if manager.deactivate(server):
        return _text("deactivated %s; its tools are gone from the list" % server)
    return _text("%s was not active" % server)


def _status(args, manager, settings, suggest_fn):
    rows = _rows(manager)
    if not rows:
        return _text("no servers configured")
    lines = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("active"):
            lines.append(
                "- %s: active, pid=%s, tools=%s, uptime=%ss, restarts=%s"
                % (
                    row.get("name"),
                    row.get("pid"),
                    row.get("tools", 0),
                    row.get("uptime"),
                    row.get("restarts", 0),
                )
            )
        else:
            lines.append("- %s: inactive" % row.get("name"))
        if row.get("last_error"):
            lines.append("  last_error: %s" % row.get("last_error"))
    return _text("\n".join(lines))


def _call(args, manager, settings, suggest_fn):
    server = str(args.get("server") or "").strip()
    tool = str(args.get("tool") or "").strip()
    if not server or not tool:
        return _error("mcp_call needs both server and tool")
    arguments = args.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return _error("arguments must be a JSON object")
    if not isinstance(arguments, dict):
        arguments = {}
    was_active = manager.is_active(server)
    if not was_active:
        manager.activate(server)
    result = _child_result(manager.call(server, tool, arguments))
    if not was_active:
        result["content"].append(
            {"type": "text", "text": "(activated %s for this call)" % server}
        )
    return result


_HANDLERS = {
    "mcp_list": _list,
    "mcp_search": _search,
    "mcp_activate": _activate,
    "mcp_deactivate": _deactivate,
    "mcp_status": _status,
    "mcp_call": _call,
}


def handle(name, args, manager, settings, suggest_fn=None):
    """Dispatch one meta-tool call; never raises."""
    handler = _HANDLERS.get(name)
    if handler is None:
        return _error(
            "unknown meta tool %r; available: %s" % (name, ", ".join(META_NAMES))
        )
    payload = args if isinstance(args, dict) else {}
    try:
        return handler(payload, manager, settings or {}, suggest_fn)
    except Exception as exc:  # every failure becomes a tool result, never a crash
        return _error("%s failed: %s" % (name, exc))
