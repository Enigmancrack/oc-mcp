# Handoff — how `oc-mcp` is built

Everything you need to change it without reading all 2642 lines first.

## Mental model: intent vs reality

`oc-mcp` is a **stateless CLI over a few text files** plus an optional **plugin** that calls it.
There is no daemon and no database. What changed in 4.0 is that the CLI no longer confuses the
files it writes with the machine it runs on.

| | Where it lives | Who writes it |
|---|---|---|
| **Intent** — policy | `~/.config/oc-mcp/config.json`, nearest `.oc-mcp.json` | `init`, the operator |
| **Intent** — visibility | `<opencode.json>` `permissions[]`, one deny rule `<name>_*` per hidden server | `hide`/`show` via `Tx` |
| **Intent** — process state | `<opencode.json>` `mcp.servers.<name>.disabled` | `hide(stop=True)` |
| **Intent** — expiry | `<state>/expiry.json` `{"<server>": <epoch>}` | `on`, `reap` |
| **Reality** | `/proc` — which pids actually run | the kernel; read by `proc_table()` |
| **Reconciliation** | `reconcile()` | SIGTERM → 3 s → SIGKILL, logged |
| **Automation** | `plugins/mcp-activator.ts` | scoring, activation, cooldown |
| **Cleanup** | `systemd/oc-mcp-reaper.timer` | `reap` + `reconcile` + `prune` every 60 s |

Invariant 1: **a server is hidden exactly when a deny rule for `<name>_*` exists** in the live
config (and in the optional manifest, written in the same pass).

Invariant 2: **intent is not evidence.** `disabled: true` and a deny rule say what the CLI wants;
only a matching process in `/proc` says whether the RAM came back. `ps` and `doctor` compare the
two and call the mismatch a zombie; `reconcile` is the only thing that kills.

Invariant 3: **the kill is conservative.** A pid is a candidate only if its argv matches that
server's configured `command[0]` + args (`matches_command()`), it is not `opencode`, not this
process, and not an ancestor of it (`proc_ancestors()`). A bare deny rule with no `disabled` —
i.e. `off --keep-running` — is never a stop order (`should_be_stopped()`); neither is a future
TTL, or a server in `always`.

## The one-engine rule

All MCP servers must be children of **one** `opencode serve`. Two engines mean every server exists
twice: double RAM, two ports, and `oc-mcp off` reaches only the copy that the config file
influences — the other keeps running, which is exactly the zombie class this repo now measures.
The engine is never a kill target.

`doctor` detects engines by process table + cgroup unit (`engine_rows()`, `unit_for_engine()`),
prints pid/port/child count/unit per engine, and:

- `warnings` always names the extra engine and the unit that started it — report only;
- `problems` (rc=1) only if the extra engine is actually running servers from this config.

Nothing in `install.sh`, the CLI or the plugin stops, disables or masks an engine unit. If your
box starts a second engine from a user unit (the reference box had a `god-front`-style unit —
`enigma-god-front.service` — and an `/etc/systemd/system/enigma-engine.service`), the operator
disables it by hand:

```bash
# documented, never executed by this repo — inspect before you touch it
systemctl --user status  enigma-god-front.service
systemctl --user disable --now enigma-god-front.service
# if the extra engine comes from a system unit instead:
systemctl status enigma-engine.service
```

After that, confirm the effect with reality, not with a unit file:

```bash
oc-mcp doctor --json | python3 -m json.tool | sed -n '/"engines"/,/]/p'
oc-mcp ps
```

If `engines` still lists two pids, something else restarted it; `doctor` names the unit when it
can resolve one from the cgroup, otherwise it says `unknown unit`.

## Code map (`oc-mcp`, 2642 lines, Python 3 stdlib)

| Area | Lines (approx.) | Notes |
|---|---|---|
| header + env | 1–105 | `OC_MCP_CONFIG`, `OC_MCP_MANIFEST`, `OC_MCP_STATE`, `OC_MCP_SETTINGS`, `OC_MCP_INTENTS`, `OC_MCP_NO_RELOAD` |
| settings | 106–175 | `SETTINGS_DEFAULTS`, `project_settings()`, `resolve_settings_path()`, `load_settings()`, `setting_int()` |
| basics | 177–275 | `log()`, `servers()`, `is_denied()`, `set_denied()`, `policy()` |
| lock + atomic writes | 276–396 | `state_lock()` (flock, 50 × 100 ms → rc 3), `save_pair()`, `_refuse_real_config_in_tests()` |
| engine state | 397–457 | `live_state()`, `wait_ready()`, `reload_engine()` |
| transaction | 458–570 | `Tx` — one read-modify-write pass, `commit()` decides about reload |
| intents / suggest | 580–747 | `fold()` (NFKD), `tokens()`, `tok_match()`, `suggest()`, `score_all()` |
| commands | 748–1289 | `cmd_*`, one function per subcommand |
| proxy + v5 commands | 1290–1649 | `cmd_proxy`, `_discovery`, `cmd_export`/`cmd_import`/`cmd_clients`/`cmd_mode`, `proxy_warnings`, `parse_ttl` |
| process table | 1650–1894 | `proc_info()`, `proc_table()`, `matches_command()`, `server_processes()`, `should_be_stopped()` |
| reconcile | 1895–2010 | `kill_tree()` (TERM, grace, KILL), `reconcile()` (`--dry-run`, `--json`) |
| engines / doctor data | 2011–2206 | `unit_dirs()`, `engine_rows()`, `zombie_rows()`, `engine_warnings()`, `doctor()` |
| ps / trace / stats | 2207–2401 | `ps_rows()`, `cmd_trace()`, `log_events()`, `stats_extra()`, `last_use()` |
| argparse | 2402–2538 | `build_parser()`, `sub()` |
| dispatch | 2539+ | `main()`; settings path resolved here once per call |

Rule: **no server name in the code.** Any literal name belongs in the user's config or in an
intent map. `foreign_proof.sh` greps the shipped files for the reference servers by word boundary
and fails on a leak; the negation keyword list is data too (`intents/*.json`).

## Log grammar (the only durable history)

`~/.local/state/oc-mcp/log`, one line, `<iso> <verb> <server> [k=v ...]`:

| Verb | Written by | Read by |
|---|---|---|
| `show` / `hide` / `stop` | `Tx.commit()` | `stats`, `trace`, `last_use`, `last_source` |
| `reap` | `cmd_reap` (expiry) | `stats` (false activations) |
| `idle` | `cmd_reap` (`idle_minutes`) | `stats` |
| `kill` | `reconcile` (real kills only) | `trace`, `stats` |

`stats_extra()` recomputes everything from these lines: kept/saved tokens from the live rules,
process-hours from hide→show intervals (open intervals count if still hidden), false activations
from a `reap` within 60 s of a `show`. The plugin log (`$MCP_ACTIVATOR_LOG`) is separate and is
read only by `trace`, `last_source()` and `last_use()`.

## Adding a subcommand

1. `def cmd_foo(args...) -> int` returning the exit code.
2. `sp = sub("foo", "one line help")` in `build_parser()`; add `--json` when the output is data.
3. Dispatch in `main()`: `if cmd == "foo": return cmd_foo(...)`.
4. Test it in `tests/test_oc_mcp.py` (CLI tests use a fake `PATH` with `opencode`/`systemctl`
   stubs, `OC_MCP_NO_RELOAD=1`, `OC_MCP_TEST_GUARD=1`, temp dirs).
5. Every write goes through `Tx` + `state_lock()`; never write `opencode.json` directly. If the
   command changes visibility, call `reconcile(quiet=True)` at the end — intent without
   enforcement is the bug this repo exists to avoid.

## Changing the scoring

`suggest()` returns `[(server, score)]`. Inputs per server: exact name token `+3`, name part
prefix `+1`, intent keyword `+1`, tool-name token `+2`. `fold()` strips diacritics (NFKD) and
lowercases; `tok_match()` accepts exact or prefix matches of length ≥ 4, both directions, which
handles Czech inflection (`sachovou` → `sach`).

The plugin calls `oc-mcp suggest --json --top 1` — one scoring implementation, two consumers.
Keep it that way; the plugin must not grow its own matcher. Negative keywords are the exception:
the plugin owns that filter (`isNegative()` in `activator-core.ts`) and reads the list from the
intent map.

## Plugin rules (non-negotiable)

- Fail open, always: no throw can escape a hook; timeouts 1.5 s (suggest) / 15 s (activate).
- Decision order in `decideActivation()`: mode → empty → harness → no candidate → floor →
  negative → cooldown → core → stopped → already-active → session-used → cap → activate/hint.
- Negative keywords: text names the server **and** carries a keyword → skip, whatever the score.
- Cooldown: `state/cooldown.json`, `{server: epoch_s}`; stamped on every plugin-initiated `off`
  and when an out-of-band `oc-mcp off` is observed; pruned when the server is visible again.
- Cap: 2 servers per session; the third gets one hint line, no config write.
- Never touch `always[]` servers. Max one activation per prompt per session (text-hash dedupe).
- Ignore harness text: subagent briefs, `<system-update>`, `<background-result>`,
  `<conversation-checkpoint>`, anything > 4000 chars.
- Push the system line **before** activating: the config write can reload the plugin context.
- Activation is a detached spawn (`MCP_ACTIVATOR_SYNC=1` for synchronous tests only).
- Stopped server → hint, not activation: a wrong guess must not cost 15 s.
- `session_end` runs a detached `oc-mcp off` (5 s budget) for the servers this session armed.

## Tests

```bash
python3 tests/test_oc_mcp.py          # 86 unit + CLI tests, temp dirs only
bash tests/accept.sh                 # acceptance gates (suite, corpus, proofs, hygiene, tsc)
bash tests/foreign_proof.sh          # 3 unknown servers, no intent map, no name leaks
bash tests/zombie_proof.sh           # TERM-ignoring fake server dies; foreign process survives
OC_MCP_NO_RELOAD=1 MCP_ACTIVATOR_SYNC=1 bun tests/activator_smoke.mjs
node_modules/.bin/tsc --noEmit --strict --target es2022 --module commonjs --types node plugin/*.ts
```

All must be green before a commit. The corpus in `test_oc_mcp.py` holds 30 sentences — 15 that
must arm the right server at top-1 and 15 that must stay inactive — because "it does not activate
on status questions" is a testable claim, not a hope. `zombie_proof.sh` is the regression guard
for the original bug: a fake server that ignores SIGTERM must be gone within 5 s, an unrelated
`sleep` and an `opencode`-named process must still be alive.

## Known issues

| Issue | Status |
|---|---|
| A second `opencode serve` engine → servers exist twice | detected and reported by `doctor` (`engines`, `warnings`), never auto-fixed; operator disables the unit (above) |
| Process stops are POSIX-only (`/proc`, `pgid`) | win32 backend exists; Windows process control is best-effort |
| `github-mcp-server` logs `duplicate initialize received` after a reload | upstream; needs a full OpenCode restart, not fixable here |
| Config write triggers OpenCode's watcher → stream hiccup | inherent to live config edits; writes are batched into one pass |
| Cold start 3–15 s | `always[]` for daily drivers, `--keep-running` for "hidden but warm" |
| `suggest` is keyword matching | intentional: offline, deterministic, zero tokens |
| `stats` false activations are a heuristic (reap within 60 s) | good enough to tune `score_floor`; not a precise label |

## Release checklist

1. `python3 tests/test_oc_mcp.py`, `bash tests/accept.sh`, `bash tests/foreign_proof.sh`,
   `bash tests/zombie_proof.sh`, `bun tests/activator_smoke.mjs`.
2. `node_modules/.bin/tsc --noEmit --strict --target es2022 --module commonjs --types node plugin/*.ts`.
3. `bash -n install.sh`; run `./install.sh` on a clean-enough machine; `oc-mcp doctor --json` →
   `"ok": true`, `"zombies": []`, one engine.
4. Bump `VERSION` in `oc-mcp` and the release notes.
5. `git tag vX.Y.Z && git push --tags`.

## v5

v5 adds the **proxy**: one stdio MCP server that fronts N child servers, so any MCP client
(Claude Desktop, Cursor, VS Code, Codex, Gemini, Zed) can use the same lazy-loading story
OpenCode has had since v1. The native deny-rule mode is untouched and remains the default.
Read [`ARCHITECTURE.md`](ARCHITECTURE.md) before changing anything in `ocmcp/`.

### New files

| File | Role |
|---|---|
| `ocmcp/__init__.py` | package marker; `__version__ = "5.0.0"`, kept in step with the CLI's `VERSION` |
| `ocmcp/cli.py` | console-script entry (`ocmcp.cli:main`); executes the packaged `_cli.py` copy of `./oc-mcp` (or the checkout file) and forwards argv |
| `pyproject.toml` | hatchling build, no runtime deps, entry point `oc-mcp = ocmcp.cli:main`; wheel force-includes `./oc-mcp`, `intents/` and the systemd units |
| `ocmcp/jsonrpc.py` | newline-delimited framing, error codes, `read_message`/`write_message` |
| `ocmcp/children.py` | `Child` + `ChildManager`: spawn, handshake, restart, drain |
| `ocmcp/meta.py` | `META_TOOLS`, `META_NAMES`, six handlers, `handle()` |
| `ocmcp/proxy.py` | `ProxyServer` dispatch, resources/prompts passthrough, `build_server()`, `serve()` |
| `ocmcp/discovery.py` | `CLIENTS`, `client_paths`, `detect`, `import_servers`, `export_config`, `write_config` |
| `ocmcp/procs.py` | process table for linux/darwin/win32, `descendants`, `kill_tree` |
| `tests/test_proxy.py`, `tests/proxy_proof.sh` | meta-tool surface, spawn/restart/namespacing, end-to-end stdio |
| `tests/test_procs.py`, `tests/test_discovery.py` | backends and client adapters |
| `tests/test_cli_v5.py`, `tests/bench_tokens.py` | `import`/`export`/`clients`/`mode` + doctor warnings; token measurement |

Installed layout: the CLI keeps its single file at `~/.local/bin/oc-mcp`. `install.sh` copies the
package to `~/.local/lib/oc-mcp/ocmcp` and symlinks it to `~/.local/bin/ocmcp`. Both are needed
because the CLI looks in two places: `_discovery()` (`oc-mcp:1322-1332`) inserts
`~/.local/lib/oc-mcp` itself, which covers `import`/`export`/`clients`/`mode`; `cmd_proxy()`
(`oc-mcp:1291-1294`) inserts only the script's own directory, so the symlink beside the CLI is
what makes `proxy` importable with no `PYTHONPATH` and no edit to the CLI file. Verified on a
throwaway `HOME`: `~/.local/bin/oc-mcp proxy` answers `initialize` + `tools/list` with the six
meta-tools.

Packaged layout (5.0.0): `pyproject.toml` ships the same `./oc-mcp` file inside the wheel as
`ocmcp/_cli.py`, so `pipx install oc-mcp` / `uv tool install oc-mcp` and `install.sh` run
byte-identical CLI code — there is no second copy to keep in sync. `ocmcp/cli.py` is only a
finder plus `argv` forwarder; `_cli.py` is generated by hatchling's `force-include` at build
time and must never be committed. The version lives in three places that the release wave
gates in CI: `oc-mcp` (`VERSION`), `ocmcp/__init__.py` (`__version__`) and `package.json`.

### Adding a meta-tool

1. Append one dict to `META_TOOLS` in `ocmcp/meta.py`: `name`, `description` (write it for a
   model that has no system prompt: say what to do next), `inputSchema`.
2. Add the name to `META_NAMES` — `proxy.py` uses that tuple to decide "meta or child tool".
3. Write `def _foo(args, manager, settings, suggest_fn)` returning `_text(...)` or `_error(...)`
   and register it in `_HANDLERS`. Read `manager.status()`/`manager.children()`; never touch
   `manager._children` (the accessor exists precisely so `proxy.py` does not).
4. If the tool can change the set of active servers, do nothing extra: `_tools_call()` compares
   `_active_names()` before and after and queues `notifications/tools/list_changed`
   (`proxy.py:210-223`).
5. Test it in `tests/test_proxy.py` at the JSON-RPC level, not through the handler function.

Rule: a meta handler must never raise. `handle()` wraps everything in `try/except` and turns a
failure into an `isError` tool result, because a protocol-level crash kills the client session.

### Adding a client adapter

1. `CLIENTS` in `ocmcp/discovery.py:166` — append the name; `detect()` and `import`/`export`
   iterate it in this order, which is also the merge order.
2. `_CLIENT_TABLE` (`:169`) — the keys that hold the `{name: spec}` map inside that client's
   document (`("mcp", "servers")` for OpenCode, `("mcpServers",)` for Claude/Cursor/Gemini,
   `("servers",)` for VS Code, `("context_servers",)` for Zed, `("mcp_servers",)` for Codex).
3. `client_paths(client, start=None)` (`:195`) — candidate paths in priority order, first
   existing wins. Keep platform-specific candidates conditional (the Windows `%APPDATA%` Claude
   path is appended only when `_appdata()` is not `None`) and add a test asserting the Linux path
   count stays stable.
4. Import: `import_servers(client, path)` (`:346`) — flat `{name: {command, args, env}}`
   documents go through `_import_simple`; a different shape gets its own `_import_<client>`
   (see `_import_zed`, `_import_codex`). Output must be the `_normalise_spec` shape:
   `{"command": [argv...], "env": {}, "cwd": None, "url": None}`.
5. Export: `export_config()` (`:428`) returns a *partial document* for JSON clients and a TOML
   string for Codex; `_export_entry()` (`:408`) is where the per-client entry shape lives
   (`type: "stdio"` for VS Code, `type: "local"` + `enabled` for OpenCode, `command: {path, args}`
   for Zed).
6. Writing: `write_config(client, path, payload)` (`:621`) merges, backs up, and only allows the
   paths it is allowed to touch (Codex: `~/.codex/config.toml`). Never add a code path that
   rewrites an `opencode.json` as a servers document — `import` refuses that on purpose.
7. Tests: one assertion in `tests/test_discovery.py` (paths + import/export round trip) and one
   in `tests/test_cli_v5.py` (`export --to <client> | python3 -m json.tool`).

### Adding a proc backend

1. `backend()` (`ocmcp/procs.py:73`) resolves the platform per call, never at import: importing
   the module must not touch `/proc`, `ctypes.windll` or run `subprocess`.
2. `iter_processes()` (`:311`) dispatches to `_iter_linux()` / `_iter_darwin()` /
   `_iter_win32()`. A new backend is `_iter_<name>()` returning `list[ProcInfo]`, raising
   `RuntimeError("unsupported platform")` only when actually used.
3. `ProcInfo` carries `pid, ppid, argv, state, rss_kb` and **no pgid**: `proc_table_via_procs()`
   in the CLI re-derives the group with `os.getpgid()` precisely because of that
   (`oc-mcp:1682-1690`). Keep it that way or the dict view breaks `kill_tree()`.
4. A pid that vanishes mid-scan is skipped, never fatal; `state` may be `""` when the platform
   does not expose it (darwin). Document the approximation in the module docstring — `argv` on
   macOS is split on whitespace and is therefore lossy.
5. `descendants(pid)` and `kill_tree(pid, grace=3.0)` build on the table; test both in
   `tests/test_procs.py` with a real `sleep` child, and assert that `oc-mcp`'s own ancestor chain
   and `opencode` are never kill targets.

### Rule: one scoring implementation

`suggest()` in the CLI is the only matcher. The plugin calls `oc-mcp suggest --json --top 1`; the
proxy passes the same function into `ProxyServer(suggest_fn=...)` for `mcp_search`. Two
implementations would drift and the numbers in `stats` (false activations) would stop meaning
anything. If scoring must change, change `suggest()`/`fold()`/`tok_match()` and re-run the
30-sentence corpus — never add a second matcher to a client, a plugin or `meta.py`. The negative
keyword filter is the one documented exception, and it is data (`intents/*.json`), applied by the
plugin.

### Measured claim

`tests/bench_tokens.py` computes chars/4 for the six meta-tools versus the `tools/list` of 12
fake servers and prints the ratio. The README quotes its output with the measurement date. If you
change `META_TOOLS` descriptions or add client entries, re-run it and update the README line —
an unmeasured number in the docs is a bug.

