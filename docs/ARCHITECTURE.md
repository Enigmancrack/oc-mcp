# Architecture

**Last updated:** 2026-12-07
**Entry points:** `oc-mcp proxy` (`ocmcp/proxy.py:433`), `oc-mcp` (single-file CLI),
`ocmcp/meta.py` (the six meta-tools), `ocmcp/children.py` (child pool),
`ocmcp/jsonrpc.py` (framing), `ocmcp/discovery.py` (client adapters),
`ocmcp/procs.py` (process table + kill tree).

`oc-mcp` is two products in one binary:

| Mode | What runs | Where the policy lives |
|---|---|---|
| **proxy** (v5) | `oc-mcp proxy`, one stdio MCP server in front of N children | `~/.config/oc-mcp/servers.json` |
| **native OpenCode** (v1–v4) | nothing extra; the CLI rewrites `opencode.json` | `opencode.json` deny rules + `mcp.servers.*.disabled` |

The two modes share the scoring code (`intents/*.json` + `suggest()`), the process table
(`ocmcp/procs.py`) and the log, and nothing else. `mode` in
`~/.config/oc-mcp/config.json` records which one the machine is expected to use; the CLI
never acts on it except to print snippets (`mode proxy` / `mode hybrid`).

## Process model

```
 client (Claude / Cursor / VS Code / Codex / Gemini)
   │  spawns `oc-mcp proxy` as an MCP stdio server, speaks newline-delimited JSON-RPC
   ▼
 ┌─────────────────────────── oc-mcp proxy ───────────────────────────┐
 │ main thread: read stdin → ProxyServer.handle_request → write stdout │
 │   ChildManager (RLock, server specs, max_children=8)                │
 │     ├─ reader thread per child (daemon) → pending[id] queue         │
 │     ├─ child "filesystem"  pid 4021  start_new_session=True         │
 │     └─ child "github"      pid 4098  start_new_session=True         │
 └────────────────────────────────────────────────────────────────────┘
```

- **One process, no daemon, no socket, no port.** The client owns the lifetime: when it
  closes stdin, `serve()` returns and `manager.close()` deactivates every child
  (`ocmcp/proxy.py:433-470`).
- **Children are `subprocess.Popen` with `stdin`/`stdout` pipes and
  `start_new_session=True`** (`ocmcp/children.py:325-333`): each child gets its own session and
  process group, so a kill reaches grandchildren (`_signal_group` → `os.killpg`,
  `ocmcp/children.py:539-546`).
  `stderr` goes to `<state>/child-<name>.log`, never to the protocol stream.
- **One daemon reader thread per child** routes responses to the caller waiting on a
  `queue.Queue` keyed by JSON-RPC id (`ocmcp/children.py:118-145`, `:416-445`). Writes are
  serialised by a per-child `write_lock`; the pool itself is guarded by one `RLock`.
- **State directory** — `$OC_MCP_STATE` > `$XDG_STATE_HOME/oc-mcp` >
  `~/.local/state/oc-mcp` (`ocmcp/children.py:55-63`). The proxy keeps child logs there and
  nothing else: no pid files, no expiry map, no lock. Two proxies do not coordinate, which is
  why the proxy has no equivalent of `ps`/`reconcile` — see "Why proxy mode cannot use
  per-server deny rules".
- **N clients = N proxies = N pools.** A Claude instance and a Cursor instance each spawn their
  own `oc-mcp proxy`, and neither sees the other's children. Activate once per client.

## Framing

`ocmcp/jsonrpc.py` implements the MCP **stdio** transport exactly as specified:

- **newline-delimited JSON**: one object per line, UTF-8, no `Content-Length` headers
  (`ocmcp/jsonrpc.py:1-5`, `:73-80`);
- `MAX_MESSAGE_BYTES = 4 MiB` per message (`:8`); a longer line is a `JsonRpcTooLarge`;
- blank lines are skipped, EOF returns `None`, invalid UTF-8 or non-object JSON raises
  `JsonRpcParseError` (`:37-70`);
- **JSON-RPC batches are not supported** — an array is rejected as "message is not a JSON
  object" (`:68-69`). Every current MCP client sends single objects.
- `serve()` never dies on bad input: a parse error is answered with `id: null` and the loop
  continues (`ocmcp/proxy.py:439-445`).

Protocol version is **`2025-06-18`** (`ocmcp/children.py:33`, `ocmcp/proxy.py:32`). On
`initialize` the proxy echoes the client's `protocolVersion` when it sent one, otherwise it
answers `2025-06-18` (`ocmcp/proxy.py:148-161`). It advertises `listChanged` for tools,
resources and prompts but only ever emits `notifications/tools/list_changed`.

## Child lifecycle

States are the phases of `ChildManager`, not enum strings on the object: the truth is "is the
name in `_children`" plus `Child.dead` (`proc.poll()`). Read the table with that in mind.

| State | Code path | Observable |
|---|---|---|
| `down` | name in `_servers`, absent from `_children` | `mcp_list` says `inactive`, no process |
| `spawning` | `_spawn()` — `Popen`, stderr log opened, reader thread started (`children.py:313-352`) | `log: spawn <name> pid=` |
| `handshake` | `_handshake()` — `initialize` → `notifications/initialized` → paginated `tools/list` (`:354-379`) | `HANDSHAKE_TIMEOUT = 30 s`, `MAX_PAGES = 100` |
| `ready` | in `_children`, `child.dead is False`, tools cached | listed by `mcp_list`, callable as `<server>__<tool>` |
| `draining` | `_stop()` — close stdin, `SIGTERM` to the group, `TERM_GRACE = 3 s`, then `SIGKILL` (`:381-404`) | `log: deactivate <name> how=term\|kill` |
| `dead` | popped from `_children`, `proc.poll() is not None` | `mcp_status` says `inactive`, RAM back |

Transitions that matter:

- `down → spawning → handshake → ready` on `mcp_activate`/`mcp_call`; a handshake failure
  force-kills the half-started child and logs `failed <name> error=`, so a broken server never
  sits in the pool (`:292-311`).
- `ready → ready` is idempotent: `activate()` returns the existing child (`:186-191`).
- `ready → dead → spawning` is the **restart path**: only when the child is already dead, or dies
  *during* the call, with backoff `RESTART_BACKOFF = (0.5, 2.0)` — two attempts, then
  `ChildError` (`:259-288`). A tool that returns `isError` never triggers a restart.
- `ready → draining → dead` on `mcp_deactivate`, on `close()`, and on any call that finds the
  child dead.
- `max_children` (default 8, `--max-children`) is a hard cap: activating a ninth server raises
  `max_children reached` and changes nothing (`:199-202`).

## Tool namespacing

A child's tools are invisible until it is `ready`. Then:

- `tools/list` = the six meta-tools (`ocmcp/meta.py:23-119`) **plus** every tool of every active
  child, renamed `<server>__<tool>` (`ocmcp/children.py:477-496`), with the description
  prefixed `[<server>] ` (`ocmcp/proxy.py:193-195`);
- `_split_name()` splits on `__`, longest server name first, so `my__server` + `tool` and
  `my` + `server__tool` are unambiguous for server names that themselves contain `__`
  (`ocmcp/proxy.py:67-73`);
- a call to `<server>__<tool>` for a *configured but inactive* server returns a tool result
  telling the model to call `mcp_activate`, not a protocol error (`:236-247`);
- resources are namespaced `server__uri` and prompts `server__name`; `resources/read` and
  `prompts/get` strip the prefix before asking the child (`:285-386`);
- server names are used verbatim. Only the *log file name* is sanitised
  (`_SAFE_NAME`, `children.py:40-52`). A server named `a__b` is legal but makes
  `<server>__<tool>` ambiguous for clients that split on the first `__` — avoid it.

## Notification fan-out

```
child ──notification──▶ reader thread ──▶ log line "notification <name> method="
child ──request──────▶ reader thread ──▶ immediate error METHOD_NOT_FOUND to the child
proxy ──meta call changes the active set──▶ queue notifications/tools/list_changed
      ──▶ written after the response that caused it  (proxy.py:210-223, :419-430)
```

- **Child notifications are not forwarded to the client.** They are logged
  (`ocmcp/children.py:447-452`) and dropped. `notifications/progress`,
  `notifications/message` and child-side `list_changed` therefore never reach the model; the
  client refreshes after `mcp_activate`/`mcp_deactivate` because the proxy queues its own
  `tools/list_changed`.
- **Server-initiated requests are refused** with `-32601` (`:453-460`). Sampling and
  elicitation are not proxied.
- **Client notifications are accepted and ignored** (`ocmcp/proxy.py:98-100` returns without
  dispatching), so nothing a client sends as a notification is forwarded to a child. Each child
  still receives its own `notifications/initialized` from its handshake.
- **Exactly one notification type is emitted**, and only when a meta call changes the set of
  active names — never on restart or on a passthrough call.

## Failure modes

| Trigger | Behaviour | Surface |
|---|---|---|
| handshake timeout / error | child force-killed, `failed` log, `ChildError` | `mcp_activate` returns `isError` text |
| child dies before a call | restart (0.5 s, 2 s), then `ChildError` | tool result `isError` |
| child dies during a call | one restart + one retry, logged `retry <name> tool=` | transparent when it works |
| malformed JSON from a child | reader thread ends, pending waiters get `-32603 "child exited"` | tool result `isError` |
| write to a dead child | `BrokenPipeError` → `ChildError` | tool result `isError` |
| 9th activation | `max_children reached (8)` | `mcp_activate` returns `isError` |
| server spec has `url` | `UnsupportedServer: remote MCP over HTTP is not supported yet` | `mcp_activate` returns `isError` |
| unknown tool name | tool result with the search→activate hint | never a protocol error |
| meta handler exception | `"<tool> failed: …"` as a tool result | protocol stays healthy |
| client closes stdin | `finally: manager.close()` — every child drained | process exits 0 |
| passthrough (`resources`/`prompts`) | `min(call_timeout, 30 s)`, failures swallowed per server | partial list, no error |

## Why proxy mode cannot use per-server deny rules

A deny rule is `<name>_*` inside `opencode.json`'s permission table: it tells **OpenCode's
permission engine** to refuse those tool names. It works because the server is configured in
`opencode.json` and its tools are in the model's tool list even when denied.

In proxy mode neither half holds:

1. the client config contains exactly one entry, `oc-mcp`; the child servers are known only to
   `~/.config/oc-mcp/servers.json`, which the client never reads;
2. until `mcp_activate`, the child's tools are not in the client's tool list at all — there is
   nothing to deny, and after activation the client must be able to call them.

So proxy mode enforces by **not spawning**: an inactive child costs no RAM and contributes no
schema. Deny-rule mode enforces by **permission**: the process may run, the tools are refused.
The two are not composable in one config — which is exactly what the `doctor` duplicate-exposure
warning detects (a server defined both directly and behind the proxy entry). Other clients
(Claude Desktop, Cursor, Codex) have no permission DSL at all, which is why the proxy exists.

`hybrid` is therefore not a third enforcement mechanism: it prints both snippets so an operator
can run the deny rules for OpenCode and the proxy entry for everything else, and relies on the
doctor warning to keep the two from overlapping.

## Why `mcp/` was not used as the package name

`mcp` is the top-level module of the official Python SDK. The CLI prepends its own directory to
`sys.path` (`oc-mcp:1293`, `oc-mcp:1693`) before importing the package, so a local `mcp/`
directory would shadow an installed SDK for the CLI process — and any script that puts the
checkout on `sys.path` would then import the wrong thing. `ocmcp` is unambiguous, is importable
from both the checkout and `~/.local/lib/oc-mcp` (`oc-mcp:1329`), and keeps the "no third-party
imports" claim honest.

## File map

| File | Lines | Role |
|---|---|---|
| `ocmcp/jsonrpc.py` | 91 | framing, error codes, message objects |
| `ocmcp/children.py` | 554 | `Child`, `ChildManager`, lifecycle, restart, kill |
| `ocmcp/meta.py` | 418 | `META_TOOLS` + six handlers; never raises |
| `ocmcp/proxy.py` | 484 | `ProxyServer` dispatch, resources/prompts passthrough, `serve()` |
| `ocmcp/discovery.py` | 644 | `CLIENTS`, `client_paths`, `import_servers`, `export_config`, `write_config` |
| `ocmcp/procs.py` | 491 | process table (linux/darwin/win32), `descendants`, `kill_tree` |
| `ocmcp/cli.py` | 80 | console-script entry (`ocmcp.cli:main`): locates the packaged `_cli.py` copy of `./oc-mcp` (or the checkout file), executes it as a private module and forwards argv |
| `oc-mcp` | 2642 | the CLI: policy mode, proxy entry point, v5 import/export/clients/mode, doctor, ps, stats |
| `pyproject.toml` | 73 | hatchling build (no runtime deps), entry point `oc-mcp = ocmcp.cli:main`, wheel `force-include` of `./oc-mcp` → `ocmcp/_cli.py` plus intents and systemd units |

The package is imported lazily: `ocmcp/procs.py` touches no platform API at import time, so
`import ocmcp.procs` succeeds everywhere and only the unsupported backend fails
(`ocmcp/procs.py:1-30`).
