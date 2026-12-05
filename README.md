# oc-mcp — keep MCP tools out of the prompt until they are needed

`oc-mcp` is a small **MCP activator for [OpenCode](https://opencode.ai)**. It keeps every MCP
server you configured out of the model context — no tool schemas, no server instructions — and
brings exactly one back into the very request that needs it.

Two independent switches, both optional:

| Switch | What it saves | Cost |
|---|---|---|
| **Hide** (permission deny `<server>_*`) | prompt tokens (schemas + instructions) | none, tools return in < 1 s |
| **Stop** (`mcp.servers.<name>.disabled`) | RAM (the server process exits) | cold start 3–15 s |

Hiding is the default and the main point: a dozen MCP servers cost thousands of prompt tokens in
*every* request. Stopping is for people who also want the memory back.

```
oc-mcp auto        # hide+stop everything that is not in `always`
prompt: "open a pull request on github"
  → plugin: oc-mcp suggest → github
  → oc-mcp on github --ttl 30m
  → github tools are in the same request, and disappear again after 30 min
```

## Install

```bash
git clone https://github.com/Enigmancrack/oc-mcp ~/projekty/oc-mcp
cd ~/projekty/oc-mcp
./install.sh                 # copies the CLI, plugin and systemd units, then runs doctor
```

`install.sh` is plain `cp` + `systemctl --user`; read it first, it is 40 lines. Nothing is
installed outside `~/.local/bin`, `~/.config/opencode/plugins`, `~/.config/systemd/user` and
`~/.local/state/oc-mcp`.

Requirements: Python 3.10+ (stdlib only), OpenCode 2.x, optional `bun` for the plugin and
systemd user units for the reaper. No dependencies, no daemon, no network calls.

## Quick start

```bash
oc-mcp init --always context7,enigma-memory   # who may never be hidden/stopped
oc-mcp list --short                          # servers, state, tool counts
oc-mcp auto                                  # hide (and stop) the rest
oc-mcp suggest "scrape this article"         # what would be activated
oc-mcp on scrapling --ttl 20m                # activate now
oc-mcp status                                # live connections + expiries
```

`list`, `status`, `suggest`, `doctor` and `stats` all take `--json`.

## How it works

1. **Policy** lives in `~/.config/oc-mcp/config.json` (`oc-mcp init` writes it):

   ```json
   {
     "version": 1,
     "always": ["context7", "enigma-memory"],
     "ttl_minutes": 30,
     "hidden_by_default": true,
     "stop_when_hidden": true,
     "intents": null
   }
   ```

2. **Hiding** is a permission rule appended to `permissions[]` in `opencode.json`:
   `{"action": "<server>_*", "resource": "*", "effect": "deny"}`. The server stays connected, the
   tools never reach the model. If your setup mirrors config into another file (this repo supports
   an optional copy for `opencode-doctrine`), pass it with `--manifest`.
3. **Stopping** sets `mcp.servers.<name>.disabled = true`, so OpenCode does not spawn the process.
   `on` removes both the deny rule and the flag, then polls `opencode mcp list` until the server
   reports `connected` (0.25 s interval, 25 s budget) and prints `ready in Xs`.
4. **Expiry** is one JSON file (`~/.local/state/oc-mcp/expiry.json`) plus one systemd timer that
   runs `oc-mcp reap` every minute. No per-activation timers.
5. **The plugin** (`plugins/mcp-activator.ts`) scores the last user message, and:
   - server running but hidden → activates it **before the request is assembled**;
   - server stopped → injects one line telling the model to run `oc-mcp on <name>` (it does not
     pay the cold start on a guess);
   - low confidence → does nothing. Never the `always` list, max one activation per prompt.

## Any MCP server, no configuration

There is no server list in the code. Names come from your `opencode.json`; scoring uses the
server name, the server's tool names and, if you provide one, an intent map. That means a fresh
install works with any MCP you already have — GitHub, Playwright, Postgres, whatever:

```bash
oc-mcp list --short        # your servers, right now
oc-mcp auto                # all of them hidden+stopped except `always`
```

An intent map is optional enrichment for fuzzy, non-English or domain prompts:

```json
{
  "version": 1,
  "servers": {
    "postgres": {"tools": ["query", "list_tables"], "keywords": ["sql", "databaze", "tabulk"]}
  }
}
```

Point `intents` in the config at that file (or set `OC_MCP_INTENTS`).
[`intents/cs-en.json`](intents/cs-en.json) is a full example: Czech + English keywords, diacritics
stripped. Copy it, edit names, done.

## CLI

| Command | Behaviour |
|---|---|
| `init [--always a,b] [--force]` | write the policy file |
| `list [--short] [--json]` | servers, policy, visibility, connection, tool count |
| `policy` | `always` vs lazy |
| `--version` | print the version and exit |
| `status [--json]` | live state, expiries, version |
| `on <name...> [--ttl 30m] [--keep]` | unhide, start, wait until connected |
| `off <name...>｜--all [--stop]` | hide (and stop, unless `--keep-running`) |
| `auto [--stop]` | apply the policy to everything not in `always` |
| `suggest <text...> [--top N] [--json]` | ranked servers |
| `doctor [--json]` | consistency check, rc=1 only on real problems |
| `stats [--days N]` | activations from the log |
| `reap` | hide/stop expired servers (run by the timer) |
| `prune` | rotate the log at 1 MiB, drop backups older than 30 d |

Exit codes: `0` ok · `1` doctor problems · `2` usage · `3` lock busy · `4` config error.

Every write is guarded by `flock` and is atomic for `opencode.json` + the optional manifest at
once: a concurrent `oc-mcp` call gets rc=3, never a half-written config.

## Plugin

`plugins/mcp-activator.ts` + `plugins/activator-core.ts`.

| Env | Effect |
|---|---|
| `MCP_ACTIVATOR=auto\|hint\|off` | `auto` activates, `hint` only injects the line, `off` disables |
| `MCP_ACTIVATOR_OFF_FILE` | off-switch file (default `~/.config/opencode/mcp-activator.off`) |
| `MCP_ACTIVATOR_LOG` | decision log (default `/tmp/oc-mcp-activator.log`) |
| `MCP_ACTIVATOR_SYNC=1` | run activations synchronously (tests only) |

Harness noise — subagent briefs, `<system-update>` blocks, checkpoint dumps, anything over 1500
characters — is ignored, so a worker prompt cannot silently activate a server. Everything fails
open: a broken plugin never blocks a request.

## systemd

`systemd/oc-mcp-reaper.timer` runs `oc-mcp reap` + `oc-mcp prune` every 60 s
(`OnBootSec=90s`, `Persistent=true`, `Nice=10`). Without it, TTLs are recorded but never applied;
`doctor` reports a missing timer as a problem.

## Limitations

- **Cold start is not free** — 3 s (node) to 15 s (python) per server. Keep your daily driver in
  `always` and let the long tail stop.
- **Config writes trigger OpenCode's file watcher**, which reloads location services and can cut a
  running stream. Guard work is written in one atomic pass to minimise this.
- Servers that hold state only in memory lose it when stopped (`disabled`).
- `suggest` is keyword/name matching, not a model. It is fast, offline and predictable — and
  optional.

## Handoff / internals

See [`docs/HANDOFF.md`](docs/HANDOFF.md): file map, state files, invariants, how to add a
feature, and the known issues. Tests: `python3 tests/test_oc_mcp.py` (51 cases),
`bash tests/accept.sh` (10 acceptance checks), `bun tests/activator_smoke.mjs` (4 plugin cases).

MIT licensed.
