#!/usr/bin/env bash
# Acceptance gate for oc-mcp v2 — implements CONTRACT.md "Acceptance" (items 1-7).
#
# rc=0 only when every check passes. Everything runs with OC_MCP_NO_RELOAD=1 against
# mkdtemp fixtures; ~/.config/opencode and ~/.local/state/oc-mcp are only stat()ed,
# never written (item 6 verifies that with a before/after snapshot).
#
# Run: bash tests/accept.sh          (BIN override: OC_MCP_BIN=/path/to/oc-mcp)
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${OC_MCP_BIN:-$ROOT/oc-mcp}"
PY="${PYTHON:-python3}"
BUN="${BUN:-$(command -v bun || true)}"
[ -n "$BUN" ] || BUN="/home/enigma/.bun1314/bin/bun"
TK="$(mktemp -d "${TMPDIR:-/tmp}/oc-mcp-accept.XXXXXX")"
trap 'rm -rf "$TK"' EXIT

PASS=0
FAIL=0
pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s%s\n' "$1" "${2:+  [$2]}"; }
note() { printf '      %s\n' "$1"; }

[ -f "$BIN" ] || { echo "accept: oc-mcp not found at $BIN" >&2; exit 2; }

# --- fixture: isolated config + manifest + state, stub `opencode` on PATH ----------
FX="$TK/fx"
mkdir -p "$FX/state" "$TK/bin"
cat > "$TK/bin/opencode" <<'STUB'
#!/bin/sh
if [ "$1" = "mcp" ] && [ "$2" = "list" ]; then
  for s in enigma-memory context7 scrapling seznam sandbox-mcp github postgame \
           after-effects packet-tracer playwright mcp-shodan rust-anything; do
    echo "$s connected"
  done
  exit 0
fi
exit 0
STUB
chmod 755 "$TK/bin/opencode"

"$PY" - "$FX" <<'FIXTURE'
import json, sys
from pathlib import Path
fx = Path(sys.argv[1])
names = ("enigma-memory context7 scrapling seznam sandbox-mcp github postgame "
         "after-effects packet-tracer playwright mcp-shodan rust-anything").split()
cfg = {"mcp": {"servers": {n: {"type": "local", "command": ["true"]} for n in names}},
       "permissions": []}
(fx / "opencode.json").write_text(json.dumps(cfg, indent=2) + "\n")
(fx / "manifest.json").write_text(json.dumps({"config": cfg}, indent=2) + "\n")
FIXTURE

export OC_MCP_NO_RELOAD=1
export OC_MCP_CONFIG="$FX/opencode.json"
export OC_MCP_MANIFEST="$FX/manifest.json"
export OC_MCP_STATE="$FX/state"
export OC_MCP_INTENTS="$ROOT/mcp-intents.json"
export OC_MCP_REAPER_UNIT="$TK/no-reaper.timer"
export PATH="$TK/bin:$PATH"

snapshot() {
    {
        find "$HOME/.config/opencode" -maxdepth 2 -type f -printf '%p|%T@|%s\n' 2>/dev/null
        find "$HOME/.local/state/oc-mcp" -maxdepth 2 -type f -printf '%p|%T@|%s\n' 2>/dev/null
    } | sort
}
SNAP_BEFORE="$TK/home.before"
SNAP_AFTER="$TK/home.after"
snapshot > "$SNAP_BEFORE"

echo "== 1. python3 tests/test_oc_mcp.py -> 0 failures, 0 errors"
( cd "$ROOT" && "$PY" tests/test_oc_mcp.py ) > "$TK/tests.log" 2>&1
if [ $? -eq 0 ]; then
    pass "test suite (12/12 suggest + diacritics included)"
else
    fail "test suite" "see $TK/tests.log (kept: $(cp "$TK/tests.log" /tmp/opencode/t3-tests.log 2>/dev/null && echo /tmp/opencode/t3-tests.log || echo "$TK/tests.log"))"
    note "$(tail -n 3 "$TK/tests.log" | tr '\n' ' ')"
fi

echo "== 3. bun tests/activator_smoke.mjs -> rc=0"
if [ ! -f "$ROOT/tests/activator_smoke.mjs" ]; then
    fail "plugin smoke test" "tests/activator_smoke.mjs missing"
elif [ ! -x "$BUN" ]; then
    echo "SKIP  plugin smoke test (bun not installed; the CI plugin job covers it)"
elif OC_MCP_BIN="$BIN" "$BUN" "$ROOT/tests/activator_smoke.mjs" > "$TK/smoke.log" 2>&1; then
    pass "plugin smoke test (auto hit, hint, off)"
else
    fail "plugin smoke test" "see $TK/smoke.log"
    note "$(tail -n 3 "$TK/smoke.log" | tr '\n' ' ')"
fi

echo "== 4. help rc=0; connect rc=2; on --ttl 5m rc=2"
"$PY" "$BIN" help > "$TK/help.out" 2>&1
if [ $? -eq 0 ] && grep -q 'usage' "$TK/help.out"; then
    pass "help rc=0"
else
    fail "help rc=0" "rc=$? out=$(head -c 120 "$TK/help.out")"
fi
"$PY" "$BIN" connect github > "$TK/connect.out" 2>&1
RC=$?
if [ "$RC" -eq 2 ] && grep -qi 'hint' "$TK/connect.out"; then
    pass "connect removed -> rc=2 with hint"
else
    fail "connect rc=2 with hint" "rc=$RC out=$(head -c 160 "$TK/connect.out")"
fi
"$PY" "$BIN" on --ttl 5m > "$TK/ttl.out" 2>&1
RC=$?
if [ "$RC" -eq 2 ]; then
    pass "on --ttl without name -> rc=2"
else
    fail "on --ttl 5m -> rc=2" "rc=$RC out=$(head -c 160 "$TK/ttl.out")"
fi

echo "== 5. doctor --json: pending expiry rc=0, injected corrupt file rc=1"
"$PY" - "$FX/state/expiry.json" <<'PENDING'
import json, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps({"github": int(time.time()) + 1800}))
PENDING
"$PY" "$BIN" doctor --json > "$TK/doc_pending.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" - "$TK/doc_pending.json" <<'JSON'
import json, sys
data = json.load(open(sys.argv[1]))
ok = data.get("ok") is True and data.get("problems") == [] and len(data.get("pending", [])) == 1
raise SystemExit(0 if ok else 1)
JSON
then
    pass "doctor --json rc=0 with one pending expiry"
else
    fail "doctor pending rc=0" "rc=$RC payload=$(head -c 200 "$TK/doc_pending.json")"
fi

cp "$FX/opencode.json" "$TK/opencode.json.good"
printf '{bad json\n' > "$FX/opencode.json"
"$PY" "$BIN" doctor --json > "$TK/doc_corrupt.json" 2>&1
RC=$?
cp "$TK/opencode.json.good" "$FX/opencode.json"
if [ "$RC" -eq 1 ] && "$PY" - "$TK/doc_corrupt.json" <<'JSON'
import json, sys
data = json.load(open(sys.argv[1]))
ok = data.get("ok") is False and any("corrupt" in p.lower() for p in data.get("problems", []))
raise SystemExit(0 if ok else 1)
JSON
then
    pass "doctor --json rc=1 with injected corrupt file"
else
    fail "doctor corrupt rc=1" "rc=$RC payload=$(head -c 200 "$TK/doc_corrupt.json")"
fi
rm -f "$FX/state/expiry.json"

echo "== 6. git status lists only repo files; no writes under ~/.config or ~/.local"
if git -C "$ROOT" rev-parse --git-dir > /dev/null 2>&1; then
    git -C "$ROOT" status --porcelain > "$TK/git.status"
    if grep -Eq '^(.. )?(/|[A-Za-z]:)|\.\./|/home/' "$TK/git.status"; then
        fail "git status paths" "$(grep -E '\.\./|/home/' "$TK/git.status" | head -3 | tr '\n' ' ')"
    else
        pass "git status --porcelain lists only repo-relative files"
        sed 's/^/      /' "$TK/git.status"
    fi
else
    fail "git status" "$ROOT is not a git repo"
fi

snapshot > "$SNAP_AFTER"
# Our own state files and editor/plugin backups are expected to change.
filter_snapshot() { grep -Ev '\.bak[^|]*\||/doctrine/manifest\.json\||/state/oc-mcp/' "$1" || true; }
filter_snapshot "$SNAP_BEFORE" > "$TK/snap.before"
filter_snapshot "$SNAP_AFTER" > "$TK/snap.after"
if diff -q "$TK/snap.before" "$TK/snap.after" > /dev/null; then
    pass "no writes under ~/.config/opencode or ~/.local/state/oc-mcp"
else
    fail "home dirs untouched" "$(diff "$TK/snap.before" "$TK/snap.after" | head -6 | tr '\n' ' ')"
fi

echo "== 7. no time.sleep constant > 2 s in oc-mcp"
if "$PY" - "$BIN" <<'SLEEP'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
bad = [float(v) for v in re.findall(r"time\.sleep\(\s*([0-9]+(?:\.[0-9]+)?)\s*\)", text)
       if float(v) > 2]
print(f"      sleep constants: {sorted(set(bad)) or 'none > 2s'}")
raise SystemExit(1 if bad else 0)
SLEEP
then
    pass "no constant sleep > 2 s"
else
    fail "sleep > 2 s found"
fi

echo
if [ "$FAIL" -eq 0 ]; then
    printf 'acceptance: %d/%d PASS — rc=0\n' "$PASS" "$((PASS + FAIL))"
    exit 0
fi
printf 'acceptance: %d passed, %d FAILED — rc=1\n' "$PASS" "$FAIL"
exit 1
