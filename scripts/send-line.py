#!/usr/bin/env python3
"""Type ONE command line into the Android Linux Terminal app via adb input.

WHY THIS EXISTS
---------------
Before SSH is available the only way to drive the Debian VM is through the
Terminal app's UI.  `adb shell input text` can type into it, but only when the
app is focused and the soft keyboard is up.  This helper wraps the proven
sequence in one place:

    adb shell "input text '<cmd>'"     # the whole line, single-quoted
    adb shell input keyevent 66        # ENTER

Single quotes in <cmd> are rejected: the payload is delivered inside a
device-side single-quoted string, so a quote would break out of it.  Also note
the device-side `input` command maps a literal "%s" to a space.

FOCUS MODE (--focus) is for when the keyboard is DOWN:
    1. tap 540,1200 (taps the terminal view, which raises the keyboard)
    2. brief wait
    3. type "xxx" then press DEL three times to clear anything stray

WARNING - THE PASTE-ICON TRAP
-----------------------------
Use --focus ONLY when the keyboard is DOWN.  Never tap 540,1200 when the
keyboard is already up: with the keyboard showing, that coordinate can land on
the Terminal's extra-keys / clipboard-paste button, which pastes the previous
command into the line and silently corrupts what you are about to type.  Check
the keyboard state first:

    adb shell dumpsys input_method | grep -m1 mInputShown

and ALWAYS take a screenshot after sending to confirm what actually arrived:

    adb exec-out screencap -p > terminal.png

No third-party dependencies; Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

# Terminal-app coordinates verified on a Pixel 6 (1080x2400 display): tapping
# the main terminal view raises the soft keyboard when it is down.
FOCUS_X = 540
FOCUS_Y = 1200

KEYCODE_ENTER = 66
KEYCODE_DEL = 67
DEL_PRESSES = 3
SACRIFICIAL_TEXT = "xxx"

FOCUS_SETTLE_SECONDS = 1.0
CLEAR_SETTLE_SECONDS = 0.1
PRE_ENTER_SECONDS = 0.4


class SendLineError(Exception):
    """Fatal problem while talking to adb or validating the payload."""


def adb_shell(adb, serial, command):
    """Run one raw command line through `adb shell`.

    The command is passed as a single argv element so adb forwards it verbatim
    to the device's shell; the caller is responsible for quoting it.
    """
    argv = [adb]
    if serial:
        argv += ["-s", serial]
    argv += ["shell", command]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise SendLineError(
            f"adb executable not found: {adb!r} (pass --adb /path/to/adb)"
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


def focus_terminal(adb, serial):
    """Raise the keyboard and clear any stray input.

    ONLY call this when the soft keyboard is DOWN; see the paste-icon trap in
    the module docstring.
    """
    adb_shell(adb, serial, f"input tap {FOCUS_X} {FOCUS_Y}")
    time.sleep(FOCUS_SETTLE_SECONDS)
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
    if focus:
        focus_terminal(adb, serial)
    # The whole line is one single-quoted argument to the device-side `input`.
    adb_shell(adb, serial, f"input text '{line}'")
    time.sleep(PRE_ENTER_SECONDS)
    adb_shell(adb, serial, f"input keyevent {KEYCODE_ENTER}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Type one command line into the Android Linux Terminal app.",
        epilog=(
            "Use --focus only when the soft keyboard is DOWN: tapping while the "
            "keyboard is up can hit the paste icon and paste the previous command. "
            "Always confirm the result with a screenshot "
            "(adb exec-out screencap -p > terminal.png)."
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
        help="tap the terminal and clear stray input before typing (keyboard must be DOWN)",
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
