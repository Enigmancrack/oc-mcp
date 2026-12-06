#!/usr/bin/env bash
# Proves oc-mcp is a generic tool: two foreign MCP servers, no intent map, no enigma names.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
BIN=$ROOT/oc-mcp
T=$(mktemp -d /tmp/oc-mcp-foreign-XXXXXX)
export OC_MCP_CONFIG=$T/opencode.json
export OC_MCP_MANIFEST=$T/manifest.json
export OC_MCP_STATE=$T/state
export OC_MCP_SETTINGS=$T/settings.json
export OC_MCP_INTENTS=$T/intents.json
export OC_MCP_NO_RELOAD=1
mkdir -p "$OC_MCP_STATE"
cat > "$OC_MCP_CONFIG" <<'JSON'
{
  "mcp": {
    "servers": {
      "alpha-tools": {"type": "local", "command": ["true"]},
      "beta-remote": {"type": "remote", "url": "https://example.invalid/mcp"}
    }
  },
  "permissions": [{"action": "skill", "resource": "*", "effect": "deny"}]
}
JSON
echo '{}' > "$OC_MCP_MANIFEST"
fail=0
ck() {
  if [ "$2" = "$3" ]; then echo "PASS $1 (rc=$3)"; else echo "FAIL $1 (want rc=$2 got rc=$3)"; fail=1; fi
}

python3 "$BIN" init --always alpha-tools >/dev/null 2>&1; ck "init writes policy" 0 $?
python3 -c "import json;d=json.load(open('$OC_MCP_SETTINGS'));assert d['always']==['alpha-tools'],d" && echo "PASS policy always=[alpha-tools]"

out=$(python3 "$BIN" list --short 2>&1); ck "list --short" 0 $?
echo "$out" | grep -q "active: alpha-tools" && echo "PASS alpha active" || { echo "FAIL alpha active"; fail=1; }
echo "$out" | grep -q "beta-remote" && echo "PASS beta listed" || { echo "FAIL beta listed"; fail=1; }

out=$(python3 "$BIN" auto 2>&1); ck "auto" 0 $?
echo "$out" | grep -q "hide beta-remote" && echo "PASS beta hidden by auto" || { echo "FAIL beta hidden"; fail=1; }
python3 -c "
import json;d=json.load(open('$OC_MCP_CONFIG'))
rules=[r for r in d.get('permissions',[]) if r.get('action')=='beta-remote_*']
assert rules and rules[0]['effect']=='deny', rules
print('PASS deny rule written for beta')"
python3 -c "
import json;d=json.load(open('$OC_MCP_CONFIG'))
assert any(r.get('action')=='skill' for r in d.get('permissions',[])), 'foreign rule lost'
print('PASS foreign permission preserved')"

out=$(python3 "$BIN" suggest "pouzij beta server na data" 2>&1); ck "suggest" 0 $?
echo "$out" | head -1 | grep -q "beta-remote" && echo "PASS suggest picks beta" || { echo "FAIL suggest: $out"; fail=1; }

out=$(python3 "$BIN" why "pouzij beta server na data" 2>&1); ck "why" 0 $?
echo "$out" | grep -qi "beta-remote" && echo "PASS why explains beta" || { echo "FAIL why"; fail=1; }

python3 "$BIN" off beta-remote >/dev/null 2>&1; ck "off beta" 0 $?
out=$(python3 "$BIN" on beta-remote --ttl 5m 2>&1); ck "on beta" 0 $?
echo "$out" | grep -q "ttl: 5m" && echo "PASS ttl honored" || { echo "FAIL ttl: $out"; fail=1; }

python3 -c "
import json;d=json.load(open('$OC_MCP_STATE/expiry.json'));assert 'beta-remote' in d, d;print('PASS expiry recorded')"

out=$(python3 "$BIN" doctor --json 2>&1); ck "doctor --json" 0 $?
echo "$out" | python3 -c "import sys,json;d=json.load(sys.stdin);assert d['servers']==2,d;print('PASS doctor sees 2 foreign servers')"

echo "---"
[ $fail -eq 0 ] && echo "FOREIGN-MCP PROOF: all checks passed" || echo "FOREIGN-MCP PROOF: FAILURES"
rm -rf "$T"
exit $fail
