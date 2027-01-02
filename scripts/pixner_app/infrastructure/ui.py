"""pixner_app.infrastructure.ui — UiPort (ui-tap.py) and TerminalInputPort.

Concrete subprocess adapters extracted from scripts/pixner.py (Phase B code
motion): ui-tap.py dump/find/tap calls, keyboard-state check, and the
send-line.py Terminal input call. Imports stdlib + pixner_app.connect (+ the
sibling process runner) only.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from ..connect import UiStepError
run_cmd = None  # injected by the composition root (scripts/pixner.py)

SCRIPTS = Path(__file__).resolve().parents[2]


def uitap_run(adb_path, user, *args, timeout=120):
    argv = [sys.executable, str(SCRIPTS / "ui-tap.py"), "--adb", adb_path]
    if user is not None:
        argv += ["--user", str(user)]
    argv += list(args)
    return run_cmd(argv, timeout=timeout)


def ui_find(adb_path, user, contains=None, text=None, resource_id=None, content_desc=None):
    """Return (nodes, rc) where rc is ui-tap's: 0 unique, 2 multiple, 1 none."""
    sel = []
    if text is not None:
        sel += ["--text", text]
    if contains is not None:
        sel += ["--contains", contains]
    if resource_id is not None:
        sel += ["--resource-id", resource_id]
    if content_desc is not None:
        sel += ["--content-desc", content_desc]
    proc = uitap_run(adb_path, user, "find", *sel, timeout=90)
    nodes = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            nodes.append(json.loads(line))
        except ValueError:
            continue
    return nodes, proc.returncode


def ui_tap(adb_path, user, contains, index=None, expect_text=None, retries=0, delay=1.2):
    args = ["tap", "--contains", contains]
    if index is not None:
        args += ["--index", str(index)]
    if expect_text is not None:
        args += ["--expect-text", expect_text]
    args += ["--retries", str(retries), "--delay", str(delay)]
    proc = uitap_run(adb_path, user, *args, timeout=150)
    return proc.returncode, (proc.stdout or ""), (proc.stderr or "")


def ui_dump_xml(adb_path, user=None):
    """Return the raw uiautomator hierarchy XML (read-only; no navigation)."""
    proc = uitap_run(adb_path, user, "dump", timeout=90)
    xml_text = proc.stdout or ""
    if proc.returncode != 0 or "<hierarchy" not in xml_text:
        detail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["exit %s" % proc.returncode])[-1]
        raise UiStepError("uiautomator dump failed: %s" % detail[:160])
    return xml_text


def keyboard_up(adb):
    """True only when we can see the keyboard is up; unknown counts as up so we never tap."""
    proc = adb.shell("dumpsys", "input_method", timeout=15)
    match = re.search(r"mInputShown=(true|false)", proc.stdout or "")
    if match:
        return match.group(1) == "true"
    return True


def send_line(adb_path, line, focus=False, timeout=150):
    """Type one line into the Terminal via scripts/send-line.py (subprocess)."""
    argv = [sys.executable, str(SCRIPTS / "send-line.py"), "--adb", adb_path]
    if focus:
        argv.append("--focus")
    argv.append(line)
    return run_cmd(argv, timeout=timeout)

