#!/usr/bin/env bash
# scripts/deploy.sh — install oc-mcp v2 into the operator's home.
#
# Operator step: workers never run this and never write ~/.local/bin or ~/.config.
#
#   scripts/deploy.sh            install / upgrade
#   scripts/deploy.sh --dry-run  print the commands, touch nothing
#   scripts/deploy.sh --force    overwrite ~/.config/opencode/mcp-intents.json
#
# Installs:
#   ~/.local/bin/oc-mcp                        (from repo ./oc-mcp)
#   ~/.config/opencode/mcp-intents.json        (only when absent, unless --force)
#   ~/.config/systemd/user/oc-mcp-reaper.service
#   ~/.config/systemd/user/oc-mcp-reaper.timer
# and enables the timer (one reaper for every expiry, no per-activation timers).

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${OC_MCP_BIN_DIR:-$HOME/.local/bin}"
UNIT_DIR="${OC_MCP_UNIT_DIR:-$HOME/.config/systemd/user}"
OPENCODE_DIR="${OC_MCP_OPENCODE_DIR:-$HOME/.config/opencode}"
INTENTS="$OPENCODE_DIR/mcp-intents.json"

DRY=""
FORCE=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "deploy: unknown argument: $arg" >&2; exit 2 ;;
  esac
done

run() {
  if [ -n "$DRY" ]; then
    printf '  %s\n' "$*"
  else
    "$@"
  fi
}

say() { printf '%s\n' "$*"; }

say "repo:  $REPO"
say "bin:   $BIN_DIR/oc-mcp"
say "units: $UNIT_DIR/oc-mcp-reaper.{service,timer}"
say "intents: $INTENTS"

# 0. sanity: the script must be a working python3 program
say "== syntax check"
run python3 -m py_compile "$REPO/oc-mcp"

# 1. binary
say "== install binary"
run install -Dm755 "$REPO/oc-mcp" "$BIN_DIR/oc-mcp"

# 2. intents map — never clobber a locally edited map without --force
say "== install intents map"
if [ -e "$INTENTS" ] && [ -z "$FORCE" ]; then
  say "  keep existing $INTENTS (use --force to overwrite)"
else
  run install -Dm644 "$REPO/mcp-intents.json" "$INTENTS"
fi

# 2b. plugin (activator) — a real file in the plugin dir, imported core next to it
say "== install plugin"
if [ -f "$REPO/plugin/mcp-activator.ts" ]; then
  run install -Dm644 "$REPO/plugin/mcp-activator.ts" "$OPENCODE_DIR/plugins/mcp-activator.ts"
  run install -Dm644 "$REPO/plugin/activator-core.ts" "$OPENCODE_DIR/plugins/activator-core.ts"
else
  say "  skip: $REPO/plugin/mcp-activator.ts not built yet"
fi

# 3. systemd units
say "== install reaper units"
run install -Dm644 "$REPO/systemd/oc-mcp-reaper.service" "$UNIT_DIR/oc-mcp-reaper.service"
run install -Dm644 "$REPO/systemd/oc-mcp-reaper.timer" "$UNIT_DIR/oc-mcp-reaper.timer"
run systemctl --user daemon-reload
run systemctl --user enable --now oc-mcp-reaper.timer

# 4. retire the old per-activation transient timers (one reaper replaces them)
if [ -z "$DRY" ]; then
  mapfile -t stale < <(systemctl --user list-units --all --plain --no-legend 'oc-mcp-off-*' 2>/dev/null | awk '{print $1}')
  for unit in "${stale[@]:-}"; do
    [ -n "$unit" ] || continue
    say "  stopping stale timer $unit"
    systemctl --user stop "$unit" 2>/dev/null || true
  done
fi

# 5. state dir, then health
if [ -z "$DRY" ]; then
  mkdir -p "$HOME/.local/state/oc-mcp/backup"
  say "== doctor"
  "$BIN_DIR/oc-mcp" doctor --json || say "  doctor rc=$? — see the problems above"
  say "== status"
  "$BIN_DIR/oc-mcp" status --json || true
fi

say "done. timer: systemctl --user list-timers oc-mcp-reaper.timer"
