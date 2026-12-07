#!/usr/bin/env python3
"""Plain-stdlib checks for the Wave 2 client adapters in ocmcp.discovery.

Contract (see /tmp/opencode/oc-mcp-v5-w2.md, section "Tests"):
  * every client fixture imports as {"command": [...], "env": {...}}
  * opencode skips enabled:false / disabled:true
  * detect() finds every present client under a temp $HOME/$APPDATA
  * export_config -> write_config -> import_servers round-trips claude/cursor/
    vscode/gemini to the same server set plus exactly one "oc-mcp" entry
  * write_config makes exactly one "<file>.bak-<YYYYmmdd-HHMMSS>" sibling,
    preserves unrelated top-level keys, updates an existing oc-mcp entry and
    raises ValueError for a foreign non-oc-mcp entry of that name
  * codex export is a str carrying [mcp_servers.oc-mcp] and codex writes
    preserve an existing [mcp_servers.<other>] table

Runner: `python3 tests/test_discovery.py` prints "OK <n>" and exits 0, or
names the failing check and exits 1. No third-party imports, no network.
All state lives under a tempfile.mkdtemp() tree under /tmp.
"""

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ocmcp import discovery as d  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "discovery"

FIXTURE_FILES = {
    "opencode": "opencode.json",
    "claude": "claude_desktop_config.json",
    "cursor": "cursor-mcp.json",
    "vscode": "vscode-mcp.json",
    "gemini": "gemini-settings.json",
    "zed": "zed-settings.json",
    "codex": "codex-config.toml",
    "generic": "generic-mcp.json",
}

CASES = []
SANDBOX = None


def case(function):
    CASES.append(function)
    return function


class Sandbox:
    """Fresh $HOME/$APPDATA/cwd triple under the run-wide temp root."""

    def __init__(self, base):
        self.base = base

    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(dir=str(self.base)))
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.appdata = self.home / "AppData" / "Roaming"
        self.home.mkdir()
        self.project.mkdir()
        self.saved = {key: os.environ.get(key) for key in ("HOME", "APPDATA")}
        self.saved_cwd = os.getcwd()
        os.environ["HOME"] = str(self.home)
        os.environ["APPDATA"] = str(self.appdata)
        os.chdir(self.project)
        return self

    def __exit__(self, *exc):
        os.chdir(self.saved_cwd)
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.root, ignore_errors=True)
        return False


def read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


def install(fixture, target):
    """Copy a fixture to *target*; the fixture itself stays untouched."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / fixture, target)
    return target


def backups_of(target):
    return sorted(target.parent.glob(target.name + ".bak-*"))


def check_command_env_shape(client, servers):
    assert isinstance(servers, dict), (client, type(servers))
    assert servers, "%s: fixture imported zero servers" % client
    for name, spec in servers.items():
        assert set(("command", "env")) <= set(spec), (client, name, spec)
        assert isinstance(spec["command"], list), (client, name, spec["command"])
        assert all(isinstance(part, str) for part in spec["command"]), (client, name)
        assert isinstance(spec["env"], dict), (client, name, spec["env"])
        assert all(isinstance(k, str) and isinstance(v, str) for k, v in spec["env"].items())


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@case
def check_fixtures_present_and_parseable():
    missing = [name for name in FIXTURE_FILES.values() if not (FIXTURES / name).is_file()]
    assert not missing, "missing fixtures under %s: %s" % (FIXTURES, missing)
    for client, filename in FIXTURE_FILES.items():
        path = FIXTURES / filename
        if filename.endswith(".toml"):
            if d.tomllib is None:
                continue
            try:
                with open(path, "rb") as handle:
                    d.tomllib.load(handle)
            except Exception as exc:  # noqa: BLE001 - report the fixture, do not fix it
                raise AssertionError("malformed fixture %s: %s" % (path, exc))
        else:
            try:
                payload = read_json(path)
            except Exception as exc:  # noqa: BLE001
                raise AssertionError("malformed fixture %s: %s" % (path, exc))
            assert isinstance(payload, dict), (path, type(payload))


# ---------------------------------------------------------------------------
# client_paths / detect
# ---------------------------------------------------------------------------


@case
def check_clients_constant_and_unknown_client():
    assert d.CLIENTS == (
        "opencode",
        "claude",
        "cursor",
        "vscode",
        "gemini",
        "zed",
        "codex",
        "generic",
    ), d.CLIENTS
    for client in d.CLIENTS:
        paths = d.client_paths(client)
        assert isinstance(paths, list), (client, paths)
        assert all(isinstance(path, Path) for path in paths), (client, paths)
    for bad in ("nope", "", "OpenCode"):
        try:
            d.client_paths(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("client_paths(%r) must raise ValueError" % (bad,))


@case
def check_client_paths_match_spec():
    with Sandbox(SANDBOX) as env:
        home = env.home
        start = env.project
        appdata = env.appdata
        assert d.client_paths("opencode") == [home / ".config" / "opencode" / "opencode.json"]
        assert d.client_paths("claude") == [
            home / ".config" / "Claude" / "claude_desktop_config.json",
            home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
            appdata / "Claude" / "claude_desktop_config.json",
            home / ".claude.json",
        ], d.client_paths("claude")
        assert d.client_paths("cursor") == [
            home / ".cursor" / "mcp.json",
            start / ".cursor" / "mcp.json",
        ], d.client_paths("cursor")
        assert d.client_paths("vscode") == [
            start / ".vscode" / "mcp.json",
            home / ".config" / "Code" / "User" / "mcp.json",
        ], d.client_paths("vscode")
        assert d.client_paths("gemini") == [home / ".gemini" / "settings.json"]
        assert d.client_paths("zed") == [home / ".config" / "zed" / "settings.json"]
        assert d.client_paths("codex") == [home / ".codex" / "config.toml"]
        assert d.client_paths("generic") == []
        # An explicit start directory only affects the project-local entries.
        other = env.root / "elsewhere"
        assert d.client_paths("cursor", other)[-1] == other / ".cursor" / "mcp.json"
        assert d.client_paths("vscode", other)[0] == other / ".vscode" / "mcp.json"


@case
def check_claude_paths_stable_with_and_without_appdata():
    """The Windows claude candidate is APPDATA-only and never duplicates a path.

    Linux without APPDATA: _appdata() is None -> 3 candidates. With APPDATA set the
    list is those 3 plus the Windows entry inserted before ~/.claude.json -> 4.
    Both counts must be stable across repeated calls and contain no duplicate path,
    so a stray APPDATA in CI cannot change the Linux candidate count or order.
    """
    if sys.platform == "win32":
        return  # Windows always resolves an APPDATA fallback; covered by CI in wave 4
    with Sandbox(SANDBOX) as env:
        home = env.home
        windows_path = env.appdata / "Claude" / "claude_desktop_config.json"

        # APPDATA set (the Sandbox sets it): 4 candidates, stable, no duplicates.
        with_appdata = d.client_paths("claude")
        assert len(with_appdata) == 4, with_appdata
        assert len(d.client_paths("claude")) == len(with_appdata), "count must be stable"
        assert list(dict.fromkeys(str(p) for p in with_appdata)) == [
            str(p) for p in with_appdata
        ], "duplicate candidate when APPDATA is set: %s" % (with_appdata,)
        assert windows_path in with_appdata, with_appdata
        assert with_appdata == [
            home / ".config" / "Claude" / "claude_desktop_config.json",
            home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
            windows_path,
            home / ".claude.json",
        ], with_appdata

        saved = os.environ.pop("APPDATA", None)
        try:
            # APPDATA unset on Linux: 3 candidates, stable, no duplicates.
            without_appdata = d.client_paths("claude")
            assert len(without_appdata) == 3, without_appdata
            assert len(d.client_paths("claude")) == len(without_appdata), "count must be stable"
            assert list(dict.fromkeys(str(p) for p in without_appdata)) == [
                str(p) for p in without_appdata
            ], "duplicate candidate without APPDATA: %s" % (without_appdata,)
            assert windows_path not in without_appdata, without_appdata
            assert without_appdata == [
                home / ".config" / "Claude" / "claude_desktop_config.json",
                home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
                home / ".claude.json",
            ], without_appdata
        finally:
            if saved is not None:
                os.environ["APPDATA"] = saved

        # The delta is exactly the one Windows candidate: same head, same tail.
        assert len(with_appdata) - len(without_appdata) == 1, (without_appdata, with_appdata)
        assert with_appdata[:2] == without_appdata[:2], (without_appdata, with_appdata)
        assert with_appdata[2] == windows_path, with_appdata
        assert with_appdata[3] == without_appdata[2] == home / ".claude.json"


@case
def check_detect_empty_home():
    with Sandbox(SANDBOX):
        assert d.detect() == [], d.detect()


@case
def check_detect_finds_every_client():
    with Sandbox(SANDBOX) as env:
        install("opencode.json", env.home / ".config" / "opencode" / "opencode.json")
        install(
            "claude_desktop_config.json",
            env.home / ".config" / "Claude" / "claude_desktop_config.json",
        )
        install("cursor-mcp.json", env.project / ".cursor" / "mcp.json")
        install("vscode-mcp.json", env.project / ".vscode" / "mcp.json")
        install("gemini-settings.json", env.home / ".gemini" / "settings.json")
        install("zed-settings.json", env.home / ".config" / "zed" / "settings.json")
        install("codex-config.toml", env.home / ".codex" / "config.toml")
        found = d.detect()
        assert [client for client, _ in found] == [
            "opencode",
            "claude",
            "cursor",
            "vscode",
            "gemini",
            "zed",
            "codex",
        ], found
        for client, path in found:
            assert isinstance(path, Path) and path.is_file(), (client, path)
            assert path in d.client_paths(client), (client, path)
        assert "generic" not in [client for client, _ in found]
        # Nothing leaked outside the sandbox home.
        assert not (Path.home() / ".cursor").exists()


@case
def check_detect_first_existing_path_wins():
    with Sandbox(SANDBOX) as env:
        # claude: ~/.claude.json is the last candidate; only it exists.
        install("claude_desktop_config.json", env.home / ".claude.json")
        found = dict(d.detect())
        assert "claude" in found, found
        assert found["claude"] == env.home / ".claude.json", found["claude"]


# ---------------------------------------------------------------------------
# import_servers
# ---------------------------------------------------------------------------


@case
def check_import_normalises_all_clients():
    for client, filename in FIXTURE_FILES.items():
        path = FIXTURES / filename
        before = path.read_bytes()
        servers = d.import_servers(client, path)
        check_command_env_shape(client, servers)
        assert path.read_bytes() == before, "%s fixture was rewritten by import" % filename


@case
def check_import_opencode_skips_disabled():
    servers = d.import_servers("opencode", FIXTURES / "opencode.json")
    assert set(servers) == {"filesystem"}, servers
    assert "ghost" not in servers and "legacy" not in servers, servers
    spec = servers["filesystem"]
    assert spec["command"] == [
        "npx",
        "-y",
        "@modelcontextprotocol/server-filesystem",
        "/tmp",
    ], spec
    assert spec["env"] == {"FS_DEBUG": "1"}, spec["env"]


@case
def check_import_claude_flattens_args():
    servers = d.import_servers("claude", FIXTURES / "claude_desktop_config.json")
    assert set(servers) == {"weather"}, servers
    assert servers["weather"]["command"] == ["npx", "-y", "weather-mcp"], servers
    assert servers["weather"]["env"] == {"API_KEY": "demo"}, servers["weather"]["env"]


@case
def check_import_cursor_url_only_entry():
    servers = d.import_servers("cursor", FIXTURES / "cursor-mcp.json")
    assert set(servers) == {"sqlite", "remote"}, servers
    assert servers["sqlite"]["command"] == ["uvx", "mcp-server-sqlite", "--db", "demo.db"], servers
    assert servers["sqlite"]["env"] == {"DB": "demo.db"}
    assert servers["remote"]["command"] == [], servers["remote"]
    assert servers["remote"]["url"] == "https://example.invalid/sse", servers["remote"]


@case
def check_import_vscode_ignores_type():
    servers = d.import_servers("vscode", FIXTURES / "vscode-mcp.json")
    assert set(servers) == {"github", "canvas"}, servers
    assert servers["github"]["command"] == [
        "npx",
        "-y",
        "@modelcontextprotocol/server-github",
    ], servers["github"]
    assert servers["github"]["env"] == {"GITHUB_TOKEN": "demo"}
    assert servers["canvas"]["command"] == [], servers["canvas"]
    assert servers["canvas"]["url"] == "https://example.invalid/sse"


@case
def check_import_gemini():
    servers = d.import_servers("gemini", FIXTURES / "gemini-settings.json")
    assert set(servers) == {"memory"}, servers
    assert servers["memory"]["command"] == [
        "npx",
        "-y",
        "@modelcontextprotocol/server-memory",
    ], servers["memory"]
    assert servers["memory"]["env"] == {"MEMORY_FILE": "/tmp/mem.json"}


@case
def check_import_zed_command_object():
    servers = d.import_servers("zed", FIXTURES / "zed-settings.json")
    assert set(servers) == {"postgres"}, servers
    assert servers["postgres"]["command"] == ["uvx", "mcp-server-postgres"], servers
    assert servers["postgres"]["env"] == {"PGHOST": "localhost"}, servers["postgres"]["env"]


@case
def check_import_codex_toml():
    if d.tomllib is None:  # python < 3.11: documented degrade, skip
        return
    servers = d.import_servers("codex", FIXTURES / "codex-config.toml")
    assert set(servers) == {"fetch"}, servers
    assert servers["fetch"]["command"] == ["uvx", "mcp-server-fetch"], servers
    assert servers["fetch"]["env"] == {"HTTP_PROXY": "http://localhost:3128"}


@case
def check_import_codex_without_tomllib_returns_empty():
    saved = d.tomllib
    d.tomllib = None
    try:
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            servers = d.import_servers("codex", FIXTURES / "codex-config.toml")
        assert servers == {}, servers
        assert "tomllib" in buffer.getvalue(), buffer.getvalue()
    finally:
        d.tomllib = saved


@case
def check_import_generic():
    servers = d.import_servers("generic", FIXTURES / "generic-mcp.json")
    assert set(servers) == {"notes", "search"}, servers
    assert servers["notes"]["command"] == ["notes-mcp", "--stdio"], servers
    assert servers["notes"]["env"] == {"VAULT": "/tmp/vault"}
    # A bare string command becomes sh -c, matching Wave 1 semantics.
    assert servers["search"]["command"] == ["sh", "-c", "search-mcp --serve"], servers


@case
def check_import_missing_explicit_path_raises():
    try:
        d.import_servers("claude", FIXTURES / "does-not-exist.json")
    except FileNotFoundError:
        return
    raise AssertionError("explicit missing config must raise FileNotFoundError")


@case
def check_import_unknown_client_raises():
    try:
        d.import_servers("bogus", FIXTURES / "generic-mcp.json")
    except ValueError:
        return
    raise AssertionError("import_servers(unknown client) must raise ValueError")


@case
def check_import_without_path_uses_temp_home():
    with Sandbox(SANDBOX) as env:
        assert d.import_servers("gemini") == {}, "empty home must import {}"
        install("gemini-settings.json", env.home / ".gemini" / "settings.json")
        servers = d.import_servers("gemini")
        assert set(servers) == {"memory"}, servers
        assert servers["memory"]["command"][0] == "npx"


# ---------------------------------------------------------------------------
# merge_servers
# ---------------------------------------------------------------------------


@case
def check_merge_servers():
    base = {"a": {"command": ["./a"]}, "keep": {"command": ["./keep"]}}
    incoming = {"a": {"command": ["./other"]}, "b": {"command": ["./b"]}}
    merged, report = d.merge_servers(base, incoming, False)
    assert merged["a"]["command"] == ["./a"], merged
    assert merged["keep"]["command"] == ["./keep"], merged
    assert merged["b"]["command"] == ["./b"], merged
    assert report["skipped"] == ["a"], report
    assert report["added"] == ["b"], report
    assert report["overwritten"] == [], report
    merged, report = d.merge_servers(base, incoming, True)
    assert merged["a"]["command"] == ["./other"], merged
    assert report["overwritten"] == ["a"], report
    assert report["added"] == ["b"], report
    assert base["a"]["command"] == ["./a"], "merge must not mutate base"
    assert base == {"a": {"command": ["./a"]}, "keep": {"command": ["./keep"]}}


# ---------------------------------------------------------------------------
# export_config
# ---------------------------------------------------------------------------


@case
def check_export_shapes():
    claude = d.export_config("claude")
    assert isinstance(claude, dict), type(claude)
    assert claude == {
        "mcpServers": {"oc-mcp": {"command": ["oc-mcp", "proxy"], "env": {}}}
    }, claude

    for client in ("cursor", "gemini"):
        payload = d.export_config(client)
        assert isinstance(payload, dict), (client, type(payload))
        node = payload["mcpServers"]
        assert list(node) == ["oc-mcp"], (client, node)
        assert node["oc-mcp"]["command"] == ["oc-mcp", "proxy"], (client, node)

    vscode = d.export_config("vscode")
    assert isinstance(vscode, dict)
    assert list(vscode["servers"]) == ["oc-mcp"], vscode
    assert vscode["servers"]["oc-mcp"]["command"] == ["oc-mcp", "proxy"]
    assert vscode["servers"]["oc-mcp"]["type"] == "stdio", vscode

    opencode = d.export_config("opencode")
    assert isinstance(opencode, dict)
    assert list(opencode["mcp"]["servers"]) == ["oc-mcp"], opencode
    assert opencode["mcp"]["servers"]["oc-mcp"]["command"] == ["oc-mcp", "proxy"]

    zed = d.export_config("zed")
    assert isinstance(zed, dict)
    assert list(zed["context_servers"]) == ["oc-mcp"], zed
    assert zed["context_servers"]["oc-mcp"]["command"] == {
        "path": "oc-mcp",
        "args": ["proxy"],
        "env": {},
    }, zed


@case
def check_export_codex_is_toml_string():
    text = d.export_config("codex")
    assert isinstance(text, str), type(text)
    assert "[mcp_servers.oc-mcp]" in text, text
    assert 'command = "oc-mcp"' in text, text
    assert 'args = ["proxy"]' in text, text
    assert text.count("[mcp_servers.oc-mcp]") == 1, text


@case
def check_export_servers_path_and_custom_args():
    payload = d.export_config("claude", servers_path="/tmp/servers.json")
    assert isinstance(payload, dict)
    assert payload["mcpServers"]["oc-mcp"]["command"] == [
        "oc-mcp",
        "proxy",
        "--servers",
        "/tmp/servers.json",
    ], payload
    custom = d.export_config("claude", command="oc-mcp-alt", args=["serve"])
    assert isinstance(custom, dict)
    assert custom["mcpServers"]["oc-mcp"]["command"] == ["oc-mcp-alt", "serve"], custom
    codex = d.export_config("codex", command="oc-mcp-alt", args=["serve"], servers_path="s.json")
    assert isinstance(codex, str)
    assert 'command = "oc-mcp-alt"' in codex, codex
    assert '"serve"' in codex and '"--servers"' in codex and '"s.json"' in codex, codex
    try:
        d.export_config("bogus")
    except ValueError:
        pass
    else:
        raise AssertionError("export_config(unknown client) must raise ValueError")


# ---------------------------------------------------------------------------
# write_config + round-trip
# ---------------------------------------------------------------------------


@case
def check_roundtrip_json_clients_same_set_plus_oc_mcp():
    with Sandbox(SANDBOX) as env:
        for client, filename, key in (
            ("claude", "claude_desktop_config.json", "mcpServers"),
            ("cursor", "cursor-mcp.json", "mcpServers"),
            ("vscode", "vscode-mcp.json", "servers"),
            ("gemini", "gemini-settings.json", "mcpServers"),
        ):
            target = env.root / client / "config.json"
            install(filename, target)
            before = d.import_servers(client, target)
            assert before, (client, "fixture imported nothing")

            written = d.write_config(client, target, d.export_config(client))
            assert written == target, (client, written)
            after = d.import_servers(client, target)

            assert set(after) == set(before) | {"oc-mcp"}, (client, before, after)
            assert len(after) == len(before) + 1, (client, after)
            assert after["oc-mcp"]["command"] == ["oc-mcp", "proxy"], (client, after["oc-mcp"])
            assert after["oc-mcp"]["env"] == {}, (client, after["oc-mcp"])
            for name in before:
                assert after[name]["command"] == before[name]["command"], (client, name)
            # Exactly one "oc-mcp" entry in the serialised document.
            text = target.read_text(encoding="utf-8")
            assert text.count('"oc-mcp":') == 1, (client, text)
            assert key in read_json(target), (client, key)


@case
def check_roundtrip_zed_and_opencode():
    with Sandbox(SANDBOX) as env:
        zed = install("zed-settings.json", env.root / "zed" / "settings.json")
        before = d.import_servers("zed", zed)
        d.write_config("zed", zed, d.export_config("zed"))
        after = d.import_servers("zed", zed)
        assert set(after) == set(before) | {"oc-mcp"}, after
        assert after["oc-mcp"]["command"] == ["oc-mcp", "proxy"], after["oc-mcp"]
        assert after["postgres"]["command"] == ["uvx", "mcp-server-postgres"], after
        assert read_json(zed)["theme"] == "One Dark"

        opencode = install("opencode.json", env.root / "opencode" / "opencode.json")
        d.write_config("opencode", opencode, d.export_config("opencode"))
        servers = d.import_servers("opencode", opencode)
        assert servers["oc-mcp"]["command"] == ["oc-mcp", "proxy"], servers
        assert servers["filesystem"]["command"][0] == "npx", servers
        assert "ghost" not in servers and "legacy" not in servers, servers


@case
def check_write_backup_timestamp_and_unrelated_keys():
    with Sandbox(SANDBOX) as env:
        target = install(
            "claude_desktop_config.json",
            env.root / "claude" / "claude_desktop_config.json",
        )
        original = target.read_bytes()
        d.write_config("claude", target, d.export_config("claude"))

        data = read_json(target)
        assert data["globalShortcut"] == "Cmd+Shift+M", data
        assert "weather" in data["mcpServers"], data
        assert data["mcpServers"]["oc-mcp"]["command"] == ["oc-mcp", "proxy"], data

        backups = backups_of(target)
        assert len(backups) == 1, backups
        pattern = re.compile(r"^%s\.bak-\d{8}-\d{6}$" % re.escape(target.name))
        assert pattern.match(backups[0].name), backups[0].name
        assert backups[0].read_bytes() == original, "backup must be the pre-write copy"
        assert list(target.parent.glob("*.tmp")) == [], "no temp files left behind"


@case
def check_write_reuses_single_oc_mcp_entry():
    with Sandbox(SANDBOX) as env:
        target = env.root / "claude" / "claude_desktop_config.json"
        write_json(
            target,
            {
                "mcpServers": {
                    "weather": {"command": ["npx", "weather-mcp"]},
                    "oc-mcp": {"command": ["/usr/local/bin/oc-mcp", "proxy", "--old"]},
                },
                "globalShortcut": "Cmd+Shift+M",
            },
        )
        d.write_config("claude", target, d.export_config("claude"))
        data = read_json(target)
        assert data["mcpServers"]["oc-mcp"]["command"] == ["oc-mcp", "proxy"], data
        assert set(data["mcpServers"]) == {"weather", "oc-mcp"}, data
        assert data["globalShortcut"] == "Cmd+Shift+M", data
        text = target.read_text(encoding="utf-8")
        assert text.count('"oc-mcp":') == 1, text
        assert len(backups_of(target)) == 1, backups_of(target)


@case
def check_write_refuses_foreign_oc_mcp():
    with Sandbox(SANDBOX) as env:
        target = env.root / "claude" / "claude_desktop_config.json"
        write_json(
            target,
            {"mcpServers": {"oc-mcp": {"command": ["foreign-server"]}}, "other": {"x": 1}},
        )
        before = target.read_bytes()
        try:
            d.write_config("claude", target, d.export_config("claude"))
        except ValueError as exc:
            assert str(target) in str(exc), exc
        else:
            raise AssertionError("foreign oc-mcp entry must raise ValueError")
        assert target.read_bytes() == before, "refusal must not modify the file"
        assert backups_of(target) == [], "refusal must not create a backup"


@case
def check_write_creates_missing_parent():
    with Sandbox(SANDBOX) as env:
        target = env.root / "fresh" / "nested" / "cursor.json"
        assert not target.parent.exists()
        d.write_config("cursor", target, d.export_config("cursor"))
        assert target.is_file(), target
        assert read_json(target)["mcpServers"]["oc-mcp"]["command"] == ["oc-mcp", "proxy"]
        assert backups_of(target) == [], "no backup when the file did not exist"


# ---------------------------------------------------------------------------
# codex write path
# ---------------------------------------------------------------------------


@case
def check_codex_write_preserves_other_table():
    with Sandbox(SANDBOX) as env:
        target = install("codex-config.toml", env.home / ".codex" / "config.toml")
        original = target.read_bytes()
        d.write_config("codex", target, d.export_config("codex"))
        text = target.read_text(encoding="utf-8")
        assert 'model = "gpt-5"' in text, text
        assert "[mcp_servers.fetch]" in text, text
        assert "[mcp_servers.oc-mcp]" in text, text
        assert text.count("[mcp_servers.oc-mcp]") == 1, text
        assert text.count("[mcp_servers.fetch]") == 1, text
        if d.tomllib is not None:
            servers = d.import_servers("codex", target)
            assert servers["oc-mcp"]["command"] == ["oc-mcp", "proxy"], servers
            assert servers["fetch"]["command"] == ["uvx", "mcp-server-fetch"], servers
        backups = backups_of(target)
        assert len(backups) == 1, backups
        pattern = re.compile(r"^%s\.bak-\d{8}-\d{6}$" % re.escape(target.name))
        assert pattern.match(backups[0].name), backups[0].name
        assert backups[0].read_bytes() == original


@case
def check_codex_write_is_idempotent():
    with Sandbox(SANDBOX) as env:
        target = install("codex-config.toml", env.home / ".codex" / "config.toml")
        d.write_config("codex", target, d.export_config("codex"))
        d.write_config("codex", target, d.export_config("codex"))
        text = target.read_text(encoding="utf-8")
        assert text.count("[mcp_servers.oc-mcp]") == 1, text
        assert text.count("[mcp_servers.fetch]") == 1, text


@case
def check_codex_refuses_foreign_entry():
    with Sandbox(SANDBOX) as env:
        target = env.home / ".codex" / "config.toml"
        target.parent.mkdir(parents=True)
        target.write_text('[mcp_servers.oc-mcp]\ncommand = "other-tool"\n', encoding="utf-8")
        before = target.read_bytes()
        try:
            d.write_config("codex", target, d.export_config("codex"))
        except ValueError as exc:
            assert str(target) in str(exc), exc
        else:
            raise AssertionError("foreign codex oc-mcp entry must raise ValueError")
        assert target.read_bytes() == before
        assert backups_of(target) == []


@case
def check_codex_write_only_at_codex_path():
    with Sandbox(SANDBOX) as env:
        wrong = env.root / "elsewhere" / "config.toml"
        wrong.parent.mkdir(parents=True)
        try:
            d.write_config("codex", wrong, d.export_config("codex"))
        except ValueError as exc:
            assert str(wrong) in str(exc), exc
        else:
            raise AssertionError("codex write outside ~/.codex must raise ValueError")
        assert not wrong.exists(), "refused codex write must not create the file"


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------


def main():
    global SANDBOX
    SANDBOX = Path(tempfile.mkdtemp(prefix="ocmcp-discovery-"))
    saved = {key: os.environ.get(key) for key in ("HOME", "APPDATA", "OC_MCP_SERVERS")}
    saved_cwd = os.getcwd()
    home = SANDBOX / "home"
    home.mkdir()
    os.environ["HOME"] = str(home)
    os.environ["APPDATA"] = str(home / "AppData" / "Roaming")
    os.environ.pop("OC_MCP_SERVERS", None)
    os.chdir(SANDBOX)
    passed = 0
    try:
        for function in CASES:
            try:
                function()
            except Exception:
                print("FAIL %s" % function.__name__)
                traceback.print_exc()
                print("NOT OK %d/%d" % (passed, len(CASES)))
                return 1
            passed += 1
        print("OK %d" % passed)
        return 0
    finally:
        os.chdir(saved_cwd)
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(SANDBOX, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
