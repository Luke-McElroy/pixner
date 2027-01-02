#!/usr/bin/env python3
"""pixner_common.py — compatibility shim for the shared pixner kernel.

The implementation moved to scripts/pixner_app/connect.py (Phase A of the
clean-architecture refactor). This module re-exports every pre-existing name
so scripts/pixner.py, scripts/ui-tap.py, scripts/pixner-tui.py and the tests
keep importing pixner_common unchanged.

Compatibility (pre-rename pixner <- pixel-vps):
  * PIXNER_STATE_DIR / PIXNER_OFFLINE are primary; PIXEL_VPS_STATE_DIR /
    PIXEL_VPS_OFFLINE stay honoured as aliases.
  * An existing ~/.local/state/pixel-vps/state.json is reused while the new
    ~/.local/state/pixner dir has no state.json yet (one-time migration
    fallback so an in-flight setup resumes).

Stdlib only; Python >= 3.9.
"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from pixner_app.connect import (  # noqa: E402,F401
    DEFAULT_STATE_DIR,
    KNOWN_ADB_LOCATIONS,
    LEGACY_STATE_DIR,
    OFFLINE_ENV,
    OFFLINE_ENV_ALIAS,
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    REDACTED,
    SERIAL_TOKEN_RE,
    STATE_DIR_ENV,
    STATE_DIR_ENV_ALIAS,
    AdbLookupError,
    UiTapError,
    _chmod_best_effort,
    env_flag,
    find_adb,
    harden_state_tree,
    offline_mode,
    redact_serials,
    state_dir,
)
