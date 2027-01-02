"""pixner_app.presentation.helper_clis — ui-tap.py and send-line.py CLIs.

Phase C moved both helper scripts here verbatim (argparse descriptions, help
text, stdout/stderr wording, exit codes and failure-dump layout unchanged):

  * ui-tap: uiautomator dump/find/tap helper. Node XML parsing/selection lives
    in pixner_app.domain.ui_xml; the two node callables are injected by
    pixner_app.composition via configure_ui_handlers().
  * send-line: types one command line into the Terminal via `adb shell input`
    with the keyboard-state fail-closed guard and paste-icon-trap refusal.

Imports stdlib + pixner_app.connect only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

from ..connect import (
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    AdbLookupError,
    UiTapError,
    _chmod_best_effort,
    harden_state_tree,
)
from ..connect import find_adb as _connect_find_adb
from ..connect import state_dir as _connect_state_dir

# Node parsing/selection handlers are injected by pixner_app.composition
# (presentation does not import domain modules directly).
_find_nodes = None
_node_center = None


def configure_ui_handlers(find_nodes, node_center):
    """Inject the domain/ui_xml node callables used by ui-tap find/tap."""
    global _find_nodes, _node_center
    _find_nodes = find_nodes
    _node_center = node_center


# ---------------------------------------------------------------------------
# ui-tap.py CLI (logic moved verbatim)
# ---------------------------------------------------------------------------
DUMP_DIR = "/data/local/tmp"
DUMP_PREFIX = "pixner-ui-"
ADB_TIMEOUT = 20
DUMP_TIMEOUT = 45


# --------------------------------------------------------------------------
# adb discovery (mirrors scripts/find-adb.sh; deliberately never runs
# `adb devices`, so no serial can leak through this file)
# --------------------------------------------------------------------------
def find_adb(explicit=None):
    # Shared lookup in pixner_common; ui-tap keeps its own error type/wording.
    try:
        return _connect_find_adb(explicit)
    except AdbLookupError as exc:
        if exc.kind == "explicit":
            raise UiTapError("--adb %r is not an executable file" % explicit)
        if exc.kind == "env":
            raise UiTapError("$ADB is set to %r but that file is not executable" % exc.value)
        raise UiTapError(
            "adb not found (pass --adb, export ADB=/path/to/adb, or install Android platform-tools)"
        )


def run_adb(adb, args, timeout=ADB_TIMEOUT):
    argv = [adb] + list(args)
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, errors="replace"
        )
    except subprocess.TimeoutExpired:
        raise UiTapError("adb %s timed out after %ss" % (" ".join(args[:3]), timeout))
    except FileNotFoundError:
        raise UiTapError("adb executable not found: %r" % adb)


# --------------------------------------------------------------------------
# state dir / failure dumps
# --------------------------------------------------------------------------
def state_dir():
    # Shared resolution in pixner_common: PIXNER_STATE_DIR primary,
    # PIXEL_VPS_STATE_DIR backward-compatible alias, one-time fallback to the
    # pre-rename ~/.local/state/pixel-vps dir. ui-tap keeps returning a str.
    return str(_connect_state_dir())




def save_failure(content):
    """Persist a failure dump under <state>/ui-failures/<timestamp>.xml (0600)."""
    root = os.path.abspath(os.path.expanduser(state_dir()))
    directory = os.path.join(root, "ui-failures")
    try:
        for target in (root, directory):
            os.makedirs(target, mode=PRIVATE_DIR_MODE, exist_ok=True)
            _chmod_best_effort(target, PRIVATE_DIR_MODE)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        path = os.path.join(directory, stamp + ".xml")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE_MODE)
        try:
            os.fchmod(fd, PRIVATE_FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(content or "")
        except Exception:
            _chmod_best_effort(path, PRIVATE_FILE_MODE)
            raise
        _chmod_best_effort(path, PRIVATE_FILE_MODE)
        return path
    except OSError as exc:
        raise UiTapError("could not save failure dump: %s" % exc)


def dump_path():
    """Per-process on-device dump path (world-shared /sdcard is never used)."""
    return "%s/%s%d.xml" % (DUMP_DIR, DUMP_PREFIX, os.getpid())


# --------------------------------------------------------------------------
# dump / parse / find
# --------------------------------------------------------------------------
def dump_ui(adb, user=None):
    """Dump the current UI hierarchy and return the XML text.

    Runs `uiautomator dump [--user N] /data/local/tmp/pixner-ui-<pid>.xml` then
    `adb exec-out cat`. Older builds reject --user on uiautomator; that falls
    back once to a plain dump. The device-side XML file is removed in a finally
    path on success and failure. Any failure saves what we saw under the
    private ui-failures/ dir and raises.
    """
    device_path = dump_path()
    try:
        base = ["shell", "uiautomator", "dump"]
        args = list(base)
        if user is not None:
            args += ["--user", str(user)]
        args.append(device_path)
        proc = run_adb(adb, args, timeout=DUMP_TIMEOUT)
        combined = (proc.stdout or "") + (proc.stderr or "")
        if user is not None and "dumped" not in combined.lower():
            if re.search(r"unknown|usage|unrecogni[sz]ed|bad option|invalid option", combined, re.I):
                proc = run_adb(adb, base + [device_path], timeout=DUMP_TIMEOUT)
                combined = (proc.stdout or "") + (proc.stderr or "")
        if "dumped" not in combined.lower():
            saved = save_failure("uiautomator dump failed:\n" + combined)
            raise UiTapError(
                "uiautomator dump failed (%s): %s"
                % ((combined.strip() or "exit %s" % proc.returncode)[:160], saved)
            )
        pull = run_adb(adb, ["exec-out", "cat", device_path], timeout=DUMP_TIMEOUT)
        xml = pull.stdout or ""
        if pull.returncode != 0 or "<hierarchy" not in xml:
            saved = save_failure(xml + "\n" + (pull.stderr or ""))
            raise UiTapError("could not read %s from the device (saved: %s)" % (device_path, saved))
        return xml
    finally:
        try:
            run_adb(adb, ["shell", "rm", "-f", device_path], timeout=ADB_TIMEOUT)
        except Exception:
            pass


# --------------------------------------------------------------------------
# tap
# --------------------------------------------------------------------------
def tap_xy(adb, user, x, y):
    """Tap (x, y) through `input`. Tries `input --user N tap` first, falls
    back to plain `input tap` when the device rejects --user. Returns
    (ok, detail)."""
    def attempt(extra):
        proc = run_adb(
            adb, ["shell", "input"] + extra + ["tap", str(x), str(y)], timeout=ADB_TIMEOUT
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        bad = proc.returncode != 0 or re.search(
            r"unknown option|error|exception|usage", out, re.I
        )
        return (not bad), out

    if user is not None:
        ok, _out = attempt(["--user", str(user)])
        if ok:
            return True, ""
    ok, out = attempt([])
    if ok:
        return True, ""
    return False, (out.strip() or "input tap failed")[:200]


def _normalise(xml_text):
    return re.sub(r"\s+", " ", xml_text or "").strip()


def _node_json(node):
    return {
        "text": node["text"],
        "content-desc": node["content-desc"],
        "resource-id": node["resource-id"],
        "bounds": list(node["bounds"]),
    }


def _selector_from(args):
    return {
        "text": args.text,
        "contains": args.contains,
        "resource_id": args.resource_id,
        "content_desc": args.content_desc,
    }


def _selection(nodes, index, xml_text):
    """Resolve the match list to a single node. Returns (node, exit_code)."""
    if not nodes:
        print("ui-tap: no node matches the selector", file=sys.stderr)
        return None, 1
    if index is None:
        if len(nodes) > 1:
            for node in nodes:
                print(json.dumps(_node_json(node)))
            print(
                "ui-tap: %d nodes match; refusing to guess (pass --index)" % len(nodes),
                file=sys.stderr,
            )
            return None, 2
        return nodes[0], 0
    if not (0 <= index < len(nodes)):
        print(
            "ui-tap: --index %d out of range (%d match(es))" % (index, len(nodes)),
            file=sys.stderr,
        )
        return None, 1
    return nodes[index], 0


def do_find(adb, user, sel, index):
    xml_text = dump_ui(adb, user)
    nodes = _find_nodes(xml_text, **sel)
    node, code = _selection(nodes, index, xml_text)
    if code != 0:
        return code
    print(json.dumps(_node_json(node)))
    return 0


def do_tap(adb, user, sel, index, expect_text, retries, delay):
    retries = max(0, int(retries))
    for attempt in range(retries + 1):
        xml_text = dump_ui(adb, user)
        nodes = _find_nodes(xml_text, **sel)
        node, code = _selection(nodes, index, xml_text)
        if code != 0:
            return code
        cx, cy = _node_center(node["bounds"])
        ok, detail = tap_xy(adb, user, cx, cy)
        if not ok:
            path = save_failure(xml_text)
            print("ui-tap: input tap (%d,%d) failed: %s (dump saved: %s)" % (cx, cy, detail, path),
                  file=sys.stderr)
            return 1
        time.sleep(max(0.0, delay))
        after_xml = dump_ui(adb, user)
        if expect_text is None:
            print(json.dumps({"tapped": _node_json(node), "center": [cx, cy], "attempt": attempt + 1}))
            return 0
        after = _find_nodes(after_xml)
        found = any(
            expect_text in n["text"] or expect_text in n["content-desc"] for n in after
        )
        if found:
            print(json.dumps({"tapped": _node_json(node), "center": [cx, cy], "attempt": attempt + 1}))
            return 0
        unchanged = _normalise(after_xml) == _normalise(xml_text)
        if not unchanged:
            # The screen moved, so re-tapping blindly could hit the wrong
            # thing. Stop and hand the dump back to the caller.
            path = save_failure(after_xml)
            print(
                "ui-tap: tapped (%d,%d); screen changed but no node contains %r "
                "(dump saved: %s)" % (cx, cy, expect_text, path),
                file=sys.stderr,
            )
            return 3
        if attempt < retries:
            print(
                "ui-tap: screen unchanged after tap (attempt %d/%d); retrying"
                % (attempt + 1, retries + 1),
                file=sys.stderr,
            )
            time.sleep(max(0.0, delay))
            continue
        path = save_failure(after_xml)
        print(
            "ui-tap: no node contains %r after %d attempt(s) (screen unchanged; "
            "dump saved: %s)" % (expect_text, attempt + 1, path),
            file=sys.stderr,
        )
        return 3
    return 3


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(
        prog="ui-tap.py",
        description="Dump the Android UI hierarchy, find nodes, and tap a uniquely resolved node centre.",
        epilog="Exit codes: 0 ok, 1 not found/failure, 2 ambiguous, 3 --expect-text not satisfied.",
    )
    parser.add_argument("--adb", default=None, help="path to adb (default: $ADB, PATH, common locations)")
    parser.add_argument("--user", type=int, default=None, help="Android user id for uiautomator/input")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("dump", help="dump the UI hierarchy XML to stdout")
    for name, helptext in (("find", "find nodes (JSON lines)"), ("tap", "find one node and tap its centre")):
        sp = sub.add_parser(name, help=helptext)
        sp.add_argument("--text", default=None, help="exact node text")
        sp.add_argument("--contains", default=None, help="substring of text or content-desc")
        sp.add_argument("--resource-id", dest="resource_id", default=None)
        sp.add_argument("--content-desc", dest="content_desc", default=None)
        sp.add_argument("--index", type=int, default=None, help="pick the Nth match when ambiguous")
        if name == "tap":
            sp.add_argument("--expect-text", dest="expect_text", default=None,
                            help="after tapping, require a node containing this text")
            sp.add_argument("--retries", type=int, default=2,
                            help="extra attempts, only while the screen is unchanged (default 2)")
            sp.add_argument("--delay", type=float, default=1.0, help="seconds to wait after a tap (default 1.0)")
    return parser


def ui_tap_main(argv=None):
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args(argv)
    harden_state_tree(state_dir())
    try:
        adb = find_adb(args.adb)
        if args.cmd == "dump":
            xml_text = dump_ui(adb, args.user)
            sys.stdout.write(xml_text if xml_text.endswith("\n") else xml_text + "\n")
            return 0
        sel = _selector_from(args)
        if all(sel[k] is None for k in sel):
            parser.error("give at least one of --text, --contains, --resource-id, --content-desc")
        if args.cmd == "find":
            return do_find(adb, args.user, sel, args.index)
        return do_tap(adb, args.user, sel, args.index, args.expect_text, args.retries, args.delay)
    except UiTapError as exc:
        print("ui-tap: %s" % exc, file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# send-line.py CLI (logic moved verbatim)
# ---------------------------------------------------------------------------
ADB_TIMEOUT_SECONDS = 20

KEYCODE_ENTER = 66
KEYCODE_DEL = 67
DEL_PRESSES = 3
SACRIFICIAL_TEXT = "xxx"

FOCUS_SETTLE_SECONDS = 1.0
CLEAR_SETTLE_SECONDS = 0.1
PRE_ENTER_SECONDS = 0.4

WM_SIZE_RE = re.compile(
    r"(?im)^\s*(Override|Physical)\s+size:\s*(\d+)x(\d+)\s*$"
)
INPUT_SHOWN_RE = re.compile(r"(?m)\bmInputShown=(true|false)\b")


class SendLineError(Exception):
    """Fatal problem while talking to adb or validating the payload."""


def adb_shell(adb, serial, command, timeout=ADB_TIMEOUT_SECONDS):
    """Run one raw command line through `adb shell`.

    The command is passed as a single argv element so adb forwards it verbatim
    to the device's shell; the caller is responsible for quoting it.  Every
    invocation is bounded by a timeout so a wedged adb/device cannot hang the
    caller.
    """
    argv = [adb]
    if serial:
        argv += ["-s", serial]
    argv += ["shell", command]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise SendLineError(
            f"adb executable not found: {adb!r} (pass --adb /path/to/adb)"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise SendLineError(
            f"adb timed out after {timeout}s running `{command}`"
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SendLineError(f"adb failed ({proc.returncode}) for `{command}`: {detail}")
    return proc.stdout


def validate_line(line):
    """Reject payloads that cannot be delivered safely through `input text`."""
    if not line.strip():
        raise SendLineError("refusing to send an empty line")
    if "\n" in line or "\r" in line:
        raise SendLineError("the command must be a single line (no newlines)")
    if "'" in line:
        raise SendLineError(
            "single quotes are not allowed in the command.\n"
            "The payload is delivered as: adb shell \"input text '<cmd>'\"\n"
            "so a single quote would close the device-side string early.\n"
            "Rewrite the command using double quotes instead."
        )


def screen_size(adb, serial):
    """Return (width, height) from `wm size`; Override wins over Physical."""
    out = adb_shell(adb, serial, "wm size")
    override = None
    physical = None
    for match in WM_SIZE_RE.finditer(out):
        kind = match.group(1).lower()
        width = int(match.group(2))
        height = int(match.group(3))
        if kind == "override":
            override = (width, height)
        else:
            physical = (width, height)
    size = override or physical
    if not size or size[0] <= 0 or size[1] <= 0:
        raise SendLineError(
            "could not determine the screen size from `wm size` output: "
            f"{out.strip()!r}; refusing to guess tap coordinates"
        )
    return size


def keyboard_shown(adb, serial):
    """Return True/False from `dumpsys input_method` mInputShown, or None."""
    out = adb_shell(adb, serial, "dumpsys input_method")
    match = INPUT_SHOWN_RE.search(out)
    if not match:
        return None
    return match.group(1) == "true"


def focus_terminal(adb, serial):
    """Raise the keyboard and clear any stray input.

    ONLY called after keyboard_shown() returned False; the caller refuses
    --focus while the keyboard is already up (paste-icon trap).  The tap
    coordinate is the centre of the current display from `wm size`.
    """
    width, height = screen_size(adb, serial)
    x, y = width // 2, height // 2
    adb_shell(adb, serial, f"input tap {x} {y}")
    time.sleep(FOCUS_SETTLE_SECONDS)
    shown = keyboard_shown(adb, serial)
    if shown is None:
        raise SendLineError(
            "could not determine the soft-keyboard state after tapping the "
            "screen centre; refusing to type blind"
        )
    if not shown:
        raise SendLineError(
            f"soft keyboard is still DOWN after tapping the screen centre "
            f"({x},{y} on {width}x{height}); refusing to type blind. Take a "
            "screenshot and make sure the Terminal app is in the foreground."
        )
    adb_shell(adb, serial, f"input text '{SACRIFICIAL_TEXT}'")
    time.sleep(CLEAR_SETTLE_SECONDS)
    for _ in range(DEL_PRESSES):
        adb_shell(adb, serial, f"input keyevent {KEYCODE_DEL}")
        time.sleep(CLEAR_SETTLE_SECONDS)


def send_line(adb, serial, line, focus):
    validate_line(line)
    if "%s" in line:
        print(
            "send-line: warning: payload contains a literal '%s'; the device-side "
            "`input text` turns '%s' into a space",
            file=sys.stderr,
        )
    shown = keyboard_shown(adb, serial)
    if shown is None:
        raise SendLineError(
            "could not determine the soft-keyboard state from "
            "`dumpsys input_method` (no mInputShown line); refusing to type "
            "blind. Take a screenshot and check the Terminal app."
        )
    if focus:
        if shown:
            raise SendLineError(
                "soft keyboard is already UP (mInputShown=true); do NOT use "
                "--focus — tapping while the keyboard is up can hit the "
                "Terminal paste icon and paste the previous command. Re-run "
                "without --focus."
            )
        focus_terminal(adb, serial)
    elif not shown:
        raise SendLineError(
            "soft keyboard is DOWN (mInputShown=false); refusing to type "
            "blind. Re-run with --focus to tap the terminal and raise the "
            "keyboard first."
        )
    # The whole line is one single-quoted argument to the device-side `input`.
    adb_shell(adb, serial, f"input text '{line}'")
    time.sleep(PRE_ENTER_SECONDS)
    adb_shell(adb, serial, f"input keyevent {KEYCODE_ENTER}")


def send_line_main(argv=None):
    parser = argparse.ArgumentParser(
        description="Type one command line into the Android Linux Terminal app.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  %(prog)s --adb \"$ADB\" echo hello\n"
            "  %(prog)s --adb \"$ADB\" --focus ls -la /home/droid\n"
            "  echo uname -a | %(prog)s --stdin\n"
            "\n"
            "Keyboard state is checked via dumpsys input_method (mInputShown) "
            "before typing. --focus is refused when the keyboard is already UP "
            "(paste-icon trap) and taps the screen centre derived from wm size "
            "(540,1200 on 1080x2400). Always confirm with a screenshot: "
            "adb exec-out screencap -p > terminal.png"
        ),
    )
    parser.add_argument(
        "command",
        nargs="*",
        help="command tokens (joined with single spaces); omit with --stdin",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="read the command line from stdin instead of argv",
    )
    parser.add_argument(
        "--focus",
        action="store_true",
        help=(
            "tap the screen centre (from wm size) and clear stray input before "
            "typing; only when the keyboard is DOWN (refused if already UP)"
        ),
    )
    parser.add_argument(
        "--adb",
        default=os.environ.get("ADB", "adb"),
        help="path to adb (default: $ADB or 'adb' on PATH)",
    )
    parser.add_argument(
        "--serial",
        default=os.environ.get("ANDROID_SERIAL"),
        help="device serial (default: $ANDROID_SERIAL or the only attached device)",
    )
    args = parser.parse_args(argv)

    if args.stdin:
        if args.command:
            parser.error("give either a command on the command line or --stdin, not both")
        raw = sys.stdin.read()
        # Strip the single trailing newline an editor/heredoc adds; any other
        # newline is a multi-line payload and validate_line() rejects it.
        line = raw[:-1] if raw.endswith("\n") else raw
    else:
        if not args.command:
            parser.error("no command given (pass tokens, or use --stdin)")
        line = " ".join(args.command)

    try:
        send_line(args.adb, args.serial, line, args.focus)
    except SendLineError as exc:
        print(f"send-line: {exc}", file=sys.stderr)
        return 1

    print("send-line: sent; verify with: adb exec-out screencap -p > terminal.png")
    return 0
