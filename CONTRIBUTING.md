# Contributing

Thanks for taking a look. This project is intentionally small: one Python file, two TypeScript
files, no runtime dependencies.

## Ground rules

- **No server names in the code.** `oc-mcp` must work with any MCP setup. Servers come from the
  live OpenCode config and the optional intent map.
- **Python standard library only.** No third-party packages.
- **The plugin must fail open.** A broken plugin may never block a prompt.
- **Tests must never touch `~/.config/opencode`.** They run against temp dirs and set
  `OC_MCP_TEST_GUARD=1`.

## Local checks

```bash
python3 tests/test_oc_mcp.py        # 51 tests, includes suggest accuracy
bash tests/accept.sh                # end-to-end acceptance, 10 checks
npm i -D typescript @types/node
npx tsc --noEmit --strict --target es2022 --module commonjs --types node \
  plugin/activator-core.ts plugin/mcp-activator.ts
bun tests/activator_smoke.mjs
```

`git status` must stay clean afterwards.

## Adding a subcommand

1. `def cmd_foo(...)` near the other commands.
2. `sp = sub("foo", "...")` in `build_parser()`.
3. Dispatch it in `main()`.
4. Mutations go through `Tx` inside `state_lock()`; never write the config directly.
5. Add a test that covers both the happy path and the failure path.

## Changing the scoring

`suggest()` is covered by `SuggestTests.CASES` (12 real Czech prompts, 100% top-1 required).
Add a case before you change weights.

## Commit style

`type: short imperative summary` — `fix:`, `feat:`, `docs:`, `test:`, `chore:`.
