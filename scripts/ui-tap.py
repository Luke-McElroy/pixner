#!/usr/bin/env python3
"""ui-tap.py — uiautomator dump / find / tap helper for pixner.

WHY: the Terminal app has no adb-callable API for its settings (Memory size,
Keep awake, Port control) or for first-run consent dialogs. uiautomator gives
an accessibility XML tree; this helper dumps it, finds nodes by selector and
taps the CENTRE of a uniquely resolved node (never a guessed coordinate, no
OCR), then re-dumps and optionally asserts that expected text appeared.

CLI:
  ui-tap.py [--adb PATH] [--user N] dump
  ui-tap.py [--adb PATH] [--user N] find --text T | --contains T |
            --resource-id ID | --content-desc T [--index 0]
  ui-tap.py [--adb PATH] [--user N] tap  <same selectors> [--index 0]
            [--expect-text T] [--retries 2] [--delay 1.0]

Selector semantics (all given selectors are ANDed):
  --text T          node text equals T
  --contains T      T is a substring of the node text or content-desc
  --resource-id ID  exact resource-id (or a :id/... suffix if no ':' given)
  --content-desc T  node content-desc equals T

Exit codes:
  dump/find/tap  0 = ok, 1 = nothing found / adb failure,
                 2 = ambiguous (multiple matches, no --index) or usage error,
                 3 = tap happened but --expect-text was never satisfied.

Failure dumps (dump/pull failure or a failed --expect-text assertion) are
saved under ${PIXNER_STATE_DIR:-~/.local/state/pixner}/ui-failures/ with mode
0600 in a 0700 directory (PIXEL_VPS_STATE_DIR / the old
~/.local/state/pixel-vps dir are still used as fallbacks; see state_dir()).
The on-device XML dump is written to /data/local/tmp/pixner-ui-<pid>.xml (not
/sdcard) and removed in a finally path on success and failure.

Privacy: the device serial is never printed. adb is resolved locally
($ADB, PATH, common install locations — same order as find-adb.sh) and every
call relies on "the only attached device"; `adb devices` output is never
echoed. Every subprocess call has a timeout.

Stdlib only; Python >= 3.9.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

DUMP_DIR = "/data/local/tmp"
DUMP_PREFIX = "pixner-ui-"
ADB_TIMEOUT = 20
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
DUMP_TIMEOUT = 45
KNOWN_ADB_LOCATIONS = (
    "~/Library/Android/sdk/platform-tools/adb",
    "~/Downloads/platform-tools/adb",
    "~/Android/Sdk/platform-tools/adb",
    "~/platform-tools/adb",
)
BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


class UiTapError(Exception):
    """A problem talking to adb/uiautomator that the caller must know about."""


# --------------------------------------------------------------------------
# adb discovery (mirrors scripts/find-adb.sh; deliberately never runs
# `adb devices`, so no serial can leak through this file)
# --------------------------------------------------------------------------
def find_adb(explicit=None):
    if explicit:
        path = os.path.expanduser(explicit)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        raise UiTapError("--adb %r is not an executable file" % explicit)
    env = os.environ.get("ADB")
    if env:
        path = os.path.expanduser(env)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        raise UiTapError("$ADB is set to %r but that file is not executable" % env)
    which = shutil.which("adb")
    if which:
        return which
    for cand in KNOWN_ADB_LOCATIONS:
        path = os.path.expanduser(cand)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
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
    # PIXNER_STATE_DIR is primary; PIXEL_VPS_STATE_DIR is a backward-compatible
    # alias. Mirrors scripts/pixner.py state_dir(), including the one-time
    # fallback to the pre-rename ~/.local/state/pixel-vps dir when it holds
    # state.json and the new dir does not.
    base = os.environ.get("PIXNER_STATE_DIR") or os.environ.get("PIXEL_VPS_STATE_DIR")
    if base:
        return os.path.expanduser(base)
    new_dir = os.path.expanduser("~/.local/state/pixner")
    old_dir = os.path.expanduser("~/.local/state/pixel-vps")
    if not os.path.exists(os.path.join(new_dir, "state.json")) and os.path.exists(
        os.path.join(old_dir, "state.json")
    ):
        return old_dir
    return new_dir


def _chmod_best_effort(path, mode):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def harden_state_tree(root=None):
    """One-time correction of an existing state tree: dirs 0700, files 0600."""
    base = os.path.abspath(os.path.expanduser(root if root is not None else state_dir()))
    if not os.path.isdir(base):
        return
    _chmod_best_effort(base, PRIVATE_DIR_MODE)
    for dirpath, dirnames, filenames in os.walk(base):
        for name in dirnames:
            _chmod_best_effort(os.path.join(dirpath, name), PRIVATE_DIR_MODE)
        for name in filenames:
            _chmod_best_effort(os.path.join(dirpath, name), PRIVATE_FILE_MODE)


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


def _parse_bounds(text):
    match = BOUNDS_RE.search(text or "")
    if not match:
        return None
    return tuple(int(v) for v in match.groups())


def node_center(bounds):
    """Centre point of an (x1, y1, x2, y2) bounds tuple."""
    x1, y1, x2, y2 = bounds
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def iter_nodes(xml_text):
    """Yield every <node> with usable bounds as a dict."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise UiTapError("could not parse the UI dump XML: %s" % exc)
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag != "node":
            continue
        attrs = elem.attrib
        bounds = _parse_bounds(attrs.get("bounds", ""))
        if bounds is None:
            continue
        yield {
            "text": attrs.get("text", "") or "",
            "content-desc": attrs.get("content-desc", "") or "",
            "resource-id": attrs.get("resource-id", "") or "",
            "bounds": bounds,
        }


def _matches(node, text, contains, resource_id, content_desc):
    if text is not None and node["text"] != text:
        return False
    if contains is not None:
        if contains not in node["text"] and contains not in node["content-desc"]:
            return False
    if resource_id is not None:
        rid = node["resource-id"]
        if rid != resource_id:
            if ":" in resource_id:
                return False
            if not (rid.endswith(":" + resource_id) or rid.endswith("/" + resource_id)):
                return False
    if content_desc is not None and node["content-desc"] != content_desc:
        return False
    return True


def find_nodes(xml_text, text=None, contains=None, resource_id=None, content_desc=None):
    """Return matching nodes as dicts {text, content-desc, resource-id, bounds}."""
    return [
        node
        for node in iter_nodes(xml_text)
        if _matches(node, text, contains, resource_id, content_desc)
    ]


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
    nodes = find_nodes(xml_text, **sel)
    node, code = _selection(nodes, index, xml_text)
    if code != 0:
        return code
    print(json.dumps(_node_json(node)))
    return 0


def do_tap(adb, user, sel, index, expect_text, retries, delay):
    retries = max(0, int(retries))
    for attempt in range(retries + 1):
        xml_text = dump_ui(adb, user)
        nodes = find_nodes(xml_text, **sel)
        node, code = _selection(nodes, index, xml_text)
        if code != 0:
            return code
        cx, cy = node_center(node["bounds"])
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
        after = find_nodes(after_xml)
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


def main(argv=None):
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


if __name__ == "__main__":
    sys.exit(main())
