# Security policy

## Supported versions

| Version | Supported |
|---|---|
| 5.x | yes — fixes land here |
| 4.x | best-effort — critical issues only, no new features |
| ≤ 3.x | no |

Only the version in `./oc-mcp` (`VERSION`), `ocmcp/__init__.py` (`__version__`) and
`package.json` is a release; anything else is a checkout.

## Reporting a vulnerability

Use the repository's **private security advisory** flow:
<https://github.com/Enigmancrack/oc-mcp/security/advisories/new>.

Do not open a public issue for a suspected vulnerability, and do not include live tokens, config
dumps containing credentials, or customer server definitions in a report. A reproduction with
placeholder values is enough; we will ask for more over the advisory if needed.

You can expect an acknowledgement within 7 days. There is no bounty and no formal SLA — this is
a single-maintainer project — but every report gets a written answer, and a fix is released with
a `CHANGELOG.md` entry that does not disclose the reporter without consent.

## Threat model (what this tool does and does not do)

1. **Local stdio only.** `oc-mcp` and `oc-mcp proxy` speak JSON-RPC over stdin/stdout to the
   client that spawned them. There is no listening socket, no HTTP endpoint, no daemon, and no
   authentication layer — the trust boundary is "whoever can run a process as you".
2. **No network calls of its own.** The CLI reads and writes local files (`~/.config/oc-mcp/`,
   the client config, `~/.local/state/oc-mcp/`) and `/proc`; it never fetches a URL. A child MCP
   server you configure may of course use the network — that is the child's behaviour, not ours.
3. **Child processes inherit the parent environment**, including any API keys the client had, and
   their stderr goes to a log file under the state directory. Secrets therefore belong in the
   client config (or a wrapper that injects them), **never in `servers.json`** — that file is
   plain text, is meant to be readable and diffable, and gets copied by `import`/`export`.

Consequences worth stating plainly: a malicious `servers.json` entry runs an arbitrary command as
you (that is what the tool is for), and `oc-mcp export --write` edits another application's config
file — it takes a backup first, but review the diff before committing it anywhere.
