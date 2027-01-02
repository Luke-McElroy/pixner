"""pixner_app.application.device — adb query use-cases over AdbPort.

Extracted from scripts/pixner.py (Phase B code motion). Uses domain parsers
plus the duck-typed adb object passed in; imports connect + domain only.
"""
from __future__ import annotations

import re

from ..domain.android import TERMINAL_PKG, parse_users


def fetch_users(adb):
    text = []
    for args in (("cmd", "user", "list", "-v"), ("dumpsys", "user"), ("pm", "list", "users")):
        proc = adb.shell(*args, timeout=20)
        text.append(proc.stdout or "")
    return parse_users("\n".join(text))


def current_user(adb):
    proc = adb.shell("am", "get-current-user", timeout=15)
    out = (proc.stdout or "").strip()
    return int(out) if re.fullmatch(r"\d+", out) else None


def require_foreground_user(adb, target_user):
    """Gate any adb-forward / SSH / scp use on the target profile being foreground.

    Returns (ok, detail). Never touches SSH; it only runs `am get-current-user`.
    """
    if target_user is None:
        return False, "target user is unresolved"
    cur = current_user(adb)
    if cur is None:
        return False, "could not read the foreground user (am get-current-user)"
    if int(cur) == int(target_user):
        return True, "foreground user %s matches target user %s" % (cur, target_user)
    return False, "foreground user is %s but the target profile is user %s" % (cur, target_user)


def terminal_present(adb, users):
    """Aggregate `pm list packages` across the device and every known user."""
    proc = adb.shell("pm", "list", "packages", timeout=30)
    haystacks = [proc.stdout or ""]
    for uid in sorted(users):
        q = adb.shell("pm", "list", "packages", "--user", str(uid), timeout=30)
        haystacks.append(q.stdout or "")
    needle = "package:" + TERMINAL_PKG
    return any(needle in (h or "") for h in haystacks)


def dumpsys_pkg_user(adb, target):
    """installed/enabled/version for TERMINAL_PKG at one user.

    The `User <id>:` header line itself may carry installed=/enabled=..., so the
    section extractor includes the header (the historic awk pitfall skipped it).
    """
    proc = adb.shell("dumpsys", "package", "--user", str(target), TERMINAL_PKG, timeout=30)
    out = proc.stdout or ""
    if not re.search(r"^\s*User \d+:", out, re.M):
        proc = adb.shell("dumpsys", "package", TERMINAL_PKG, timeout=30)
        out = proc.stdout or ""
    version_match = re.search(r"versionName=(\S+)", out)
    section = []
    inside = False
    for line in out.splitlines():
        match = re.match(r"^\s*User (\d+):", line)
        if match:
            inside = int(match.group(1)) == int(target)
            if inside:
                section.append(line)  # header line carries installed=/enabled=
            continue
        if inside:
            section.append(line)
    sec = "\n".join(section)
    return {
        "installed": bool(re.search(r"(^|\s)installed=true(\s|$)", sec)),
        "enabled": bool(re.search(r"(^|\s)enabled=1(\s|$)", sec)),
        "version": version_match.group(1) if version_match else None,
    }
