"""pixner_app.infrastructure.state — JSON state file, flock and private artifacts.

Extracted verbatim from scripts/pixner.py (Phase B code motion): atomic
0600 save, schema-1 merge, non-blocking exclusive lock. Imports stdlib +
pixner_app.connect only.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

from ..connect import (  # noqa: F401  (state_dir is re-exported/patchable here)
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    PixelError,
    _chmod_best_effort,
    ensure_private_dir,
    now_iso,
    state_dir,
)


SCHEMA = 1


def state_path():
    return state_dir() / "state.json"


def new_state():
    return {
        "schema": SCHEMA,
        "profile_mode": None,
        "target_user_id": None,
        "guest_id": None,
        "key_path": None,
        "phases": {},
        "last_error": None,
    }


def load_state():
    path = state_path()
    if not path.exists():
        return new_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PixelError("state file %s is unreadable: %s" % (path, exc))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise PixelError("state file %s has unsupported schema %r (want %d)" % (path, data.get("schema") if isinstance(data, dict) else None, SCHEMA))
    merged = new_state()
    merged.update(data)
    merged["phases"] = dict(data.get("phases") or {})
    return merged


def save_state(state):
    directory = ensure_private_dir(state_dir())
    tmp = directory / (".state.json.tmp.%d" % os.getpid())
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE_MODE)
    try:
        os.fchmod(fd, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        _chmod_best_effort(tmp, PRIVATE_FILE_MODE)
        raise
    os.replace(tmp, state_path())
    _chmod_best_effort(state_path(), PRIVATE_FILE_MODE)


class StateLock:
    """Non-blocking exclusive flock held for the duration of setup/deploy."""

    def __init__(self):
        self.fh = None
        self.path = state_dir() / "pixner.lock"

    def __enter__(self):
        ensure_private_dir(self.path.parent)
        self.fh = open(self.path, "a+", encoding="utf-8")
        _chmod_best_effort(self.path, PRIVATE_FILE_MODE)
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.seek(0)
            holder = self.fh.read().strip()
            self.fh.close()
            self.fh = None
            raise PixelError(
                "another pixner setup/deploy is running (lock %s%s); wait for it to finish"
                % (self.path, (": " + holder) if holder else "")
            )
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write("pid=%d started=%s\n" % (os.getpid(), now_iso()))
        self.fh.flush()
        return self

    def __exit__(self, *exc):
        if self.fh:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self.fh.close()
            self.fh = None
        return False
