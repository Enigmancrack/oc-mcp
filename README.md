# oc-mcp — MCP activator

Every configured MCP server stays **connected**; only the core three are **visible**. A
permission rule `{"action":"<server>_*","resource":"*","effect":"deny"}` strips a server's
tools *and* its instruction block from the model context, while the stdio process and its
session state stay warm. Activating = removing the rule + `opencode reload` (~0.3 s); the
process never restarts.

Surface described here is the v2 surface fixed by [`CONTRACT.md`](CONTRACT.md) — if code and
this file disagree, the contract wins.

```
core   (always active)   enigma-memory, context7, scrapling
lazy   (hidden by rule)  everything else, until `oc-mcp on <name>`
```

## Quick start

```bash
oc-mcp list --short                  # what is active / hidden / connected
oc-mcp on github                     # activate, TTL 30m (default), cold start 3-15 s
oc-mcp suggest "prohlížeč"           # which server for this task (ranked, offline)
oc-mcp off github                    # hide and stop (frees RAM)
oc-mcp status                        # live state + expiry entries + age
oc-mcp doctor                        # consistency check, rc=1 only on real problems
```

A missing tool namespace means *activate it*: `oc-mcp on <name>`. Never "the tool does not
exist".

## CLI

```
oc-mcp [GLOBAL] <command> [args]

GLOBAL: --config PATH --manifest PATH --state-dir PATH --no-reload -q/--quiet
        (env: OC_MCP_CONFIG, OC_MCP_MANIFEST, OC_MCP_STATE, OC_MCP_NO_RELOAD)
```

| Command | Behaviour |
|---|---|
| `help [cmd]` | rc=0, usage text; `help` for an unknown cmd → rc=2 |
| `list [--short] [--json]` | servers, policy (core/lazy), state (active/hidden), tool count, connection |
| `policy` | core vs lazy, rc=0 |
| `status [--json]` | live state + expiry entries + age + version |
| `on <name...> [--ttl 30m] [--keep]` | remove deny rule, reload, poll until connected; **default ttl 30m**; `--keep` = no expiry |
| `off <name...>｜--all` | deny rule + `disabled=true` (non-core) + cancel expiry; `--keep-running` keeps it connected |
| `auto` | hide and stop everything that is not core |
| `suggest <text...> [--top N] [--json]` | ranked servers; N default 3 |
| `doctor [--json]` | consistency check, rc=1 only on real problems |
| `stats [--days N]` | activation counts from the log |
| `reap` | hide servers whose expiry passed; idempotent; no reload when nothing expired |
| `prune` | rotate log > 1 MiB to `log.1`, drop backup files older than 30 d |

`--ttl` is accepted **only** by `on`. Anywhere else it is a usage error (`rc=2`), never
silently ignored. `--json` is supported by `list`, `status`, `suggest`, `doctor`, `stats`.

`connect` and `disconnect` are **removed** — they exit `rc=2` with `hint: use on/off`.
`disabled` in `mcp.servers.*` is never written by this tool: the design keeps every server
connected.

### Exit codes

`0` ok · `1` doctor problems · `2` usage / unknown command · `3` lock busy · `4` config error.

## State and files

| Path | Content |
|---|---|
| `~/.config/opencode/opencode.json` | live config; `permissions[]` carries the deny rules |
| `~/.config/opencode/doctrine/manifest.json` | mirror under `config.permissions` (drift = oc-heal reverts) |
| `~/.local/state/oc-mcp/expiry.json` | `{"<server>": <epoch_seconds>, ...}` |
| `~/.local/state/oc-mcp/lock` | flock target |
| `~/.local/state/oc-mcp/backup/` | pre-write copies, pruned after 30 d |
| `~/.local/state/oc-mcp/log` | one line per change: `<iso> show github; hide playwright` |
| `~/.config/opencode/mcp-intents.json` | intent map, shared by CLI and plugin |

Deny rule shape is unchanged and other tools'/skills' rules are preserved byte-for-byte, in
order.

## Atomicity and latency

- One `fcntl.flock(LOCK_EX)` around read-modify-write of config + manifest + expiry; retry
  50 × 100 ms, then `rc=3`.
- Writes go to `<path>.tmp` in the same directory and `os.replace()`. Both files updated or
  neither.
- `reload` (`opencode reload`, ~0.3 s) only when something actually changed.
- No `time.sleep` > 2 s anywhere. Readiness = poll `opencode mcp list` every 0.25 s, max 10 s;
  `on` prints elapsed (`ready in 0.9s`).

## Doctor

Problems (rc=1): connection `failed`, live-vs-manifest permission drift, corrupt JSON, expiry
entry still active > 5 min, reaper timer missing/disabled.

**Not** a problem: a legitimate pending expiry, a server that is `pending`/initializing.

`doctor --json` → `{"ok": bool, "servers": n, "active": n, "hidden": n, "problems": [...]}`.

## Suggest

Offline intent match, no network:

1. `unicodedata.normalize("NFKD")` → drop combining marks → lowercase → tokens `[a-z0-9]+`.
2. Load `mcp-intents.json` (`$OC_MCP_INTENTS` or `~/.config/opencode/mcp-intents.json`; the
   built-in map is a fallback only).
3. Keyword hit `+1`, tool-name hit `+2`, whole token equals server name `+3`.
4. Token match = exact, or prefix match with length ≥ 4 on either side (`commitni`→`commit`,
   `sachovou`→`sach`).
5. Return `[(server, score)]` with `score ≥ 1`, sorted by score desc then name asc, capped at
   `--top`.

Czech with diacritics works: `oc-mcp suggest "prohlížeč"` → `playwright`,
`oc-mcp suggest "šachová partie"` → `postgame`. Target is 12/12 top-1 in
`tests/test_oc_mcp.py`.

## Reaper

TTL is one file plus one timer, not one transient systemd unit per activation.

- `systemd/oc-mcp-reaper.timer` runs `oc-mcp reap` on a short interval (units ship with the
  repo, installed by `scripts/deploy.sh`).
- `reap` hides expired servers, is idempotent, and skips the reload when nothing expired.
- `prune` rotates `log` past 1 MiB to `log.1` and drops backups older than 30 d.

## Plugin (`plugin/mcp-activator.ts`)

Reveals the right hidden server in the prompt hook, before the model request is assembled, so
the agent does not spend a turn on activation.

| Setting | Meaning |
|---|---|
| `MCP_ACTIVATOR=auto` | default: top score ≥ 2, server hidden and not core → `oc-mcp on <name> --ttl 30m -q`, then one system line |
| `MCP_ACTIVATOR=hint` | system line only, no activation |
| `MCP_ACTIVATOR=off` | disabled |
| `~/.config/opencode/mcp-activator.off` | same as `off`, without touching the environment |

Scoring goes through `oc-mcp suggest --json --top 1` (1.5 s timeout, 5 s cache) so CLI and
plugin share one intent source. At most one activation per prompt per session; core servers
(`enigma-memory`, `context7`, `scrapling`) are never auto-activated. Never throws, fails open,
log at `/tmp/oc-mcp-activator.log`.

## Tests

```bash
cd ~/projekty/oc-mcp
python3 tests/test_oc_mcp.py                   # unit/integration (temp dirs, OC_MCP_NO_RELOAD=1)
bash tests/accept.sh                           # acceptance gate from CONTRACT.md
~/.bun1314/bin/bun tests/activator_smoke.mjs   # plugin: auto hit, hint, off
```

All tests run against the repo `oc-mcp` (`OC_MCP_BIN`), never the deployed copy, and never
trigger a reload.

## Migrating from v1

| v1 | v2 |
|---|---|
| `connect` / `disconnect` | removed → `on` / `off` (rc=2 with hint) |
| `--ttl` on any command | `--ttl` only on `on` (else rc=2) |
| default TTL 45m | default TTL **30m** |
| one `systemd-run --on-active` timer per activation | `expiry.json` + single reaper timer + `reap` |
| `doctor` flagged pending expiries | pending expiry is legitimate; only orphaned / expired-still-active > 5 min fails |
| readiness sleep 12 s | poll `opencode mcp list` every 0.25 s, cap 10 s |

## Layout

```
oc-mcp                      the CLI (python3, stdlib only)
plugin/mcp-activator.ts     prompt hook
plugin/activator-core.ts    pure decideActivation()
systemd/oc-mcp-reaper.*     TTL reaper
scripts/deploy.sh           installs CLI + units (operator runs it)
tests/                      test_oc_mcp.py, accept.sh, activator_smoke.mjs
```

Operator-facing docs that must follow this surface: `docs/DOCS-SYNC.md`.
