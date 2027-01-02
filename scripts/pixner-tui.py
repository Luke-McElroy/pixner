#!/usr/bin/env python3
"""pixner-tui.py — thin executable shim for the pixner terminal UI.

The curses/text TUI lives in pixner_app.presentation.tui; composition wires the
entry point. Historical module attributes resolve lazily from the same module.
"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import pixner_app.composition as _composition  # noqa: E402


def __getattr__(name):
    return getattr(_composition.tui_module, name)


if __name__ == "__main__":
    sys.exit(_composition.tui_main())
