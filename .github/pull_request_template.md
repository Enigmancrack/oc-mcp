## What

## Why

## Checks

- [ ] `python3 tests/test_oc_mcp.py` passes (51 tests, 12/12 suggest)
- [ ] `bash tests/accept.sh` passes
- [ ] `tsc --strict` clean, `bun tests/activator_smoke.mjs` passes (if plugin touched)
- [ ] no server names hardcoded in `oc-mcp`
- [ ] tests never write to `~/.config/opencode`
