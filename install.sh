#!/usr/bin/env bash
# Install oc-mcp: CLI, plugin, systemd reaper, policy file.
# Everything lands in the user's home. Nothing is started except the user timer.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
PLUGIN_DIR="${PLUGIN_DIR:-$HOME/.config/opencode/plugins}"
UNIT_DIR="${UNIT_DIR:-$HOME/.config/systemd/user}"
CONF_DIR="${CONF_DIR:-$HOME/.config/oc-mcp}"
STATE_DIR="${STATE_DIR:-$HOME/.local/state/oc-mcp}"

say() { printf '  %s\n' "$*"; }

echo "oc-mcp install"
mkdir -p "$BIN_DIR" "$PLUGIN_DIR" "$UNIT_DIR" "$CONF_DIR" "$STATE_DIR/backup"

say "cli      $BIN_DIR/oc-mcp"
install -m755 "$REPO/oc-mcp" "$BIN_DIR/oc-mcp"

say "plugin   $PLUGIN_DIR/mcp-activator.ts + activator-core.ts"
install -m644 "$REPO/plugin/mcp-activator.ts" "$REPO/plugin/activator-core.ts" "$PLUGIN_DIR/"

if [[ -f "$CONF_DIR/config.json" ]]; then
  say "policy   $CONF_DIR/config.json (kept)"
else
  "$BIN_DIR/oc-mcp" init >/dev/null
  say "policy   $CONF_DIR/config.json (created, always=[])"
fi

if [[ ! -f "$CONF_DIR/intents.json" && -f "$REPO/intents/cs-en.json" ]]; then
  install -m644 "$REPO/intents/cs-en.json" "$CONF_DIR/intents.json"
  say "intents  $CONF_DIR/intents.json (example map, edit names)"
fi

say "systemd  $UNIT_DIR/oc-mcp-reaper.{service,timer}"
install -m644 "$REPO/systemd/oc-mcp-reaper.service" "$REPO/systemd/oc-mcp-reaper.timer" "$UNIT_DIR/"
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user daemon-reload
  systemctl --user enable --now oc-mcp-reaper.timer >/dev/null 2>&1 || true
  say "timer    enabled (reap every 60 s)"
else
  say "timer    systemd user session not available - run: systemctl --user enable --now oc-mcp-reaper.timer"
fi

# v1 leftovers: transient per-activation timers
for unit in $(systemctl --user list-timers --all --no-legend 2>/dev/null | awk '{print $NF}' | grep '^oc-mcp-off-' || true); do
  systemctl --user stop "$unit" 2>/dev/null || true
  systemctl --user reset-failed "$unit" 2>/dev/null || true
  say "cleanup  stopped stale $unit"
done

echo
say "done. next:"
say "  oc-mcp list --short"
say "  oc-mcp init --always <your-always-on-servers> --force"
say "  oc-mcp auto"
say "  opencode reload"
echo
"$BIN_DIR/oc-mcp" doctor || true
