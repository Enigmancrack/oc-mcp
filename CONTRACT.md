# CONTRACT — oc-mcp v2

Source of truth for the parallel build. Every worker reads this file first.
If code and this contract disagree, the contract wins; if the contract is wrong, stop and report.

## Goal

Make the MCP activator cheap, honest and self-driving:

- **P0** — no lie in the surface, no silent flags, no dead commands, no 12 s sleep, no false-positive doctor.
- **P1** — intent matching works in Czech with diacritics; 12/12 top-1.
- **P2** — one reaper instead of N transient systemd timers; state in `expiry.json`; `status --json`.
- **P3** — `plugins/mcp-activator.ts` reveals the right hidden server **before the model request is assembled** (plugin prompt hook), so the agent never spends a turn on activation.

Non-goals: no daemon, no database, no network calls, no new dependencies (Python stdlib + bun only).

## File ownership (one writer per file)

| Task | Owner writes | Must NOT touch |
|---|---|---|
| A | `oc-mcp`, `systemd/*`, `scripts/deploy.sh` | `plugin/*`, `tests/*`, `*.md` |
| B | `plugin/mcp-activator.ts`, `plugin/activator-core.ts`, `tests/activator_smoke.mjs` | `oc-mcp`, `tests/test_oc_mcp.py` |
| C | `tests/test_oc_mcp.py`, `tests/accept.sh` | `oc-mcp`, `plugin/*` |
| D | `README.md`, `docs/DOCS-SYNC.md` | anything outside those two |

Never write to `~/.local/bin/oc-mcp`, `~/.config/opencode/*`, `~/.config/systemd/user/*`.
Deployment is the operator's step (`scripts/deploy.sh` is written but not executed by workers).

## CLI surface

```
oc-mcp [GLOBAL] <command> [args]

GLOBAL: --config PATH --manifest PATH --state-dir PATH --no-reload -q/--quiet
        (env equivalents: OC_MCP_CONFIG, OC_MCP_MANIFEST, OC_MCP_STATE, OC_MCP_NO_RELOAD)
```

| Command | Behaviour |
|---|---|
| `help [cmd]` | rc=0, usage text; `help` for an unknown cmd → rc=2 |
| `list [--short] [--json]` | servers, policy (core/lazy), state (active/hidden), tool count, connection |
| `policy` | core vs lazy, rc=0 |
| `status [--json]` | live state + expiry entries + age + version |
| `on <name...> [--ttl 30m] [--keep]` | remove deny rule, reload, poll until connected; default ttl **30m**; `--keep` = no expiry |
| `off <name...>｜--all` | add deny rule, cancel expiry; never touches `disabled` |
| `auto` | hide everything that is not core |
| `suggest <text...> [--top N] [--json]` | ranked servers; N default 3 |
| `doctor [--json]` | consistency check, rc=1 only on real problems |
| `stats [--days N]` | activation counts from the log |
| `reap` | hide servers whose expiry passed; idempotent; no reload when nothing expired |
| `prune` | rotate log > 1 MiB to `log.1`, drop backup files older than 30 d |

`connect` / `disconnect` are **removed** → rc=2 with `hint: use on/off`. The `disabled` field in
`mcp.servers.*` is never written by this tool (the design keeps every server connected).

Exit codes: `0` ok · `1` doctor problems · `2` usage/unknown · `3` lock busy · `4` config error.

`--ttl` is only accepted by `on`; elsewhere it is a usage error (rc=2), never silently ignored.

## State and files

| Path | Content |
|---|---|
| `~/.config/opencode/opencode.json` | live config; `permissions[]` carries the deny rules |
| `~/.config/opencode/doctrine/manifest.json` | mirror under `config.permissions` (drift = oc-heal reverts) |
| `~/.local/state/oc-mcp/expiry.json` | `{"<server>": <epoch_seconds>, ...}` |
| `~/.local/state/oc-mcp/lock` | flock target |
| `~/.local/state/oc-mcp/backup/` | pre-write copies, pruned after 30 d |
| `~/.local/state/oc-mcp/log` | one line per change: `<iso> show github; hide playwright` |
| `~/.config/opencode/mcp-intents.json` | intent map, shared by CLI and plugin (schema below) |

Deny rule shape is unchanged: `{"action": "<server>_*", "resource": "*", "effect": "deny"}`.
Rules for other tools/skills must be preserved byte-for-byte and in order.

## Atomicity

- One `fcntl.flock(LOCK_EX)` around read-modify-write of config + manifest + expiry; retry 50 × 100 ms, then rc=3.
- Write to `<path>.tmp` in the same directory, `os.replace()`. Both files updated or neither.
- `reload` (`opencode reload`, ~0.3 s) happens only when something actually changed.
- No `time.sleep` > 2 s anywhere. Readiness = poll `opencode mcp list` every 0.25 s, max 10 s.
- `on` prints elapsed seconds (`ready in 0.9s`).

## Doctor rules

Problems (rc=1): connection `failed`, live-vs-manifest permission drift, corrupt JSON, expired entry
still active > 5 min, reaper timer missing/disabled.
**Not** a problem: a legitimate pending expiry, a server that is `pending`/initializing.
`--json` emits `{"ok": bool, "servers": n, "active": n, "hidden": n, "problems": [...]}`.

## Suggest algorithm

1. `unicodedata.normalize("NFKD")` → drop combining marks → lowercase → tokens `[a-z0-9]+`.
2. Load `mcp-intents.json` (path: `$OC_MCP_INTENTS` or `~/.config/opencode/mcp-intents.json`; fall back to the built-in map only if missing).
3. Score per server: keyword hit `+1`, tool-name hit `+2`, whole token equals server name `+3`.
4. Token match = exact, or prefix match with length ≥ 4 on either side (handles `commitni`→`commit`, `sachovou`→`sach`).
5. Return `[(server, score)]` with `score ≥ 1`, sorted by score desc then name asc, capped at `--top`.

Target: all 12 cases in `tests/test_oc_mcp.py::SuggestTests::CASES` correct at top-1, and
`suggest("prohlížeč")` / `suggest("šachová partie")` non-empty.

## intents schema

```json
{
  "version": 1,
  "servers": {
    "github": {"tools": ["create_pull_request", "list_issues"], "keywords": ["github", "repo", "pull", "issue", "commit", "review", "release", "vetev", "sloucit"]},
    "playwright": {"tools": ["browser_navigate", "browser_click"], "keywords": ["prohlizec", "stranka", "browser", "screenshot", "vyfot", "klikni", "formular", "login"]}
  }
}
```
All 12 servers present. Keywords stored **without diacritics**; both Czech and English.

## Plugin contract (`plugin/mcp-activator.ts`)

- Registered via plugin object; hooks `ctx.session.hook("prompt", …)` (same API as `skill-router.ts`).
- Last user message only; skip `system`, `attachment`, `background-result` messages.
- Decide via pure `decideActivation({text, active, mode})` in `plugin/activator-core.ts` (unit-testable).
- `mode` = `MCP_ACTIVATOR` env (`auto|hint|off`, default `auto`) or off-file `~/.config/opencode/mcp-activator.off`.
- Score source: `oc-mcp suggest --json --top 1` (subprocess, 1.5 s timeout, 5 s cache) — one intent source.
- `auto`: if top score ≥ 2 and server is hidden and not core → run `oc-mcp on <name> --ttl 30m -q`
  (10 s timeout), then `event.system.push({type:"text", text:"[mcp-activator] <name> aktivní (30m)."})`.
- `hint`: only the system line, no activation.
- Max 1 activation per prompt per session (`Set`), never activate `enigma-memory|context7|scrapling`.
- Never throw, never block > 10 s, fail-open. Log `/tmp/oc-mcp-activator.log`:
  `<iso> mode=auto text="<40 chars>" pick=<server> score=<n> action=activate ms=<n>`.

## Acceptance (operator gate)

1. `python3 tests/test_oc_mcp.py` → 0 failures, 0 errors (includes 12/12 suggest + diacritics).
2. `bash tests/accept.sh` → rc=0.
3. `~/.bun1314/bin/bun tests/activator_smoke.mjs` → rc=0 (3 cases: auto hit, hint, off).
4. `python3 oc-mcp help` rc=0; `python3 oc-mcp connect github` rc=2; `python3 oc-mcp on --ttl 5m` rc=2.
5. `python3 oc-mcp doctor --json` rc=0 with one pending expiry; rc=1 with an injected corrupt file.
6. `git status --porcelain` shows only repo files, no writes under `~/.config` or `~/.local`.
7. No `sleep(` with a constant > 2 s in `oc-mcp`.
