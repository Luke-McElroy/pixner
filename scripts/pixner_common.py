#!/usr/bin/env python3
"""pixner_common.py — shared constants and helpers for the pixner host scripts.

Imported by scripts/pixner.py, scripts/ui-tap.py and scripts/pixner-tui.py so
the state-directory resolution, adb discovery, environment aliases and
serial-token redaction live in ONE place. It adds no behaviour of its own:
each caller keeps its own exception type and wording (thin wrappers).

Compatibility (pre-rename pixner <- pixel-vps):
  * PIXNER_STATE_DIR / PIXNER_OFFLINE are primary; PIXEL_VPS_STATE_DIR /
    PIXEL_VPS_OFFLINE stay honoured as aliases.
  * An existing ~/.local/state/pixel-vps/state.json is reused while the new
    ~/.local/state/pixner dir has no state.json yet (one-time migration
    fallback so an in-flight setup resumes).

Stdlib only; Python >= 3.9.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

# Environment variable names (primary + pre-rename aliases).
STATE_DIR_ENV = "PIXNER_STATE_DIR"
STATE_DIR_ENV_ALIAS = "PIXEL_VPS_STATE_DIR"
OFFLINE_ENV = "PIXNER_OFFLINE"
OFFLINE_ENV_ALIAS = "PIXEL_VPS_OFFLINE"
SKIP_DIAGNOSE_ENV = "PIXNER_SKIP_DIAGNOSE"
SKIP_DIAGNOSE_ENV_ALIAS = "PIXEL_VPS_SKIP_DIAGNOSE"

DEFAULT_STATE_DIR = "~/.local/state/pixner"
LEGACY_STATE_DIR = "~/.local/state/pixel-vps"

# Same order as scripts/find-adb.sh: $ADB, PATH, then common install locations.
KNOWN_ADB_LOCATIONS = (
    "~/Library/Android/sdk/platform-tools/adb",
    "~/Downloads/platform-tools/adb",
    "~/Android/Sdk/platform-tools/adb",
    "~/platform-tools/adb",
)

# Any 16-char alphanumeric token bounded by non-alphanumerics is treated as
# serial-shaped and redacted. Deliberately broad: it is better to hide a
# container name or hash than to ever draw a device serial.
SERIAL_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{16}(?![A-Za-z0-9])")
REDACTED = "[redacted]"


class AdbLookupError(Exception):
    """adb could not be resolved; kind is 'explicit', 'env' or 'missing'."""

    def __init__(self, kind, value=None):
        self.kind = kind
        self.value = value
        if kind == "explicit":
            message = "--adb %r is not an executable file" % value
        elif kind == "env":
            message = "$ADB is set to %r but that file is not executable" % value
        else:
            message = "adb not found"
        super().__init__(message)


def state_dir():
    """Resolve the state directory as a Path (alias-preserving).

    PIXNER_STATE_DIR is primary; PIXEL_VPS_STATE_DIR is a backward-compatible
    alias. Without either, ~/.local/state/pixner is used unless it has no
    state.json yet and the pre-rename ~/.local/state/pixel-vps dir does.
    """
    base = os.environ.get(STATE_DIR_ENV) or os.environ.get(STATE_DIR_ENV_ALIAS)
    if base:
        return Path(os.path.expanduser(base))
    new_dir = Path(os.path.expanduser(DEFAULT_STATE_DIR))
    old_dir = Path(os.path.expanduser(LEGACY_STATE_DIR))
    if not (new_dir / "state.json").exists() and (old_dir / "state.json").exists():
        return old_dir
    return new_dir


def env_flag(primary, alias):
    """Truthy ('1', 'true', 'yes', 'on', anything not in the false set)."""
    value = (os.environ.get(primary) or os.environ.get(alias) or "").strip().lower()
    return value not in ("", "0", "false", "no", "off")


def offline_mode():
    """PIXNER_OFFLINE primary, PIXEL_VPS_OFFLINE legacy alias."""
    return env_flag(OFFLINE_ENV, OFFLINE_ENV_ALIAS)


def redact_serials(text):
    """Replace anything that looks like a device serial with [redacted]."""
    return SERIAL_TOKEN_RE.sub(REDACTED, str(text))


def find_adb(explicit=None):
    """Resolve adb: explicit > $ADB > PATH > common install locations."""
    if explicit:
        path = os.path.expanduser(explicit)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        raise AdbLookupError("explicit", explicit)
    env = os.environ.get("ADB")
    if env:
        path = os.path.expanduser(env)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        raise AdbLookupError("env", env)
    which = shutil.which("adb")
    if which:
        return which
    for cand in KNOWN_ADB_LOCATIONS:
        path = os.path.expanduser(cand)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    raise AdbLookupError("missing")
