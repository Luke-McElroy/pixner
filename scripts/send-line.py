#!/usr/bin/env python3
"""send-line.py — thin executable shim for the Terminal line-typing helper.

The CLI lives in pixner_app.presentation.helper_clis; composition wires the
entry point and exposes the historical module attributes through
send_line_api.
"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import pixner_app.composition as _composition  # noqa: E402

main = _composition.send_line_main


def __getattr__(name):
    return getattr(_composition.send_line_api, name)


if __name__ == "__main__":
    sys.exit(main())
