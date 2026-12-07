#!/usr/bin/env bash
# Install oc-mcp: CLI, plugin, systemd reaper, policy file, ocmcp/ package.
# Everything lands in the user's home. Nothing is started except the user timer.
# Idempotent: re-running never overwrites an existing policy file or intent map.
#   OC_MCP_INSTALL_NO_SYSTEMD=1   skip every systemctl call (containers, tests)
#   BIN_DIR/PLUGIN_DIR/UNIT_DIR/CONF_DIR/STATE_DIR/LIB_DIR  override install paths
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
LIB_DIR="${LIB_DIR:-$HOME/.local/lib/oc-mcp}"
PLUGIN_DIR="${PLUGIN_DIR:-$HOME/.config/opencode/plugins}"
UNIT_DIR="${UNIT_DIR:-$HOME/.config/systemd/user}"
CONF_DIR="${CONF_DIR:-$HOME/.config/oc-mcp}"
STATE_DIR="${STATE_DIR:-$HOME/.local/state/oc-mcp}"
NO_SYSTEMD="${OC_MCP_INSTALL_NO_SYSTEMD:-0}"

say() { printf '  %s\n' "$*"; }

echo "oc-mcp install"
mkdir -p "$BIN_DIR" "$PLUGIN_DIR" "$UNIT_DIR" "$CONF_DIR" "$STATE_DIR/backup"

# ---------------------------------------------------------------- cli + plugin
say "cli      $BIN_DIR/oc-mcp"
install -m755 "$REPO/oc-mcp" "$BIN_DIR/oc-mcp"
VERSION="$("$BIN_DIR/oc-mcp" --version)"
say "version  $VERSION"

say "plugin   $PLUGIN_DIR/mcp-activator.ts + activator-core.ts"
install -m644 "$REPO/plugin/mcp-activator.ts" "$REPO/plugin/activator-core.ts" "$PLUGIN_DIR/"

# ---------------------------------------------------------------- ocmcp package
# The CLI is a single file that imports `ocmcp` lazily. Two lookup paths matter:
#   * `_discovery()` (oc-mcp:1329) inserts ~/.local/lib/oc-mcp itself, so
#     import/export/clients/mode work from this copy alone;
#   * `cmd_proxy()` (oc-mcp:1293) inserts only the script's own directory, so the
#     package is also linked into BIN_DIR next to the CLI (= sys.path[0]).
# Copy + symlink is the PYTHONPATH-free install: no environment variable, no
# edit to the CLI file, and a real directory at BIN_DIR/ocmcp is never replaced.
if [[ -d "$REPO/ocmcp" ]]; then
  say "package  $LIB_DIR/ocmcp"
  mkdir -p "$LIB_DIR"
  rm -rf "$LIB_DIR/ocmcp"
  cp -R "$REPO/ocmcp" "$LIB_DIR/ocmcp"
  find "$LIB_DIR/ocmcp" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
  if [[ -e "$BIN_DIR/ocmcp" && ! -L "$BIN_DIR/ocmcp" ]]; then
    say "link     $BIN_DIR/ocmcp exists and is not a symlink — left alone"
  else
    ln -sfn "$LIB_DIR/ocmcp" "$BIN_DIR/ocmcp"
    say "link     $BIN_DIR/ocmcp -> $LIB_DIR/ocmcp"
  fi
fi

# ---------------------------------------------------------------- policy
# New file: `init` writes every key of SETTINGS_DEFAULTS (always, ttl_minutes,
# hidden_by_default, stop_when_hidden, idle_minutes, cooldown_minutes, score_floor,
# intents). Existing file: never touched — the CLI resolves absent keys from the
# same defaults at runtime, so an older config keeps working unchanged.
POLICY="$CONF_DIR/config.json"
if [[ -f "$POLICY" ]]; then
  missing="$(python3 - "$POLICY" <<'PY'
import json, os, sys
path = sys.argv[1]
defaults = ["version", "always", "ttl_minutes", "hidden_by_default",
            "stop_when_hidden", "idle_minutes", "cooldown_minutes",
            "score_floor", "intents"]
try:
    data = json.load(open(path))
except (OSError, json.JSONDecodeError):
    print("unreadable")
    raise SystemExit(0)
if not isinstance(data, dict):
    print("unreadable")
    raise SystemExit(0)
print(",".join(key for key in defaults if key not in data))
PY
)"
  if [[ "$missing" == "unreadable" ]]; then
    say "policy   $POLICY (kept, unreadable JSON — fix it by hand)"
  elif [[ -n "$missing" ]]; then
    say "policy   $POLICY (kept; defaults apply at runtime for: ${missing//,/, })"
  else
    say "policy   $POLICY (kept)"
  fi
else
  OC_MCP_SETTINGS="$POLICY" "$BIN_DIR/oc-mcp" init >/dev/null
  say "policy   $POLICY (created, always=[], idle_minutes=0, cooldown_minutes=10, score_floor=3)"
fi

INTENTS="$CONF_DIR/intents.json"
if [[ -f "$INTENTS" ]]; then
  say "intents  $INTENTS (kept)"
elif [[ -f "$REPO/intents/cs-en.json" ]]; then
  install -m644 "$REPO/intents/cs-en.json" "$INTENTS"
  say "intents  $INTENTS (example map, edit names)"
fi

# ---------------------------------------------------------------- systemd
say "systemd  $UNIT_DIR/oc-mcp-reaper.{service,timer}"
install -m644 "$REPO/systemd/oc-mcp-reaper.service" "$REPO/systemd/oc-mcp-reaper.timer" "$UNIT_DIR/"
if [[ "$NO_SYSTEMD" == "1" ]]; then
  say "timer    skipped (OC_MCP_INSTALL_NO_SYSTEMD=1)"
elif command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable --now oc-mcp-reaper.timer >/dev/null 2>&1 || true
  say "timer    enabled (reap + reconcile + prune every 60 s)"
else
  say "timer    systemd user session not available - run: systemctl --user enable --now oc-mcp-reaper.timer"
fi

# v1 leftovers: transient per-activation timers
if [[ "$NO_SYSTEMD" != "1" ]] && command -v systemctl >/dev/null; then
  for unit in $(systemctl --user list-timers --all --no-legend 2>/dev/null | awk '{print $NF}' | grep '^oc-mcp-off-' || true); do
    systemctl --user stop "$unit" 2>/dev/null || true
    systemctl --user reset-failed "$unit" 2>/dev/null || true
    say "cleanup  stopped stale $unit"
  done
fi

# ---------------------------------------------------------------- next steps
echo
say "done. next:"
say "  oc-mcp list --short"
say "  oc-mcp init --always <your-always-on-servers> --force"
say "  oc-mcp auto"
say "  oc-mcp ps"
say "  opencode reload"
echo
"$BIN_DIR/oc-mcp" doctor || true
