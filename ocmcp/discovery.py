"""Server discovery for the oc-mcp v5 proxy.

Resolution order:
    explicit path > $OC_MCP_SERVERS > ./.oc-mcp-servers.json (walk up)
    > ~/.config/oc-mcp/servers.json > ~/.config/opencode/opencode.json (mcp.servers)

A file whose top level carries an "mcp" key is treated as an opencode.json
and imported; anything else is a plain {name: spec} mapping.
"""

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ImportError:  # pragma: no cover - old interpreters degrade gracefully
    tomllib = None

CONFIG_DIR = Path.home() / ".config" / "oc-mcp"
SERVERS_FILE = CONFIG_DIR / "servers.json"
LOCAL_FILE_NAME = ".oc-mcp-servers.json"
OPENCODE_FILE = Path.home() / ".config" / "opencode" / "opencode.json"

ENV_VAR = "OC_MCP_SERVERS"


def _candidate_local_file(start=None):
    """Walk from *start* (default cwd) up to / looking for .oc-mcp-servers.json."""
    path = Path(start or os.getcwd())
    try:
        path = path.resolve()
    except OSError:
        return None
    for directory in (path, *path.parents):
        candidate = directory / LOCAL_FILE_NAME
        if candidate.is_file():
            return candidate
    return None


def _resolve_path(path=None):
    if path is not None:
        return Path(path).expanduser()
    env = os.environ.get(ENV_VAR)
    if env:
        return Path(env).expanduser()
    local = _candidate_local_file()
    if local is not None:
        return local
    if SERVERS_FILE.is_file():
        return SERVERS_FILE
    if OPENCODE_FILE.is_file():
        return OPENCODE_FILE
    return None


def _normalise_spec(spec):
    """Return {"command": list[str], "env": dict, "cwd": str|None, "url": str|None}."""
    if isinstance(spec, str):
        spec = {"command": spec}
    if not isinstance(spec, dict):
        spec = {}
    command = spec.get("command")
    if isinstance(command, str):
        command = ["sh", "-c", command]
    elif isinstance(command, (list, tuple)):
        command = [str(part) for part in command]
    else:
        command = []
    env = spec.get("env")
    if not isinstance(env, dict):
        env = {}
    env = {str(k): str(v) for k, v in env.items()}
    cwd = spec.get("cwd")
    cwd = str(cwd) if cwd is not None else None
    url = spec.get("url")
    url = str(url) if url is not None else None
    return {"command": command, "env": env, "cwd": cwd, "url": url}


def _import_opencode(data):
    servers = {}
    raw = data.get("mcp", {}).get("servers", {})
    if not isinstance(raw, dict):
        return servers
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        if spec.get("enabled") is False or spec.get("disabled") is True:
            continue
        merged = {
            "command": spec.get("command"),
            "env": spec.get("environment", spec.get("env", {})),
            "cwd": spec.get("cwd"),
            "url": spec.get("url"),
        }
        servers[str(name)] = _normalise_spec(merged)
    return servers


def _read_file(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("%s: top-level JSON must be an object" % path)
    return data


def load_servers(path=None):
    """Load and normalise the server table.

    Returns {} when nothing is configured. An explicitly given path must exist.
    """
    explicit = path is not None
    resolved = _resolve_path(path)
    if resolved is None:
        return {}
    if not resolved.is_file():
        if explicit:
            raise FileNotFoundError("server config not found: %s" % resolved)
        return {}
    data = _read_file(resolved)
    if "mcp" in data:
        return _import_opencode(data)
    servers = {}
    for name, spec in data.items():
        servers[str(name)] = _normalise_spec(spec)
    return servers


def save_servers(servers, path=None):
    """Atomically write *servers* to *path* (default SERVERS_FILE)."""
    target = Path(path).expanduser() if path is not None else SERVERS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(servers, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


# ---------------------------------------------------------------------------
# Wave 2 — client adapters
#
# Every client is normalised to the shape produced by ``_normalise_spec``:
# ``{"command": [str, ...], "env": {str: str}, "cwd": str|None, "url": str|None}``.
# Importing is read-only; writing happens only through ``write_config``.
# ---------------------------------------------------------------------------

CLIENTS = ("opencode", "claude", "cursor", "vscode", "gemini", "zed", "codex", "generic")

# Keys that hold the {name: spec} table inside each client document.
_CLIENT_TABLE = {
    "opencode": ("mcp", "servers"),
    "claude": ("mcpServers",),
    "cursor": ("mcpServers",),
    "vscode": ("servers",),
    "gemini": ("mcpServers",),
    "zed": ("context_servers",),
    "codex": ("mcp_servers",),
    "generic": ("mcpServers",),
}


def _home():
    """Home directory resolved at call time (tests swap $HOME)."""
    return Path.home()


def _appdata():
    value = os.environ.get("APPDATA")
    if value:
        return Path(value)
    if sys.platform == "win32":
        return _home() / "AppData" / "Roaming"
    return None


def client_paths(client, start=None) -> "list[Path]":
    """Return candidate config paths for *client*, first existing wins."""
    if client not in CLIENTS:
        raise ValueError("unknown client: %r (expected one of %s)" % (client, ", ".join(CLIENTS)))
    home = _home()
    here = Path(start) if start is not None else Path.cwd()
    if client == "opencode":
        return [home / ".config" / "opencode" / "opencode.json"]
    if client == "claude":
        paths = [
            home / ".config" / "Claude" / "claude_desktop_config.json",
            home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        ]
        appdata = _appdata()
        if appdata is not None:
            # Windows candidate only when APPDATA exists; Linux/CI must not gain a path
            paths.append(appdata / "Claude" / "claude_desktop_config.json")
        paths.append(home / ".claude.json")
        return paths
    if client == "cursor":
        return [home / ".cursor" / "mcp.json", here / ".cursor" / "mcp.json"]
    if client == "vscode":
        return [here / ".vscode" / "mcp.json", home / ".config" / "Code" / "User" / "mcp.json"]
    if client == "gemini":
        return [home / ".gemini" / "settings.json"]
    if client == "zed":
        return [home / ".config" / "zed" / "settings.json"]
    if client == "codex":
        return [home / ".codex" / "config.toml"]
    return []  # generic: explicit path only


def detect() -> "list[tuple[str, Path]]":
    """Return ``[(client, path), ...]`` for existing configs, in CLIENTS order."""
    found = []
    for client in CLIENTS:
        if client == "generic":
            continue
        for candidate in client_paths(client):
            if candidate.is_file():
                found.append((client, candidate))
                break
    return found


def _combined_command(spec):
    """Merge a string ``command`` with a sibling ``args`` list."""
    command = spec.get("command")
    args = spec.get("args")
    if isinstance(command, str) and isinstance(args, (list, tuple)):
        return [command, *[str(part) for part in args]]
    return command


def _plain_spec(spec):
    """Spec with string command + args flattened, ready for ``_normalise_spec``."""
    if isinstance(spec, str):
        return {"command": spec}
    if not isinstance(spec, dict):
        return {}
    env = spec.get("env")
    if not isinstance(env, dict):
        env = spec.get("environment", {})
    return {
        "command": _combined_command(spec),
        "env": env,
        "cwd": spec.get("cwd"),
        "url": spec.get("url"),
    }


def _import_simple(raw):
    servers = {}
    if not isinstance(raw, dict):
        return servers
    for name, spec in raw.items():
        servers[str(name)] = _normalise_spec(_plain_spec(spec))
    return servers


def _import_zed(raw):
    servers = {}
    if not isinstance(raw, dict):
        return servers
    for name, spec in raw.items():
        if isinstance(spec, str):
            servers[str(name)] = _normalise_spec(spec)
            continue
        if not isinstance(spec, dict):
            continue
        command = spec.get("command")
        if isinstance(command, dict):
            path = command.get("path", command.get("command"))
            args = command.get("args")
            env = command.get("env", spec.get("env", {}))
            parts = [path] if isinstance(path, str) else (path if isinstance(path, list) else [])
            if isinstance(args, (list, tuple)):
                parts = [*parts, *[str(part) for part in args]]
            merged = {
                "command": parts,
                "env": env,
                "cwd": command.get("cwd", spec.get("cwd")),
                "url": spec.get("url"),
            }
        else:
            merged = _plain_spec(spec)
        servers[str(name)] = _normalise_spec(merged)
    return servers


def _import_codex(path):
    if tomllib is None:
        sys.stderr.write("oc-mcp: tomllib unavailable, skipping codex config %s\n" % path)
        return {}
    with open(path, "rb") as handle:
        data = tomllib.load(handle)
    raw = data.get("mcp_servers", {})
    servers = {}
    if not isinstance(raw, dict):
        return servers
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        command = spec.get("command")
        args = spec.get("args")
        if isinstance(command, str) and isinstance(args, (list, tuple)):
            command = [command, *[str(part) for part in args]]
        merged = {
            "command": command,
            "env": spec.get("env", {}),
            "cwd": spec.get("cwd"),
            "url": spec.get("url"),
        }
        servers[str(name)] = _normalise_spec(merged)
    return servers


def _import_generic(data):
    if isinstance(data.get("mcpServers"), dict):
        return _import_simple(data["mcpServers"])
    servers = {}
    for name, spec in data.items():
        if str(name) in ("mcp", "mcpServers", "$schema", "description"):
            continue
        if isinstance(spec, str):
            servers[str(name)] = _normalise_spec(spec)
        elif isinstance(spec, dict) and ("command" in spec or "url" in spec):
            servers[str(name)] = _normalise_spec(_plain_spec(spec))
    return servers


def import_servers(client, path=None) -> "dict[str, dict]":
    """Read *client*'s config and return normalised ``{name: spec}`` (no writes)."""
    if client not in CLIENTS:
        raise ValueError("unknown client: %r (expected one of %s)" % (client, ", ".join(CLIENTS)))
    explicit = path is not None
    if explicit:
        target = Path(path).expanduser()
    else:
        target = None
        for candidate in client_paths(client):
            if candidate.is_file():
                target = candidate
                break
        if target is None:
            return {}
    if not target.is_file():
        if explicit:
            raise FileNotFoundError("client config not found: %s" % target)
        return {}
    if client == "codex":
        return _import_codex(target)
    data = _read_file(target)
    if client == "opencode":
        return _import_opencode(data)
    if client == "zed":
        return _import_zed(data.get("context_servers", {}))
    if client == "generic":
        return _import_generic(data)
    key = _CLIENT_TABLE[client][-1]
    return _import_simple(data.get(key, {}))


def _clone(value):
    if isinstance(value, dict):
        return {key: _clone(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clone(item) for item in value]
    return value


def merge_servers(base, incoming, overwrite) -> "tuple[dict, dict]":
    """Merge *incoming* into *base*; return ``(merged, report)``.

    ``report`` holds ``added``, ``skipped`` and ``overwritten`` name lists.
    With ``overwrite=False`` a name present in both is kept from *base*.
    """
    merged = {str(key): _clone(item) for key, item in (base or {}).items()}
    added, skipped, overwritten = [], [], []
    for name, spec in (incoming or {}).items():
        name = str(name)
        if name in merged:
            if overwrite:
                merged[name] = _clone(spec)
                overwritten.append(name)
            else:
                skipped.append(name)
        else:
            merged[name] = _clone(spec)
            added.append(name)
    return merged, {"added": added, "skipped": skipped, "overwritten": overwritten}


def _export_entry(client, argv):
    command = list(argv)
    if client == "zed":
        return {
            "command": {"path": command[0], "args": command[1:], "env": {}},
            "settings": {},
        }
    entry = {"command": command, "env": {}}
    if client == "vscode":
        entry["type"] = "stdio"
    if client == "opencode":
        entry["type"] = "local"
        entry["enabled"] = True
    return entry


def _toml_string(value):
    return json.dumps(str(value), ensure_ascii=False)


def export_config(client, command="oc-mcp", args=None, servers_path=None) -> "dict | str":
    """Build a client config fragment for a single ``oc-mcp`` proxy entry.

    JSON clients return a dict partial document, ``codex`` returns a TOML string.
    """
    if client not in CLIENTS:
        raise ValueError("unknown client: %r (expected one of %s)" % (client, ", ".join(CLIENTS)))
    argv = [str(command)]
    argv.extend([str(part) for part in (["proxy"] if args is None else args)])
    if servers_path is not None:
        argv.extend(["--servers", str(servers_path)])
    if client == "codex":
        lines = [
            "[mcp_servers.oc-mcp]",
            "command = %s" % _toml_string(argv[0]),
            "args = [%s]" % ", ".join(_toml_string(part) for part in argv[1:]),
            "",
        ]
        return "\n".join(lines)
    entry = _export_entry(client, argv)
    if client == "opencode":
        return {"mcp": {"servers": {"oc-mcp": entry}}}
    if client == "zed":
        return {"context_servers": {"oc-mcp": entry}}
    if client == "vscode":
        return {"servers": {"oc-mcp": entry}}
    return {"mcpServers": {"oc-mcp": entry}}


def _table_of(client, document):
    node = document
    for key in _CLIENT_TABLE.get(client, ()):
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node if isinstance(node, dict) else None


def _entry_command(entry):
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict):
        return None
    command = entry.get("command")
    if isinstance(command, str):
        return command
    if isinstance(command, (list, tuple)) and command:
        return str(command[0])
    if isinstance(command, dict):
        path = command.get("path", command.get("command"))
        if isinstance(path, str):
            return path
    return None


def _is_ours(entry):
    command = _entry_command(entry)
    if not command:
        return False
    name = os.path.basename(str(command).replace("\\", "/")).lower()
    return name.startswith("oc-mcp")


def _merge_document(existing, payload):
    """Deep-merge *payload* into *existing*, replacing the ``oc-mcp`` entry."""
    result = dict(existing)
    for key, value in payload.items():
        if key == "oc-mcp":
            result[key] = _clone(value)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_document(result[key], value)
        else:
            result[key] = _clone(value)
    return result


def _atomic_write(target, text):
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _backup(target):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = target.with_name("%s.bak-%s" % (target.name, stamp))
    if backup_path.exists():
        return backup_path
    with open(target, "rb") as source, open(backup_path, "wb") as sink:
        while True:
            chunk = source.read(65536)
            if not chunk:
                break
            sink.write(chunk)
    return backup_path


def _codex_target():
    return _home() / ".codex" / "config.toml"


def _codex_blocks(text):
    """Return the text lines belonging to ``[mcp_servers.oc-mcp*]`` tables."""
    blocks = []
    current = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            header = stripped.strip("[]").strip().strip('"')
            header = header.replace('"', "")
            if header == "mcp_servers.oc-mcp" or header.startswith("mcp_servers.oc-mcp."):
                current = [line]
                blocks.append(current)
                continue
            current = None
        if current is not None:
            current.append(line)
    return blocks


def _codex_entry_ours(block):
    for line in block:
        stripped = line.strip()
        if stripped.startswith("command"):
            value = stripped.split("=", 1)[-1].strip().strip('"').strip("'")
            return os.path.basename(value.replace("\\", "/")).lower().startswith("oc-mcp")
    return False


def _strip_codex_oc_mcp(text):
    kept = []
    skipping = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            header = stripped.strip("[]").strip().replace('"', "")
            skipping = header == "mcp_servers.oc-mcp" or header.startswith("mcp_servers.oc-mcp.")
            if skipping:
                continue
        if not skipping:
            kept.append(line)
    body = "\n".join(kept).strip()
    return body + "\n" if body else ""


def _write_codex(target, payload, backup=True):
    expected = _codex_target()
    try:
        same = target.resolve() == expected.resolve()
    except OSError:
        same = False
    if not same:
        raise ValueError("codex config is only writable at %s (got %s)" % (expected, target))
    existing_text = ""
    if target.is_file():
        existing_text = target.read_text(encoding="utf-8")
        foreign = False
        if tomllib is not None:
            try:
                parsed = tomllib.loads(existing_text)
            except tomllib.TOMLDecodeError:
                parsed = {}
            entry = (parsed.get("mcp_servers") or {}).get("oc-mcp")
            if entry is not None and not _is_ours(entry):
                foreign = True
        else:
            for block in _codex_blocks(existing_text):
                if not _codex_entry_ours(block):
                    foreign = True
        if foreign:
            raise ValueError("refusing to overwrite non-oc-mcp entry 'oc-mcp' in %s" % target)
        if backup:
            _backup(target)
        body = _strip_codex_oc_mcp(existing_text)
    else:
        body = ""
    text = (body + "\n" + payload) if body else payload
    if not text.endswith("\n"):
        text += "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, text)
    return target


def write_config(client, path, payload, backup=True) -> "Path":
    """Merge *payload* into the config at *path*; return the written path."""
    if client not in CLIENTS:
        raise ValueError("unknown client: %r (expected one of %s)" % (client, ", ".join(CLIENTS)))
    target = Path(path).expanduser()
    if client == "codex":
        if not isinstance(payload, str):
            raise TypeError("codex payload must be a TOML string")
        return _write_codex(target, payload, backup=backup)
    if not isinstance(payload, dict):
        raise TypeError("%s payload must be a dict" % client)
    existing = {}
    if target.is_file():
        existing = _read_file(target)
        table = _table_of(client, existing)
        if table is not None and "oc-mcp" in table and not _is_ours(table["oc-mcp"]):
            raise ValueError("refusing to overwrite non-oc-mcp entry 'oc-mcp' in %s" % target)
        if backup:
            _backup(target)
    document = _merge_document(existing, payload)
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, text)
    return target
