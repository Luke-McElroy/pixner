"""pixner_app.domain.android — pure parsers for Android and VM shell output.

Extracted verbatim from scripts/pixner.py (Phase A code motion). No I/O, no
adb/ssh calls, no state: text in, plain data out. Imports stdlib only.
"""
from __future__ import annotations

import re


USERINFO_RE = re.compile(r"UserInfo\{(\d+):([^:}]*):([^}]*)\}")


# Explicit ephemeral markers only: tri-state (True / False / None=unknown).
# Note the substring trap: "isEphemeral=false" contains "ephemeral" but is a
# false marker, never true.
EPHEMERAL_TRUE_RE = re.compile(
    r"(?<![A-Za-z0-9_])FLAG_EPHEMERAL[A-Z0-9_]*"
    r"|(?<![A-Za-z0-9_])is_?ephemeral\s*[:=]\s*(?:true|1)(?![A-Za-z0-9_])",
    re.I,
)


EPHEMERAL_FALSE_RE = re.compile(
    r"(?<![A-Za-z0-9_])is_?ephemeral\s*[:=]\s*(?:false|0)(?![A-Za-z0-9_])",
    re.I,
)


SSHD_EXPECTED = (
    ("passwordauthentication", "no"),
    ("kbdinteractiveauthentication", "no"),
    ("pubkeyauthentication", "yes"),
    ("permitrootlogin", "no"),
    ("authenticationmethods", "publickey"),
)


SERVICE_UNITS = ("ssh", "docker")


TERMINAL_PKG = "com.android.virtualization.terminal"
DEFAULT_ACTIVITY = TERMINAL_PKG + "/.new2.ui.MainActivity"

PERSISTENCE_SERVICES_CMD = (
    'for u in ssh docker; do printf "PIXNER[%s] enabled=%s active=%s\\n" "$u" '
    '"$(systemctl is-enabled $u 2>&1)" "$(systemctl is-active $u 2>&1)"; done'
)


def classify_ephemeral_text(text):
    """Return True / False / None (unknown) from explicit ephemeral markers."""
    if not text:
        return None
    if EPHEMERAL_TRUE_RE.search(text):
        return True
    if EPHEMERAL_FALSE_RE.search(text):
        return False
    return None


def parse_users(text):
    """Parse UserInfo records from cmd user list -v / dumpsys user / pm list users.

    ``ephemeral`` is tri-state: True (explicit ephemeral marker), False
    (explicit persistent marker) or None (no marker => unknown; callers must
    fail closed, never assume persistent).
    """
    users = {}
    for line in (text or "").splitlines():
        for match in USERINFO_RE.finditer(line):
            uid = int(match.group(1))
            rec = users.setdefault(uid, {"id": uid, "name": "", "flags": "", "is_guest": False, "ephemeral": None})
            if match.group(2) and not rec["name"]:
                rec["name"] = match.group(2)
            if match.group(3) and not rec["flags"]:
                rec["flags"] = match.group(3)
            if "GUEST" in line:
                rec["is_guest"] = True
            marker = classify_ephemeral_text(line)
            if marker is True:
                rec["ephemeral"] = True
            elif marker is False and rec["ephemeral"] is None:
                rec["ephemeral"] = False
    for rec in users.values():
        if re.match(r"^guest(\s|$)", rec["name"] or "", re.I):
            rec["is_guest"] = True
    return users


def parse_battery(text):
    def grab(pattern, cast=str):
        match = re.search(pattern, text or "", re.M)
        if not match:
            return None
        try:
            return cast(match.group(1))
        except ValueError:
            return None
    return {
        "ac": (grab(r"^\s*AC powered:\s*(\w+)") or "").lower() == "true",
        "level": grab(r"^\s*level:\s*(\d+)", int),
        "status": grab(r"^\s*status:\s*(\d+)", int),
        "policy": grab(r"^\s*Charging policy:\s*(\d+)", int),
    }


def parse_free_m_total(text):
    """Return the Mem: total in MB from `free -m` output, or None."""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Mem:"):
            parts = stripped.split()
            if len(parts) >= 2 and re.fullmatch(r"\d+", parts[1]):
                return int(parts[1])
    return None


def parse_service_states(text):
    """Parse PIXNER[unit] enabled=X active=Y lines into a dict."""
    states = {}
    for line in (text or "").splitlines():
        match = re.match(r"^\s*PIXNER\[(\w+)\]\s+enabled=(\S+)\s+active=(\S+)\s*$", line)
        if match:
            states[match.group(1)] = {"enabled": match.group(2), "active": match.group(3)}
    return states


def parse_persistence_services(text):
    """Precise service check: ssh.service and docker.service must be exactly
    enabled=active; disabled/missing/other values are False."""
    states = parse_service_states(text)
    bad = []
    for unit in SERVICE_UNITS:
        rec = states.get(unit)
        if rec is None:
            bad.append("%s.service missing from systemctl output" % unit)
        elif rec["enabled"] != "enabled":
            bad.append("%s.service is enabled=%s (need enabled)" % (unit, rec["enabled"]))
        elif rec["active"] != "active":
            bad.append("%s.service is active=%s (need active)" % (unit, rec["active"]))
    if bad:
        return False, "; ".join(bad)
    return True, "ssh.service and docker.service are enabled and active"


def sshd_missing(cfg):
    missing = []
    for key, want in SSHD_EXPECTED:
        match = re.search(r"^%s\s+(\S+)" % key, cfg or "", re.M | re.I)
        if not match or match.group(1).lower() != want:
            missing.append("%s=%s" % (key, want))
    return missing


def sentinel_command(cmd, token):
    """Wrap a typed command so its exit status is echoed with a unique marker."""
    return "%s; rc=$?; echo PIXNER_DONE_%s:$rc" % (cmd, token)


def sentinel_marker(token):
    return "PIXNER_DONE_%s:" % token


def parse_sentinel(text, token):
    """Return the rc from PIXNER_DONE_<token>:<rc> in `text`, or None."""
    match = re.search(r"PIXNER_DONE_%s:(-?\d+)" % re.escape(token), text or "")
    return int(match.group(1)) if match else None
