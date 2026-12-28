#!/usr/bin/env python3
"""Type ONE command line into the Android Linux Terminal app via adb input.

WHY THIS EXISTS
---------------
Before SSH is available the only way to drive the Debian VM is through the
Terminal app's UI.  `adb shell input text` can type into it, but only when the
app is focused and the soft keyboard is up.  This helper wraps the proven
sequence in one place and refuses to type blind:

    adb shell "input text '<cmd>'"     # the whole line, single-quoted
    adb shell input keyevent 66        # ENTER

Single quotes in <cmd> are rejected: the payload is delivered inside a
device-side single-quoted string, so a quote would break out of it.  Also note
the device-side `input` command maps a literal "%s" to a space.

KEYBOARD-STATE CHECK (fail closed)
----------------------------------
Before typing, the script reads `dumpsys input_method` and looks for
`mInputShown`.  If the keyboard is DOWN and --focus was not given, it fails
with an error instead of typing into the void.  If the state cannot be
determined, it also refuses to type.

FOCUS MODE (--focus) is for when the keyboard is DOWN:
    1. tap the screen centre from `wm size` (x = w/2, y = h/2; that is
       540,1200 on a 1080x2400 Pixel 6 display), which focuses the terminal
       view and raises the keyboard
    2. re-check `mInputShown`; fail if the keyboard is still DOWN
    3. type "xxx" then press DEL three times to clear anything stray

WARNING - THE PASTE-ICON TRAP
-----------------------------
Use --focus ONLY when the keyboard is DOWN.  Never tap the centre when the
keyboard is already up: with the keyboard showing, that coordinate can land on
the Terminal's extra-keys / clipboard-paste button, which pastes the previous
command into the line and silently corrupts what you are about to type.  The
script refuses --focus when `mInputShown=true`; re-run without --focus instead.

Check the keyboard state yourself any time with:

    adb shell dumpsys input_method | grep -m1 mInputShown

and ALWAYS take a screenshot after sending to confirm what actually arrived:

    adb exec-out screencap -p > terminal.png

No third-party dependencies; Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time

# Timeout (seconds) for every individual adb invocation: adb must never hang.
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


def main(argv=None):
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


if __name__ == "__main__":
    sys.exit(main())
