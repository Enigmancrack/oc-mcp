# Handoff — how `oc-mcp` is built

Everything you need to change it without reading all 1200 lines first.

## Mental model

`oc-mcp` is a **stateless CLI over three text files** plus an optional **plugin** that calls it.
There is no daemon and no database.

| Layer | File | Owns |
|---|---|---|
| Policy | `~/.config/oc-mcp/config.json` | `always[]`, `ttl_minutes`, `hidden_by_default`, `stop_when_hidden`, `intents` |
| Visibility | `<opencode.json>` `permissions[]` | one deny rule per hidden server: `<name>_*` |
| Process state | `<opencode.json>` `mcp.servers.<name>.disabled` | `true` = not spawned |
| Expiry | `~/.local/state/oc-mcp/expiry.json` | `{"<server>": <epoch>}`, applied by the reaper |
| Optional mirror | `--manifest <file>` | same permission list, for config-sync tools |
| Automation | `plugins/mcp-activator.ts` | scoring + activation at request time |
| Cleanup | `systemd/oc-mcp-reaper.timer` | `reap` + `prune` every 60 s |

Invariant: **a server is hidden exactly when a deny rule for `<name>_*` exists.** The live config
is the single source of truth; `expiry.json` only says when to hide it again. `doctor` compares
live rules, the optional manifest and the expiry file.

## Code map (`oc-mcp`, ~1200 lines, Python 3 stdlib)

| Area | Lines (approx.) | Notes |
|---|---|---|
| paths + env | 60–110 | `OC_MCP_CONFIG`, `OC_MCP_MANIFEST`, `OC_MCP_STATE`, `OC_MCP_SETTINGS`, `OC_MCP_INTENTS`, `OC_MCP_NO_RELOAD` |
| settings | 100–160 | `load_settings()`, `core()`, `stop_when_hidden()` |
| permission engine | 180–300 | `set_denied()`, `is_denied()`, `Tx.hide/show` (`stop=` sets `disabled`) |
| atomic writes | 240–300 | `save_pair()` — temp file + `os.replace`, both files or neither |
| lock | 300–330 | `state_lock()` — `flock`, 50 × 100 ms → rc 3 |
| readiness | 330–365 | `wait_ready()` — poll `opencode mcp list`, 0.25 s, 25 s budget |
| apply | 440–500 | `apply_cfg(names, hidden, keep_running, ...)` |
| suggest | 520–640 | `fold()` (NFKD), `tokens()`, `tok_match()`, `suggest()`, `target_servers()` |
| commands | 600–1000 | `cmd_*` — one function per subcommand |
| argparse | 1040–1120 | `build_parser()`, `sub()` |
| dispatch | 1120+ | `main()` |

Rule: **no server name in the code.** Any literal name belongs in the user's config or in an
intent map. `tests/test_oc_mcp.py` enforces the behaviour, not the names.

## Adding a subcommand

1. `def cmd_foo(args...) -> int` returning the exit code.
2. `sp = sub("foo", "one line help")` in `build_parser()`; add flags with `sp.add_argument`.
3. Dispatch in `main()`: `if cmd == "foo": return cmd_foo(...)`.
4. Test it in `tests/test_oc_mcp.py` (CLI tests use a fake `PATH` with `opencode`/`systemctl`
   stubs and `OC_MCP_NO_RELOAD=1`).
5. Every write goes through `Tx` + `state_lock()`; never write `opencode.json` directly.

## Changing the scoring

`suggest()` returns `[(server, score)]`. Inputs per server: exact name token `+3`, name part
prefix `+1`, intent keyword `+1`, tool-name token `+2`. `fold()` strips diacritics (NFKD) and
lowercases; `tok_match()` accepts exact or prefix matches of length ≥ 4, both directions, which
handles Czech inflection (`sachovou` → `sach`).

The plugin calls `oc-mcp suggest --json --top 1` — one scoring implementation, two consumers.
Keep it that way; the plugin must not grow its own matcher.

## Plugin rules (non-negotiable)

- Fail open, always: no throw can escape a hook; timeouts 1.5 s (suggest) / 15 s (activate).
- Never touch `always[]` servers.
- Max one activation per prompt per session; dedupe by text hash.
- Ignore harness text: subagent briefs, `<system-update>`, `<background-result>`,
  `<conversation-checkpoint>`, anything > 1500 chars.
- Push the system line **before** activating: the config write can reload the plugin context.
- Activation is a detached spawn (`MCP_ACTIVATOR_SYNC=1` for synchronous tests only).
- Stopped server → hint, not activation: a wrong guess must not cost 15 s.

## Tests

```bash
python3 tests/test_oc_mcp.py          # 51 unit + CLI tests, temp dirs only
bash tests/accept.sh                  # 10 acceptance gates (help, doctor, lock, no sleeps, ...)
bun tests/activator_smoke.mjs         # 4 plugin cases, temp config/settings/log
```

All three must be green before a commit. `accept.sh` also asserts that nothing outside the repo
was modified during the run.

## Known issues

| Issue | Status |
|---|---|
| `github-mcp-server` logs `duplicate initialize received` after a reload | upstream; needs a full OpenCode restart, not fixable here |
| Config write triggers OpenCode's watcher → stream hiccup | inherent to live config edits; writes are batched into one pass |
| Cold start 3–15 s | `always[]` for daily drivers, `--keep-running` for "hidden but warm" |
| `suggest` is keyword matching | intentional: offline, deterministic, zero tokens |

## Release checklist

1. `python3 tests/test_oc_mcp.py`, `bash tests/accept.sh`, `bun tests/activator_smoke.mjs`.
2. `node_modules/.bin/tsc --noEmit --strict --target es2022 --module commonjs --types node plugin/*.ts`.
3. `./install.sh` on a clean-enough machine; `oc-mcp doctor --json` → `"ok": true`.
4. Bump `VERSION` in `oc-mcp` and the `CHANGELOG` section of the release notes.
5. `git tag vX.Y.Z && git push --tags`.
