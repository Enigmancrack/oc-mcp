#!/usr/bin/env python3
"""Integration tests for the oc-mcp v5 client surface (stdlib unittest).

    python3 tests/test_cli_v5.py      # last line "OK <n>", exit 0/1

Every case runs the real ``./oc-mcp`` binary through subprocess with a fresh
``HOME`` (mkdtemp) and ``OC_MCP_SETTINGS`` / ``OC_MCP_SERVERS`` / ``OC_MCP_STATE``
/ ``OC_MCP_CONFIG`` pointing into that tree, so nothing under the operator's
``~/.config`` or ``~/.local`` is read-modified-written. The cwd of every CLI run
is the temp home as well, so discovery cannot pick up a project config.

Covered: ``--version`` (pinned literal, cross-checked against pyproject/package.json),
``export --to claude|codex`` and ``export --to claude --write`` into the detected
client path, ``clients --json`` typing/flags, ``import --from opencode|claude``
(dry run writes nothing, ``--write`` merges, ``--force`` overwrites, a foreign
document is refused with rc=2), ``mode`` (default, explicit opencode, proxy,
hybrid, key preservation, config without a ``mode`` key) and both report-only v5
doctor checks (duplicate exposure, remote-url servers) plus doctor rc=0 on a
clean temp HOME.

Version note: Wave 4 (release) already moved the tree from 4.2.0 to 5.0.0
(``oc-mcp:52``, ``pyproject.toml``, ``package.json``, ``dist/oc_mcp-5.0.0*``,
README). This file pins the shipped string and proves it agrees with the
packaging metadata, so a silent bump in either direction fails.

Process hygiene: every CLI child is started with ``start_new_session=True`` and
its whole process group is SIGKILLed in teardown, so the suite leaves no
orphans even when a command times out.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BIN = Path(os.environ.get("OC_MCP_BIN") or REPO / "oc-mcp").resolve()
# Shipped release string (Wave 4 bumped 4.2.0 -> 5.0.0); pinned exactly so any
# silent drift fails, and cross-checked against the packaging metadata below.
RELEASE_VERSION = "5.0.0"

# Environment variables that would make `export` infer some other client.
_INFERENCE_VARS = (
    "CURSOR_TRACE_ID",
    "TERM_PROGRAM",
    "VSCODE_PID",
    "CLAUDECODE",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "CODEX_SANDBOX",
    "GEMINI_CLI",
    "GEMINI_CONFIG_DIR",
    "OPENCODE_SESSION_ID",
    "OPENCODE_CONFIG",
    "APPDATA",
)


def kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL *proc* and every process in its session (never SIGTERM)."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:  # pragma: no cover - already gone
            pass


class CliTestCase(unittest.TestCase):
    """Temp HOME + temp config paths, one CLI invocation helper."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="oc-mcp-v5-cli-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "opencode.json"
        self.config.write_text(json.dumps({"mcp": {"servers": {}}}) + "\n")
        self.settings = self.root / "config.json"
        self.servers = self.root / "servers.json"
        self.state = self.root / "state"
        self.procs: list[subprocess.Popen] = []

    def tearDown(self):
        for proc in self.procs:
            kill_group(proc)
            try:
                proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError):  # pragma: no cover
                pass
        shutil.rmtree(self.root, ignore_errors=True)

    # ------------------------------------------------------------------ helpers

    def env(self) -> dict:
        env = {key: value for key, value in os.environ.items()
               if key not in _INFERENCE_VARS}
        env.pop("OC_MCP_SERVERS", None)
        env.update({
            "HOME": str(self.home),
            "OC_MCP_SETTINGS": str(self.settings),
            "OC_MCP_SERVERS": str(self.servers),
            "OC_MCP_STATE": str(self.state),
            "OC_MCP_CONFIG": str(self.config),
            "OC_MCP_MANIFEST": str(self.root / "manifest.json"),
            "OC_MCP_INTENTS": str(self.root / "intents.json"),
            "OC_MCP_TEST_GUARD": "1",
            "OC_MCP_NO_RELOAD": "1",
        })
        return env

    def run_cli(self, *args: str, timeout: float = 60.0):
        proc = subprocess.Popen(
            [str(BIN), *args],
            cwd=str(self.home),
            env=self.env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.procs.append(proc)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            out, err = proc.communicate()
            self.fail("oc-mcp %s timed out after %.0fs" % (" ".join(args), timeout))
        return proc.returncode, out, err

    def write_claude(self, table: dict) -> Path:
        path = self.home / ".config" / "Claude" / "claude_desktop_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": table}, indent=2) + "\n")
        return path

    def write_opencode(self, table: dict) -> Path:
        path = self.home / ".config" / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcp": {"servers": table}}, indent=2) + "\n")
        return path

    def read_servers(self) -> dict:
        return json.loads(self.servers.read_text())


class VersionTest(CliTestCase):
    def test_version_is_release_version(self):
        rc, out, err = self.run_cli("--version")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), RELEASE_VERSION)

    def test_release_version_matches_packaging_metadata(self):
        pyproject = REPO / "pyproject.toml"
        metadata = pyproject.read_text()
        line = re.search(r'^\s*version\s*=\s*"([^"]+)"', metadata, re.M)
        if line is None:
            self.fail("pyproject.toml has no version")
        self.assertEqual(line.group(1), RELEASE_VERSION, "pyproject.toml drifted")
        package = json.loads((REPO / "package.json").read_text())
        self.assertEqual(package["version"], RELEASE_VERSION, "package.json drifted")
        init = (REPO / "ocmcp" / "__init__.py").read_text()
        literal = re.search(r'__version__\s*=\s*"([^"]+)"', init)
        if literal is None:
            self.fail("ocmcp/__init__.py has no __version__")
        self.assertEqual(literal.group(1), RELEASE_VERSION, "ocmcp/__init__.py drifted")


class ExportTest(CliTestCase):
    def test_export_claude_is_one_proxy_entry(self):
        rc, out, err = self.run_cli("export", "--to", "claude")
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertIsInstance(doc, dict)
        table = doc["mcpServers"]
        self.assertEqual(list(table), ["oc-mcp"], table)
        entry = table["oc-mcp"]
        self.assertIsInstance(entry["command"], list)
        self.assertIn("proxy", entry["command"], entry)

    def test_export_codex_is_toml_not_json(self):
        rc, out, err = self.run_cli("export", "--to", "codex")
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith("[mcp_servers.oc-mcp]"), out[:120])
        with self.assertRaises(json.JSONDecodeError):
            json.loads(out)
        self.assertIn('command = "oc-mcp"', out)
        self.assertIn('"proxy"', out)

    def test_export_claude_write_uses_detected_path_and_merges(self):
        path = self.write_claude({"other": {"command": ["/bin/true"]}})
        rc, out, err = self.run_cli("export", "--to", "claude", "--write")
        self.assertEqual(rc, 0, out + err)
        self.assertIn(str(path), out + err)
        doc = json.loads(path.read_text())
        self.assertEqual(sorted(doc["mcpServers"]), ["oc-mcp", "other"],
                         "export --write dropped an unrelated entry")
        self.assertIn("proxy", doc["mcpServers"]["oc-mcp"]["command"])
        self.assertEqual(doc["mcpServers"]["other"]["command"], ["/bin/true"])
        self.assertTrue(list(path.parent.glob("claude_desktop_config.json.bak-*")),
                        "export --write must back up the previous file")


class ClientsTest(CliTestCase):
    def test_clients_json_valid_and_typed(self):
        self.write_claude({
            "oc-mcp": {"command": ["oc-mcp", "proxy"]},
            "fs": {"command": ["/usr/bin/true"]},
        })
        cursor = self.home / ".cursor" / "mcp.json"
        cursor.parent.mkdir(parents=True, exist_ok=True)
        cursor.write_text(json.dumps(
            {"mcpServers": {"direct-only": {"command": ["/bin/echo"]}}}) + "\n")
        rc, out, err = self.run_cli("clients", "--json")
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        rows = doc["clients"]
        self.assertIsInstance(rows, list)
        by_name = {row["client"]: row for row in rows}
        self.assertIn("claude", by_name)
        self.assertIn("opencode", by_name)
        for row in rows:
            self.assertIsInstance(row["exists"], bool, row)
            self.assertIsInstance(row["proxy"], bool, row)
            self.assertIsInstance(row["direct"], list, row)
            self.assertTrue(row["path"] is None or isinstance(row["path"], str), row)
        claude = by_name["claude"]
        self.assertTrue(claude["exists"])
        self.assertTrue(claude["proxy"])
        self.assertEqual(claude["direct"], ["fs"])
        cursor_row = by_name["cursor"]
        self.assertTrue(cursor_row["exists"])
        self.assertFalse(cursor_row["proxy"], "direct-only client reported a proxy entry")
        self.assertEqual(cursor_row["direct"], ["direct-only"])
        self.assertFalse(by_name["opencode"]["exists"])


class ImportTest(CliTestCase):
    def test_import_json_without_write_changes_nothing(self):
        self.write_claude({"fs": {"command": ["/bin/echo", "STALE"]}})
        rc, out, err = self.run_cli("import", "--from", "claude", "--json")
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertEqual(list(doc), ["fs"], doc)
        self.assertEqual(doc["fs"]["command"], ["/bin/echo", "STALE"])
        self.assertIn("dry run", err)
        self.assertFalse(self.servers.exists(), "import without --write wrote a file")

    def test_import_write_keeps_unrelated_and_force_overwrites(self):
        self.write_claude({"fs": {"command": ["/bin/echo", "STALE"]}})
        rc, out, err = self.run_cli("import", "--from", "claude", "--json", "--write")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.servers.is_file(), out)
        self.assertEqual(self.read_servers()["fs"]["command"], ["/bin/echo", "STALE"])

        data = self.read_servers()
        data["keep"] = {"command": ["/bin/true"]}
        self.servers.write_text(json.dumps(data, indent=2) + "\n")

        self.write_claude({"fs": {"command": ["/bin/echo", "NEW"]}})
        rc, out, err = self.run_cli("import", "--from", "claude", "--json", "--write")
        self.assertEqual(rc, 0, err)
        merged = self.read_servers()
        self.assertEqual(merged["fs"]["command"], ["/bin/echo", "STALE"],
                         "without --force an existing name must be kept")
        self.assertIn("keep", merged, "an unrelated entry was dropped")

        rc, out, err = self.run_cli(
            "import", "--from", "claude", "--json", "--write", "--force"
        )
        self.assertEqual(rc, 0, err)
        forced = self.read_servers()
        self.assertEqual(forced["fs"]["command"], ["/bin/echo", "NEW"])
        self.assertIn("keep", forced, "--force must not drop unrelated entries")

    def test_import_from_opencode_json_parses_and_writes_nothing(self):
        self.write_opencode({
            "ctx7": {"type": "local", "command": ["npx", "-y", "ctx7"]},
            "remote": {"type": "remote", "url": "https://example.test/mcp"},
        })
        rc, out, err = self.run_cli("import", "--from", "opencode", "--json")
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertEqual(sorted(doc), ["ctx7", "remote"], doc)
        self.assertEqual(doc["ctx7"]["command"], ["npx", "-y", "ctx7"])
        self.assertEqual(doc["remote"]["url"], "https://example.test/mcp")
        self.assertIn("dry run", err)
        self.assertFalse(self.servers.exists(),
                         "import --from opencode without --write wrote a file")
        self.assertFalse((self.home / ".config" / "oc-mcp" / "servers.json").exists(),
                         "import without --write wrote the default servers.json")

    def test_import_from_opencode_write_merges_and_force_overwrites(self):
        # Spec row `import`: clients are "merged in CLIENT order" and an existing
        # name is kept unless --force. Refusing the second --write would break
        # `import` with no --from (two clients defining the same name).
        self.write_opencode({"ctx7": {"type": "local", "command": ["npx", "ctx7@1"]}})
        rc, out, err = self.run_cli("import", "--from", "opencode", "--json", "--write")
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(self.servers.is_file(), out)
        self.assertEqual(self.read_servers()["ctx7"]["command"], ["npx", "ctx7@1"])

        self.write_opencode({
            "ctx7": {"type": "local", "command": ["npx", "ctx7@2"]},
            "added": {"type": "local", "command": ["/bin/true"]},
        })
        rc, out, err = self.run_cli("import", "--from", "opencode", "--json", "--write")
        self.assertEqual(rc, 0, out + err)
        merged = self.read_servers()
        self.assertEqual(merged["ctx7"]["command"], ["npx", "ctx7@1"],
                         "without --force an existing name must be kept")
        self.assertEqual(merged["added"]["command"], ["/bin/true"])

        rc, out, err = self.run_cli(
            "import", "--from", "opencode", "--json", "--write", "--force")
        self.assertEqual(rc, 0, out + err)
        forced = self.read_servers()
        self.assertEqual(forced["ctx7"]["command"], ["npx", "ctx7@2"])
        self.assertEqual(forced["added"]["command"], ["/bin/true"])

    def test_import_write_refuses_a_foreign_document(self):
        self.write_opencode({"ctx7": {"type": "local", "command": ["npx", "ctx7"]}})
        self.servers.write_text(json.dumps(
            {"mcp": {"servers": {"x": {"command": ["/bin/true"]}}}}) + "\n")
        before = self.servers.read_text()
        rc, out, err = self.run_cli("import", "--from", "opencode", "--write")
        self.assertNotEqual(rc, 0, "an opencode.json target must be refused")
        self.assertEqual(rc, 2, out + err)
        self.assertIn("refusing to write an opencode.json", err)
        self.assertEqual(self.servers.read_text(), before,
                         "refused import still rewrote the target")


class ModeTest(CliTestCase):
    def test_mode_default_is_opencode(self):
        self.assertFalse(self.settings.exists())
        rc, out, err = self.run_cli("mode")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "opencode")

    def test_config_without_mode_key_behaves_as_opencode(self):
        # Backward compatibility: a pre-v5 settings file has no "mode" key.
        self.settings.write_text(json.dumps({"ttl_minutes": 5, "score_floor": 3}) + "\n")
        rc, out, err = self.run_cli("mode")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "opencode")
        self.assertNotIn("mode", json.loads(self.settings.read_text()),
                         "reading the mode must not write it")

    def test_mode_persists_without_destroying_keys(self):
        self.settings.write_text(json.dumps(
            {"ttl_minutes": 10, "always": ["fs"]}, indent=2) + "\n")
        rc, out, err = self.run_cli("mode", "proxy")
        self.assertEqual(rc, 0, err)
        data = json.loads(self.settings.read_text())
        self.assertEqual(data["mode"], "proxy")
        self.assertEqual(data["ttl_minutes"], 10)
        self.assertEqual(data["always"], ["fs"])

        rc, out, err = self.run_cli("mode")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "proxy")

        rc, out, err = self.run_cli("mode", "hybrid")
        self.assertEqual(rc, 0, err)
        data = json.loads(self.settings.read_text())
        self.assertEqual(data["mode"], "hybrid")
        self.assertEqual(data["ttl_minutes"], 10)
        self.assertEqual(data["always"], ["fs"])

        # opencode round-trip, last so the file ends in the default state.
        rc, out, err = self.run_cli("mode", "opencode")
        self.assertEqual(rc, 0, err)
        self.assertIn("deny rules", out)
        rc, out, err = self.run_cli("mode")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "opencode")
        data = json.loads(self.settings.read_text())
        self.assertEqual(data["mode"], "opencode")
        self.assertEqual(data["ttl_minutes"], 10)

    def test_mode_rejects_unknown_value(self):
        rc, out, err = self.run_cli("mode", "sideways")
        self.assertEqual(rc, 2, out + err)
        self.assertFalse(self.settings.exists(),
                         "a rejected mode must not create the settings file")


class DoctorV5Test(CliTestCase):
    def doctor(self) -> dict:
        rc, out, err = self.run_cli("doctor", "--json")
        self.assertEqual(rc, 0, "doctor rc=%d\n%s\n%s" % (rc, out, err))
        payload = json.loads(out)
        self.assertEqual(payload["blocking"], 0, payload["problems"])
        self.assertEqual(payload["problems"], [],
                         "v5 checks must be report-only, never problems")
        return payload

    def test_clean_home_rc_zero_and_no_v5_warnings(self):
        # Pre-Wave-3 baseline: an empty temp HOME has no problems, rc 0, and
        # neither v5 warning fires.
        payload = self.doctor()
        joined = "\n".join(payload["warnings"])
        self.assertNotIn("duplicate exposure", joined)
        self.assertNotIn("remote MCP", joined)

    def test_duplicate_exposure_and_remote_url_warnings(self):
        # One doctor run proves both report-only checks (each costs ~15 s here).
        self.write_claude({
            "oc-mcp": {"command": ["oc-mcp", "proxy"]},
            "fs": {"command": ["/usr/bin/true"]},
        })
        self.servers.write_text(json.dumps({
            "remote": {"url": "https://example.test/mcp"},
        }, indent=2) + "\n")
        payload = self.doctor()
        joined = "\n".join(payload["warnings"])
        self.assertIn("duplicate exposure", joined)
        self.assertIn("'fs'", joined)
        self.assertIn("claude_desktop_config.json", joined)
        self.assertIn("remote MCP not supported by proxy yet", joined)
        self.assertIn("'remote'", joined)
        self.assertIn("https://example.test/mcp", joined)


def main() -> int:
    if not BIN.is_file():
        sys.stderr.write("test: oc-mcp not found at %s (set OC_MCP_BIN)\n" % BIN)
        return 2
    result = unittest.main(exit=False, verbosity=2).result
    if not result.wasSuccessful():
        return 1
    print("OK %d" % result.testsRun)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
