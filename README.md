# oc-mcp — one MCP gateway for every client

`oc-mcp` is a **single MCP server that fronts all your MCP servers**. The model sees six
meta-tools and nothing else; a server is spawned the first time you ask for it, and it is gone
again when the task is done. It works with any MCP client — Claude Desktop, Cursor, VS Code,
Codex, Gemini, Zed, OpenCode — because it is just one stdio server. No daemon, no
dependencies, Python 3.10+ stdlib only, no network calls.

## What it saves

Every MCP server you configure contributes its full tool schemas — and often a server-level
instruction block — to **every** request, whether the model needs it or not. Twelve servers is
tens of thousands of characters of tool description before the prompt is even read. `oc-mcp`
replaces that fixed cost with six small meta-tools: the tools of an inactive server are simply
not in the list, and the server is not even running, so it costs neither context nor RAM.

measured on 2026-12-07: 6 meta-tools ≈ 522 tokens vs ≈ 1815 for 12 servers (3.5×), chars/4 heuristic

That line is the literal output of `python3 tests/bench_tokens.py` on this tree. Both numbers are
the `tools` array of a `tools/list` result, not an estimate: 2087 JSON bytes for the six
meta-tools vs 7259 bytes for 42 tools (the six meta-tools plus 12 × 3 tools from
`tests/fake_server.py`), divided by the usual four characters per token. Re-run the script on
your own machine rather than trusting this line.

## How it works

```
 client (Claude / Cursor / VS Code / Codex / Gemini / Zed)
   │  stdio MCP, one server entry named `oc-mcp`
   ▼
 oc-mcp proxy ── 6 meta-tools always ──▶ mcp_search → mcp_activate → <server>__<tool>
   │
   ├─ child "filesystem"  (spawned on first activate, killed on deactivate)
   ├─ child "github"      (spawned on first activate, killed on deactivate)
   └─ … up to --max-children (default 8)
```

1. The client starts `oc-mcp proxy` as a normal MCP stdio server and sees six tools.
2. `mcp_search "open a pull request"` ranks the servers you configured in
   `~/.config/oc-mcp/servers.json`.
3. `mcp_activate github` spawns that child, handshakes it, and its tools appear as
   `github__create_pull_request`. The proxy sends `notifications/tools/list_changed`, so the
   client refreshes without a reconnect.
4. `mcp_deactivate github` — or the client exiting — stops the child and frees the RAM.

Internals (process model, framing, lifecycle state machine, failure modes) are in
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Per-client quickstart

Install once, then connect the client you actually use.

```bash
git clone https://github.com/Enigmancrack/oc-mcp ~/projekty/oc-mcp
cd ~/projekty/oc-mcp
./install.sh          # CLI, plugin, reaper timer, policy file, ocmcp/ package
oc-mcp import --write # read every detected client config into ~/.config/oc-mcp/servers.json
```

`install.sh` is plain `cp` + `systemctl --user`; read it, it is about 130 lines. Nothing is
installed outside `~/.local/bin`, `~/.local/lib/oc-mcp`, `~/.config/opencode/plugins`,
`~/.config/systemd/user`, `~/.config/oc-mcp` and `~/.local/state/oc-mcp`. It is idempotent:
re-running never overwrites an existing policy file or intent map.

The 5.0 tree also builds as a normal Python distribution (`pyproject.toml`), so once a release is
published `pipx install oc-mcp` (or `uv tool install oc-mcp`) gives the same CLI with no
checkout; `install.sh` stays the path that additionally wires the OpenCode plugin and the reaper
timer. Compatibility: Linux is the fully supported target and macOS uses the darwin process
backend — Windows: proxy works, process control is best-effort.

Publishing to PyPI is wired but not enabled by default: the repository owner has to add a
trusted publisher for this repository on pypi.org once (workflow `release.yml`, environment
`pypi`). Until that one-time step exists, the publish job runs with `continue-on-error: true`,
so a release still produces its GitHub Release assets while the upload step is skipped or fails.

Every snippet below is the literal output of `oc-mcp export --to <client>`. `--write` merges it
into that client's config file (backup first), never replacing your other entries.

### Claude Desktop

```bash
oc-mcp export --to claude            # print
oc-mcp export --to claude --write    # merge into ~/.config/Claude/claude_desktop_config.json
```

```json
{
  "mcpServers": {
    "oc-mcp": {
      "command": [
        "oc-mcp",
        "proxy"
      ],
      "env": {}
    }
  }
}
```

macOS path: `~/Library/Application Support/Claude/claude_desktop_config.json`
(`client_paths("claude")` also knows `~/.claude.json`). Restart Claude Desktop.

### Cursor

```bash
oc-mcp export --to cursor --write    # ~/.cursor/mcp.json
```

```json
{
  "mcpServers": {
    "oc-mcp": {
      "command": [
        "oc-mcp",
        "proxy"
      ],
      "env": {}
    }
  }
}
```

For a per-project setup write `.cursor/mcp.json` with `--file .cursor/mcp.json`.

### VS Code

```bash
oc-mcp export --to vscode --write    # ./.vscode/mcp.json (project) or ~/.config/Code/User/mcp.json
```

```json
{
  "servers": {
    "oc-mcp": {
      "command": [
        "oc-mcp",
        "proxy"
      ],
      "env": {},
      "type": "stdio"
    }
  }
}
```

### Codex and Gemini

```bash
oc-mcp export --to codex             # TOML, raw
oc-mcp export --to gemini --write    # ~/.gemini/settings.json
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.oc-mcp]
command = "oc-mcp"
args = ["proxy"]
```

Gemini:

```json
{
  "mcpServers": {
    "oc-mcp": {
      "command": [
        "oc-mcp",
        "proxy"
      ],
      "env": {}
    }
  }
}
```

Zed works the same way: `oc-mcp export --to zed` emits `context_servers.oc-mcp` with
`{"command": {"path": "oc-mcp", "args": ["proxy"], "env": {}}, "settings": {}}`.

### OpenCode, proxy mode

```bash
oc-mcp export --to opencode --write  # merges mcp.servers.oc-mcp into opencode.json
```

```json
{
  "mcp": {
    "servers": {
      "oc-mcp": {
        "command": [
          "oc-mcp",
          "proxy"
        ],
        "env": {},
        "type": "local",
        "enabled": true
      }
    }
  }
}
```

OpenCode has a second, original mode that needs no proxy at all — see
[Native OpenCode mode](#native-opencode-mode).

### OpenCode native mode (no proxy)

Today's OpenCode story: keep the servers configured exactly as they are and let `oc-mcp` hide
and stop them with deny rules and `disabled: true`. Nothing to export:

```bash
oc-mcp init --always <always-on-server>
oc-mcp auto
```

## The six meta-tools

| Tool | Arguments | Purpose |
|---|---|---|
| `mcp_list` | `active_only?: bool` | configured servers, active or not, tool counts, pids |
| `mcp_search` | `query: string` (required) | rank servers for a task; front door of the workflow |
| `mcp_activate` | `server: string` (required) | spawn one server, expose `<server>__<tool>`, emit `tools/list_changed` |
| `mcp_deactivate` | `server: string` (required) | stop it, remove its tools, free the RAM |
| `mcp_status` | *(none)* | per server: active, pid, uptime, tool count, restarts, last error |
| `mcp_call` | `server`, `tool`, `arguments` (all required) | activate-if-needed and call in one step — the fallback for clients that ignore `list_changed` |

The descriptions teach the workflow (`mcp_search` → `mcp_activate` → call
`<server>__<tool>`), because most clients never send a system prompt the server could extend.
Tool names are namespaced with a double underscore; the longest server name wins on a split, so
server names containing `__` stay unambiguous.

## `import`, `export`, `clients`, `mode`

| Command | Flags | Behaviour |
|---|---|---|
| `import` | `--from CLIENT` `--file PATH` `--write` `--force` `--json` | read a client config into `~/.config/oc-mcp/servers.json`; without `--from` every detected client is merged in `CLIENTS` order; prints only, writes with `--write` |
| `export` | `--to CLIENT` `--file PATH` `--servers PATH` `--write` `--json` | print (default) or merge that client's config with the single `oc-mcp` proxy entry; `--servers` pins a servers.json into the generated argv |
| `clients` | `--json` | every detected client config: path, `exists`, `proxy` entry present, `direct` entries present |
| `mode` | `opencode\|proxy\|hybrid` (positional, omit to print) | persist `"mode"` in `~/.config/oc-mcp/config.json`; `proxy` prints the client snippet, `hybrid` prints the deny-rule commands and the snippet |

```bash
oc-mcp clients                       # what is on this machine, and what each file already has
oc-mcp import --from claude --json   # dry run: print the merged servers document
oc-mcp import --from claude --write  # merge into ~/.config/oc-mcp/servers.json
oc-mcp export --to vscode --file .vscode/mcp.json --write
oc-mcp mode                          # -> opencode
oc-mcp mode proxy                    # prints the snippet to paste; does not edit client configs
```

`import` never rewrites unrelated entries and refuses to write an `opencode.json` as a servers
document; `--force` overwrites same-name entries only. `export --write` backs the target up
first and replaces only the `oc-mcp` entry. A config without `"mode"` behaves as `opencode`, so
an install that never ran `oc-mcp mode` is unchanged by upgrading.

## Native OpenCode mode

Everything below is the original product: `oc-mcp` as a **policy engine for OpenCode's own MCP
servers**, with no proxy in the path. Two independent switches, both optional:

| Switch | What it saves | Cost |
|---|---|---|
| **Hide** (permission deny `<server>_*`) | prompt tokens (schemas + instructions) | none, tools return in < 1 s |
| **Stop** (`mcp.servers.<name>.disabled`) | RAM (the server process exits) | cold start 3–15 s |

Hiding is the default and the main point: a dozen MCP servers cost thousands of prompt tokens
in *every* request. Stopping is for people who also want the memory back.

```
oc-mcp auto        # hide+stop everything that is not in `always`
prompt: "open a pull request on github"
  → plugin: oc-mcp suggest → github
  → oc-mcp on github --ttl 10m
  → github tools are in the same request, and disappear again after the TTL
```

### The v4 lesson: state can lie

Until 4.0 the tool wrote *intent* and trusted it. `oc-mcp off foo` appended the deny rule and
set `disabled: true`, `list --short` reported `off` — and the process kept running, because
something else had spawned it: a supervisor restart, a second engine, a stop that never reached
the process group. The config said "off", the RAM said otherwise. **Writing an intention is not
enforcement.**

v4 separates the two:

| | What it is | How you see it |
|---|---|---|
| **Intent** | deny rule in `opencode.json`, `disabled: true`, an `expiry.json` entry | `list`, `status`, `policy` |
| **Reality** | processes actually alive right now (`/proc`), measured | `ps`, `doctor`, `reconcile` |

`ps` compares both and labels the disagreement a **zombie**: intent says hidden/stopped, a
process is still there. `reconcile` is the only code that closes the gap — it terminates the
process tree of every server that should be stopped, and it is called automatically at the end
of `off`, `auto`, `reap`, and from the systemd unit every minute. Nothing in this repo now
claims a server is down without checking `/proc`.

### When something else also writes the config

`oc-mcp` owns exactly two things inside `opencode.json`: the `{"action":"<server>_*"}` deny
rules and `mcp.servers.<name>.disabled`. Nothing else. If another tool of yours also mirrors
configuration into that file — a dotfile manager, a template renderer, a doctrine/assert script
that re-applies a snapshot — it can silently undo the gate: `on` reports success, the server is
hidden again a second later, and the tool looks broken.

Symptom and cure:

```bash
oc-mcp on foo --keep          # works
oc-mcp list --short           # a second later foo is off again -> another writer won
oc-mcp doctor                 # "manifest mirrors mcp.servers.* — a later merge would revert"
```

Two ways out, both fine:

- keep `mcp.*` out of the other tool's snapshot (one writer per config key — the cleanest), or
- point `oc-mcp` at its own file with `OC_MCP_CONFIG`, so the two never touch the same bytes.

`oc-mcp doctor` reads an optional manifest (`OC_MCP_MANIFEST`) purely to warn about exactly this.

### Quick start

```bash
oc-mcp init --always <always-on-server>      # who may never be hidden/stopped
oc-mcp list --short                          # servers, state, tool counts
oc-mcp auto                                  # hide (and stop) the rest
oc-mcp suggest "scrape this article"         # what would be activated
oc-mcp on <scraper-server> --ttl 20m         # activate now
oc-mcp ps                                    # intent vs reality, RAM, TTL, source
oc-mcp status                                # live connections + expiries
```

`list`, `status`, `suggest`, `doctor`, `ps`, `trace`, `stats` and `reconcile` all take `--json`.

### CLI reference

| Command | Behaviour |
|---|---|
| `init [--always a,b] [--force] [--project]` | write the user policy file, or `./.oc-mcp.json` |
| `list [--short] [--json]` | servers, policy, visibility, connection, tool count |
| `policy` | `always` vs lazy |
| `status [--json]` | live state, expiries, version |
| `on <name...> [--ttl 10m] [--keep]` | unhide, start, wait until connected |
| `off <name...>` / `off --all [--stop]` | hide (and stop, unless `--keep-running`); then `reconcile` |
| `auto [--stop]` | apply the policy to everything not in `always`; then `reconcile` |
| `suggest <text...> [--top N] [--json]` | ranked servers |
| `why "<task>" [--json]` | score + reasons per server, for tuning an intent map |
| `quick "<task>" [--ttl 10m]` | suggest and activate in one step |
| `reconcile [--dry-run] [--json]` | make reality match intent: SIGTERM, 3 s, SIGKILL |
| `ps [--json]` | table: state, RAM MB, TTL remaining, last activation source |
| `trace <name> [--json]` | last CLI + plugin lines for one server, read-only |
| `doctor [--json]` | consistency check: zombies, engines, expiries, reaper timer, proxy hygiene |
| `stats [--days N] [--json]` | activations, kept/saved tokens, process-hours, false arms |
| `reap` | hide/stop expired and idle servers (run by the timer) |
| `prune` | rotate the log at 1 MiB, drop backups older than 30 d |
| `proxy [--servers PATH] [--max-children N] [--call-timeout SEC]` | the stdio gateway (this document's main topic) |
| `import` / `export` / `clients` / `mode` | see [`import`, `export`, `clients`, `mode`](#import-export-clients-mode) |
| `help [command]` | the parser's own help; every subcommand has it |
| `--version` | print the version and exit |

Exit codes: `0` ok · `1` doctor blocking problems · `2` usage · `3` lock busy · `4` config error.

Every write is guarded by `flock` and is atomic for `opencode.json` + the optional manifest at
once: a concurrent `oc-mcp` call gets rc=3, never a half-written config.

### Enforcement: `reconcile`, `ps`, `trace`, `idle_minutes`, `stats`

#### `oc-mcp reconcile [--dry-run] [--json]`

Desired state comes from the config, actual state from `/proc`:

- a server is **to be stopped** only when the CLI itself set `disabled: true`; a bare deny rule
  (`off --keep-running`) or a future TTL is never a kill order, and `always` servers are skipped;
- a candidate is killed only if its command line matches that server's configured
  `command[0]` + args — a foreign process with a different argv is never touched, and neither is
  `opencode` or any ancestor of the running CLI;
- SIGTERM to the process group (or the pid), 3 s grace, then SIGKILL to survivors; one
  `<ts> kill <server> pid=<pid> signal=KILL` line per kill, and a `--dry-run` that reports without
  logging.

It runs automatically after `off`, `auto`, `reap`, a failed `on`, and from the systemd unit. You
rarely need it by hand — you need it when `ps` shows a zombie:

```bash
oc-mcp ps --json | python3 -c 'import json,sys;print([r["server"] for r in json.load(sys.stdin)["servers"] if r["state"]=="zombie"])'
oc-mcp reconcile --dry-run     # what would die
oc-mcp reconcile               # enforce
```

#### `oc-mcp ps [--json]`

| State | Meaning |
|---|---|
| `running` | visible to the model, process alive |
| `hidden` | deny rule present, no process — the normal resting state |
| `stopped` | visible but no process yet (engine has not spawned it) |
| `zombie` | deny rule (or `disabled`) present **and** a matching process alive — intent lied |

Columns: server, state, RAM MB (sum of RSS), TTL remaining, source (`cli:show|hide <ts>` or
`plugin:activate <ts>`). `--json` adds `pids` and the policy class.

#### `oc-mcp trace <name>`

Read-only: the last 20 CLI log lines that mention the server plus the last 20 plugin decision
lines (`pick=<name>`). It answers "who turned this on, when, from the CLI or from a session?" —
usually the first thing to check when a server is unexpectedly active.

#### `idle_minutes`

TTL expires a timer; idle expiry catches the other case — a server that was activated, never
used again, and whose TTL keeps sliding. With `idle_minutes > 0`, `reap` hides a server whose
newest evidence of use (a `show` line or a plugin activation) is older than the window, even if
`expiry.json` still has time left. Log verb: `idle <server> minutes=<n>`.

#### `stats`

`stats` is computed from the existing log, no side file: activations per server, **kept vs saved
tokens** (`kept` = schemas in the prompt now, `saved` = schemas hidden now), **process-hours
saved** (hidden periods summed), and **false activations** — a `reap` within 60 s of a `show`,
i.e. the plugin armed something and the request did not need it. A false-activation count that
grows is the signal to raise `score_floor` or add a negative keyword.

`doctor` also reports two proxy-specific conditions as **warnings only** (never problems, never
a non-zero exit):

- `duplicate exposure: <file> defines '<server>' directly while the oc-mcp proxy also serves it`
- `remote MCP not supported by proxy yet: '<name>' (<url>) in <servers.json>`

### Plugin

`plugin/mcp-activator.ts` + `plugin/activator-core.ts` (pure decision core, no I/O).

| Env | Effect |
|---|---|
| `MCP_ACTIVATOR=auto\|hint\|off` | `auto` activates, `hint` only injects the line, `off` disables |
| `MCP_ACTIVATOR_OFF_FILE` | off-switch file (default `~/.config/opencode/mcp-activator.off`) |
| `MCP_ACTIVATOR_LOG` | decision log (default `/tmp/oc-mcp-activator.log`) |
| `MCP_ACTIVATOR_COOLDOWN` | cooldown state (default `<state>/cooldown.json`) |
| `MCP_ACTIVATOR_SYNC=1` | run activations synchronously (tests only) |

Rules, in order (first match wins):

1. **harness text** — subagent briefs, `<system-update>`/`<background-result>` blocks, checkpoint
   dumps, anything over 4000 characters: never arms anything.
2. **score floor** — below `score_floor` (default 3) nothing is armed.
3. **negative keyword** — a message that names a server *and* contains a word from the negative
   list is a question/status/disable request, never an activation: `kolik`, `jeste`, `still`,
   `again`, `why`, `proc`, `vypni`, `vypnout`, `vypnuty`, `stop`, `status`, `stav`, `zastav`,
   `deaktiv`. The list is **data**, shipped in [`intents/cs-en.json`](intents/cs-en.json) as
   `negative_keywords`; the plugin unions it with its built-in fallback, so you extend the list by
   editing JSON, not TypeScript.
4. **cooldown** — a server turned off by the plugin (session end, popup action) or by an
   out-of-band `oc-mcp off` is not auto-armed for `cooldown_minutes`. A manual `oc-mcp on` makes it
   visible again, which clears the entry.
5. **cap** — at most 2 servers are armed per session; a third becomes one hint line naming it
   plus the manual command, no config write.
6. `always` servers are never the plugin's business; max one activation per prompt; a stopped
   server gets a hint (cold start is not paid on a guess).

The system line is pushed *before* the activation, because the config write can reload the plugin
context. Everything fails open: a broken plugin never blocks a request. When the desktop supports
it (`notify-send --action`), the notification carries a **vypnout** button that runs
`oc-mcp off <server>` — the same path stamps the cooldown.

### systemd

`systemd/oc-mcp-reaper.timer` runs `oc-mcp reap`, `oc-mcp reconcile --quiet` and `oc-mcp prune`
every 60 s (`OnBootSec=90s`, `Persistent=true`, `Nice=10`). Without it, TTLs and idle windows are
recorded but never applied, and zombies from any source are only cleaned when you run the CLI;
`doctor` reports a missing timer as a problem. Keep exactly **one** engine: a second
`opencode serve` spawns its own copy of every server, and stopping a server in one engine does
not touch the copy in the other.

## Intent maps

There is no server list in the code. In proxy mode names come from
`~/.config/oc-mcp/servers.json` (written by `import`); in native mode they come from your
`opencode.json`. Scoring uses the server name, its tool names and, if you provide one, an intent
map. That means a fresh install works with any MCP you already have:

```bash
oc-mcp list --short        # your servers, right now
oc-mcp auto                # native mode: all hidden+stopped except `always`
```

An intent map is optional enrichment for fuzzy, non-English or domain prompts:

```json
{
  "version": 1,
  "negative_keywords": ["status", "vypni", "why", "stav"],
  "servers": {
    "postgres": {"tools": ["query", "list_tables"], "keywords": ["sql", "databaze", "tabulk"]}
  }
}
```

Point `intents` in the config at that file (or set `OC_MCP_INTENTS`).
[`intents/cs-en.json`](intents/cs-en.json) is a full example: Czech + English keywords, diacritics
stripped, negative keywords included. Copy it, edit names, done. `mcp_search` uses the same
scoring, so a map tuned for OpenCode also improves the proxy.

## Settings reference

Policy lives in `~/.config/oc-mcp/config.json` (`oc-mcp init` writes it):

```json
{
  "version": 1,
  "always": ["example-always"],
  "ttl_minutes": 10,
  "hidden_by_default": true,
  "stop_when_hidden": true,
  "idle_minutes": 0,
  "cooldown_minutes": 10,
  "score_floor": 3,
  "intents": null
}
```

| Key | Default | Meaning |
|---|---|---|
| `always` | `[]` | never hidden, never stopped, never reaped |
| `ttl_minutes` | `10` | default TTL for `on` |
| `hidden_by_default` | `true` | `auto` hides every server not in `always` |
| `stop_when_hidden` | `true` | hidden servers are also stopped (RAM back); `--keep-running` overrides per call |
| `idle_minutes` | `0` | `> 0`: `reap` also hides a server whose last use (`show` / plugin activation) is older than this, even with TTL left. `0` disables |
| `cooldown_minutes` | `10` | plugin: never auto-arms a server that was turned off within this window |
| `score_floor` | `3` | plugin: minimum intent score before anything is armed |
| `intents` | `null` | optional intent map (keywords, per-server tools, negative keywords) |
| `mode` | `opencode` | `opencode` (deny rules), `proxy` (gateway), `hybrid` (both) — written by `oc-mcp mode`, absent means `opencode` |

**Resolution order, every command:** `OC_MCP_SETTINGS` > nearest `.oc-mcp.json` walking up from
the current directory > `~/.config/oc-mcp/config.json`. One command writes the per-project file:

```bash
cd ~/src/some-project
oc-mcp init --project                 # writes ./.oc-mcp.json, refuses to overwrite without --force
git add .oc-mcp.json                  # commit it: the whole team gets the same policy
```

A project file only needs the keys it overrides; everything else falls back to the defaults in
the table above. The plugin reads the user config (or `OC_MCP_SETTINGS`) — project overrides apply
to the CLI.

Server specs for the proxy live in `~/.config/oc-mcp/servers.json` (override with
`OC_MCP_SERVERS` or `proxy --servers PATH`). Each entry is
`{"command": [argv...], "env": {...}, "cwd": null}`; `import` normalises every client's flavour
into that shape. State directory: `OC_MCP_STATE` > `$XDG_STATE_HOME/oc-mcp` >
`~/.local/state/oc-mcp`.

## Limitations

- **Remote MCP servers (`url` entries) are not supported by the proxy.** `mcp_activate` returns
  `remote MCP over HTTP is not supported yet`; `doctor` warns about every such entry in
  `servers.json`. Only stdio servers are fronted.
- **One proxy per client.** Each `oc-mcp proxy` process owns its own children; activating a
  server in Claude Desktop does not warm it for Cursor.
- **Subagents and sampling are not proxied.** Server-initiated requests get `-32601`, and child
  notifications (progress, logging) are logged but not forwarded to the client.
- **JSON-RPC batches are rejected** — one object per line, as the stdio transport specifies.
- **`export` emits `command` as an argv array** for every JSON client. Clients whose schema wants
  `command` (string) + `args` (array) — Claude Desktop is the common one — need the two-element
  array split by hand or by the client's own importer; the proxy argv is always
  `["oc-mcp", "proxy"]`.
- **`import --from generic` has no default config path** (`client_paths("generic") == []`), and
  `--file` on `import` names the *output* document, not the input. Use a named client, or
  `export --to generic` when you only need a snippet.
- **`import` reads the `oc-mcp` proxy entry back** into `servers.json` if the client was already
  wired — to the merge it is just another server, so you end up with
  `"oc-mcp": {"command": ["oc-mcp", "proxy"]}` and the proxy would spawn itself. Import before
  wiring the proxy, or delete that one key from `servers.json` afterwards (observed 2026-12-07;
  the release wave filters self-entries).
- **One engine** (native mode). All MCP servers must be children of the same `opencode serve`.
  `doctor` detects and reports extra engines with the unit that started them; it never disables
  anything. Details and the operator step: [`docs/HANDOFF.md`](docs/HANDOFF.md).
- **Cold start is not free** — 3 s (node) to 15 s (python) per server. Keep your daily driver in
  `always` (or activate it first) and let the long tail stop.
- **Config writes trigger OpenCode's file watcher**, which reloads location services and can cut a
  running stream. Guard work is written in one atomic pass to minimise this.
- Servers that hold state only in memory lose it when stopped (`disabled`) or deactivated.
- `suggest`/`mcp_search` are keyword/name matching, not a model. Fast, offline, predictable — and
  optional.
- Killing is POSIX-first (`/proc`, process groups); the process table has darwin/win32 backends.
  Windows: proxy works, process control is best-effort.

## Tests

```bash
python3 tests/test_cli_v5.py                 # import/export/clients/mode + doctor warnings
python3 tests/bench_tokens.py                # the two token numbers in this README
python3 tests/test_oc_mcp.py                 # unit/CLI tests, temp dirs only
python3 tests/test_proxy.py                   # meta-tools, spawn, restart, namespacing
bash tests/proxy_proof.sh                     # end-to-end stdio proxy over a real child
bash tests/accept.sh                          # acceptance gates (help, doctor, lock, hygiene, ...)
bash tests/foreign_proof.sh                   # any MCP server, no intent map, no leaks
bash tests/zombie_proof.sh                    # TERM-ignoring fake server must die by SIGKILL
OC_MCP_NO_RELOAD=1 MCP_ACTIVATOR_SYNC=1 bun tests/activator_smoke.mjs
node_modules/.bin/tsc --noEmit --strict --target es2022 --module commonjs --types node plugin/*.ts
```

The v5 acceptance set is exactly:

```bash
./oc-mcp clients --json | python3 -m json.tool >/dev/null
./oc-mcp export --to claude | python3 -m json.tool >/dev/null
./oc-mcp import --from opencode --json | python3 -m json.tool >/dev/null   # must NOT write
```

The suite includes a 30-sentence corpus (15 must arm the right server at top-1, 15 must stay
inactive) and the proofs above. CI runs the same commands on Python 3.10, 3.12 and 3.13 plus the
plugin job. `accept.sh` also diffs `$HOME` before and after the run to prove nothing outside the
temp dir was written; if a dotfile manager or a second config writer fires mid-run, re-run with
`OC_MCP_ACCEPT_IGNORE_HOME=1`.

## Comparison

| | oc-mcp | mcp-hub | metamcp | 1mcp | Docker MCP gateway |
|---|---|---|---|---|---|
| runtime dependency | none (Python 3.10+ stdlib) | Node | Node | Node | Docker |
| long-running daemon | no — one process per client, exits with it | yes | yes | yes | yes (container) |
| token accounting | built in: `stats` (kept/saved, process-hours, false arms) | no | partial (per-server usage) | no | no |
| hides servers inside OpenCode | yes — deny rules + `disabled` (native mode) | no | no | no | no |
| per-project policy | `.oc-mcp.json`, committed | global config | global config | global config | global config |
| remote `url` servers | **no** | yes | yes | yes | yes |
| enforcement is measurable | `ps` / `reconcile` compare intent with `/proc` | — | — | — | container state |

Columns 2–5 describe each project's own documented behaviour as of 2026-12; they change faster
than this README, so verify before quoting. The point of the table is the first four rows: no
runtime, no daemon, and the only gateway that can also account for what it saved.

## Handoff / internals

See [`docs/HANDOFF.md`](docs/HANDOFF.md) (file map, invariants, how to add a command, a
meta-tool, a client adapter, a process backend) and
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) (process model, framing, lifecycle, failure modes).

MIT licensed.
