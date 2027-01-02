#!/usr/bin/env python3
"""pixner_app.connect — shared kernel for the pixner host scripts.

Stdlib-only and dependency-free: constants, environment aliases, shared
exception types, state-directory resolution, adb discovery, serial-token
redaction and private-file helpers. Imported by scripts/pixner.py,
scripts/ui-tap.py and scripts/pixner-tui.py (the last two through the
pixner_common compatibility shim) so all shared behaviour lives in ONE place.
It adds no behaviour of its own: each caller keeps its own exception wording
where it needs to (thin wrappers).

Compatibility (pre-rename pixner <- pixel-vps):
  * PIXNER_STATE_DIR / PIXNER_OFFLINE are primary; PIXEL_VPS_STATE_DIR /
    PIXEL_VPS_OFFLINE stay honoured as aliases.
  * An existing ~/.local/state/pixel-vps/state.json is reused while the new
    ~/.local/state/pixner dir has no state.json yet (one-time migration
    fallback so an in-flight setup resumes).

Nothing in this module imports pixner_app.domain or any feature script.
Stdlib only; Python >= 3.9.
"""
from __future__ import annotations

import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

# Environment variable names (primary + pre-rename aliases).
STATE_DIR_ENV = "PIXNER_STATE_DIR"
STATE_DIR_ENV_ALIAS = "PIXEL_VPS_STATE_DIR"
OFFLINE_ENV = "PIXNER_OFFLINE"
OFFLINE_ENV_ALIAS = "PIXEL_VPS_OFFLINE"

DEFAULT_STATE_DIR = "~/.local/state/pixner"
LEGACY_STATE_DIR = "~/.local/state/pixel-vps"

# Shared loopback endpoint: sshd in the VM is reached through adb forward.
SSH_PORT = 8022
SSH_HOST = "127.0.0.1"
SSH_TARGET = "droid@127.0.0.1"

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


class PixelError(Exception):
    """Hard failure -> exit 1 (unless raised inside a phase, which marks it failed)."""


class UiStepError(Exception):
    """A best-effort UI automation sub-step could not be completed safely."""


class TypedStepError(Exception):
    """Typing into the Terminal could not be done safely."""


class UiTapError(Exception):
    """A problem talking to adb/uiautomator that the caller must know about."""


# ---------------------------------------------------------------------------
# Ports consumed across layers (application uses these duck-typed contracts;
# the composition root wires concrete infrastructure objects in). Only ports
# actually passed across a layer boundary are declared.
# ---------------------------------------------------------------------------
class ProcessPort(Protocol):
    def run_cmd(self, argv, timeout=30, input=None, env=None, cwd=None): ...


class AdbPort(Protocol):
    path: str

    def run(self, *args, timeout=30, input=None): ...

    def shell(self, *args, timeout=30): ...

    def devices(self, timeout=15): ...

    def forward_list(self): ...

    def ensure_forward(self, port): ...


class StateStore(Protocol):
    def new_state(self) -> dict: ...

    def load_state(self) -> dict: ...

    def save_state(self, state: dict) -> None: ...

    def state_path(self) -> Path: ...

    def state_dir(self) -> Path: ...

    StateLock: Callable[..., Any]


class SshPort(Protocol):
    def resolve_key_path(self, state=None): ...

    def ssh_exec(self, key_path, remote_cmd, timeout=20, input=None, allow_reset=None): ...

    def ssh_probe(self, key_path, timeout=12, allow_reset=None): ...

    def sshd_t(self, key_path): ...

    def scp_to(self, key_path, local, remote_dir="~/"): ...

    def apply_keyonly(self, key_path): ...

    def ensure_keypair(self, key_path): ...

    def ssh_stream_file(self, key_path, remote_cmd, local_path, timeout=300): ...

    def remote_long_run(self, key_path, name, script, timeout=900, poll=4, progress=None): ...

    def heartbeat_progress(self, label, log_fn=None): ...

    def deploy_label(self, name): ...

    def already_running_message(self, name): ...

    def timeout_check_hint(self, script, job, timeout, key): ...

    def remote_timeout_error(self, res, script, job, timeout, key): ...


class UiPort(Protocol):
    def uitap_run(self, adb_path, user, *args, timeout=120): ...

    def ui_find(self, adb_path, user, contains=None, text=None, resource_id=None, content_desc=None): ...

    def ui_tap(self, adb_path, user, contains, index=None, expect_text=None, retries=0, delay=1.2): ...

    def ui_dump_xml(self, adb_path, user=None): ...


class TerminalInputPort(Protocol):
    def keyboard_up(self, adb): ...

    def send_line(self, adb_path, line, focus=False, timeout=150): ...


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


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def stamp():
    return datetime.now().strftime("%Y%m%dT%H%M%S")


def _chmod_best_effort(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def ensure_private_dir(path):
    """Create (if needed) a directory and force it to 0700."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    _chmod_best_effort(path, PRIVATE_DIR_MODE)
    return path


def harden_state_tree(root=None):
    """One-time correction of an existing state tree: dirs 0700, files 0600.

    Idempotent; called on startup so an older, world-readable state dir/log
    tree is narrowed before new artifacts are written into it.
    """
    base = Path(os.path.abspath(os.path.expanduser(str(root)))) if root is not None else state_dir()
    if not base.is_dir():
        return
    _chmod_best_effort(base, PRIVATE_DIR_MODE)
    for dirpath, dirnames, filenames in os.walk(base):
        for name in dirnames:
            _chmod_best_effort(os.path.join(dirpath, name), PRIVATE_DIR_MODE)
        for name in filenames:
            _chmod_best_effort(os.path.join(dirpath, name), PRIVATE_FILE_MODE)


def write_private_file(path, text, private_parent=False):
    """Write text to path with mode 0600; optionally force the parent dir 0700."""
    path = Path(path)
    if private_parent:
        ensure_private_dir(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _chmod_best_effort(path, PRIVATE_FILE_MODE)
    return path
