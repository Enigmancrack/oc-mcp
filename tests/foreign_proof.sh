#!/usr/bin/env bash
# Foreign proof: oc-mcp must be a generic tool. Three servers it has never heard of,
# no intent map at all, and not a single real MCP server name anywhere in the code.
#
# Run from the repo: bash tests/foreign_proof.sh
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${OC_MCP_BIN:-$ROOT/oc-mcp}"
PY="${PYTHON:-python3}"
T="$(mktemp -d "${TMPDIR:-/tmp}/oc-mcp-foreign-XXXXXX")"
PASS=0
FAIL=0

cleanup() { rm -rf "$T"; }
trap cleanup EXIT

pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s%s\n' "$1" "${2:+  [$2]}"; }

cli() { "$PY" "$BIN" "$@"; }

# Names that must never appear in the shipped tool.
REAL_NAMES='enigma-memory|context7|scrapling|packet-tracer|mcp-shodan|rust-anything|after-effects|sandbox-mcp|postgame|playwright|seznam|github'

FX="$T/fx"
mkdir -p "$FX/state"
cat > "$FX/opencode.json" <<'JSON'
{
  "mcp": {
    "servers": {
      "alpha-tools": {"type": "local", "command": ["true"]},
      "beta-remote": {"type": "remote", "url": "https://example.invalid/mcp"},
      "gamma-remote": {"type": "remote", "url": "https://example.invalid/gamma"}
    }
  },
  "permissions": [{"action": "skill", "resource": "*", "effect": "deny"}]
}
JSON
"$PY" - "$FX/opencode.json" "$FX/manifest.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
json.dump({"config": cfg}, open(sys.argv[2], "w"), indent=2)
PY

export OC_MCP_NO_RELOAD=1
export OC_MCP_TEST_GUARD=1
export OC_MCP_CONFIG="$FX/opencode.json"
export OC_MCP_MANIFEST="$FX/manifest.json"
export OC_MCP_STATE="$FX/state"
export OC_MCP_SETTINGS="$FX/settings.json"
export OC_MCP_INTENTS="$FX/no-such-intents.json"
export OC_MCP_REAPER_UNIT="$T/no-reaper.timer"
export MCP_ACTIVATOR_LOG="$T/activator.log"

snapshot() {
    find "$HOME/.config/opencode" "$HOME/.config/oc-mcp" "$HOME/.local/state/oc-mcp" \
        -maxdepth 2 -type f -printf '%p|%T@|%s\n' 2>/dev/null | sort
}
snapshot > "$T/home.before"

# --- 1. policy bootstrap -------------------------------------------------------------
if cli init --always alpha-tools > "$T/init.out" 2>&1; then
    pass "init --always writes the policy file"
else
    fail "init --always" "$(head -c 200 "$T/init.out")"
fi
if "$PY" - "$FX/settings.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if d.get("always") == ["alpha-tools"] else 1)
PY
then
    pass "settings always=[alpha-tools]"
else
    fail "settings content" "$(head -c 200 "$FX/settings.json")"
fi

# --- 2. help/list stay generic -------------------------------------------------------
cli help > "$T/help.out" 2>&1
if [ $? -eq 0 ] && grep -q 'usage' "$T/help.out"; then
    pass "help rc=0"
else
    fail "help rc=0"
fi
if grep -Eq "$REAL_NAMES" "$T/help.out"; then
    fail "help leaks a real server name" "$(grep -Eo "$REAL_NAMES" "$T/help.out" | sort -u | tr '\n' ' ')"
else
    pass "help mentions no real server name"
fi

cli list --short > "$T/list.out" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && grep -q 'active: alpha-tools' "$T/list.out"; then
    pass "list --short marks alpha-tools active"
else
    fail "list --short" "rc=$RC $(head -c 200 "$T/list.out")"
fi
if grep -q 'beta-remote' "$T/list.out" && grep -q 'gamma-remote' "$T/list.out"; then
    pass "both remote servers are listed"
else
    fail "beta/gamma missing from list"
fi

# --- 3. auto hides, foreign rules survive --------------------------------------------
cli auto > "$T/auto.out" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && grep -q 'hide beta-remote' "$T/auto.out"; then
    pass "auto hides every non-core server"
else
    fail "auto" "rc=$RC $(head -c 200 "$T/auto.out")"
fi
if "$PY" - "$FX/opencode.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
rules = d.get("permissions", [])
deny = {r["action"] for r in rules if r.get("effect") == "deny"}
ok = "beta-remote_*" in deny and "alpha-tools_*" not in deny
sys.exit(0 if ok else 1)
PY
then
    pass "deny rule written for beta-remote only"
else
    fail "deny rules wrong" "$(head -c 300 "$FX/opencode.json")"
fi
if "$PY" - "$FX/opencode.json" <<'PY'
import json, sys
rules = json.load(open(sys.argv[1])).get("permissions", [])
sys.exit(0 if any(r.get("action") == "skill" for r in rules) else 1)
PY
then
    pass "foreign permission rule preserved"
else
    fail "foreign permission rule lost"
fi

# --- 4. suggest / why with no intent map ---------------------------------------------
cli suggest "pouzij beta server na data" > "$T/sug.out" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && head -1 "$T/sug.out" | grep -q 'beta-remote'; then
    pass "suggest picks beta-remote without an intent map"
else
    fail "suggest" "rc=$RC $(head -c 200 "$T/sug.out")"
fi
cli suggest "pouzij beta server na data" --json > "$T/sug.json" 2>&1
if "$PY" - "$T/sug.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if d["suggestions"][0]["server"] == "beta-remote" else 1)
PY
then
    pass "suggest --json top-1 is beta-remote"
else
    fail "suggest --json" "$(head -c 200 "$T/sug.json")"
fi
cli why "pouzij beta server na data" > "$T/why.out" 2>&1
if [ $? -eq 0 ] && grep -qi 'beta-remote' "$T/why.out"; then
    pass "why explains the beta-remote pick"
else
    fail "why" "$(head -c 200 "$T/why.out")"
fi

# --- 5. on/off/ttl -------------------------------------------------------------------
cli off beta-remote > "$T/off.out" 2>&1
[ $? -eq 0 ] && pass "off beta-remote rc=0" || fail "off beta-remote"
cli on beta-remote --ttl 5m > "$T/on.out" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && grep -q 'ttl: 5m' "$T/on.out"; then
    pass "on --ttl 5m reports the TTL"
else
    fail "on --ttl 5m" "rc=$RC $(head -c 200 "$T/on.out")"
fi
if "$PY" - "$FX/state/expiry.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if "beta-remote" in d else 1)
PY
then
    pass "expiry recorded for beta-remote"
else
    fail "expiry not recorded"
fi

# --- 6. read-only surfaces -----------------------------------------------------------
cli doctor --json > "$T/doc.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$T/doc.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
ok = (d["servers"] == 3 and d["zombies"] == [] and isinstance(d["engines"], list)
      and {"ok", "blocking", "problems", "warnings", "pending"} <= set(d))
sys.exit(0 if ok else 1)
PY
then
    pass "doctor --json rc=0, 3 servers, zombies=[], contract keys present"
else
    fail "doctor --json" "rc=$RC $(head -c 240 "$T/doc.json")"
fi

cli ps --json > "$T/ps.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$T/ps.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
keys = {"server", "policy", "state", "pids", "ram_mb", "ttl_remaining", "source"}
sys.exit(0 if d["total"] == 3 and all(set(r) == keys for r in d["servers"]) else 1)
PY
then
    pass "ps --json: 3 rows with the documented keys"
else
    fail "ps --json" "rc=$RC $(head -c 240 "$T/ps.json")"
fi

cli trace alpha-tools --json > "$T/trace.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$T/trace.json" "$FX/settings.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
ok = (d["server"] == "alpha-tools" and d["settings_source"] == "env"
      and d["settings"] == sys.argv[2] and isinstance(d["cli_log"], list))
sys.exit(0 if ok else 1)
PY
then
    pass "trace --json names the settings source and the log"
else
    fail "trace --json" "rc=$RC $(head -c 240 "$T/trace.json")"
fi

cli trace nope-tools > "$T/trace2.out" 2>&1
RC=$?
if [ "$RC" -eq 2 ] && grep -q 'unknown server' "$T/trace2.out"; then
    pass "trace on an unknown server -> rc=2"
else
    fail "trace unknown server" "rc=$RC"
fi

# --- 7. reconcile on a foreign config ------------------------------------------------
cli reconcile --json > "$T/rec.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$T/rec.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if d["killed_count"] == 0 and d["config_error"] is None else 1)
PY
then
    pass "reconcile --json finds nothing to kill (nothing is running)"
else
    fail "reconcile --json" "rc=$RC $(head -c 240 "$T/rec.json")"
fi
cli reconcile --dry-run > "$T/rec2.out" 2>&1
if [ $? -eq 0 ] && grep -q 'nothing to kill' "$T/rec2.out"; then
    pass "reconcile --dry-run says 'nothing to kill'"
else
    fail "reconcile --dry-run" "$(head -c 200 "$T/rec2.out")"
fi

# --- 8. idle window on a foreign server ----------------------------------------------
"$PY" - "$FX/settings.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d["idle_minutes"] = 1
json.dump(d, open(sys.argv[1], "w"), indent=2)
PY
cli on gamma-remote > /dev/null 2>&1   # visible again: auto hid every lazy server above
mkdir -p "$FX/state"
STAMP=$("$PY" -c 'import datetime,time;print(datetime.datetime.fromtimestamp(time.time()-3*3600, datetime.timezone.utc).isoformat())')
printf '%s show gamma-remote\n' "$STAMP" > "$FX/state/log"
cli reap > "$T/reap.out" 2>&1
RC=$?
if [ "$RC" -eq 0 ] \
   && "$PY" - "$FX/opencode.json" <<'PY'
import json, sys
rules = json.load(open(sys.argv[1])).get("permissions", [])
deny = {r["action"] for r in rules if r.get("effect") == "deny"}
sys.exit(0 if "gamma-remote_*" in deny else 1)
PY
then
    pass "reap hides gamma-remote after the idle window"
else
    fail "idle reap" "rc=$RC $(head -c 200 "$T/reap.out")"
fi
if grep -q 'idle gamma-remote minutes=1' "$FX/state/log"; then
    pass "idle decision is logged with its window"
else
    fail "idle log line missing" "$(tail -2 "$FX/state/log" | tr '\n' ' ')"
fi

# --- 9. no real server name in the shipped code --------------------------------------
# Word-boundary match that ignores URLs (https://github.com/... is not a server name).
LEAK_RE="(^|[^[:alnum:]/._-])(${REAL_NAMES//|/|})([^[:alnum:]/_-]|$)"
LEAKS=0
for file in "$ROOT/oc-mcp" "$ROOT"/plugin/*.ts "$ROOT"/systemd/oc-mcp-reaper.*; do
    [ -f "$file" ] || continue
    hits=$(grep -nE "$LEAK_RE" "$file" | grep -v 'https\?://' | head -3 || true)
    if [ -n "$hits" ]; then
        LEAKS=$((LEAKS + 1))
        fail "server name leak in ${file#$ROOT/}" "$(printf '%s' "$hits" | head -1 | cut -c1-120)"
    fi
done
[ "$LEAKS" -eq 0 ] && pass "no real MCP server name in oc-mcp, plugin/*.ts or systemd/"

# --- 10. nothing written outside the repo / temp dir ---------------------------------
snapshot > "$T/home.after"
if diff -q "$T/home.before" "$T/home.after" > /dev/null; then
    pass "no writes under ~/.config/opencode, ~/.config/oc-mcp or ~/.local/state/oc-mcp"
else
    fail "home dirs touched" "$(diff "$T/home.before" "$T/home.after" | head -4 | tr '\n' ' ')"
fi

if git -C "$ROOT" rev-parse --git-dir > /dev/null 2>&1; then
    git -C "$ROOT" status --porcelain > "$T/git.status"
    if grep -Eq '^(.. )?(/|[A-Za-z]:)|\.\./|/home/' "$T/git.status"; then
        fail "git writes outside the repo" "$(grep -E '\.\./|/home/' "$T/git.status" | head -2 | tr '\n' ' ')"
    else
        pass "git status --porcelain lists only repo-relative paths"
    fi
else
    fail "git status" "$ROOT is not a git repository"
fi

echo "---"
if [ "$FAIL" -eq 0 ] && [ "$PASS" -ge 19 ]; then
    printf 'FOREIGN-MCP PROOF: %d checks, 0 failed\n' "$PASS"
    exit 0
fi
printf 'FOREIGN-MCP PROOF: %d passed, %d FAILED (need >= 19 passing)\n' "$PASS" "$FAIL"
exit 1
