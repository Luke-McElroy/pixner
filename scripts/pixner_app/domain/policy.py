"""pixner_app.domain.policy — pure profile, charge, status and verdict policy.

Extracted verbatim from scripts/pixner.py (Phase A code motion). No I/O, no
state mutation: decisions and user-facing plan text only. Imports stdlib +
pixner_app.connect (PixelError) only.
"""
from __future__ import annotations

from ..connect import PixelError


PHASES = [
    "preflight",
    "profile-resolve",
    "terminal-enable",
    "terminal-first-launch",
    "terminal-settings",
    "ssh-key",
    "vm-bootstrap",
    "docker",
    "charge-limit",
    "persistence",
    "verify",
]


MUTATION_PHASES = (
    "profile-resolve",
    "terminal-enable",
    "terminal-first-launch",
    "terminal-settings",
    "charge-limit",
)


UI_SCREEN_PHASES = ("terminal-first-launch", "terminal-settings")


PROFILES = ("guest", "owner")


# Consent buttons worth tapping on first launch; nothing else is ever tapped.
CONSENT_NEEDLES = ("Install", "Allow", "While using the app", "Only this time", "Accept", "Continue")
FORBIDDEN_TAP_WORDS = ("cancel", "deny", "don't allow", "dont allow", "remove guest", "uninstall", "delete", "decline")


CHARGE_KEYS = (("adaptive_charging_enabled", "0"), ("charge_optimization_mode", "1"))


VM_RAM_MIN_MB = 3000


def profile_label(profile):
    return "owner profile (user 0)" if profile == "owner" else "Guest profile"


def profile_mode_for_state(state):
    mode = (state or {}).get("profile_mode")
    return mode if mode in PROFILES else "guest"


def resolve_verify_profile(explicit, state):
    if explicit in PROFILES:
        return explicit
    return profile_mode_for_state(state)


def settings_manual_steps(profile="guest"):
    first = (
        "Owner profile -> open Terminal -> tap the gear icon (Settings)."
        if profile == "owner"
        else "Guest profile -> open Terminal -> tap the gear icon (Settings)."
    )
    return [
        first,
        "Memory size -> choose 4.0 GB (applies on the next VM start).",
        "Keep awake -> choose 1 day (dialog offers Off/1min/.../1day + OK).",
        "Security -> Port control -> add port 8022 (toggle ON); the page should save and show 8022.",
        "Restart the VM when convenient: close Terminal and reopen it, wait for the droid@...:~$ prompt.",
        "Never tap 'Remove guest'.",
    ]


def consent_manual_steps(profile="guest"):
    if profile == "owner":
        first = "On the phone unlock the owner profile (user 0) and open the Terminal app if it is not already showing."
    else:
        first = "On the phone switch to the Guest profile (Quick Settings user switcher) and open the Terminal app if it is not already showing."
    return [
        first,
        "Accept the first-run permission dialogs (tap Allow / While using the app).",
        "Accept the image download consent (tap Install, ~607 MB). Keep the phone on Wi-Fi and do NOT force-stop Terminal while it downloads.",
        "Wait until the Debian VM finishes booting and the Terminal shows a prompt like droid@...:~$.",
        "Never tap 'Remove guest'.",
    ]


def profile_switch_steps(profile="guest"):
    if profile == "owner":
        return [
            "On the phone: unlock the phone (owner profile, user 0).",
            "Open the Terminal app in the owner profile and wait for the droid@...:~$ prompt.",
        ]
    return [
        "On the phone: unlock the OWNER profile first (the Guest will not run until you do).",
        "Switch to the Guest profile (Quick Settings user tile).",
        "Open Terminal and wait for the droid@...:~$ prompt.",
    ]


def foreground_manual_steps(profile, rerun):
    steps = profile_switch_steps(profile)
    steps.append("Then rerun: " + rerun)
    return steps


def rerun_command_for(state, skip_ui=False, skip_docker=False):
    profile = profile_mode_for_state(state)
    cmd = "python3 scripts/pixner.py setup --profile " + profile
    gid = (state or {}).get("guest_id")
    if profile == "guest" and gid is not None:
        try:
            cmd += " --guest-id %d" % int(gid)
        except (TypeError, ValueError):
            pass
    if skip_ui:
        cmd += " --skip-ui"
    if skip_docker:
        cmd += " --skip-docker"
    return cmd


def _validate_guest_id(users, gid):
    rec = users.get(int(gid))
    if rec is None:
        raise PixelError("user id %s does not exist in the live user list" % gid)
    ephemeral = rec.get("ephemeral")
    if ephemeral is not False:
        if ephemeral is True:
            return "user %s is ephemeral (FLAG_EPHEMERAL / explicit ephemeral marker)" % gid
        return ("user %s: ephemeral status is unknown (no explicit persistent marker); "
                "refusing to trust it as a persistent Guest" % gid)
    if not rec.get("is_guest"):
        return "user %s is not a GUEST-type user (name=%r flags=%r)" % (gid, rec.get("name"), rec.get("flags"))
    return None


def is_download_waiting(taps_made, install_tapped, dump_failures, prompt_nodes):
    """True only when ALL hold: >=1 consent tap this invocation, the last
    tapped needle was Install (case-insensitive), zero UI dump failures at the
    deadline, and no droid@ prompt node is visible."""
    return bool(taps_made and int(taps_made) >= 1 and install_tapped
                and dump_failures == 0 and not prompt_nodes)


def charge_behavior_ok(foreground_ok, ac, policy, pct):
    """Behavioral proof for the charge limit (keys read back 0/1 is not proof).

    Succeeds only when the target user is in the foreground, the phone is on
    AC, and dumpsys battery reports the limit policy (``Charging policy: 2``).
    ``pct`` is the battery level; it is informational here (the caller uses it
    to tell "still charging up to 80%" apart from a calibration charge).
    """
    return bool(foreground_ok) and bool(ac) and policy == 2


def doctor_verdict(adb_found, device_ok, ssh_ok, docker_rows, charge_policy):
    """Pure doctor verdict; first matching rule wins. Profile-neutral wording."""
    if not adb_found:
        return "verdict: unknown — doctor could not read the device (adb not found)"
    if not device_ok:
        return ("verdict: no phone attached — plug it in, unlock it, and accept the USB "
                "debugging prompt, then rerun doctor")
    if not ssh_ok:
        return ('verdict: ssh is down — the VM is not reachable from this computer; '
                'see the hint under "ssh:" above')
    if docker_rows is not None and docker_rows >= 1:
        suffix = ", 80% charge limit active" if charge_policy == 2 else ""
        return "verdict: healthy — ssh is up, Docker is running %d container(s)%s" % (docker_rows, suffix)
    return "verdict: degraded — ssh is up but Docker reports no running containers"


def fast_doctor_verdict(adb_found, device_ok):
    """Pure `doctor --fast` verdict: claims only the checks that actually ran."""
    if not adb_found:
        return "verdict: unknown — doctor could not read the device (adb not found)"
    if not device_ok:
        return ("verdict: no phone attached — plug it in, unlock it, and accept the USB "
                "debugging prompt, then rerun doctor")
    return "verdict: partial (--fast) — phone attached, battery read; full doctor for ssh/docker"


def _phase_satisfied(rec):
    status = (rec or {}).get("status")
    if status == "done":
        return True
    if status == "skipped":
        return not str((rec or {}).get("detail") or "").startswith("blocked by")
    return False


def status_next_step(state, state_error=None):
    """Pure next-step lines for `status`; first matching variant wins."""
    phases = (state or {}).get("phases") or {}
    if state is None or not phases:
        lines = [
            "next step: no pixner setup run is recorded on this computer, so there is nothing to resume.",
            "           If the phone is already set up, python3 scripts/pixner.py verify tells you whether it is healthy.",
            "           If not, start with: python3 scripts/pixner.py setup --profile guest",
        ]
        if state_error:
            lines.append("           note: %s" % state_error)
        return lines
    rerun = rerun_command_for(state)
    failed = [n for n in PHASES if (phases.get(n) or {}).get("status") == "failed"]
    if failed:
        return [
            "next step: %s failed. Fix the cause above, then: %s" % (failed[0], rerun),
            "           Full detail: python3 scripts/pixner.py doctor",
        ]
    manual = [n for n in PHASES if (phases.get(n) or {}).get("status") == "manual"]
    if manual:
        return [
            "next step: the run stopped at %s and needs you on the phone." % ", ".join(manual),
            "           Do the OWNER ACTION steps, then: %s" % rerun,
        ]
    if all(_phase_satisfied(phases.get(n)) for n in PHASES):
        return [
            "next step: the server is set up and verified. Nothing to do.",
            "           To confirm it is still healthy after a reboot or an unplug: python3 scripts/pixner.py verify",
        ]
    some_done = any((phases.get(n) or {}).get("status") == "done" for n in PHASES)
    if some_done:
        return [
            "next step: the last run stopped partway. Resume it: %s" % rerun,
            "           It resumes where it stopped; finished phases are skipped.",
        ]
    return [
        "next step: the last run stopped partway (no phase finished). Start it again: %s" % rerun,
        "           It resumes where it stopped; finished phases are skipped.",
    ]
