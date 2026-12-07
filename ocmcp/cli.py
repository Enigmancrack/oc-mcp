"""Console-script entry point for the packaged ``oc-mcp`` distribution.

The CLI itself is the repository's ``./oc-mcp`` script and stays the single
source of truth for both install paths. At build time hatchling copies that
file into the wheel as ``ocmcp/_cli.py`` (see
``tool.hatch.build.targets.wheel.force-include``), so an installed
distribution runs exactly the same 2600+ lines instead of a fork. Running from
the repository layout (``pipx install --editable .``, tests, ``uv run``) falls
back to the ``./oc-mcp`` file next to this package.

This module therefore contains no CLI logic on purpose: it locates the script,
executes it under a private module name (so the ``if __name__ == "__main__"``
guard stays inert) and forwards ``argv`` to its ``main()``.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

__all__ = ["main", "cli_path"]

_MODULE_NAME = "ocmcp._cli_runtime"
_LOADED: dict[str, ModuleType] = {}


def cli_path() -> Path:
    """Return the CLI script to execute: packaged copy first, repo layout second."""
    packaged = Path(__file__).resolve().with_name("_cli.py")
    if packaged.is_file():
        return packaged
    repo = Path(__file__).resolve().parent.parent / "oc-mcp"
    if repo.is_file():
        return repo
    raise FileNotFoundError(
        f"oc-mcp core script not found next to {Path(__file__).resolve()} "
        f"(expected _cli.py in the package or ./oc-mcp in {repo.parent}); "
        "reinstall the distribution (pipx install oc-mcp) or run ./oc-mcp from a checkout"
    )


def _load(path: Path) -> ModuleType:
    cached = _LOADED.get(str(path))
    if cached is not None:
        return cached
    # The repo-layout script has no .py suffix, so the loader must be explicit:
    # spec_from_file_location() alone returns no loader for it.
    loader = importlib.machinery.SourceFileLoader(_MODULE_NAME, str(path))
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, str(path), loader=loader)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the oc-mcp CLI from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_MODULE_NAME, None)
        raise
    if not callable(getattr(module, "main", None)):
        raise ImportError(f"{path} does not expose main(argv)")
    _LOADED[str(path)] = module
    return module


def main(argv: list[str] | None = None) -> int:
    """Run the packaged oc-mcp CLI and return its exit status."""
    try:
        module = _load(cli_path())
    except (OSError, ImportError, SyntaxError) as exc:
        print(f"oc-mcp: cannot start the CLI: {exc}", file=sys.stderr)
        return 1
    args = list(sys.argv[1:] if argv is None else argv)
    return int(module.main(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
