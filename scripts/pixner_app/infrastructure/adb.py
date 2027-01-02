"""pixner_app.infrastructure.adb — adb wrapper (never prints serials).

Extracted from scripts/pixner.py (Phase B code motion). Imports stdlib +
pixner_app.connect (+ the sibling process runner) only.
"""
from __future__ import annotations

from ..connect import (
    AdbLookupError,
    PixelError,
)
from ..connect import find_adb as _connect_find_adb
run_cmd = None  # injected by the composition root (scripts/pixner.py)


def find_adb():
    try:
        return _connect_find_adb()
    except AdbLookupError as exc:
        if exc.kind == "env":
            raise PixelError("$ADB is set to %r but that file is not executable" % exc.value)
        raise PixelError(
            "adb not found: install Android platform-tools (macOS: brew install --cask "
            "android-platform-tools) or export ADB=/path/to/adb"
        )


class Adb:
    def __init__(self, path):
        self.path = path

    def run(self, *args, timeout=30, input=None):
        return run_cmd([self.path] + list(args), timeout=timeout, input=input)

    def shell(self, *args, timeout=30):
        proc = self.run("shell", *args, timeout=timeout)
        proc.stdout = (proc.stdout or "").replace("\r", "")
        proc.stderr = (proc.stderr or "").replace("\r", "")
        return proc

    def devices(self, timeout=15):
        """Return (states, rc, stderr). Serial column is parsed but discarded."""
        proc = self.run("devices", timeout=timeout)
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        if lines and lines[0].lower().startswith("list of devices"):
            lines = lines[1:]
        states = []
        for line in lines:
            if line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            state = parts[1]
            if state == "no" and len(parts) > 2 and parts[2].startswith("permissions"):
                state = "no permissions"
            states.append(state)
        return states, proc.returncode, (proc.stderr or "").strip()

    def forward_list(self):
        """Return [(local, remote)] with the adb serial column stripped."""
        proc = self.run("forward", "--list", timeout=15)
        rows = []
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                rows.append((parts[1], parts[2]))
            elif len(parts) == 2:
                rows.append((parts[0], parts[1]))
        return rows

    def ensure_forward(self, port):
        self.run("forward", "--remove", "tcp:%d" % port, timeout=10)
        proc = self.run("forward", "tcp:%d" % port, "tcp:%d" % port, timeout=15)
        if proc.returncode != 0:
            return False
        return any(l == "tcp:%d" % port and r == "tcp:%d" % port for l, r in self.forward_list())


def forward_present(adb, port):
    if adb is None:
        return False
    return any(l == "tcp:%d" % port for l, _r in adb.forward_list())
