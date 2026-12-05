#!/usr/bin/env python3
"""Acceptance tests for oc-mcp v2 (repo oc-mcp, CONTRACT.md).

Covered: suggest accuracy 12/12 + diacritics, rule engine, flock + atomic writes,
expiry.json + reap + prune, doctor --json (pending ok vs orphan/corrupt rc=1),
status --json, help/ttl/removed-command exit codes, concurrency.

Every CLI run sets OC_MCP_NO_RELOAD=1 and points --config/--manifest/--state-dir at a
fresh mkdtemp, so nothing under ~/.config or ~/.local is read-modified-written.
Set OC_MCP_BIN to test a different oc-mcp build.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# Refuse to write the operator's real config from any test subprocess.
os.environ["OC_MCP_TEST_GUARD"] = "1"

BIN = Path(os.environ.get("OC_MCP_BIN") or REPO / "oc-mcp").resolve()
SERVERS = ["enigma-memory", "context7", "scrapling", "seznam", "sandbox-mcp", "github",
           "postgame", "after-effects", "packet-tracer", "playwright", "mcp-shodan",
           "rust-anything"]
INTENTS = REPO / "intents" / "cs-en.json"
FAKE_OPCODE = """#!/bin/sh
if [ "$1" = "mcp" ] && [ "$2" = "list" ]; then
  for s in %s; do
    if [ "$s" = "github" ] && [ "${FAKE_GITHUB_FAIL:-0}" = "1" ]; then
      echo "github failed"
    else
      echo "$s connected"
    fi
  done
  exit 0
fi
if [ "$1" = "reload" ]; then
  exit 0
fi
exit 0
""" % " ".join(SERVERS)
FAKE_SYSTEMCTL = "#!/bin/sh\nexit ${FAKE_SYSTEMCTL_RC:-0}\n"

if not BIN.is_file():
    sys.stderr.write(f"test: oc-mcp not found at {BIN} (set OC_MCP_BIN)\n")
    raise SystemExit(2)


def load_module(path: Path = BIN):
    loader = importlib.machinery.SourceFileLoader("ocmcp", str(path))
    spec = importlib.util.spec_from_loader("ocmcp", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


M = load_module()

_GLOBALS = ("CONFIG", "MANIFEST", "STATE", "BACKUP", "LOG", "EXPIRY", "LOCK", "INTENTS", "SETTINGS")
_ORIG = {name: getattr(M, name) for name in _GLOBALS}
_ORIG_LIVE_STATE = M.live_state
_ORIG_RELOAD = M.reload_engine


def make_cfg(names=SERVERS, perms=None) -> dict:
    return {
        "mcp": {"servers": {n: {"type": "local", "command": ["true"]} for n in names}},
        "permissions": list(perms or []),
    }


def write_pair(live: Path, manifest: Path, cfg: dict | None = None) -> None:
    cfg = cfg if cfg is not None else make_cfg()
    live.write_text(json.dumps(cfg, indent=2) + "\n")
    manifest.write_text(json.dumps({"config": cfg}, indent=2) + "\n")


CORE_SERVERS = ["enigma-memory", "context7", "scrapling"]


class ModuleBase(unittest.TestCase):
    """Points every module global at a throwaway dir and neutralises the engine."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.base = base
        self.live = base / "opencode.json"
        self.manifest = base / "manifest.json"
        self.state = base / "state"
        self.backup = self.state / "backup"
        write_pair(self.live, self.manifest)
        for name, value in {
            "CONFIG": self.live, "MANIFEST": self.manifest, "STATE": self.state,
            "BACKUP": self.backup, "LOG": self.state / "log",
            "EXPIRY": self.state / "expiry.json", "LOCK": self.state / "lock",
            "SETTINGS": self.base / "oc-mcp-config.json",
        }.items():
            if name == "SETTINGS":
                Path(value).write_text(json.dumps({"always": CORE_SERVERS}))
            setattr(M, name, value)
        setattr(M, "live_state", lambda timeout=15.0: {n: "connected" for n in SERVERS})
        setattr(M, "reload_engine", lambda skip: None)
        os.environ["OC_MCP_REAPER_UNIT"] = str(base / "no-reaper.timer")

    def tearDown(self):
        for name in _GLOBALS:
            setattr(M, name, _ORIG[name])
        setattr(M, "live_state", _ORIG_LIVE_STATE)
        setattr(M, "reload_engine", _ORIG_RELOAD)
        os.environ.pop("OC_MCP_REAPER_UNIT", None)
        self.tmp.cleanup()

    # helpers -------------------------------------------------------------
    def live_data(self) -> dict:
        return json.loads(self.live.read_text())

    def manifest_data(self) -> dict:
        return json.loads(self.manifest.read_text())

    def expiry_data(self) -> dict:
        return json.loads((self.state / "expiry.json").read_text())


class SuggestTests(ModuleBase):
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

    def setUp(self):
        self._intents = M.INTENTS

    def tearDown(self):
        setattr(M, "INTENTS", self._intents)

    def _accuracy(self) -> list:
        misses = []
        for text, want in self.CASES:
            picks = M.suggest(text)
            got = picks[0][0] if picks else None
            if got != want:
                misses.append((text, want, picks))
        return misses

    def test_top1_accuracy_shipped_intents(self):
        """CONTRACT: 12/12 top-1 against the shipped mcp-intents.json."""
        setattr(M, "INTENTS", INTENTS)
        misses = self._accuracy()
        self.assertEqual(misses, [], f"misses: {misses}")
        print(f"\nsuggest accuracy: {100.0 * (len(self.CASES) - len(misses)) / len(self.CASES):.0f} %"
              f" ({len(self.CASES) - len(misses)}/{len(self.CASES)})")

    def test_generic_match_without_intents(self):
        """No intent map: server and tool names alone must still match."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "opencode.json"
            cfg.write_text(json.dumps(
                {"mcp": {"servers": {"github": {"type": "local", "command": ["true"]}}}}))
            # Never rely on the ambient M.CONFIG: it may point at the operator's
            # real ~/.config/opencode/opencode.json outside this temp dir.
            assert str(cfg).startswith(tmp), cfg
            saved_cfg, saved_intents = M.CONFIG, M.INTENTS
            M.CONFIG = cfg
            M.INTENTS = Path(tmp) / "absent-intents.json"
            try:
                self.assertEqual(M.suggest("otevri github a issue")[0][0], "github")
                self.assertEqual(M.suggest("git checkout"), [])
            finally:
                M.CONFIG, M.INTENTS = saved_cfg, saved_intents

    def test_empty_query(self):
        setattr(M, "INTENTS", INTENTS)
        self.assertEqual(M.suggest(""), [])
        self.assertEqual(M.suggest("qwertyuiop"), [])

    def test_diacritics(self):
        setattr(M, "INTENTS", INTENTS)
        self.assertEqual(M.suggest("prohlížeč")[0][0], "playwright")
        self.assertEqual(M.suggest("šachová partie")[0][0], "postgame")
        self.assertEqual(M.suggest("PŘÍLOHA: šachová partie")[0][0], "postgame")


class RuleEngineTests(ModuleBase):
    def test_auto_hides_lazy_keeps_core(self):
        M.apply_cfg([n for n in SERVERS if n not in M.core()], True, False, True, True)
        rules = self.live_data()["permissions"]
        self.assertEqual(len([r for r in rules if r["effect"] == "deny"]), 9)
        for core in M.core():
            self.assertFalse(M.is_denied(rules, core))
        for lazy in ("github", "playwright", "packet-tracer"):
            self.assertTrue(M.is_denied(rules, lazy))

    def test_manifest_mirrors_live(self):
        M.apply_cfg(["github"], True, False, True, True)
        mcfg = self.manifest_data()["config"]
        self.assertTrue(M.is_denied(mcfg["permissions"], "github"))
        self.assertTrue(M.is_denied(self.live_data()["permissions"], "github"))
        self.assertEqual(mcfg["permissions"], self.live_data()["permissions"])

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

    def test_off_stops_server(self):
        M.apply_cfg(["github"], True, False, True, True)
        self.assertTrue(self.live_data()["mcp"]["servers"]["github"]["disabled"])

    def test_off_keep_running_stays_connected(self):
        M.apply_cfg(["github"], True, True, True, True)
        self.assertNotIn("disabled", self.live_data()["mcp"]["servers"]["github"])

    def test_foreign_rules_preserved(self):
        data = self.live_data()
        foreign = {"action": "bash", "resource": "*", "effect": "deny"}
        data["permissions"] = [foreign]
        self.live.write_text(json.dumps(data))
        M.apply_cfg(["github"], True, False, True, True)
        self.assertEqual(self.live_data()["permissions"][0], foreign)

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
        self.assertEqual(list(self.state.glob("*.tmp")), [])

    def test_on_writes_expiry_json(self):
        deadline = int(time.time()) + 1800
        M.apply_cfg(["github"], False, False, True, True, expiry={"github": deadline})
        self.assertTrue((self.state / "expiry.json").exists())
        self.assertEqual(self.expiry_data(), {"github": deadline})

    def test_reap_hides_expired_and_is_idempotent(self):
        M.apply_cfg(["github"], False, False, True, True,
                    expiry={"github": int(time.time()) - 5})
        self.assertEqual(M.cmd_reap(True, True), 0)
        self.assertTrue(M.is_denied(self.live_data()["permissions"], "github"))
        self.assertTrue(M.is_denied(self.manifest_data()["config"]["permissions"], "github"))
        self.assertEqual(self.expiry_data(), {})
        before = self.live.read_text()
        self.assertEqual(M.cmd_reap(True, True), 0)
        self.assertEqual(before, self.live.read_text())
        self.assertEqual(self.expiry_data(), {})

    def test_reap_keeps_pending(self):
        deadline = int(time.time()) + 600
        M.apply_cfg(["github"], False, False, True, True, expiry={"github": deadline})
        self.assertEqual(M.cmd_reap(True, True), 0)
        self.assertFalse(M.is_denied(self.live_data()["permissions"], "github"))
        self.assertEqual(self.expiry_data(), {"github": deadline})

    def test_lock_busy_exits_3(self):
        with M.state_lock(attempts=2, delay=0.01):
            with self.assertRaises(SystemExit) as caught:
                with M.state_lock(attempts=2, delay=0.01):
                    pass
        self.assertEqual(caught.exception.code, 3)

    def test_prune_rotates_log(self):
        self.state.mkdir(parents=True, exist_ok=True)
        M.LOG.write_bytes(b"x" * (1024 * 1024 + 10))
        self.assertEqual(M.cmd_prune(True), 0)
        rotated = self.state / "log.1"
        self.assertTrue(rotated.exists())
        self.assertGreater(rotated.stat().st_size, 1024 * 1024)
        # prune logs its own action, so LOG may be recreated — but it must be a fresh
        # small log, never the old oversized one.
        fresh = M.LOG.stat().st_size if M.LOG.exists() else 0
        self.assertLess(fresh, 4096)


class StatsTests(ModuleBase):
    def test_counts(self):
        self.state.mkdir(parents=True, exist_ok=True)
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        M.LOG.write_text(
            f"{now} show github\n{now} hide github\n{now} show playwright\n"
            f"{now} show github; hide playwright\n"
        )
        from contextlib import redirect_stdout
        import io
        buf = io.StringIO()
        with redirect_stdout(buf):
            M.cmd_stats(days=7)
        out = buf.getvalue()
        self.assertIn("github", out)
        self.assertIn("playwright", out)
        self.assertIn("celkem 3", out)


class CliBase(unittest.TestCase):
    """Subprocess tests: real CLI, fake `opencode` on PATH, temp dirs only."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="ocmcp-cli-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=self.root))
        self.live = self.base / "opencode.json"
        self.manifest = self.base / "manifest.json"
        self.state = self.base / "state"
        write_pair(self.live, self.manifest)
        fake = self.base / "bin"
        fake.mkdir()
        (fake / "opencode").write_text(FAKE_OPCODE)
        (fake / "opencode").chmod(0o755)
        (fake / "systemctl").write_text(FAKE_SYSTEMCTL)
        (fake / "systemctl").chmod(0o755)
        (self.base / "oc-mcp-config.json").write_text(
            json.dumps({"always": CORE_SERVERS}))
        env = dict(os.environ)
        env.update({
            "OC_MCP_NO_RELOAD": "1",
            "OC_MCP_CONFIG": str(self.live),
            "OC_MCP_MANIFEST": str(self.manifest),
            "OC_MCP_STATE": str(self.state),
            "OC_MCP_INTENTS": str(INTENTS),
            "OC_MCP_SETTINGS": str(self.base / "oc-mcp-config.json"),
            "OC_MCP_REAPER_UNIT": str(self.base / "no-reaper.timer"),
            "PATH": f"{fake}{os.pathsep}{env.get('PATH', '')}",
        })
        for junk in ("FAKE_GITHUB_FAIL", "FAKE_SYSTEMCTL_RC"):
            env.pop(junk, None)
        self.env = env

    def run_cli(self, *args, env_extra=None):
        env = dict(self.env)
        env.update(env_extra or {})
        return subprocess.run([sys.executable, str(BIN), *args],
                              capture_output=True, text=True, env=env, timeout=120)

    def assert_json(self, res, expect_rc=0):
        self.assertEqual(res.returncode, expect_rc, res.stderr)
        try:
            return json.loads(res.stdout)
        except json.JSONDecodeError:
            self.fail(f"not JSON (rc={res.returncode}): {res.stdout[:400]!r}")


class CliSurfaceTests(CliBase):
    def test_help_rc0(self):
        res = self.run_cli("help")
        self.assertEqual(res.returncode, 0)
        self.assertIn("usage", res.stdout)

    def test_help_topic_rc0(self):
        res = self.run_cli("help", "list")
        self.assertEqual(res.returncode, 0)
        self.assertIn("--short", res.stdout)

    def test_help_unknown_topic_rc2(self):
        res = self.run_cli("help", "frobnicate")
        self.assertEqual(res.returncode, 2)
        self.assertIn("unknown command", res.stderr)

    def test_connect_removed_rc2(self):
        res = self.run_cli("connect", "github")
        self.assertEqual(res.returncode, 2)
        self.assertIn("hint", res.stderr)
        self.assertIn("on", res.stderr)

    def test_disconnect_removed_rc2(self):
        res = self.run_cli("disconnect", "github")
        self.assertEqual(res.returncode, 2)
        self.assertIn("hint", res.stderr)
        self.assertIn("off", res.stderr)

    def test_ttl_rejected_outside_on(self):
        for argv in (("list", "--ttl", "5m"), ("doctor", "--ttl", "5m"),
                     ("status", "--ttl", "5m"), ("reap", "--ttl", "5m")):
            with self.subTest(argv=argv):
                res = self.run_cli(*argv)
                self.assertEqual(res.returncode, 2, f"{argv} -> {res.stdout} {res.stderr}")

    def test_on_without_name_rc2(self):
        res = self.run_cli("on", "--ttl", "5m")
        self.assertEqual(res.returncode, 2)
        self.assertIn("usage", (res.stdout + res.stderr).lower())

    def test_suggest_requires_query_rc2(self):
        res = self.run_cli("suggest")
        self.assertEqual(res.returncode, 2)
        self.assertIn("usage", res.stderr)

    def test_unknown_command_rc2(self):
        self.assertEqual(self.run_cli("frobnicate").returncode, 2)

    def test_policy_lists_core(self):
        res = self.run_cli("policy")
        self.assertEqual(res.returncode, 0)
        for core in M.core():
            self.assertIn(core, res.stdout)

    def test_list_short(self):
        res = self.run_cli("list", "--short")
        self.assertEqual(res.returncode, 0)
        self.assertIn("active:", res.stdout)
        self.assertIn("off:", res.stdout)

    def test_list_json(self):
        data = self.assert_json(self.run_cli("list", "--json"))
        self.assertEqual(data["core"], sorted(CORE_SERVERS))
        rows = {row["name"]: row for row in data["servers"]}
        self.assertEqual(len(rows), len(SERVERS))
        self.assertEqual(rows["github"]["state"], "active")
        self.assertEqual(rows["github"]["policy"], "lazy")
        self.assertEqual(rows["context7"]["policy"], "core")

    def test_suggest_json_diacritics(self):
        data = self.assert_json(self.run_cli("suggest", "prohlížeč", "--json", "--top", "1"))
        self.assertEqual(data["suggestions"][0]["server"], "playwright")
        self.assertGreaterEqual(data["suggestions"][0]["score"], 1)


class CliStateTests(CliBase):
    def test_status_json(self):
        data = self.assert_json(self.run_cli("status", "--json"))
        self.assertEqual(data["version"], M.VERSION)
        self.assertEqual(data["servers"], len(SERVERS))
        self.assertEqual(data["active"], len(SERVERS))
        self.assertEqual(data["hidden"], 0)
        self.assertIn("expiry", data)
        self.assertEqual(data["expiry"], [])

    def test_on_ttl_writes_expiry_and_status_reports_it(self):
        res = self.run_cli("on", "github", "--ttl", "30s")
        self.assertEqual(res.returncode, 0, res.stderr)
        expiry = json.loads((self.state / "expiry.json").read_text())
        self.assertIn("github", expiry)
        self.assertAlmostEqual(expiry["github"] - time.time(), 30, delta=10)
        data = self.assert_json(self.run_cli("status", "--json"))
        rows = {row["server"]: row for row in data["expiry"]}
        self.assertEqual(rows["github"]["state"], "active")

    def test_default_ttl_is_30m(self):
        self.assertEqual(self.run_cli("on", "github").returncode, 0)
        expiry = json.loads((self.state / "expiry.json").read_text())
        self.assertAlmostEqual(expiry["github"] - time.time(), 1800, delta=60)

    def test_off_cancels_expiry(self):
        self.assertEqual(self.run_cli("on", "github", "--ttl", "5m").returncode, 0)
        self.assertEqual(self.run_cli("off", "github").returncode, 0)
        self.assertEqual(json.loads((self.state / "expiry.json").read_text()), {})
        rules = json.loads(self.live.read_text())["permissions"]
        self.assertTrue(M.is_denied(rules, "github"))

    def test_reap_cli(self):
        self.assertEqual(self.run_cli("on", "github", "--ttl", "30s").returncode, 0)
        expiry = json.loads((self.state / "expiry.json").read_text())
        (self.state / "expiry.json").write_text(
            json.dumps({k: int(time.time()) - 10 for k in expiry})
        )
        res = self.run_cli("reap")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("hide github", res.stdout)
        self.assertTrue(M.is_denied(json.loads(self.live.read_text())["permissions"], "github"))
        self.assertEqual(json.loads((self.state / "expiry.json").read_text()), {})
        again = self.run_cli("reap")
        self.assertEqual(again.returncode, 0)
        self.assertIn("nothing to reap", again.stdout)

    def test_stats_json(self):
        self.state.mkdir(parents=True, exist_ok=True)
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        (self.state / "log").write_text(f"{now} show github; hide playwright\n")
        data = self.assert_json(self.run_cli("stats", "--json"))
        self.assertEqual(data["total"], 1)
        rows = {row["server"]: row for row in data["servers"]}
        self.assertEqual(rows["github"]["on"], 1)
        self.assertEqual(rows["playwright"]["off"], 1)

    def test_concurrent_invocations_do_not_corrupt_state(self):
        procs = []
        for i in range(12):
            argv = ["on", "github", "--ttl", "30m"] if i % 2 == 0 else ["off", "github"]
            procs.append(subprocess.Popen(
                [sys.executable, str(BIN), *argv],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
            ))
        procs.append(subprocess.Popen(
            [sys.executable, str(BIN), "reap"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
        ))
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, f"rc={proc.returncode} err={err}")
        live = json.loads(self.live.read_text())
        manifest = json.loads(self.manifest.read_text())["config"]
        self.assertIsInstance(live.get("permissions"), list)
        self.assertEqual(live["permissions"], manifest["permissions"],
                         "live and manifest permissions drifted under concurrency")
        expiry = json.loads((self.state / "expiry.json").read_text())
        for name, value in expiry.items():
            self.assertIn(name, SERVERS)
            self.assertIsInstance(value, int)
        leftovers = list(self.base.rglob("*.tmp"))
        self.assertEqual(leftovers, [], f"partial writes left behind: {leftovers}")

    def test_lock_busy_rc3(self):
        import fcntl
        self.state.mkdir(parents=True, exist_ok=True)
        handle = open(self.state / "lock", "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            start = time.monotonic()
            res = self.run_cli("on", "github")
            elapsed = time.monotonic() - start
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        self.assertEqual(res.returncode, 3, res.stderr)
        self.assertIn("lock busy", res.stderr)
        self.assertGreaterEqual(elapsed, 4.5, "retry window shorter than 50 x 100 ms")


class DoctorTests(CliBase):
    def _expiry(self, payload: dict) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "expiry.json").write_text(json.dumps(payload))

    def test_pending_expiry_is_not_a_problem(self):
        self._expiry({"github": int(time.time()) + 1800})
        data = self.assert_json(self.run_cli("doctor", "--json"), expect_rc=0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])
        self.assertEqual(len(data["pending"]), 1)
        self.assertEqual(data["pending"][0]["server"], "github")

    def test_expired_still_active_rc1(self):
        self._expiry({"github": int(time.time()) - 400})
        data = self.assert_json(self.run_cli("doctor", "--json"), expect_rc=1)
        self.assertFalse(data["ok"])
        self.assertTrue(any("still active" in p for p in data["problems"]), data["problems"])

    def test_expired_within_grace_is_not_a_problem(self):
        self._expiry({"github": int(time.time()) - 60})
        data = self.assert_json(self.run_cli("doctor", "--json"), expect_rc=0)
        self.assertEqual(data["problems"], [])

    def test_corrupt_config_rc1(self):
        self.live.write_text("{bad json")
        data = self.assert_json(self.run_cli("doctor", "--json"), expect_rc=1)
        self.assertTrue(any("corrupt JSON" in p for p in data["problems"]), data["problems"])

    def test_corrupt_expiry_rc1(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "expiry.json").write_text("{bad json")
        data = self.assert_json(self.run_cli("doctor", "--json"), expect_rc=1)
        self.assertTrue(any("corrupt JSON" in p for p in data["problems"]), data["problems"])

    def test_permission_drift_rc1(self):
        manifest = json.loads(self.manifest.read_text())
        live = json.loads(self.live.read_text())
        live["permissions"] = [{"action": "github_*", "resource": "*", "effect": "deny"}]
        self.live.write_text(json.dumps(live))
        self.manifest.write_text(json.dumps(manifest))
        data = self.assert_json(self.run_cli("doctor", "--json"), expect_rc=1)
        self.assertTrue(any("drift" in p for p in data["problems"]), data["problems"])

    def test_connection_failed_rc1(self):
        data = self.assert_json(
            self.run_cli("doctor", "--json", env_extra={"FAKE_GITHUB_FAIL": "1"}),
            expect_rc=1,
        )
        self.assertTrue(any("connection failed" in p for p in data["problems"]), data["problems"])

    def test_reaper_present_but_disabled_rc1(self):
        unit = self.base / "oc-mcp-reaper.timer"
        unit.write_text("[Unit]\n")
        data = self.assert_json(
            self.run_cli("doctor", "--json",
                         env_extra={"OC_MCP_REAPER_UNIT": str(unit), "FAKE_SYSTEMCTL_RC": "1"}),
            expect_rc=1,
        )
        self.assertTrue(any("reaper" in p for p in data["problems"]), data["problems"])

    def test_reaper_enabled_rc0(self):
        unit = self.base / "oc-mcp-reaper.timer"
        unit.write_text("[Unit]\n")
        data = self.assert_json(
            self.run_cli("doctor", "--json",
                         env_extra={"OC_MCP_REAPER_UNIT": str(unit), "FAKE_SYSTEMCTL_RC": "0"}),
            expect_rc=0,
        )
        self.assertEqual(data["problems"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
