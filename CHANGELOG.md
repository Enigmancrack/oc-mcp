# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [5.0.0] - 2026-12-07

oc-mcp stops being OpenCode-only. The deny-rule mode that shipped in 1.0 is unchanged and is
still the default; 5.0 adds a second way to reach the same servers from *any* MCP client.

### Added

- **Proxy mode** — `oc-mcp proxy` is one stdio MCP server in front of N child MCP servers.
  Children are spawned lazily on first use, restarted when they die, drained on shutdown, and
  capped by `max_children` (default 8) so a fan-out storm degrades to an `isError` tool result
  instead of N processes. Implementation: `ocmcp/proxy.py`, `ocmcp/children.py`,
  `ocmcp/jsonrpc.py` (newline-delimited framing, JSON-RPC 2.0 error codes).
- **Six meta-tools** for clients that have no system prompt to explain the gateway:
  `mcp_list`, `mcp_search`, `mcp_activate`, `mcp_deactivate`, `mcp_status`, `mcp_call`
  (`ocmcp/meta.py`). Descriptions are written for a model with no prior context; every handler
  failure becomes an `isError` result instead of a protocol-level crash.
- **`oc-mcp import` / `oc-mcp export`** for seven client configs — OpenCode, Claude Desktop,
  Cursor, VS Code, Gemini CLI, Zed, Codex (TOML) — plus a `generic` JSON target
  (`ocmcp/discovery.py:166`). `import` reads every detected config into
  `~/.config/oc-mcp/servers.json`; `export --to <client>` prints the snippet and `--write`
  merges it into that file after taking a backup, never replacing the user's other entries.
- **`oc-mcp clients`** — lists every known client, whether its config exists, whether it already
  points at the proxy, and which servers it declares directly.
- **`oc-mcp mode [opencode|proxy|hybrid]`** — prints or persists the mode and shows the matching
  client snippet. `hybrid` keeps the OpenCode plugin on deny rules *and* exposes the proxy.
- **Cross-platform process backend** (`ocmcp/procs.py`) — `/proc` on Linux, `ps` on macOS,
  `tasklist`/`wmic` on Windows, each with a descendant walk and a graceful-then-forceful
  kill-tree. Linux stays the fully supported target; on Windows process control is best-effort.
- **Packaging** — `pyproject.toml` (PEP 621, hatchling, zero runtime dependencies),
  `oc-mcp = ocmcp.cli:main`, `uv build` producing sdist + wheel. The wheel ships the same
  `./oc-mcp` file as `ocmcp/_cli.py`, so `pipx install oc-mcp` and `install.sh` run byte-identical
  CLI code.
- `tests/bench_tokens.py` — reproducible measurement behind the README token claim.

### Changed

- **README** repositioned from "OpenCode MCP manager" to a universal MCP gateway, with the
  measured headline instead of a rounded one: **522 tokens vs 1815 tokens for 12 servers —
  3.48× fewer**, which is what `python3 tests/bench_tokens.py` prints.
- **`install.sh`** also installs the `ocmcp/` package into `~/.local/lib/oc-mcp` and links it into
  `~/.local/bin`, so proxy mode works from the shell install path without a checkout; it honours
  `HOME`, never overwrites an existing policy file, and is idempotent on re-run.
- The version now lives in three places that CI gates against each other: `./oc-mcp` (`VERSION`),
  `ocmcp/__init__.py` (`__version__`) and `package.json`.
- `oc-mcp doctor` gained proxy-aware, report-only warnings.

### Fixed

- `doctor` silently accepted the same server being reachable **twice** — once directly from the
  client config and once through the proxy — which yields two engines and two writers of the same
  state. It now names the duplicate exposure, and names remote/HTTP entries inside
  `servers.json` that the proxy cannot spawn (`proxy_warnings()`, `oc-mcp:1576`).
- A chatty child's stderr can no longer reach the client's JSON-RPC stream: every child is
  spawned with stderr redirected to a per-server log file in the state directory
  (`ocmcp/children.py:321`), so a warning printed by a child cannot corrupt framing.
- `ocmcp/cli.py` resolves both layouts — the build-time `ocmcp/_cli.py` inside an installed
  distribution and `./oc-mcp` next to the package in a checkout — instead of assuming the
  current directory, and reports a clear error when neither exists.

### Migration

- **From 4.x there is nothing to do.** No config format changed, no subcommand was removed, and
  deny-rule mode is still the default — 5.0 is a superset of 4.2.
- The proxy is **opt-in**: `oc-mcp mode hybrid` (or `oc-mcp mode proxy`) writes the mode and
  prints the snippet for your client. Without that command, `oc-mcp proxy` only runs when you
  start it yourself.
- Optional: `oc-mcp import --write` to seed `~/.config/oc-mcp/servers.json` from the client
  configs already on the machine.

## [4.2.0] - 2026-12-05

### Added

- `oc-mcp doctor` diagnoses a second writer of `mcp.*` (another engine, a system unit or a
  hand-edited config) and names the unit when it can resolve one from the cgroup.

## [4.1.1] - 2026-12-05

### Fixed

- The engine guard unwraps `env`/`exec`/`timeout`/`sudo`/`bash -c`, splits on shell separators
  and `=`, and refuses any token containing `opencode`, so a wrapped second engine is caught.
- `blockedServers` returns a plain list (tsc strict).

[Unreleased]: https://github.com/Enigmancrack/oc-mcp/compare/v5.0.0...HEAD
[5.0.0]: https://github.com/Enigmancrack/oc-mcp/compare/v4.2.0...v5.0.0
[4.2.0]: https://github.com/Enigmancrack/oc-mcp/compare/v4.1.1...v4.2.0
[4.1.1]: https://github.com/Enigmancrack/oc-mcp/compare/v4.1.0...v4.1.1
