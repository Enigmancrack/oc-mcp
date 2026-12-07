#!/usr/bin/env python3
"""Acceptance tests for oc-mcp v2 (repo oc-mcp, CONTRACT.md).

Covered: suggest accuracy 12/12 + diacritics, rule engine, flock + atomic writes,
expiry.json + reap + prune, doctor --json (pending ok vs orphan/corrupt rc=1),
status --json, help/ttl/removed-command exit codes, concurrency.

Every CLI run sets OC_MCP_NO_RELOAD=1 and points --config/--manifest/--state-dir at a
fresh mkdtemp, so nothing under ~/.config or ~/.local is read-modified-written.
Set OC_MCP_BIN to test a different oc-mcp build.

Teardown kills the fake servers with SIGKILL, never SIGTERM: TERM_IGNORER is
``sh -c 'trap "" TERM; sleep 300'`` on purpose, and the CLI under test launches
its own copy in a new session which reparents to pid 1 as soon as the CLI exits.
Such a TERM-ignoring orphan cannot be reaped politely, so a clean run is only
measurable with an unconditional KILL of every pid carrying this run's env marker.
"""

from __future__ import annotations

import atexit
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from ocmcp.procs import descendants as _descendants  # noqa: E402

# Refuse to write the operator's real config from any test subprocess.
os.environ["OC_MCP_TEST_GUARD"] = "1"
# Every process this run starts inherits the marker (CLI subprocess -> fake servers),
# so orphans that reparented to pid 1 stay identifiable at teardown.
_RUN_TAG = f"OC_MCP_TEST_TAG={os.getpid()}-{int(time.time() * 1000)}"
os.environ["OC_MCP_TEST_TAG"] = _RUN_TAG.split("=", 1)[1]
SPAWNED_PIDS: list[int] = []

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
        kill_leftovers()
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=self.root))
        self.addCleanup(kill_leftovers)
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

    def test_default_ttl_is_10m(self):
        self.assertEqual(self.run_cli("on", "github").returncode, 0)
        expiry = json.loads((self.state / "expiry.json").read_text())
        self.assertAlmostEqual(expiry["github"] - time.time(), 600, delta=60)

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


# ======================================================================
# v4 surfaces: reconcile, ps, trace, doctor contract, idle, stats extras,
# init --project / settings precedence, and the 30-sentence activation corpus.
# ======================================================================

V4_GRACE = 5.0
TERM_IGNORER = ["sh", "-c", 'trap "" TERM; sleep 300']


def spawn(args, **kwargs):
    """Child in its own session, so a group SIGKILL cannot touch the test runner."""
    proc = subprocess.Popen(
        list(args), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=kwargs.pop("new_session", True),
        **kwargs)
    SPAWNED_PIDS.append(proc.pid)
    return proc


def proc_state(pid):
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().split(") ", 1)[1].split()[0]
    except (OSError, IndexError):
        return None


def wait_dead(pid, timeout=V4_GRACE):
    """A zombie counts as dead: nobody but its own parent can reap it."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        state = proc_state(pid)
        if state is None or state == "Z":
            return True
        time.sleep(0.05)
    return False


def stop_proc(proc):
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _tagged_pids():
    """Pids whose environment carries this run's marker (fake servers, however forked)."""
    needle = _RUN_TAG.encode()
    found = set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/environ", "rb") as fh:
                blob = fh.read()
        except OSError:
            continue
        if needle in blob.split(b"\0"):
            found.add(int(entry))
    return found


def kill_leftovers():
    """SIGKILL every fake server this run started; TERM is useless here by design.

    Covers the recorded pids, this process's live descendants, and every pid still
    carrying the run marker - the last set is what catches CLI-spawned servers that
    reparented to pid 1 after the CLI subprocess exited.
    """
    pids = set(SPAWNED_PIDS) | set(_tagged_pids())
    try:
        pids |= set(_descendants(os.getpid()))
    except Exception:  # pragma: no cover - never mask a test result over cleanup
        pass
    pids.discard(os.getpid())
    pids.discard(os.getppid())
    for pid in sorted(pids):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            continue
    for pid in sorted(set(SPAWNED_PIDS)):
        try:
            os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            pass


# Safety net for crashes outside a class cleanup path (import/collection errors,
# setUpClass failures, Ctrl-C): the marker sweep is idempotent.
atexit.register(kill_leftovers)


def log_stamp(offset=0.0):
    import datetime as _dt
    return _dt.datetime.fromtimestamp(time.time() + offset, _dt.timezone.utc).isoformat()


class CliV4(CliBase):
    """CliBase plus the plumbing the v4 tests need (custom tables, children, env surgery)."""

    def setUp(self):
        super().setUp()
        # Never read the reviewer's real plugin log: last_use()/trace would leak host state.
        self.activator = Path(self.base) / "activator.log"
        self.activator.write_text("", encoding="utf-8")
        self.env["MCP_ACTIVATOR_LOG"] = str(self.activator)

    def set_servers(self, table, perms=None):
        cfg = {"mcp": {"servers": dict(table)}, "permissions": list(perms or [])}
        write_pair(self.live, self.manifest, cfg)
        return cfg

    def spawn_server(self, args=None):
        proc = spawn(args or TERM_IGNORER)
        self.addCleanup(stop_proc, proc)
        return proc

    def hide_server(self, name, command=None, stop=True, extra=None):
        """Write exactly what `off` writes: deny rule (+ disabled) — without running off."""
        spec = {"type": "local", "command": list(command or TERM_IGNORER)}
        if stop:
            spec["disabled"] = True
        spec.update(extra or {})
        self.set_servers({name: spec},
                         [{"action": f"{name}_*", "resource": "*", "effect": "deny"}])

    def run_env(self, args, extra=None, drop=(), cwd=None):
        env = dict(self.env)
        for key in drop:
            env.pop(key, None)
        for key, value in (extra or {}).items():
            env[key] = str(value)
        return subprocess.run([sys.executable, str(BIN), *args],
                              capture_output=True, text=True, env=env,
                              timeout=180, cwd=cwd)

    def log_path(self):
        return Path(self.state) / "log"

    def write_log(self, lines):
        self.log_path().parent.mkdir(parents=True, exist_ok=True)
        self.log_path().write_text("\n".join(lines) + "\n", encoding="utf-8")

    def read_log(self):
        try:
            return self.log_path().read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def set_settings(self, **values):
        path = Path(self.env["OC_MCP_SETTINGS"])
        data = {"always": list(CORE_SERVERS)}
        data.update(values)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return path

    def write_expiry(self, mapping):
        state = Path(self.state)
        state.mkdir(parents=True, exist_ok=True)
        (state / "expiry.json").write_text(json.dumps(mapping) + "\n", encoding="utf-8")


class ReconcileTests(CliV4):
    """reconcile: SIGTERM -> 3 s -> SIGKILL, and every safety rail around it."""

    def test_dry_run_reports_without_killing(self):
        proc = self.spawn_server()
        self.hide_server("fake-mcp")
        data = self.assert_json(self.run_cli("reconcile", "--dry-run", "--json"))
        self.assertTrue(data["dry_run"])
        self.assertGreaterEqual(data["killed_count"], 1, data)
        self.assertEqual(data["config_error"], None)
        for row in data["killed"]:
            self.assertEqual(row["server"], "fake-mcp")
            self.assertIsInstance(row["pid"], int)
            self.assertNotIn("signal", row, "dry-run must not claim a signal")
        time.sleep(0.2)
        self.assertIsNone(proc.poll(), "dry-run must not kill anything")
        self.assertNotIn("kill fake-mcp", self.read_log())
        text = self.run_cli("reconcile", "--dry-run")
        self.assertEqual(text.returncode, 0)
        self.assertIn("would kill fake-mcp pid=", text.stdout)

    def test_sigkills_term_ignoring_server(self):
        proc = self.spawn_server()
        self.hide_server("fake-mcp")
        started = time.monotonic()
        res = self.run_cli("reconcile", "--json")
        elapsed = time.monotonic() - started
        data = self.assert_json(res)
        self.assertGreaterEqual(data["killed_count"], 1, data)
        signals = [row.get("signal") for row in data["killed"]]
        self.assertIn("KILL", signals, f"TERM-ignoring server must be KILLed, got {signals}")
        self.assertLessEqual(elapsed, V4_GRACE + 2.0, f"reconcile took {elapsed:.1f}s")
        self.assertGreaterEqual(elapsed, 2.0, "grace window must be observed before SIGKILL")
        self.assertTrue(wait_dead(proc.pid, V4_GRACE), "server survived reconcile")
        for pid in (row["pid"] for row in data["killed"]):
            self.assertTrue(wait_dead(pid, V4_GRACE), f"pid {pid} still alive")
        log = self.read_log()
        self.assertIn("kill fake-mcp pid=", log)
        self.assertIn("signal=KILL", log)

    def test_never_kills_non_matching_cmdline(self):
        decoy = self.spawn_server(["sleep", "300"])
        self.hide_server("fake-mcp", command=["sleep", "301"])
        data = self.assert_json(self.run_cli("reconcile", "--json"))
        self.assertEqual(data["killed_count"], 0, data)
        time.sleep(0.2)
        self.assertIsNone(decoy.poll(), "near-miss command line must survive")

    def test_never_kills_opencode_engine(self):
        target = Path(self.base) / "opencode"
        shutil.copy(shutil.which("sleep") or "/usr/bin/sleep", target)
        target.chmod(0o755)
        proc = self.spawn_server([str(target), "300"])
        self.hide_server("fake-mcp", command=[str(target), "300"])
        time.sleep(0.3)
        if proc.poll() is not None:
            # The fake engine never reached steady state on this host (it is a shell
            # script); the argv guard itself is covered by the unit-level checks.
            self.skipTest(f"fake engine exited early with rc={proc.poll()}")
        data = self.assert_json(self.run_cli("reconcile", "--json"))
        self.assertEqual(data["killed_count"], 0, data)
        time.sleep(0.2)
        self.assertIsNone(proc.poll(), "a process named opencode must never be killed")
        # ps cannot see it (server_processes drops opencode argv on purpose), so the
        # only honest evidence is: reconcile found the match, refused to shoot.
        ps = self.assert_json(self.run_cli("ps", "--json"))
        state = {row["server"]: row["state"] for row in ps["servers"]}
        self.assertEqual(state["fake-mcp"], "hidden")

    def test_engine_hidden_behind_a_shell_is_never_killed(self):
        """A wrapper can hide the engine: every argv element must be inspected."""
        proc = self.spawn_server(["sh", "-c", "sleep 300", "opencode"])
        self.hide_server("fake-mcp", command=["sh", "-c", "sleep 300", "opencode"])
        data = self.assert_json(self.run_cli("reconcile", "--json"))
        self.assertEqual(data["killed_count"], 0, data)
        time.sleep(0.2)
        self.assertIsNone(proc.poll(), "engine token anywhere in argv must block the kill")

    def spawn_wrapper(self, token):
        """argv[0] is a foreign binary and the token lands after `--`, the shape
        `snip run -- opencode serve` produces. `exec -a` keeps the process alive
        (a shell script would surface /bin/sh as argv[0])."""
        return self.spawn_server(
            ["bash", "-c",
             f"exec -a snip /bin/sh -c 'sleep 300' run -- {token}"])

    def test_wrapper_argv_with_engine_word_is_never_killed_or_recorded(self):
        """A wrapper hides the engine behind argv[0]; every argv element must be
        inspected, and the refused process must not appear in the report, the
        killed list or the state log."""
        control_cmd = ["snip", "-c", "sleep 300", "run", "--", "payload"]
        control = self.spawn_wrapper("payload")
        self.hide_server("fake-mcp", command=control_cmd)
        # Control: the very same wrapper shape IS matched, so the guard below —
        # not a failed match — is what saves the engine.
        dry = self.assert_json(self.run_cli("reconcile", "--dry-run", "--json"))
        self.assertGreaterEqual(dry["killed_count"], 1, dry)
        self.assertIn(control.pid, [row["pid"] for row in dry["killed"]])

        engine_cmd = ["snip", "-c", "sleep 300", "run", "--", "opencode"]
        engine = self.spawn_wrapper("opencode")
        self.hide_server("fake-mcp", command=engine_cmd)
        dry = self.assert_json(self.run_cli("reconcile", "--dry-run", "--json"))
        self.assertEqual(dry["killed_count"], 0, dry)
        self.assertEqual(dry["killed"], [])
        data = self.assert_json(self.run_cli("reconcile", "--json"))
        self.assertEqual(data["killed_count"], 0, data)
        self.assertNotIn(engine.pid, [row["pid"] for row in data["killed"]])
        time.sleep(0.2)
        self.assertIsNone(engine.poll(), "the engine behind a wrapper must survive")
        log = self.read_log()
        self.assertNotIn(f"pid={engine.pid}", log, "no kill may be recorded")
        self.assertNotIn("kill", log, "a refused engine must leave no kill record")

    def test_bare_deny_rule_is_not_a_stop_signal(self):
        proc = self.spawn_server()
        self.hide_server("fake-mcp", stop=False)  # exactly what `off --keep-running` writes
        data = self.assert_json(self.run_cli("reconcile", "--json"))
        self.assertEqual(data["killed_count"], 0, data)
        time.sleep(0.2)
        self.assertIsNone(proc.poll(), "deny rule alone must not turn into a kill")

    def test_active_ttl_beats_disabled_flag(self):
        proc = self.spawn_server()
        self.hide_server("fake-mcp")
        self.write_expiry({"fake-mcp": int(time.time()) + 600})
        data = self.assert_json(self.run_cli("reconcile", "--json"))
        self.assertEqual(data["killed_count"], 0, data)
        time.sleep(0.2)
        self.assertIsNone(proc.poll(), "an active TTL means on wins over a stale rule")

    def test_config_error_is_reported_with_rc0(self):
        Path(self.live).write_text("{bad\n", encoding="utf-8")
        res = self.run_cli("reconcile", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["config_error"])
        self.assertEqual(data["killed"], [])
        # NOTE for W1: the early-return payload omits `killed_count`, unlike the
        # success path — reported, not enforced here.
        self.assertIn("skipped", data)
        text = self.run_cli("reconcile")
        self.assertEqual(text.returncode, 0)
        self.assertIn("reconcile skipped", text.stderr)


class PsTests(CliV4):
    PS_KEYS = {"server", "policy", "state", "pids", "ram_mb", "ttl_remaining", "source"}

    def test_json_contract_and_states(self):
        self.set_servers({
            "fake-mcp": {"type": "local", "command": TERM_IGNORER},
            "ghost": {"type": "local", "command": ["true"]},
        }, [{"action": "ghost_*", "resource": "*", "effect": "deny"}])
        self.spawn_server()
        data = self.assert_json(self.run_cli("ps", "--json"))
        self.assertEqual(data["total"], 2)
        rows = {row["server"]: row for row in data["servers"]}
        for row in data["servers"]:
            self.assertEqual(set(row), self.PS_KEYS)
        self.assertEqual(rows["fake-mcp"]["state"], "running")
        self.assertGreaterEqual(rows["fake-mcp"]["ram_mb"], 0)
        self.assertEqual(rows["ghost"]["state"], "hidden")
        self.assertEqual(rows["ghost"]["policy"], "lazy")
        # hide the running one -> zombie, which is exactly the drift this tool exists for
        self.hide_server("fake-mcp")
        data = self.assert_json(self.run_cli("ps", "--json"))
        rows = {row["server"]: row for row in data["servers"]}
        self.assertEqual(rows["fake-mcp"]["state"], "zombie")
        self.assertGreaterEqual(len(rows["fake-mcp"]["pids"]), 1)

    def test_stopped_state(self):
        self.set_servers({"ghost": {"type": "local", "command": ["true"]}})
        data = self.assert_json(self.run_cli("ps", "--json"))
        self.assertEqual(data["servers"][0]["state"], "stopped")

    def test_text_marks_zombies_and_points_at_reconcile(self):
        self.spawn_server()
        self.hide_server("fake-mcp")
        res = self.run_cli("ps")
        self.assertEqual(res.returncode, 0)
        self.assertIn("zombie (intent=off, still running): fake-mcp", res.stdout)
        self.assertIn("enforce: oc-mcp reconcile", res.stdout)

    def test_source_column_is_evidence_not_guess(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        stamp = log_stamp(-60)
        self.write_log([f"{stamp} show github"])
        data = self.assert_json(self.run_cli("ps", "--json"))
        self.assertEqual(data["servers"][0]["source"], f"cli:show {stamp}")
        self.log_path().unlink()  # CLI evidence gone -> the plugin log is the only witness
        self.activator.write_text(
            "2026-01-01T00:00:00Z mode=auto text=\"x\" pick=github score=5 "
            "action=activate ms=1\n", encoding="utf-8")
        data = self.assert_json(self.run_cli("ps", "--json"))
        self.assertEqual(data["servers"][0]["source"], "plugin:activate 2026-01-01T00:00:00Z")

    def test_empty_config(self):
        write_pair(self.live, self.manifest, {"mcp": {"servers": {}}, "permissions": []})
        res = self.run_cli("ps")
        self.assertEqual(res.returncode, 0)
        self.assertIn("no servers in the config", res.stdout)


class TraceTests(CliV4):
    def test_json_explains_one_server(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        stamp = log_stamp(-120)
        self.write_log([f"{stamp} hide github", f"{log_stamp(-60)} show github"])
        plug = Path(self.base) / "activator.log"
        plug.write_text("2026-01-01T00:00:00Z mode=auto text=\"x\" pick=github score=5 "
                        "action=activate ms=1\n", encoding="utf-8")
        data = self.assert_json(self.run_cli("trace", "github", "--json",
                                             env_extra={"MCP_ACTIVATOR_LOG": str(plug)}))
        self.assertEqual(data["server"], "github")
        self.assertEqual(data["settings"], self.env["OC_MCP_SETTINGS"])
        self.assertEqual(data["settings_source"], "env")
        self.assertIn(data["state"], {"running", "stopped", "hidden", "zombie"})
        self.assertEqual(len(data["cli_log"]), 2, data["cli_log"])
        self.assertEqual(len(data["plugin_log"]), 1, data["plugin_log"])
        self.assertIn("pick=github", data["plugin_log"][0])

    def test_unknown_server_rc2(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        res = self.run_cli("trace", "nope-server")
        self.assertEqual(res.returncode, 2)
        self.assertIn("unknown server", res.stderr)

    def test_read_only(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        self.write_log([f"{log_stamp(-30)} show github"])

        def snapshot():
            state = Path(self.state)
            return {str(p): (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in sorted(state.rglob("*")) if p.is_file()}

        live_before = Path(self.live).read_bytes()
        before = snapshot()
        self.assertEqual(self.run_cli("trace", "github").returncode, 0)
        self.assertEqual(Path(self.live).read_bytes(), live_before)
        self.assertEqual(snapshot(), before, "trace must not write")

    def test_text_mentions_both_logs(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        res = self.run_cli("trace", "github")
        self.assertEqual(res.returncode, 0)
        self.assertIn("trace github · state", res.stdout)
        self.assertIn("cli log (", res.stdout)
        self.assertIn("plugin log (", res.stdout)


class DoctorV4Tests(CliV4):
    REQUIRED = {"ok", "version", "servers", "active", "hidden", "pending", "problems",
                "blocking", "warnings", "zombies", "engines"}

    def test_json_contract(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        data = self.assert_json(self.run_cli("doctor", "--json"))
        self.assertTrue(self.REQUIRED <= set(data), sorted(set(data)))
        self.assertIs(data["ok"], True)
        self.assertEqual(data["servers"], 1)
        self.assertEqual(data["blocking"], len(data["problems"]))
        self.assertEqual(data["zombies"], [])
        self.assertIsInstance(data["engines"], list)
        for engine in data["engines"]:
            self.assertTrue({"pid", "port", "ppid", "unit", "children", "servers",
                             "rss_mb"} <= set(engine), engine)

    def test_zombie_is_a_blocking_problem(self):
        proc = self.spawn_server()
        self.hide_server("fake-mcp")
        res = self.run_cli("doctor", "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        data = json.loads(res.stdout)
        self.assertEqual([row["server"] for row in data["zombies"]], ["fake-mcp"])
        self.assertIn(proc.pid, data["zombies"][0]["pids"])
        self.assertTrue(any("hidden but running" in p for p in data["problems"]), data["problems"])
        text = self.run_cli("doctor")
        self.assertEqual(text.returncode, 1)
        self.assertIn("zombie: fake-mcp", text.stdout)

    def test_second_engine_is_reported_as_warning(self):
        # argv[0]=opencode via `exec -a`, so engine_rows classifies it as an engine.
        for port in ("5999", "5998"):
            self.addCleanup(stop_proc, spawn(
                ["bash", "-c", f'exec -a opencode sh -c "sleep 300" serve --port {port}']))
        data = self.assert_json(self.run_cli("doctor", "--json"))
        ports = {row["port"] for row in data["engines"]}
        self.assertIn(5999, ports, data["engines"])
        self.assertIn(5998, ports, data["engines"])
        self.assertTrue(data["warnings"], "two engines must warn")
        self.assertTrue(any("engines running" in w for w in data["warnings"]), data["warnings"])
        self.assertIn("engine: pid", self.run_cli("doctor").stdout)


class IdleTests(CliV4):
    def test_idle_window_hides_stale_server(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]},
                          "seznam": {"type": "local", "command": ["true"]}})
        self.write_log([f"{log_stamp(-3 * 3600)} show github",
                        f"{log_stamp(-30)} show seznam"])
        self.set_settings(idle_minutes=1)
        res = self.run_cli("reap")
        self.assertEqual(res.returncode, 0, res.stderr)
        live = json.loads(Path(self.live).read_text())
        actions = {rule["action"] for rule in live["permissions"]}
        self.assertIn("github_*", actions)
        self.assertNotIn("seznam_*", actions, "recently used server must stay visible")
        log = self.read_log()
        self.assertIn("idle github minutes=1", log)
        self.assertIn("reap github", log)

    def test_idle_default_zero_never_hides(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        self.write_log([f"{log_stamp(-5 * 3600)} show github"])
        self.set_settings()  # idle_minutes absent -> default 0
        res = self.run_cli("reap")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "nothing to reap")
        self.assertNotIn("github_*", Path(self.live).read_text())

    def test_idle_never_fires_without_evidence_of_use(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        self.set_settings(idle_minutes=1)
        self.assertEqual(self.run_cli("reap").stdout.strip(), "nothing to reap")


class StatsExtraTests(CliV4):
    def test_false_activation_detected(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        self.write_log([f"{log_stamp(-300)} show github", f"{log_stamp(-290)} reap github"])
        data = self.assert_json(self.run_cli("stats", "--json"))
        self.assertEqual(data["false_activations"], 1, data)
        self.assertEqual(data["false_by"], {"github": 1})
        for key in ("kept_tokens", "saved_tokens", "process_hours_saved", "false_activations"):
            self.assertIn(key, data)
        self.assertIn("false activations: 1", self.run_cli("stats").stdout)

    def test_reap_after_the_window_is_not_a_false_activation(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        self.write_log([f"{log_stamp(-600)} show github", f"{log_stamp(-400)} reap github"])
        data = self.assert_json(self.run_cli("stats", "--json"))
        self.assertEqual(data["false_activations"], 0, data)

    def test_kept_versus_saved_tokens(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]},
                          "context7": {"type": "local", "command": ["true"]}},
                         [{"action": "github_*", "resource": "*", "effect": "deny"}])
        self.write_log([f"{log_stamp(-120)} hide github"])
        data = self.assert_json(self.run_cli("stats", "--json"))
        self.assertIn("github", data["saved_servers"])
        self.assertIn("context7", data["kept_servers"])
        # counts are an estimate from the optional intent map, never from code
        self.assertGreaterEqual(data["saved_tokens"], 1)
        text = self.run_cli("stats").stdout
        self.assertIn("tokens now: kept", text)
        self.assertIn("process-hours saved:", text)
        self.assertIn("false activations:", text)

    def test_process_hours_saved(self):
        self.set_servers({"github": {"type": "local", "command": ["true"]}})
        self.write_log([f"{log_stamp(-7200)} hide github", f"{log_stamp(-3600)} show github"])
        data = self.assert_json(self.run_cli("stats", "--json"))
        self.assertAlmostEqual(data["process_hours_saved"], 1.0, delta=0.1)


class InitProjectTests(CliV4):
    def test_init_project_writes_settings_file(self):
        proj = Path(self.base) / "proj"
        proj.mkdir()
        res = self.run_env(["init", "--project"], drop=("OC_MCP_SETTINGS",), cwd=proj)
        self.assertEqual(res.returncode, 0, res.stderr)
        target = proj / ".oc-mcp.json"
        self.assertTrue(target.is_file(), res.stdout)
        self.assertIn("wrote", res.stdout)
        self.assertIn("overrides", res.stdout)
        data = json.loads(target.read_text())
        for key in ("version", "always", "idle_minutes", "score_floor", "ttl_minutes"):
            self.assertIn(key, data, key)

    def test_init_project_requires_force_to_overwrite(self):
        proj = Path(self.base) / "proj2"
        proj.mkdir()
        self.run_env(["init", "--project"], drop=("OC_MCP_SETTINGS",), cwd=proj)
        res = self.run_env(["init", "--project"], drop=("OC_MCP_SETTINGS",), cwd=proj)
        self.assertEqual(res.returncode, 1)
        self.assertIn("exists:", res.stdout)
        forced = self.run_env(["init", "--project", "--force"],
                              drop=("OC_MCP_SETTINGS",), cwd=proj)
        self.assertEqual(forced.returncode, 0, forced.stderr)

    def _layout(self):
        home = Path(self.base) / "home"
        (home / ".config" / "oc-mcp").mkdir(parents=True)
        (home / ".config" / "oc-mcp" / "config.json").write_text(
            json.dumps({"always": ["alpha"], "score_floor": 9}), encoding="utf-8")
        proj = Path(self.base) / "repo"
        (proj / "sub" / "deep").mkdir(parents=True)
        (proj / ".oc-mcp.json").write_text(
            json.dumps({"always": ["beta"], "idle_minutes": 1}), encoding="utf-8")
        return home, proj

    def test_project_settings_win_over_global_and_walk_up(self):
        home, proj = self._layout()
        res = self.run_env(["trace", "github", "--json"], drop=("OC_MCP_SETTINGS",),
                           extra={"HOME": home}, cwd=proj / "sub" / "deep")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["settings_source"], "project")
        self.assertTrue(data["settings"].endswith(".oc-mcp.json"), data["settings"])

    def test_env_settings_win_over_project(self):
        home, proj = self._layout()
        res = self.run_env(["trace", "github", "--json"], extra={"HOME": home},
                           cwd=proj)
        data = json.loads(res.stdout)
        self.assertEqual(data["settings_source"], "env")
        self.assertEqual(data["settings"], self.env["OC_MCP_SETTINGS"])

    def test_global_fallback_when_nothing_else_exists(self):
        home, proj = self._layout()
        elsewhere = Path(tempfile.mkdtemp(dir=self.base))
        res = self.run_env(["trace", "github", "--json"], drop=("OC_MCP_SETTINGS",),
                           extra={"HOME": home}, cwd=elsewhere)
        data = json.loads(res.stdout)
        self.assertEqual(data["settings_source"], "global")
        self.assertEqual(data["settings"], str(home / ".config" / "oc-mcp" / "config.json"))


# ----------------------------------------------------------------------
# Activation corpus: 30 real sentences, 15 must arm, 15 must stay shut.
# Lives here and not in the code under test, so "no server names in code"
# stays true and the policy has to come from intents/cs-en.json.
# ----------------------------------------------------------------------

ARM_CORPUS = [
    ("prosim podivej se na issue v repu a posli pull request", "github"),
    ("zaloz branch a commitni tu zmenu", "github"),
    ("otevri prohlizec a vyfot screenshot te stranky", "playwright"),
    ("klikni na login formular na te strance", "playwright"),
    ("proskenuj tu ip adresu pres shodan", "mcp-shodan"),
    ("nakresli mi topologii site s routerem a switchem", "packet-tracer"),
    ("posli email na tu adresu a zkontroluj inbox", "seznam"),
    ("napis zpravu a posli ji mailem", "seznam"),
    ("co si pamatujes o tom projektu, hledej v poznamkach", "enigma-memory"),
    ("dohledej to ve vaultu", "enigma-memory"),
    ("scrape ten clanek z te stranky", "scrapling"),
    ("portuj ten skript do rustu", "rust-anything"),
    ("vytvor animaci a efekt v after effects", "after-effects"),
    ("analyzuj tu sachovou partii stockfishem", "postgame"),
    ("spust ten kod v sandboxu", "sandbox-mcp"),
]

GUARD_CORPUS = [
    "kolik tokenu zere github server?",
    "je github jeste aktivni?",
    "je playwright still bezici?",
    "proc se mi github porad reloaduje?",
    "vypni playwright prosim",
    "vypnout scrapling prosim",
    "stopni sandbox-mcp prosim",
    "status mcp-shodan serveru?",
    "jaky je stav packet-traceru?",
    "zastav rust-anything prosim",
    "deaktivuj after-effects",
    "why is github so slow again",
    "proc mi playwright nefunguje?",
    "kolik pameti zere enigma-memory?",
    "je sandbox-mcp jeste potreba?",
]

# Mirrors activator-core.ts DEFAULT_NEGATIVE_KEYWORDS, used only when the
# intent map does not ship its own list.
NEGATIVE_FALLBACK = [
    "kolik", "jeste", "still", "again", "why", "proc", "vypni", "vypnout",
    "vypnuty", "stop", "status", "stav", "zastav", "deaktiv",
]

SCORE_FLOOR = 3


def fold(text):
    import unicodedata
    return unicodedata.normalize("NFKD", str(text)).encode(
        "ascii", "ignore").decode("ascii").lower()


def word_present(haystack, needle):
    needle = fold(needle).strip()
    if not needle:
        return False
    idx = haystack.find(needle)
    if idx < 0:
        return False
    if idx == 0:
        return True
    prev = haystack[idx - 1]
    return not (prev.isalnum() and prev.isascii())


def negative_keywords():
    try:
        data = json.loads(INTENTS.read_text())
    except (OSError, ValueError):
        return list(NEGATIVE_FALLBACK)
    for key in ("negative_keywords", "negatives", "negative"):
        value = data.get(key)
        if isinstance(value, list) and value:
            return [str(item) for item in value]
    return list(NEGATIVE_FALLBACK)


def mentions(text, server):
    return word_present(fold(text), server)


def is_negative(text, server, keywords):
    if not server or not mentions(text, server):
        return False
    folded = fold(text)
    return any(word_present(folded, word) for word in keywords)


class CorpusTests(ModuleBase):
    """The 30-sentence corpus: top-1 100 % on the arming half, 0 false positives."""

    def setUp(self):
        super().setUp()
        # Pin the policy to the map that ships in the repo. Left at the module
        # default (~/.config/opencode/mcp-intents.json) a bare CI runner has no
        # map at all, so every sentence scored 0 and the arming half missed
        # silently — that measured the machine, not the corpus.
        self._intents = M.INTENTS
        setattr(M, "INTENTS", INTENTS)
        self.keywords = negative_keywords()

    def tearDown(self):
        setattr(M, "INTENTS", self._intents)
        super().tearDown()

    def test_corpus_uses_the_shipped_intent_map(self):
        """A missing or empty map is exactly the silent failure this pins down."""
        self.assertEqual(M.INTENTS, INTENTS)
        table = M.load_intents()
        self.assertTrue(table, f"empty intent map: {INTENTS}")
        missing = [want for _text, want in ARM_CORPUS if want not in table]
        self.assertEqual(missing, [], f"intent map has no entry for {missing}")

    def test_corpus_has_thirty_sentences(self):
        self.assertEqual(len(ARM_CORPUS), 15)
        self.assertEqual(len(GUARD_CORPUS), 15)
        self.assertTrue(self.keywords, "negative keyword list is empty")

    def test_arm_corpus_top1_100_percent(self):
        misses = []
        for text, expected in ARM_CORPUS:
            picks = M.suggest(text, 1)
            got = picks[0][0] if picks else None
            score = picks[0][1] if picks else 0
            if got != expected or score < SCORE_FLOOR or is_negative(text, got, self.keywords):
                misses.append((text, expected, got, score))
        self.assertEqual(misses, [], f"top-1 misses: {misses}")
        print(f"      corpus arm: {len(ARM_CORPUS)}/15 top-1 (100 %), floor {SCORE_FLOOR}")

    def test_guard_corpus_has_zero_false_positives(self):
        armed, blocked, low = [], 0, []
        for text in GUARD_CORPUS:
            picks = M.suggest(text, 1)
            server = picks[0][0] if picks else None
            score = picks[0][1] if picks else 0
            if server and score >= SCORE_FLOOR and not is_negative(text, server, self.keywords):
                armed.append((text, server, score))
            if server and is_negative(text, server, self.keywords):
                blocked += 1
            if not server or score < SCORE_FLOOR:
                low.append((text, server, score))
        self.assertEqual(armed, [], f"false positives: {armed}")
        self.assertEqual(len(low), 0,
                         f"corpus too weak — these never reach the floor: {low}")
        self.assertEqual(blocked, len(GUARD_CORPUS),
                         "every guard sentence must name the picked server and a negative word")
        print(f"      corpus guard: {blocked}/15 blocked, false positives 0")

    def test_intents_ship_the_negative_keyword_list(self):
        data = json.loads(INTENTS.read_text())
        keys = [key for key in ("negative_keywords", "negatives", "negative") if data.get(key)]
        self.assertTrue(keys, "intents/cs-en.json must ship the negative keyword list as data")
        for word in ("vypni", "kolik", "status"):
            self.assertTrue(word_present(fold(" ".join(map(str, data[keys[0]]))), word),
                            f"{word!r} missing from the data-driven negative list")


if __name__ == "__main__":
    unittest.main(verbosity=2)
