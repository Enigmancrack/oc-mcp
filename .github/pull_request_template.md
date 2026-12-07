## What

## Why

## Checks

Run every suite, not just the one you touched — the proxy, the CLI and the process backend share
state helpers.

- [ ] `python3 tests/test_oc_mcp.py` — CLI, policy, suggest (12/12 top-1), doctor
- [ ] `python3 tests/test_proxy.py` — JSON-RPC framing, meta-tools, child lifecycle
- [ ] `bash tests/proxy_proof.sh` — end-to-end proxy against fake servers
- [ ] `python3 tests/test_discovery.py` — client detection, `import` / `export` / `clients`
- [ ] `python3 tests/test_procs.py` — process backend for this platform
- [ ] `python3 tests/test_cli_v5.py` — `mode`, doctor proxy warnings
- [ ] `bash tests/accept.sh` — full acceptance chain, `miss` zero

Or in one shot:

```bash
python3 tests/test_oc_mcp.py && python3 tests/test_proxy.py && bash tests/proxy_proof.sh \
  && python3 tests/test_discovery.py && python3 tests/test_procs.py && python3 tests/test_cli_v5.py \
  && bash tests/accept.sh
```

## Rules

- [ ] `VERSION` in `./oc-mcp`, `version` in `package.json` and `__version__` in `ocmcp/__init__.py`
      are identical (CI fails otherwise)
- [ ] Python standard library only — no new runtime dependency
- [ ] No server names hardcoded in `oc-mcp`; no network calls from oc-mcp itself
- [ ] Tests never write to `~/.config/opencode`, `~/.config/oc-mcp` or `~/.local/state/oc-mcp`
      (`OC_MCP_TEST_GUARD=1`, mkdtemp fixtures)
- [ ] `max_children` was not renamed; `proxy.py` uses `manager.children()`, never `manager._children`
- [ ] A meta-tool handler cannot raise — failures return `isError`
- [ ] `CHANGELOG.md` has an entry under `[Unreleased]` (or the version being released)
- [ ] If the plugin is touched: `npx tsc --noEmit --strict …` clean and `bun tests/activator_smoke.mjs` passes

## Notes for the reviewer

<!-- Anything a reviewer cannot see from the diff: platform you tested, what you did not verify. -->
