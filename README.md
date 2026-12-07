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
  → oc-mcp on github --ttl 10m
  → github tools are in the same request, and disappear again after the TTL
```

## The v4 lesson: state can lie

Until 4.0 the tool wrote *intent* and trusted it. `oc-mcp off foo` appended the deny rule and set
`disabled: true`, `list --short` reported `off` — and the process kept running, because something
else had spawned it: a supervisor restart, a second engine, a stop that never reached the process
group. The config said "off", the RAM said otherwise. **Writing an intention is not enforcement.**

v4 separates the two:

| | What it is | How you see it |
|---|---|---|
| **Intent** | deny rule in `opencode.json`, `disabled: true`, an `expiry.json` entry | `list`, `status`, `policy` |
| **Reality** | processes actually alive right now (`/proc`), measured | `ps`, `doctor`, `reconcile` |

`ps` compares both and labels the disagreement a **zombie**: intent says hidden/stopped, a process
is still there. `reconcile` is the only code that closes the gap — it terminates the process tree
of every server that should be stopped, and it is called automatically at the end of `off`,
`auto`, `reap`, and from the systemd unit every minute. Nothing in this repo now claims a server
is down without checking `/proc`.

## When something else also writes the config

`oc-mcp` owns exactly two things inside `opencode.json`: the `{"action":"<server>_*"}` deny rules
and `mcp.servers.<name>.disabled`. Nothing else. If another tool of yours also mirrors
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

## Install

```bash
git clone https://github.com/Enigmancrack/oc-mcp ~/projekty/oc-mcp
cd ~/projekty/oc-mcp
./install.sh                 # copies the CLI, plugin and systemd units, then runs doctor
```

`install.sh` is plain `cp` + `systemctl --user`; read it, it is about 100 lines. Nothing is
installed outside `~/.local/bin`, `~/.config/opencode/plugins`, `~/.config/systemd/user`,
`~/.config/oc-mcp` and `~/.local/state/oc-mcp`. It is idempotent: re-running it never overwrites
an existing policy file or intent map — it only adds settings keys that a config written by an
older version is missing.

Requirements: Python 3.10+ (stdlib only), OpenCode 2.x, optional `bun` for the plugin, systemd
user units for the reaper. No dependencies, no daemon, no network calls.

## Quick start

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

## Settings and policy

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

## CLI

| Command | Behaviour |
|---|---|
| `init [--always a,b] [--force] [--project]` | write the user policy file, or `./.oc-mcp.json` |
| `list [--short] [--json]` | servers, policy, visibility, connection, tool count |
| `policy` | `always` vs lazy |
| `--version` | print the version and exit |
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
| `doctor [--json]` | consistency check: zombies, engines, expiries, reaper timer |
| `stats [--days N] [--json]` | activations, kept/saved tokens, process-hours, false arms |
| `reap` | hide/stop expired and idle servers (run by the timer) |
| `prune` | rotate the log at 1 MiB, drop backups older than 30 d |

Exit codes: `0` ok · `1` doctor blocking problems · `2` usage · `3` lock busy · `4` config error.

Every write is guarded by `flock` and is atomic for `opencode.json` + the optional manifest at
once: a concurrent `oc-mcp` call gets rc=3, never a half-written config.

## Enforcement: `reconcile`, `ps`, `trace`, `idle_minutes`, `stats`

### `oc-mcp reconcile [--dry-run] [--json]`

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

### `oc-mcp ps [--json]`

| State | Meaning |
|---|---|
| `running` | visible to the model, process alive |
| `hidden` | deny rule present, no process — the normal resting state |
| `stopped` | visible but no process yet (engine has not spawned it) |
| `zombie` | deny rule (or `disabled`) present **and** a matching process alive — intent lied |

Columns: server, state, RAM MB (sum of RSS), TTL remaining, source (`cli:show|hide <ts>` or
`plugin:activate <ts>`). `--json` adds `pids` and the policy class.

### `oc-mcp trace <name>`

Read-only: the last 20 CLI log lines that mention the server plus the last 20 plugin decision
lines (`pick=<name>`). It answers "who turned this on, when, from the CLI or from a session?" —
usually the first thing to check when a server is unexpectedly active.

### `idle_minutes`

TTL expires a timer; idle expiry catches the other case — a server that was activated, never
used again, and whose TTL keeps sliding. With `idle_minutes > 0`, `reap` hides a server whose
newest evidence of use (a `show` line or a plugin activation) is older than the window, even if
`expiry.json` still has time left. Log verb: `idle <server> minutes=<n>`.

### `stats`

`stats` is computed from the existing log, no side file: activations per server, **kept vs saved
tokens** (`kept` = schemas in the prompt now, `saved` = schemas hidden now), **process-hours
saved** (hidden periods summed), and **false activations** — a `reap` within 60 s of a `show`,
i.e. the plugin armed something and the request did not need it. A false-activation count that
grows is the signal to raise `score_floor` or add a negative keyword.

## Plugin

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

## Any MCP server, no configuration

There is no server list in the code. Names come from your `opencode.json`; scoring uses the
server name, the server's tool names and, if you provide one, an intent map. That means a fresh
install works with any MCP you already have:

```bash
oc-mcp list --short        # your servers, right now
oc-mcp auto                # all of them hidden+stopped except `always`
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
stripped, negative keywords included. Copy it, edit names, done.

## systemd

`systemd/oc-mcp-reaper.timer` runs `oc-mcp reap`, `oc-mcp reconcile --quiet` and `oc-mcp prune`
every 60 s (`OnBootSec=90s`, `Persistent=true`, `Nice=10`). Without it, TTLs and idle windows are
recorded but never applied, and zombies from any source are only cleaned when you run the CLI;
`doctor` reports a missing timer as a problem. Keep exactly **one** engine (see below) — a second
`opencode serve` spawns its own copy of every server, and stopping a server in one engine does not
touch the copy in the other.

## Limitations

- **One engine.** All MCP servers must be children of the same `opencode serve`. `doctor` detects
  and reports extra engines with the unit that started them; it never disables anything. Details
  and the operator step: [`docs/HANDOFF.md`](docs/HANDOFF.md).
- **Cold start is not free** — 3 s (node) to 15 s (python) per server. Keep your daily driver in
  `always` and let the long tail stop.
- **Config writes trigger OpenCode's file watcher**, which reloads location services and can cut a
  running stream. Guard work is written in one atomic pass to minimise this.
- Servers that hold state only in memory lose it when stopped (`disabled`).
- `suggest` is keyword/name matching, not a model. It is fast, offline and predictable — and
  optional.
- Killing is POSIX (`/proc`, process groups). Windows is not supported.

## Tests

```bash
python3 tests/test_oc_mcp.py                 # 89 unit/CLI tests, temp dirs only
bash tests/accept.sh                        # acceptance gates (help, doctor, lock, hygiene, ...)
bash tests/foreign_proof.sh                 # any MCP server, no intent map, no leaks
bash tests/zombie_proof.sh                  # TERM-ignoring fake server must die by SIGKILL
OC_MCP_NO_RELOAD=1 MCP_ACTIVATOR_SYNC=1 bun tests/activator_smoke.mjs
node_modules/.bin/tsc --noEmit --strict --target es2022 --module commonjs --types node plugin/*.ts
```

The suite includes a 30-sentence corpus (15 must arm the right server at top-1, 15 must stay
inactive) and the proofs above. CI runs the same commands on Python 3.10, 3.12 and 3.13 plus the
plugin job. `accept.sh` also diffs `$HOME` before and after the run to prove nothing outside the
temp dir was written; if a dotfile manager or a second config writer fires mid-run, re-run with
`OC_MCP_ACCEPT_IGNORE_HOME=1`.

## Handoff / internals

See [`docs/HANDOFF.md`](docs/HANDOFF.md): file map, state files, invariants, how to add a
feature, and the known issues.

MIT licensed.
