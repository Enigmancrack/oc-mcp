# DOCS-SYNC — operator docs vs. oc-mcp v2

Read-only sync sheet. The three files under `/home/enigma/.config/opencode/` are operator
docs; this file only lists the exact single-line replacements, one block per line to change.
Apply with `sed -i`/editor by hand — no worker writes there.

Source of truth: `/home/enigma/projekty/oc-mcp/CONTRACT.md`.

Rules for applying: every pair replaces exactly one full line; keep the file's line count
(no inserted or deleted lines), keep the code-block comment column (`#` at column 32) as it
is, and copy the values byte-for-byte, including Czech diacritics.

## 1. `/home/enigma/.config/opencode/AGENTS.md`

### 1.1 line 74 — activation latency

```text
path: /home/enigma/.config/opencode/AGENTS.md
line: 74
why:  readiness is polled, sub-2 s instead of a fixed ~10 s wait
old: oc-mcp on <name> [--ttl 30m] # aktivovat (tools se objeví do ~10 s)
new: oc-mcp on <name> [--ttl 30m] # aktivovat (ready < 2 s, TTL default 30m)
```

### 1.2 line 80 — TTL default and reaper

```text
path: /home/enigma/.config/opencode/AGENTS.md
line: 80
why:  default TTL is 30m and expiry is cleaned by the reaper timer, not a transient unit
old: `oc-mcp on <name> --ttl 30m`, ať se sám vypne. Plná inventura: `doctrine/modules/mcp.md`.
new: `oc-mcp on <name> --ttl 30m`, ať se sám vypne (default 30m, úklid dělá reaper timer). Plná inventura: `doctrine/modules/mcp.md`.
```

### 1.3 line 83 — `auto-on` does not exist (optional, same doc)

```text
path: /home/enigma/.config/opencode/AGENTS.md
line: 83
why:  optional cleanup outside the required three facts; `auto-on` is not a v2 command
old: kandidáty, `oc-mcp auto-on "<úkol>" --ttl 45m` je rovnou aktivuje. Mapa:
new: kandidáty, `oc-mcp on <name> --ttl 30m` je rovnou aktivuje. Mapa:
```

## 2. `/home/enigma/.config/opencode/doctrine/modules/mcp.md`

### 2.1 line 20 — activation latency and default TTL

```text
path: /home/enigma/.config/opencode/doctrine/modules/mcp.md
line: 20
why:  sub-2 s activation, TTL default 30m is now the flag default
old: oc-mcp on github --ttl 30m     # activate, auto-hide after the TTL
new: oc-mcp on github --ttl 30m     # activate, ready < 2 s, auto-hide after TTL (default 30m)
```

### 2.2 line 23 — `disconnect` removed

```text
path: /home/enigma/.config/opencode/doctrine/modules/mcp.md
line: 23
why:  connect/disconnect no longer exist (rc=2 with hint); the line is reused for the reaper
old: oc-mcp disconnect --all        # RAM emergency: stop the processes too
new: oc-mcp reap                    # hide servers whose TTL expired (reaper timer)
```

### 2.3 line 24 — `connect` removed

```text
path: /home/enigma/.config/opencode/doctrine/modules/mcp.md
line: 24
why:  connect/disconnect no longer exist (rc=2 with hint); the line is reused for log rotation
old: oc-mcp connect --all           # start them again
new: oc-mcp prune                   # rotate log > 1 MiB, drop backups > 30 d
```

## 3. `/home/enigma/.config/opencode/TOKEN-STACK.md`

Path note: this file lives under `~/.config/opencode/`, not in `$HOME`.

### 3.1 line 115 — command cheatsheet gains `reap`/`prune`

```text
path: /home/enigma/.config/opencode/TOKEN-STACK.md
line: 115
why:  surface gains reap/prune; TTL default 30m already shown here
old: oc-mcp list | on <name> [--ttl 30m] | off <name>|--all | auto
new: oc-mcp list | on <name> [--ttl 30m] | off <name>|--all | auto | reap | prune
```

### 3.2 line 116 — `disconnect`/`connect` removed

```text
path: /home/enigma/.config/opencode/TOKEN-STACK.md
line: 116
why:  both commands are gone; the line is reused for the JSON diagnostics surface
old: oc-mcp disconnect --all | connect --all        # RAM emergency
new: oc-mcp status --json | doctor --json | stats   # diagnostics; --json everywhere
```

### 3.3 line 121 — `--ttl` mechanism, first half

```text
path: /home/enigma/.config/opencode/TOKEN-STACK.md
line: 121
why:  reload happens only on a real change; TTL is a state entry, not a timer
old: (`~/.local/state/oc-mcp/backup/`) a `opencode reload`; `--ttl` naplánuje
new: (`~/.local/state/oc-mcp/backup/`) a `opencode reload` (jen když se něco změnilo); `--ttl` zapíše
```

### 3.4 line 122 — `--ttl` mechanism, second half

```text
path: /home/enigma/.config/opencode/TOKEN-STACK.md
line: 122
why:  `systemd-run --on-active` per activation is replaced by one reaper timer
old: `systemd-run --user --on-active` na opětovné skrytí. Chybějící namespace = `oc-mcp on <name>`.
new: `expiry.json` a skrytí provede `oc-mcp reap` z reaper timeru. Chybějící namespace = `oc-mcp on <name>`.
```

## Summary

| # | file | line | fact |
|---|---|---|---|
| 1.1 | `AGENTS.md` | 74 | activation takes < 2 s |
| 1.2 | `AGENTS.md` | 80 | TTL default 30m, cleanup by reaper timer |
| 1.3 | `AGENTS.md` | 83 | `auto-on` replaced by `on --ttl 30m` (optional) |
| 2.1 | `doctrine/modules/mcp.md` | 20 | activation < 2 s, TTL default 30m |
| 2.2 | `doctrine/modules/mcp.md` | 23 | `disconnect` gone → `reap` |
| 2.3 | `doctrine/modules/mcp.md` | 24 | `connect` gone → `prune` |
| 3.1 | `TOKEN-STACK.md` | 115 | surface gains `reap`/`prune` |
| 3.2 | `TOKEN-STACK.md` | 116 | `disconnect`/`connect` gone |
| 3.3 | `TOKEN-STACK.md` | 121 | reload only on change, TTL is state |
| 3.4 | `TOKEN-STACK.md` | 122 | one reaper timer instead of `systemd-run` |
