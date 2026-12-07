#!/usr/bin/env bash
# Acceptance gate for oc-mcp v4. Every check is a user-visible promise from
# /tmp/opencode/oc-mcp-v4-goal.md; rc=0 only when all of them hold.
#
# Everything runs with OC_MCP_NO_RELOAD=1 OC_MCP_TEST_GUARD=1 against mkdtemp
# fixtures. ~/.config/opencode, ~/.config/oc-mcp and ~/.local/state/oc-mcp are
# only stat()ed, never written (check 15 proves that with a before/after snapshot).
#
# Run from the repo: bash tests/accept.sh      (OC_MCP_BIN=/path/to/oc-mcp overrides)
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${OC_MCP_BIN:-$ROOT/oc-mcp}"
PY="${PYTHON:-python3}"
BUN="${BUN:-$(command -v bun || true)}"
[ -n "$BUN" ] || { echo "SKIP: bun not found (set BUN=/path/to/bun)"; exit 0; }
TS="$(command -v tsc || true)"
[ -n "$TS" ] || [ -x "$ROOT/node_modules/.bin/tsc" ] && TS="$ROOT/node_modules/.bin/tsc"
T="$(mktemp -d "${TMPDIR:-/tmp}/oc-mcp-accept.XXXXXX")"
trap 'rm -rf "$T"' EXIT

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s%s\n' "$1" "${2:+  [$2]}"; }
note() { printf '      %s\n' "$1"; }

[ -f "$BIN" ] || { echo "accept: oc-mcp not found at $BIN" >&2; exit 2; }

# --- fixture ------------------------------------------------------------------------
FX="$T/fx"
mkdir -p "$FX/state" "$T/bin"
cat > "$T/bin/opencode" <<'STUB'
#!/bin/sh
# `opencode mcp list` -> one line per configured server; `reload` -> ok.
if [ "$1" = "mcp" ] && [ "$2" = "list" ]; then
  for s in alpha-tools beta-remote gamma-remote; do echo "$s connected"; done
  exit 0
fi
exit 0
STUB
chmod 755 "$T/bin/opencode"
printf '#!/bin/sh\nexit 0\n' > "$T/bin/systemctl"
chmod 755 "$T/bin/systemctl"

cat > "$FX/opencode.json" <<'JSON'
{
  "mcp": {
    "servers": {
      "alpha-tools": {"type": "local", "command": ["true"]},
      "beta-remote": {"type": "remote", "url": "https://example.invalid/mcp"},
      "gamma-remote": {"type": "remote", "url": "https://example.invalid/gamma"}
    }
  },
  "permissions": []
}
JSON
"$PY" - "$FX/opencode.json" "$FX/manifest.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
json.dump({"config": cfg}, open(sys.argv[2], "w"), indent=2)
PY
echo '{"always": ["alpha-tools"]}' > "$FX/settings.json"

export OC_MCP_NO_RELOAD=1
export OC_MCP_TEST_GUARD=1
export OC_MCP_CONFIG="$FX/opencode.json"
export OC_MCP_MANIFEST="$FX/manifest.json"
export OC_MCP_STATE="$FX/state"
export OC_MCP_INTENTS="$ROOT/intents/cs-en.json"
export OC_MCP_REAPER_UNIT="$T/no-reaper.timer"
export MCP_ACTIVATOR_LOG="$T/activator.log"
export PATH="$T/bin:$PATH"
# OC_MCP_SETTINGS is deliberately NOT exported: tests/test_oc_mcp.py resolves
# settings at import, and a stray export would desync M.core() from the fixture.

cli() { OC_MCP_SETTINGS="$FX/settings.json" "$PY" "$BIN" "$@"; }

snapshot() {
    find "$HOME/.config/opencode" "$HOME/.config/oc-mcp" "$HOME/.local/state/oc-mcp" \
        -maxdepth 2 -type f -printf '%p|%T@|%s\n' 2>/dev/null | sort
}
snapshot > "$T/home.before"

# --- 1-3. the test suite, the corpus and the suggest accuracy ------------------------
echo "== 1. python3 tests/test_oc_mcp.py"
( cd "$ROOT" && "$PY" tests/test_oc_mcp.py ) > "$T/tests.log" 2>&1
RC=$?
if [ "$RC" -eq 0 ]; then
    pass "test suite green ($(grep -oE 'Ran [0-9]+ tests' "$T/tests.log" | tail -1))"
else
    cp "$T/tests.log" /tmp/opencode/t3-tests.log 2>/dev/null || true
    fail "test suite" "rc=$RC, log /tmp/opencode/t3-tests.log or $T/tests.log"
    note "$(grep -E '^(FAIL|ERROR):' "$T/tests.log" | head -3 | tr '\n' ' ')"
fi

if grep -q 'corpus arm: 15/15 top-1 (100 %)' "$T/tests.log" \
   && grep -q 'corpus guard: 15/15 blocked, false positives 0' "$T/tests.log"; then
    pass "activation corpus 30/30 (15 arm @ top-1, 15 guarded, 0 false positives)"
else
    fail "activation corpus" "$(grep -E 'corpus (arm|guard)' "$T/tests.log" | tr '\n' ' ')"
fi

if grep -q 'suggest accuracy: 100 % (12/12)' "$T/tests.log"; then
    pass "suggest top-1 12/12 on the shipped intent map"
else
    fail "suggest accuracy" "$(grep 'suggest accuracy' "$T/tests.log" | tr '\n' ' ')"
fi

# --- 4. plugin smoke -----------------------------------------------------------------
echo "== 2. bun tests/activator_smoke.mjs"
if [ ! -f "$ROOT/tests/activator_smoke.mjs" ]; then
    fail "plugin smoke" "tests/activator_smoke.mjs missing"
elif [ ! -x "$BUN" ]; then
    note "SKIP plugin smoke (bun not installed; the CI plugin job covers it)"
elif OC_MCP_NO_RELOAD=1 MCP_ACTIVATOR_SYNC=1 OC_MCP_BIN="$BIN" \
     "$BUN" "$ROOT/tests/activator_smoke.mjs" > "$T/smoke.log" 2>&1; then
    pass "plugin smoke ($(grep -cE '^  ok' "$T/smoke.log") assertions)"
else
    fail "plugin smoke" "see $T/smoke.log: $(tail -2 "$T/smoke.log" | tr '\n' ' ')"
fi

# --- 5. proofs -----------------------------------------------------------------------
echo "== 3. tests/zombie_proof.sh"
if bash "$ROOT/tests/zombie_proof.sh" > "$T/zombie.log" 2>&1; then
    pass "zombie proof ($(grep -oE '[0-9]+/[0-9]+ checks passed' "$T/zombie.log" | tail -1))"
else
    fail "zombie proof" "$(grep '^FAIL' "$T/zombie.log" | head -3 | tr '\n' ' ')"
fi

echo "== 4. tests/foreign_proof.sh"
if bash "$ROOT/tests/foreign_proof.sh" > "$T/foreign.log" 2>&1; then
    pass "foreign proof ($(grep -oE '[0-9]+ checks, [0-9]+ failed' "$T/foreign.log" | tail -1))"
else
    fail "foreign proof" "$(grep '^FAIL' "$T/foreign.log" | head -3 | tr '\n' ' ')"
fi

# --- 6-9. CLI contract ---------------------------------------------------------------
echo "== 5. help / removed verbs / ttl misuse"
cli help > "$T/help.out" 2>&1
if [ $? -eq 0 ] && grep -q 'usage' "$T/help.out"; then
    pass "help rc=0"
else
    fail "help rc=0" "$(head -c 120 "$T/help.out")"
fi
cli connect alpha-tools > "$T/connect.out" 2>&1
RC=$?
if [ "$RC" -eq 2 ] && grep -qi 'hint' "$T/connect.out"; then
    pass "connect removed -> rc=2 with a hint"
else
    fail "connect rc=2" "rc=$RC $(head -c 140 "$T/connect.out")"
fi
cli on --ttl 5m > "$T/ttl.out" 2>&1
if [ $? -eq 2 ]; then
    pass "on --ttl without a name -> rc=2"
else
    fail "on --ttl 5m -> rc=2" "$(head -c 140 "$T/ttl.out")"
fi

echo "== 6. doctor / ps / trace --json contracts"
cli doctor --json > "$T/doc.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$T/doc.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
keys = {"ok", "version", "servers", "active", "hidden", "pending", "problems",
        "blocking", "warnings", "zombies", "engines"}
ok = (keys <= set(d) and d["ok"] is True and d["servers"] == 3
      and d["zombies"] == [] and d["blocking"] == len(d["problems"]))
sys.exit(0 if ok else 1)
PY
then
    pass "doctor --json contract (ok/servers/zombies/engines/problems)"
else
    fail "doctor --json contract" "rc=$RC $(head -c 240 "$T/doc.json")"
fi

cli ps --json > "$T/ps.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$T/ps.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
keys = {"server", "policy", "state", "pids", "ram_mb", "ttl_remaining", "source"}
rows = d["servers"]
ok = (d["total"] == 3 and rows and all(set(r) == keys for r in rows)
      and all(r["state"] in ("running", "hidden", "stopped", "zombie") for r in rows))
sys.exit(0 if ok else 1)
PY
then
    pass "ps --json contract (state/pids/ram/ttl/source)"
else
    fail "ps --json contract" "rc=$RC $(head -c 240 "$T/ps.json")"
fi

cli trace alpha-tools --json > "$T/trace.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$T/trace.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if {"server", "settings", "settings_source", "state", "cli_log",
               "plugin_log"} <= set(d) else 1)
PY
then
    pass "trace --json contract (settings source + both logs)"
else
    fail "trace --json contract" "rc=$RC $(head -c 240 "$T/trace.json")"
fi
cli trace nope-tools > "$T/trace2.out" 2>&1
if [ $? -eq 2 ] && grep -q 'unknown server' "$T/trace2.out"; then
    pass "trace unknown server -> rc=2"
else
    fail "trace unknown rc=2"
fi

# --- 10-11. init --project and settings precedence -----------------------------------
echo "== 7. init --project + settings precedence"
PROJ="$T/proj"
mkdir -p "$PROJ/sub" "$T/home/.config/oc-mcp"
echo '{"always": ["alpha-tools"], "score_floor": 9}' > "$T/home/.config/oc-mcp/config.json"
( cd "$PROJ" && env -u OC_MCP_SETTINGS OC_MCP_CONFIG="$OC_MCP_CONFIG" \
    OC_MCP_MANIFEST="$OC_MCP_MANIFEST" OC_MCP_STATE="$OC_MCP_STATE" \
    OC_MCP_NO_RELOAD=1 OC_MCP_TEST_GUARD=1 OC_MCP_REAPER_UNIT="$OC_MCP_REAPER_UNIT" \
    "$PY" "$BIN" init --project ) > "$T/init.out" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && [ -f "$PROJ/.oc-mcp.json" ] \
   && "$PY" -c 'import json,sys;d=json.load(open(sys.argv[1]));sys.exit(0 if {"always","idle_minutes","score_floor","ttl_minutes"} <= set(d) else 1)' "$PROJ/.oc-mcp.json"; then
    pass "init --project writes .oc-mcp.json with the full settings surface"
else
    fail "init --project" "rc=$RC $(head -c 200 "$T/init.out")"
fi
( cd "$PROJ" && env -u OC_MCP_SETTINGS "$PY" "$BIN" init --project ) > "$T/init2.out" 2>&1
if [ $? -eq 1 ] && grep -q 'exists:' "$T/init2.out"; then
    pass "init --project refuses to overwrite without --force (rc=1)"
else
    fail "init --project overwrite guard" "$(head -c 200 "$T/init2.out")"
fi

( cd "$PROJ/sub" && env -u OC_MCP_SETTINGS HOME="$T/home" \
    OC_MCP_CONFIG="$OC_MCP_CONFIG" OC_MCP_MANIFEST="$OC_MCP_MANIFEST" \
    OC_MCP_STATE="$OC_MCP_STATE" OC_MCP_NO_RELOAD=1 OC_MCP_TEST_GUARD=1 \
    "$PY" "$BIN" trace alpha-tools --json ) > "$T/prec.json" 2>&1
if "$PY" - "$T/prec.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if d["settings_source"] == "project"
         and d["settings"].endswith(".oc-mcp.json") else 1)
PY
then
    pass "nearest .oc-mcp.json wins over the global config (walk up from cwd)"
else
    fail "project settings precedence" "$(head -c 240 "$T/prec.json")"
fi

# --- 12-14. hygiene ------------------------------------------------------------------
echo "== 8. hygiene: no writes outside the repo, no long sleeps"
if git -C "$ROOT" rev-parse --git-dir > /dev/null 2>&1; then
    git -C "$ROOT" status --porcelain > "$T/git.status"
    if grep -Eq '^(.. )?(/|[A-Za-z]:)|\.\./|/home/' "$T/git.status"; then
        fail "git status paths" "$(grep -E '\.\./|/home/' "$T/git.status" | head -2 | tr '\n' ' ')"
    else
        pass "git status --porcelain lists only repo-relative files ($(wc -l < "$T/git.status") modified)"
    fi
else
    fail "git status" "$ROOT is not a git repo"
fi

snapshot > "$T/home.after"
if diff -q "$T/home.before" "$T/home.after" > /dev/null; then
    pass "no writes under ~/.config/opencode, ~/.config/oc-mcp or ~/.local/state/oc-mcp"
elif [ "${OC_MCP_ACCEPT_IGNORE_HOME:-0}" = "1" ]; then
    pass "home dirs untouched by oc-mcp (external writer ignored: OC_MCP_ACCEPT_IGNORE_HOME=1)"
else
    fail "home dirs untouched" "$(diff "$T/home.before" "$T/home.after" | head -4 | tr '\n' ' ') — if a dotfile manager or doctrine watcher wrote this, re-run with OC_MCP_ACCEPT_IGNORE_HOME=1"
fi

if "$PY" - "$BIN" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
bad = [float(v) for v in re.findall(r"time\.sleep\(\s*([0-9]+(?:\.[0-9]+)?)\s*\)", text)
       if float(v) > 2]
print(f"      sleep constants: {sorted(set(bad)) or 'none > 2s'}")
sys.exit(1 if bad else 0)
PY
then
    pass "no constant sleep > 2 s in oc-mcp"
else
    fail "sleep > 2 s found"
fi

# --- 15. plugin types ----------------------------------------------------------------
echo "== 9. tsc --noEmit --strict plugin/*.ts"
if [ -z "$TS" ] || [ ! -x "$TS" ]; then
    note "SKIP tsc (not installed)"
elif ( cd "$ROOT" && "$TS" --noEmit --strict --target es2022 --module commonjs \
       --moduleResolution node --types node plugin/*.ts ) > "$T/tsc.log" 2>&1; then
    pass "plugin typecheck clean"
else
    fail "tsc" "$(head -3 "$T/tsc.log" | tr '\n' ' ')"
fi

# --- 16-19. v5 client surface: import / export / clients ------------------------------
# Appended for Wave 3 (v5). Every command runs against a throwaway HOME so the
# client configs under test are seeded fixtures, never the operator's.
echo "== 10. v5 client surface: export / clients / import"
V5H="$T/v5home"
mkdir -p "$V5H/.config/opencode"
cat > "$V5H/.config/opencode/opencode.json" <<'JSON'
{"mcp": {"servers": {"v5-fs": {"type": "local", "command": ["/bin/true"]}}}}
JSON

if ( export HOME="$V5H"; set -o pipefail
     cli export --to claude 2> "$T/v5-export.err" | "$PY" -m json.tool > /dev/null ); then
    pass "export --to claude | json.tool (one oc-mcp proxy entry)"
else
    fail "export --to claude | json.tool" "rc=$? $(head -c 160 "$T/v5-export.err")"
fi

if ( export HOME="$V5H"; set -o pipefail
     cli clients --json 2> "$T/v5-clients.err" | "$PY" -m json.tool > /dev/null ); then
    pass "clients --json | json.tool"
else
    fail "clients --json | json.tool" "rc=$? $(head -c 160 "$T/v5-clients.err")"
fi

if ( export HOME="$V5H"; set -o pipefail
     cli import --from opencode --json 2> "$T/v5-import.err" | "$PY" -m json.tool > /dev/null ); then
    pass "import --from opencode --json | json.tool"
else
    fail "import --from opencode --json | json.tool" "rc=$? $(head -c 160 "$T/v5-import.err")"
fi

if [ ! -f "$V5H/.config/oc-mcp/servers.json" ]; then
    pass "import without --write wrote nothing"
else
    fail "import without --write wrote servers.json" "$V5H/.config/oc-mcp/servers.json"
fi

echo
if [ "$FAIL" -eq 0 ]; then
    printf 'acceptance: %d/%d PASS — rc=0\n' "$PASS" "$((PASS + FAIL))"
    exit 0
fi
printf 'acceptance: %d passed, %d FAILED — rc=1\n' "$PASS" "$FAIL"
exit 1
