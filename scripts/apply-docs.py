#!/usr/bin/env python3
"""Apply the single-line replacements listed in docs/DOCS-SYNC.md.

Each block is `path:` / `line:` / `old:` / `new:` (one line each). A block is applied
only if the file still contains `old` at that exact line; anything else is reported and
left untouched. Backups go to ~/.local/state/oc-mcp/doc-backup/<file>.<epoch>.
"""
from __future__ import annotations

import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SYNC = ROOT / "docs" / "DOCS-SYNC.md"
BACKUP = Path.home() / ".local" / "state" / "oc-mcp" / "doc-backup"

BLOCK = re.compile(r"```text\n(?P<body>.*?)\n```", re.DOTALL)


def blocks() -> list[dict[str, str]]:
    text = SYNC.read_text(encoding="utf-8")
    out = []
    for match in BLOCK.finditer(text):
        fields: dict[str, str] = {}
        for line in match.group("body").splitlines():
            key, sep, value = line.partition(": ")
            if sep and key.strip() in {"path", "line", "why", "old", "new"}:
                fields[key.strip()] = value
        if {"path", "line", "old", "new"} <= fields.keys():
            out.append(fields)
    return out


def main() -> int:
    dry = "--dry-run" in sys.argv
    items = blocks()
    applied = skipped = 0
    touched: set[Path] = set()
    for item in items:
        path = Path(item["path"]).expanduser()
        lineno = int(item["line"])
        old, new = item["old"], item["new"]
        if not path.exists():
            print(f"MISS  {path}:{lineno}  (no such file)")
            skipped += 1
            continue
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        if lineno > len(lines):
            print(f"MISS  {path}:{lineno}  (file has {len(lines)} lines)")
            skipped += 1
            continue
        current = lines[lineno - 1].rstrip("\n")
        if current == new:
            print(f"SKIP  {path}:{lineno}  already applied")
            skipped += 1
            continue
        if current != old:
            print(f"MISS  {path}:{lineno}  line does not match `old`")
            print(f"      have: {current}")
            skipped += 1
            continue
        print(f"{'DRY ' if dry else 'OK  '} {path}:{lineno}")
        if not dry:
            if path not in touched:
                BACKUP.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, BACKUP / f"{path.name}.{int(time.time())}")
                touched.add(path)
            ending = "\n" if lines[lineno - 1].endswith("\n") else ""
            lines[lineno - 1] = new + ending
            path.write_text("".join(lines), encoding="utf-8")
        applied += 1
    print(f"\napplied={applied} skipped={skipped} total={len(items)} dry_run={dry}")
    return 0 if skipped == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
