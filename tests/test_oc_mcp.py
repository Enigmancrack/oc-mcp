#!/usr/bin/env python3
"""Real tests for ~/.local/bin/oc-mcp — suggest accuracy, stats, rule engine, CLI."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BIN = Path.home() / ".local/bin/oc-mcp"
SERVERS = ["enigma-memory", "context7", "scrapling", "seznam", "sandbox-mcp", "github",
           "postgame", "after-effects", "packet-tracer", "playwright", "mcp-shodan",
           "rust-anything"]


def load_module():
    loader = importlib.machinery.SourceFileLoader("ocmcp", str(BIN))
    spec = importlib.util.spec_from_loader("ocmcp", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


M = load_module()


def make_cfg(names=SERVERS, perms=None) -> dict:
    return {
        "mcp": {"servers": {n: {"type": "local", "command": ["true"]} for n in names}},
        "permissions": list(perms or []),
    }


class SuggestTests(unittest.TestCase):
    CASES = [
        ("udělej screenshot stránky v prohlížeči", "playwright"),
        ("vytvoř pull request na githubu", "github"),
        ("nakonfiguruj cisco router s vlan", "packet-tracer"),
        ("najdi otevřené porty na IP přes shodan", "mcp-shodan"),
        ("pošli e-mail do schránky", "seznam"),
        ("přepiš tenhle python skript do rustu", "rust-anything"),
        ("vyrob after effects kompozici s efektem", "after-effects"),
        ("analyzuj šachovou partii", "postgame"),
        ("scrape ten článek z webu", "scrapling"),
        ("otevři stránku a vyfoť ji", "playwright"),
        ("commitni změny a otevři issue", "github"),
        ("přidej VLAN na switch", "packet-tracer"),
    ]

    def test_top1_accuracy(self):
        misses = []
        for text, want in self.CASES:
            picks = M.suggest(text)
            got = picks[0][0] if picks else None
            if got != want:
                misses.append((text, want, picks))
        self.assertEqual(misses, [], f"misses: {misses}")
        accuracy = 100.0 * (len(self.CASES) - len(misses)) / len(self.CASES)
        print(f"\nsuggest accuracy: {accuracy:.0f} % ({len(self.CASES) - len(misses)}/{len(self.CASES)})")

    def test_empty_query(self):
        self.assertEqual(M.suggest(""), [])
        self.assertEqual(M.suggest("qwertyuiop"), [])

    def test_diacritics(self):
        self.assertEqual(M.suggest("prohlížeč")[0][0], "playwright")
        self.assertEqual(M.suggest("šachová partie")[0][0], "postgame")


class RuleEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.live = base / "opencode.json"
        self.manifest = base / "manifest.json"
        self.live.write_text(json.dumps(make_cfg()))
        self.manifest.write_text(json.dumps({"config": make_cfg()}))
        M.CONFIG, M.MANIFEST = self.live, self.manifest
        M.BACKUP = base / "backup"
        M.reload_engine = lambda skip: None

    def tearDown(self):
        self.tmp.cleanup()

    def live_data(self) -> dict:
        return json.loads(self.live.read_text())

    def manifest_data(self) -> dict:
        return json.loads(self.manifest.read_text())

    def test_auto_hides_lazy_keeps_core(self):
        M.apply_cfg([n for n in SERVERS if n not in M.CORE], True, False, True, True)
        data = self.live_data()
        rules = data["permissions"]
        self.assertEqual(len([r for r in rules if r["effect"] == "deny"]), 9)
        for core in M.CORE:
            self.assertFalse(M.is_denied(rules, core))
        for lazy in ("github", "playwright", "packet-tracer"):
            self.assertTrue(M.is_denied(rules, lazy))

    def test_manifest_mirrors_live(self):
        M.apply_cfg(["github"], True, False, True, True)
        mcfg = self.manifest_data()["config"]
        self.assertTrue(M.is_denied(mcfg["permissions"], "github"))
        self.assertTrue(M.is_denied(self.live_data()["permissions"], "github"))

    def test_on_removes_rule(self):
        M.apply_cfg(["github"], True, False, True, True)
        M.apply_cfg(["github"], False, False, True, True)
        self.assertFalse(M.is_denied(self.live_data()["permissions"], "github"))
        self.assertFalse(M.is_denied(self.manifest_data()["config"]["permissions"], "github"))

    def test_on_strips_disabled(self):
        data = self.live_data()
        data["mcp"]["servers"]["github"]["disabled"] = True
        self.live.write_text(json.dumps(data))
        M.apply_cfg(["github"], False, False, True, True)
        self.assertNotIn("disabled", self.live_data()["mcp"]["servers"]["github"])

    def test_off_keeps_connected(self):
        M.apply_cfg(["github"], True, False, True, True)
        self.assertNotIn("disabled", self.live_data()["mcp"]["servers"]["github"])

    def test_disconnect_sets_disabled(self):
        M.apply_cfg(["github"], True, True, True, True)
        self.assertTrue(self.live_data()["mcp"]["servers"]["github"]["disabled"])

    def test_core_protection(self):
        with self.assertRaises(SystemExit):
            M.apply_cfg(["context7"], True, False, True, True)

    def test_unknown_server(self):
        with self.assertRaises(SystemExit):
            M.apply_cfg(["no-such-server"], True, False, True, True)

    def test_idempotent(self):
        M.apply_cfg(["github"], True, False, True, True)
        first = self.live.read_text()
        M.apply_cfg(["github"], True, False, True, True)
        self.assertEqual(first, self.live.read_text())

    def test_no_partial_write_on_error(self):
        before = self.live.read_text()
        with self.assertRaises(SystemExit):
            M.apply_cfg(["github", "nope"], True, False, True, True)
        self.assertEqual(before, self.live.read_text())


class StatsTests(unittest.TestCase):
    def test_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log"
            from datetime import datetime
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            log.write_text(
                f"{now} show github\n{now} hide github\n{now} show playwright\n"
                f"{now} show github; hide playwright\n"
            )
            old_log = M.LOG
            M.LOG = log
            try:
                import io
                from contextlib import redirect_stdout
                buf = io.StringIO()
                with redirect_stdout(buf):
                    M.cmd_stats(days=7)
                out = buf.getvalue()
                self.assertIn("github", out)
                self.assertIn("playwright", out)
                self.assertIn("celkem 3", out)
            finally:
                M.LOG = old_log


class CliTests(unittest.TestCase):
    def run_cli(self, *args, env_extra=None):
        env = dict(os.environ, OC_MCP_NO_RELOAD="1")
        env.update(env_extra or {})
        return subprocess.run([str(BIN), *args], capture_output=True, text=True, env=env, timeout=60)

    def test_list_short(self):
        res = self.run_cli("list", "--short")
        self.assertEqual(res.returncode, 0)
        self.assertIn("active:", res.stdout)
        self.assertIn("off:", res.stdout)

    def test_suggest_requires_query(self):
        res = self.run_cli("suggest")
        self.assertEqual(res.returncode, 2)
        self.assertIn("usage", res.stderr)

    def test_unknown_command(self):
        res = self.run_cli("frobnicate")
        self.assertEqual(res.returncode, 2)

    def test_policy_lists_core(self):
        res = self.run_cli("policy")
        self.assertEqual(res.returncode, 0)
        for core in M.CORE:
            self.assertIn(core, res.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
