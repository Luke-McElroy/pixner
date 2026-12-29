#!/usr/bin/env python3
"""pixner-tui.py — menu-driven terminal UI for the pixner orchestrator.

Usage
  python3 scripts/pixner-tui.py [--profile guest|owner] [--text]

The TUI never talks to the phone itself: every action is translated into a
command line for the orchestrator (scripts/pixner.py) or one of the helper
scripts, run as a child process with the terminal inherited. When curses is
unavailable or stdout is not a TTY (or --text is given), a plain numbered
text menu is used instead.

The pure helpers (build_command, MENU_ITEMS, dashboard_lines, quick_doctor)
do not need curses and are unit-tested headlessly in tests/test_tui.py.

Safety: device serials are never shown. quick_doctor() parses only a few
whitelisted fields and defensively redacts any 16-char alphanumeric token;
dashboard_lines() applies the same redaction to whatever dict it is given.

Stdlib only; Python >= 3.9.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

try:  # curses is optional so the module imports on minimal Pythons
    import curses
except ImportError:  # pragma: no cover - platform dependent
    curses = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
ORCHESTRATOR = SCRIPTS_DIR / "pixner.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import pixner_common  # noqa: E402  (scripts/ must be on sys.path first)

# Budget for the dashboard's `doctor --fast` call (adb/battery/device only).
# Full `doctor` runs (menu action 3 / `pixner.py doctor`) are unchanged.
DOCTOR_TIMEOUT = 10

TITLE = "pixner — your Pixel VPS"
TAGLINE = "Your old Pixel is a server now."
FOOTER = "↑/↓ move · Enter select · q quit · r refresh status"
MIN_ROWS = 18
MIN_COLS = 54

# Any 16-char alphanumeric token bounded by non-alphanumerics is treated as
# serial-shaped and redacted. Deliberately broad: it is better to hide a
# container name or hash than to ever draw a device serial. Shared with the
# other host scripts via pixner_common (single source of truth).
SERIAL_TOKEN_RE = pixner_common.SERIAL_TOKEN_RE
REDACTED = pixner_common.REDACTED

# Plain-language meaning of the orchestrator's exit codes; the numeric code is
# always shown alongside the words.
EXIT_WORDS = {
    0: "finished",
    1: "failed",
    2: "paused — it needs you on the phone (see the OWNER ACTION steps above)",
    127: "could not start (command not found)",
    130: "interrupted",
}
UNKNOWN_EXIT_WORD = "finished with an unexpected exit code"


def exit_words(rc) -> str:
    """Return the plain-language meaning for an exit code (None is treated as 1)."""
    if rc is None:
        rc = 1
    try:
        code = int(rc)
    except (TypeError, ValueError):
        return UNKNOWN_EXIT_WORD
    return EXIT_WORDS.get(code, UNKNOWN_EXIT_WORD)


def exit_code(rc) -> int:
    """Numeric exit code to display (None is treated as 1)."""
    if rc is None:
        return 1
    try:
        return int(rc)
    except (TypeError, ValueError):
        return 1

# Whitelisted shapes for the two free-form doctor fields we keep.
SAFE_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
SAFE_STATES_RE = re.compile(r"^[a-z,]{1,64}$")

MENU_ITEMS = [
    ("1", "Setup", "setup"),
    ("2", "Verify", "verify"),
    ("3", "Doctor", "doctor"),
    ("4", "Deploy an app", "deploy"),
    ("5", "Status", "status"),
    ("6", "Charge limit (80%)", "charge-limit"),
    ("7", "Host check", "host-check"),
    ("8", "Quit", "quit"),
]

UNKNOWN_INFO = {
    "devices": "unknown",
    "device_states": "unknown",
    "current_user": "unknown",
    "battery_level": "unknown",
    "battery_policy": "unknown",
    "containers": "unknown",
}


def redact_serials(text) -> str:
    """Replace anything that looks like a device serial with [redacted]."""
    return pixner_common.redact_serials(text)


# --------------------------------------------------------------------------
# Pure helpers (no curses, no TTY)
# --------------------------------------------------------------------------


def _parse_int(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError("%s must be an integer" % label)
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("%s must be an integer, got %r" % (label, value))
    return number


def build_command(action: str, profile: str = "guest", params=None) -> list:
    """Translate a menu action into an argv list for the orchestrator.

    Raises ValueError for unknown actions, bad profiles, an empty deploy
    directory, or a deploy port below 1024.
    """
    params = dict(params or {})
    if action in ("setup", "verify"):
        if profile not in ("guest", "owner"):
            raise ValueError("profile must be 'guest' or 'owner', got %r" % (profile,))
        return [sys.executable, str(ORCHESTRATOR), action, "--profile", profile]
    if action == "doctor":
        cmd = [sys.executable, str(ORCHESTRATOR), "doctor"]
        if params.get("fast"):
            cmd.append("--fast")
        return cmd
    if action == "status":
        return [sys.executable, str(ORCHESTRATOR), "status"]
    if action == "deploy":
        directory = str(params.get("dir") or "").strip()
        if not directory:
            raise ValueError("deploy requires a non-empty app directory")
        port = _parse_int(params.get("port"), "port")
        if port < 1024:
            raise ValueError("deploy port must be >= 1024 (got %d)" % port)
        cmd = [
            sys.executable, str(ORCHESTRATOR), "deploy",
            "--dir", directory, "--port", str(port),
        ]
        name = str(params.get("name") or "").strip()
        if name:
            cmd += ["--name", name]
        container_port = params.get("container_port")
        if container_port is not None and str(container_port).strip() != "":
            cport = _parse_int(container_port, "container_port")
            if cport < 1 or cport > 65535:
                raise ValueError("container_port must be between 1 and 65535")
            cmd += ["--container-port", str(cport)]
        return cmd
    if action == "charge-limit":
        # Profile-aware: owner mode sets only user 0; guest mode keeps the
        # script default (user 0 AND the Guest profile, per user).
        if profile not in ("guest", "owner"):
            raise ValueError("profile must be 'guest' or 'owner', got %r" % (profile,))
        cmd = ["bash", str(SCRIPTS_DIR / "set-charge-limit.sh")]
        if profile == "owner":
            cmd += ["--user", "0"]
        return cmd
    if action == "host-check":
        return ["bash", str(SCRIPTS_DIR / "host-check.sh")]
    raise ValueError("unknown action: %r" % (action,))


def _safe_field(info, key: str) -> str:
    value = info.get(key) if isinstance(info, dict) else None
    if value is None:
        return "unknown"
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in value) or "none"
    text = redact_serials(str(value).strip())
    return text or "unknown"


def _user_gloss(raw) -> str:
    """Plain-language account gloss for the current foreground user id."""
    if raw is None:
        return "unknown"
    text = str(raw).strip()
    if not text:
        return "unknown"
    if text == "0":
        return "0 (owner profile)"
    if text.isdigit():
        return "%s (Guest profile)" % text
    return text


def _policy_gloss(policy: str) -> str:
    if policy == "unknown":
        return "policy unknown"
    if policy == "2":
        return "policy 2 = 80% charge limit active"
    if policy == "1":
        return "policy 1 = no charge limit"
    return "policy %s" % policy


def dashboard_lines(info) -> list:
    """Render status lines from a plain dict; missing keys become 'unknown'."""
    devices = _safe_field(info, "devices")
    states = _safe_field(info, "device_states")
    devices_text = devices if states == "unknown" else "%s (states: %s)" % (devices, states)

    user = _user_gloss(info.get("current_user") if isinstance(info, dict) else None)

    level = _safe_field(info, "battery_level")
    policy = _safe_field(info, "battery_policy")
    if level == "unknown" and policy == "unknown":
        battery_text = "unknown"
    else:
        lvl = "%s%%" % level if level != "unknown" else "unknown level"
        battery_text = "%s (%s)" % (lvl, _policy_gloss(policy))

    containers = _safe_field(info, "containers")

    lines = [
        "Devices: %s" % devices_text,
        "Current user: %s" % user,
        "Battery: %s" % battery_text,
        "Containers: %s" % containers,
    ]
    return [redact_serials(line) for line in lines]


def quick_doctor() -> dict:
    """Run `pixner.py doctor --fast` (<=10s) and keep only whitelisted fields.

    Fast mode checks only adb/battery/device, so ssh/docker fields come back
    absent and render as 'unknown' (never None). Full `doctor` is unchanged.
    Never raises: on any failure every field is 'unknown'.
    """
    info = dict(UNKNOWN_INFO)
    try:
        proc = subprocess.run(
            build_command("doctor", params={"fast": True}),
            capture_output=True,
            text=True,
            timeout=DOCTOR_TIMEOUT,
            errors="replace",
        )
    except Exception:
        return info
    if getattr(proc, "returncode", 1) != 0:
        return info
    raw = "%s\n%s" % (getattr(proc, "stdout", "") or "", getattr(proc, "stderr", "") or "")
    text = redact_serials(raw)

    match = re.search(r"^devices:\s*count=(\d+)\s+states=(\S+)", text, re.M)
    if match:
        info["devices"] = match.group(1)
        states = match.group(2).strip().strip(",")
        if SAFE_STATES_RE.match(states):
            info["device_states"] = states

    match = re.search(r"^current user:\s*(\S+)", text, re.M)
    if match:
        user = match.group(1).strip()
        if SAFE_USER_RE.match(user):
            info["current_user"] = user

    match = re.search(r"^battery:\s*level:\s*(\d{1,3})", text, re.M | re.I)
    if match:
        info["battery_level"] = match.group(1)

    match = re.search(r"^battery:\s*Charging policy:\s*(\d{1,3})", text, re.M | re.I)
    if match:
        info["battery_policy"] = match.group(1)

    match = re.search(r"^docker ps:\s*(.+?)\s*$", text, re.M)
    if match:
        containers = match.group(1).strip()
        if containers == "(no running containers)":
            containers = "none running"
        info["containers"] = redact_serials(containers)[:160]

    return info


def _display_command(cmd) -> str:
    """Short human-readable form of a command for the 'Running:' line."""
    parts = [str(p) for p in cmd]
    if len(parts) >= 2 and parts[0] == sys.executable and parts[1] == str(ORCHESTRATOR):
        return shlex.join(["pixner"] + parts[2:])
    if len(parts) == 2 and parts[0] == "bash" and parts[1].endswith(".sh"):
        return "bash scripts/%s" % Path(parts[1]).name
    return shlex.join(parts)


def _deploy_command(profile, directory, port, name, container_port):
    params = {"dir": directory, "port": port}
    if name:
        params["name"] = name
    if container_port:
        params["container_port"] = container_port
    return build_command("deploy", profile=profile, params=params)


# --------------------------------------------------------------------------
# Plain-text fallback (non-TTY or --text)
# --------------------------------------------------------------------------


def _text_prompt(label: str):
    try:
        return input(label).strip()
    except (EOFError, KeyboardInterrupt):
        print("")
        return None


def _run_child_text(cmd) -> int:
    print("Running: %s" % _display_command(cmd), flush=True)
    try:
        rc = subprocess.call(cmd)
    except KeyboardInterrupt:
        print("")
        print("Interrupted.")
        rc = 130
    except OSError as exc:
        print("Could not start: %s" % exc)
        rc = 127
    print("Done (exit %d) — %s." % (exit_code(rc), exit_words(rc)))
    return rc


def _deploy_text(profile):
    directory = _text_prompt("App directory to deploy: ")
    if not directory:
        return None
    port = _text_prompt("VM port (>= 1024): ")
    if not port:
        return None
    name = _text_prompt("Name (optional, Enter to skip): ")
    if name is None:
        print("Deploy cancelled.")
        return None
    container_port = _text_prompt("Container port (optional, Enter to skip): ")
    if container_port is None:
        print("Deploy cancelled.")
        return None
    try:
        return _deploy_command(profile, directory, port, name, container_port)
    except ValueError as exc:
        print("Deploy: %s" % exc)
        return None


def _refresh_text_status() -> None:
    """Re-run quick_doctor and print the refreshed dashboard (never stale)."""
    info = quick_doctor()
    print("Status refreshed:")
    for line in dashboard_lines(info):
        print("  " + line)


def run_text(profile: str = "guest") -> int:
    print(TITLE)
    print(TAGLINE)
    print("")
    print("Checking device status...", flush=True)
    info = quick_doctor()
    for line in dashboard_lines(info):
        print("  " + line)
    print("")
    while True:
        print("Menu:")
        for key, label, _action in MENU_ITEMS:
            print("  %s) %s" % (key, label))
        try:
            choice = input("Choose [1-8, q to quit]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("")
            return 0
        if not choice:
            continue
        if choice in ("q", "quit"):
            return 0
        match = None
        for key, _label, action in MENU_ITEMS:
            if choice == key:
                match = action
                break
        if match is None:
            print("Unknown choice: %s" % redact_serials(choice[:32]))
            continue
        if match == "quit":
            return 0
        if match == "deploy":
            try:
                cmd = _deploy_text(profile)
            except (EOFError, KeyboardInterrupt):
                print("")
                return 0
            if cmd is not None:
                _run_child_text(cmd)
                print("")
                _refresh_text_status()
            continue
        try:
            cmd = build_command(match, profile=profile)
        except ValueError as exc:
            print("Error: %s" % exc)
            continue
        _run_child_text(cmd)
        print("")
        _refresh_text_status()


# --------------------------------------------------------------------------
# Curses UI
# --------------------------------------------------------------------------


class Tui:
    def __init__(self, stdscr, profile: str = "guest"):
        self.stdscr = stdscr
        self.profile = profile
        self.cursor = 0
        self.info = None
        self.message = ""
        self.attr = 0

    # -- low-level drawing ------------------------------------------------

    def _add(self, y: int, x: int, text, attr: int = 0) -> None:
        try:
            height, width = self.stdscr.getmaxyx()
            if y < 0 or y >= height or x < 0 or x >= width:
                return
            text = str(text)
            limit = max(0, width - x - 1)
            try:
                self.stdscr.addnstr(y, x, text, limit, attr)
            except UnicodeEncodeError:
                safe = text.encode("ascii", "replace").decode("ascii")
                self.stdscr.addnstr(y, x, safe, limit, attr)
        except curses.error:
            pass

    def _refresh(self) -> None:
        try:
            self.stdscr.refresh()
        except curses.error:
            pass

    def _setup_colors(self) -> int:
        try:
            if not curses.has_colors():
                return curses.A_BOLD
            curses.start_color()
            curses.init_pair(1, curses.COLOR_GREEN, curses.COLOR_BLACK)
            return curses.color_pair(1) | curses.A_BOLD
        except curses.error:
            return curses.A_BOLD

    def _hide_cursor(self) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass

    def _draw(self, status: str = "") -> None:
        try:
            height, width = self.stdscr.getmaxyx()
        except curses.error:
            return
        try:
            self.stdscr.erase()
        except curses.error:
            return
        if height < MIN_ROWS or width < MIN_COLS:
            self._add(
                0, 0,
                "Terminal too small (%dx%d). Need at least %dx%d." % (width, height, MIN_COLS, MIN_ROWS),
                curses.A_BOLD,
            )
            self._refresh()
            return

        accent = self.attr or curses.A_BOLD
        rule = " " + "-" * (width - 2)
        y = 0
        self._add(y, 0, " " + TITLE, accent)
        y += 1
        self._add(y, 0, " " + TAGLINE, curses.A_DIM)
        y += 1
        self._add(y, 0, rule)
        y += 1

        if self.info is None:
            self._add(y, 1, status or "Checking device status...")
            y += 1
        else:
            for line in dashboard_lines(self.info):
                self._add(y, 1, line)
                y += 1

        self._add(y, 0, rule)
        y += 1

        for idx, (key, label, _action) in enumerate(MENU_ITEMS):
            selected = idx == self.cursor
            marker = ">" if selected else " "
            attr = curses.A_REVERSE if selected else 0
            self._add(y, 0, " %s %s. %s" % (marker, key, label), attr)
            y += 1

        if self.message:
            self._add(height - 2, 1, self.message, curses.A_BOLD)
        self._add(height - 1, 0, " " + FOOTER, curses.A_DIM)
        self._refresh()

    # -- input ------------------------------------------------------------

    def _prompt(self, prompt: str):
        """Bottom-line prompt. Returns stripped text, '' for empty, None if aborted."""
        try:
            height, width = self.stdscr.getmaxyx()
        except curses.error:
            return None
        row = max(0, height - 1)
        try:
            self.stdscr.move(row, 0)
            self.stdscr.clrtoeol()
            self.stdscr.addnstr(row, 0, prompt, max(0, width - 1))
            self._refresh()
            start_x = min(len(prompt), max(0, width - 2))
            self.stdscr.move(row, start_x)
            self._refresh()
            try:
                curses.curs_set(1)
            except curses.error:
                pass
            curses.echo()
            try:
                raw = self.stdscr.getstr(row, start_x, max(1, width - start_x - 2))
            finally:
                curses.noecho()
                self._hide_cursor()
        except KeyboardInterrupt:
            self._hide_cursor()
            return None
        except curses.error:
            self._hide_cursor()
            return None
        finally:
            try:
                curses.flushinp()
            except curses.error:
                pass
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", "replace")
        else:
            text = str(raw)
        if "\x1b" in text:
            return None
        return text.strip()

    def _deploy_flow(self):
        directory = self._prompt("App directory to deploy: ")
        if not directory:
            return None
        port = self._prompt("VM port (>= 1024): ")
        if not port:
            return None
        name = self._prompt("Name (optional, Enter to skip): ")
        if name is None:
            self.message = "Deploy cancelled."
            return None
        container_port = self._prompt("Container port (optional, Enter to skip): ")
        if container_port is None:
            self.message = "Deploy cancelled."
            return None
        try:
            return _deploy_command(self.profile, directory, port, name, container_port)
        except ValueError as exc:
            self.message = "Deploy: %s" % exc
            return None

    # -- child process handling ------------------------------------------

    def _resume(self) -> None:
        try:
            self.stdscr.clear()
            self.stdscr.refresh()
            self.stdscr.keypad(True)
        except curses.error:
            pass
        self._hide_cursor()
        self.attr = self._setup_colors()

    def _run_child(self, cmd) -> int:
        display = _display_command(cmd)
        try:
            curses.endwin()
        except curses.error:
            pass
        rc = 1
        try:
            try:
                print("Running: %s" % display, flush=True)
                rc = subprocess.call(cmd)
            except KeyboardInterrupt:
                print("")
                print("Interrupted.")
                rc = 130
            except OSError as exc:
                print("Could not start: %s" % exc)
                rc = 127
            print("")
            print("Done (exit %d) — %s. Press Enter to continue." % (exit_code(rc), exit_words(rc)), flush=True)
            try:
                input()
            except (EOFError, KeyboardInterrupt):
                pass
        finally:
            self._resume()
        return rc

    def _dispatch(self, action: str) -> None:
        if action == "deploy":
            cmd = self._deploy_flow()
            if cmd is None:
                if not self.message:
                    self.message = "Deploy cancelled."
                return
        else:
            try:
                cmd = build_command(action, profile=self.profile)
            except ValueError as exc:
                self.message = str(exc)
                return
        rc = self._run_child(cmd)
        self.message = "Last command: %s (exit %d)." % (exit_words(rc), exit_code(rc))

    def _select(self, index: int) -> bool:
        """Run the menu item at index. Returns False when the UI should exit."""
        self.cursor = index
        action = MENU_ITEMS[index][2]
        if action == "quit":
            return False
        self.message = ""
        self._dispatch(action)
        return True

    # -- main loop --------------------------------------------------------

    def run(self) -> int:
        try:
            curses.noecho()
        except curses.error:
            pass
        self._hide_cursor()
        try:
            self.stdscr.keypad(True)
        except curses.error:
            pass
        self.attr = self._setup_colors()
        self.info = None
        self._draw("Checking device status...")
        self.info = quick_doctor()
        self.cursor = 0
        self.message = ""
        count = len(MENU_ITEMS)
        while True:
            self._draw()
            try:
                key = self.stdscr.getch()
            except KeyboardInterrupt:
                return 0
            except curses.error:
                continue
            if key == -1 or key == curses.KEY_RESIZE:
                continue
            if key in (curses.KEY_UP, ord("k")):
                self.cursor = (self.cursor - 1) % count
                self.message = ""
                continue
            if key in (curses.KEY_DOWN, ord("j")):
                self.cursor = (self.cursor + 1) % count
                self.message = ""
                continue
            if key in (ord("q"), 27):
                return 0
            if key == ord("r"):
                self.message = ""
                self.info = None
                self._draw("Checking device status...")
                self.info = quick_doctor()
                self.message = "Status refreshed."
                continue
            index = None
            if key in (10, 13, curses.KEY_ENTER):
                index = self.cursor
            elif ord("1") <= key <= ord("9"):
                ch = chr(key)
                for idx, (menu_key, _label, _action) in enumerate(MENU_ITEMS):
                    if menu_key == ch:
                        index = idx
                        break
            if index is None:
                continue
            try:
                stay = self._select(index)
            except KeyboardInterrupt:
                self.message = "Interrupted. Press Enter to continue, q to quit."
                self._resume()
                continue
            if not stay:
                return 0


def run_curses(profile: str = "guest") -> int:
    return curses.wrapper(lambda stdscr: Tui(stdscr, profile).run())


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pixner-tui.py",
        description="Terminal UI for pixner — runs scripts/pixner.py actions from a menu.",
        epilog=(
            "Keys: up/down or j/k move, Enter selects, 1-8 jump to an item, "
            "r refreshes the status block, q/Esc quits. Without a TTY, or with "
            "--text, a plain numbered text menu is used instead."
        ),
    )
    parser.add_argument(
        "--profile",
        choices=("guest", "owner"),
        default="guest",
        help="profile passed to setup/verify (default: guest)",
    )
    parser.add_argument(
        "--text",
        action="store_true",
        help="force the plain-text menu even on a TTY",
    )
    return parser


def main(argv=None) -> int:
    os.umask(0o077)
    args = _build_parser().parse_args(argv)
    interactive = (
        curses is not None
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )
    if args.text or not interactive:
        return run_text(args.profile)
    try:
        return run_curses(args.profile)
    except KeyboardInterrupt:
        return 0
    except curses.error as exc:
        print("pixner-tui: curses failed (%s); using text mode." % exc, file=sys.stderr)
        return run_text(args.profile)


if __name__ == "__main__":
    sys.exit(main())
