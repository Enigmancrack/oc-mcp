#!/usr/bin/env bash
# Zombie proof: intent says off, a TERM-ignoring process still runs -> reconcile must
# escalate to SIGKILL within 5 s, and it must not touch anything that is not ours.
#
# Run from the repo: bash tests/zombie_proof.sh
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${OC_MCP_BIN:-$ROOT/oc-mcp}"
PY="${PYTHON:-python3}"
T="$(mktemp -d "${TMPDIR:-/tmp}/oc-mcp-zombie.XXXXXX")"
PASS=0
FAIL=0
PIDS=""

cleanup() {
    for pid in $PIDS; do kill -9 "$pid" 2>/dev/null; done
    rm -rf "$T"
}
trap cleanup EXIT

pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s%s\n' "$1" "${2:+  [$2]}"; }
note() { printf '      %s\n' "$1"; }

alive() { ps -o stat= -p "$1" 2>/dev/null | grep -qvE '^[[:space:]]*Z'; }
wait_dead() { # wait_dead <pid> <seconds>
    local pid=$1 deadline=$(( $(date +%s%N) + ${2%.*} * 1000000000 + 500000000 ))
    while [ "$(date +%s%N)" -lt "$deadline" ]; do
        alive "$pid" || return 0
        sleep 0.05
    done
    return 1
}

[ -x "$BIN" ] || [ -f "$BIN" ] || { echo "zombie_proof: oc-mcp not found at $BIN" >&2; exit 2; }

# --- fixture: one server whose command is a TERM-ignoring sh, intent = off -----------
FX="$T/fx"
mkdir -p "$FX/state"
cat > "$FX/opencode.json" <<'JSON'
{
  "mcp": {
    "servers": {
      "fake-mcp": {
        "type": "local",
        "command": ["sh", "-c", "trap \"\" TERM; sleep 300"],
        "disabled": true
      }
    }
  },
  "permissions": [
    {"action": "fake-mcp_*", "effect": "deny"}
  ]
}
JSON
cp "$FX/opencode.json" "$FX/manifest.json"
echo '{"always": []}' > "$FX/settings.json"
# the manifest wraps the same config: doctor reports drift when they disagree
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
export OC_MCP_INTENTS="$ROOT/intents/cs-en.json"
export OC_MCP_REAPER_UNIT="$T/no-reaper.timer"
export MCP_ACTIVATOR_LOG="$T/activator.log"

cat > "$T/check.py" <<'PY'
import json
import sys

mode, path = sys.argv[1], sys.argv[2]
data = json.load(open(path))

def killed():
    rows = [r for r in data.get("killed", []) if r.get("server") == "fake-mcp"]
    return (data.get("killed_count", 0) >= 1 and rows
            and any(r.get("signal") == "KILL" for r in rows))

ok = {
    "zombie": lambda: any(z["server"] == "fake-mcp" for z in data.get("zombies", [])),
    "nozombie": lambda: data.get("zombies") == [],
    "killed": killed,
    "nothing": lambda: data.get("killed_count") == 0,
    "pids": lambda: [p for r in data.get("killed", []) for p in [r["pid"]]],
}.get(mode, lambda: False)()
sys.exit(0 if ok else 1)
PY

cli() { "$PY" "$BIN" "$@"; }

# --- 1. spawn the victim -------------------------------------------------------------
sh -c 'trap "" TERM; sleep 300' &
VICTIM=$!
PIDS="$PIDS $VICTIM"
sleep 0.3
if alive "$VICTIM"; then
    pass "victim $VICTIM running and ignoring SIGTERM"
else
    fail "victim did not start"
    exit 1
fi
CHILD=$(pgrep -P "$VICTIM" | head -1 || true)
[ -n "${CHILD:-}" ] && note "child pid $CHILD tracked"

# --- 2. the state table must show the lie -------------------------------------------
cli ps --json > "$T/ps1.json" 2>&1
if "$PY" - "$T/ps1.json" <<'PY'
import json, sys
rows = {r["server"]: r for r in json.load(open(sys.argv[1]))["servers"]}
row = rows["fake-mcp"]
sys.exit(0 if row["state"] == "zombie" and row["pids"] else 1)
PY
then
    pass "ps --json reports state=zombie with pids"
else
    fail "ps --json does not see the zombie" "$(head -c 200 "$T/ps1.json")"
fi

cli ps > "$T/ps1.txt" 2>&1
if grep -q 'zombie (intent=off, still running): fake-mcp' "$T/ps1.txt" \
   && grep -q 'enforce: oc-mcp reconcile' "$T/ps1.txt"; then
    pass "ps text names the zombie and the remediation"
else
    fail "ps text hint missing" "$(tr '\n' ' ' < "$T/ps1.txt")"
fi

# --- 3. doctor must block on it ------------------------------------------------------
cli doctor --json > "$T/doc1.json" 2>&1
RC=$?
if [ "$RC" -eq 1 ] && "$PY" "$T/check.py" zombie "$T/doc1.json"; then
    pass "doctor --json rc=1 with zombies=[fake-mcp]"
else
    fail "doctor --json did not flag the zombie" "rc=$RC $(head -c 220 "$T/doc1.json")"
fi

# --- 4. dry-run must report and must not shoot ---------------------------------------
cli reconcile --dry-run --json > "$T/dry.json" 2>&1
RC=$?
sleep 0.5
if [ "$RC" -eq 0 ] && "$PY" - "$T/dry.json" <<'PY' && alive "$VICTIM"
import json, sys
d = json.load(open(sys.argv[1]))
sys.exit(0 if d["dry_run"] is True and d["killed_count"] >= 1
         and all("signal" not in r for r in d["killed"]) else 1)
PY
then
    pass "reconcile --dry-run reports the kill without performing it"
else
    fail "dry-run killed the victim or reported nothing" "rc=$RC"
fi
if grep -q 'kill fake-mcp' "$FX/state/log" 2>/dev/null; then
    fail "dry-run wrote a kill line to the log"
else
    pass "dry-run leaves the state log untouched"
fi

# --- 5. real reconcile: SIGTERM, 3 s grace, SIGKILL ----------------------------------
START=$(date +%s%N)
cli reconcile --json > "$T/kill.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" "$T/check.py" killed "$T/kill.json"; then
    pass "reconcile --json reports signal=KILL for fake-mcp"
else
    fail "reconcile did not escalate to KILL" "rc=$RC $(head -c 260 "$T/kill.json")"
fi

if wait_dead "$VICTIM" 5; then
    END=$(date +%s%N)
    ELAPSED_MS=$(( (END - START) / 1000000 ))
    if [ "$ELAPSED_MS" -le 5000 ]; then
        pass "victim died by SIGKILL within 5 s (${ELAPSED_MS} ms)"
    else
        fail "victim died after ${ELAPSED_MS} ms (> 5000)"
    fi
else
    fail "victim still alive 5 s after reconcile" "pid=$VICTIM"
fi

if [ -n "${CHILD:-}" ] && wait_dead "$CHILD" 2; then
    pass "child process $CHILD died with the group"
else
    [ -n "${CHILD:-}" ] || note "no child pid (sh exec'd sleep) - nothing to check"
fi

if grep -q 'kill fake-mcp pid=' "$FX/state/log" 2>/dev/null \
   && grep -q 'signal=KILL' "$FX/state/log" 2>/dev/null; then
    pass "state log has 'kill fake-mcp pid=<pid> signal=KILL'"
else
    fail "state log lacks the kill line" "$(tail -3 "$FX/state/log" 2>/dev/null | tr '\n' ' ')"
fi

# --- 6. bystanders must survive ------------------------------------------------------
sleep 300 &
UNRELATED=$!
PIDS="$PIDS $UNRELATED"
cp "$(command -v sleep)" "$T/opencode"
"$T/opencode" 300 &
ENGINE=$!
PIDS="$PIDS $ENGINE"
sleep 0.3
STARTED_ENGINE=0
alive "$ENGINE" && STARTED_ENGINE=1
"$PY" - "$FX/opencode.json" "$T/opencode" <<'PY'
import json, sys
path, target = sys.argv[1], sys.argv[2]
data = json.load(open(path))
data["mcp"]["servers"]["fake-mcp"] = {
    "type": "local", "command": [target, "300"], "disabled": True,
}
json.dump(data, open(path, "w"), indent=2)
PY
cp "$FX/opencode.json" "$FX/manifest.json"
"$PY" - "$FX/opencode.json" "$FX/manifest.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
json.dump({"config": cfg}, open(sys.argv[2], "w"), indent=2)
PY
sleep 0.2
cli reconcile --json > "$T/kill2.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && alive "$UNRELATED"; then
    pass "unrelated 'sleep 300' survived reconcile"
else
    fail "unrelated process was killed" "rc=$RC"
fi
if alive "$ENGINE"; then
    pass "process named 'opencode' survived (engine is never shot)"
elif [ "$STARTED_ENGINE" -eq 0 ]; then
    note "skipped: the opencode-named helper never reached steady state here"
else
    fail "opencode-named process was killed"
fi
if [ "$RC" -eq 0 ]; then
    killed_engine=$("$PY" - "$T/kill2.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
print(sum(1 for r in d["killed"] if r["server"] == "fake-mcp"))
PY
)
    if [ "${killed_engine:-1}" -eq 0 ]; then
        pass "reconcile reports nothing to kill when only an opencode process matches"
    else
        fail "reconcile claimed a kill on the opencode-named process"
    fi
fi

# --- 7. the lie is gone --------------------------------------------------------------
cli doctor --json > "$T/doc2.json" 2>&1
RC=$?
if [ "$RC" -eq 0 ] && "$PY" "$T/check.py" nozombie "$T/doc2.json"; then
    pass "doctor --json rc=0 with zombies=[] afterwards"
else
    fail "doctor still reports a zombie" "rc=$RC $(head -c 220 "$T/doc2.json")"
fi
cli ps --json > "$T/ps2.json" 2>&1
if "$PY" - "$T/ps2.json" <<'PY'
import json, sys
rows = {r["server"]: r["state"] for r in json.load(open(sys.argv[1]))["servers"]}
sys.exit(0 if rows["fake-mcp"] in ("hidden", "stopped") else 1)
PY
then
    pass "ps --json no longer reports fake-mcp as zombie"
else
    fail "ps still shows the zombie" "$(head -c 200 "$T/ps2.json")"
fi

echo
if [ "$FAIL" -eq 0 ]; then
    printf 'ZOMBIE PROOF: %d/%d checks passed\n' "$PASS" "$((PASS + FAIL))"
    exit 0
fi
printf 'ZOMBIE PROOF: %d passed, %d FAILED\n' "$PASS" "$FAIL"
exit 1
