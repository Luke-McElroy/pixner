#!/usr/bin/env python3
"""pixner.py — thin executable shim and compatibility namespace.

The implementation lives in scripts/pixner_app (the composition root is
pixner_app.composition). All historical module attributes (helpers, constants,
Ctx, cmd_* wrappers, build_parser/main) are resolved lazily from composition
so the CLI, tests and external callers keep working unchanged.
"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import pixner_app.composition as _composition  # noqa: E402

main = _composition.main


def __getattr__(name):
    return getattr(_composition, name)


if __name__ == "__main__":
    sys.exit(main())
