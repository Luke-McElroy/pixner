"""pixner_app.application.setup — 11-phase setup state machine and handlers.

Extracted from scripts/pixner.py (Phase B code motion): Ctx, per-phase
check_*/run_* handlers, PHASE_SPECS/apply_outcome/run_setup_phases, dry-run
plan and cmd_setup. Infrastructure is reached only through the ports bundle
passed in (ctx.ports / deps); imports connect + domain (+ sibling application
helpers) only.
"""
from __future__ import annotations

import itertools
import os
import re
import time
from pathlib import Path

from ..connect import (
    PixelError,
    SSH_PORT,
    TypedStepError,
    UiStepError,
    now_iso,
    offline_mode,
    stamp,
)
from ..domain.android import (
    DEFAULT_ACTIVITY,
    PERSISTENCE_SERVICES_CMD,
    TERMINAL_PKG,
    parse_battery,
    parse_free_m_total,
    parse_persistence_services,
    parse_sentinel,
    sentinel_command,
    sentinel_marker,
    sshd_missing,
)
from ..domain.policy import (
    CHARGE_KEYS,
    MUTATION_PHASES,
    PHASES,
    UI_SCREEN_PHASES,
    VM_RAM_MIN_MB,
    _validate_guest_id,
    charge_behavior_ok,
    consent_manual_steps,
    foreground_manual_steps,
    is_download_waiting,
    rerun_command_for,
    settings_manual_steps,
)
from ..domain.ui_xml import _ui_text, settings_state_ok
from . import device as _device
from . import terminal_ui as _tui

SCRIPTS = Path(__file__).resolve().parents[2]
REPO_ROOT = SCRIPTS.parent


BOOTSTRAP_TIMEOUT = 600


DIAGNOSE_TIMEOUT = 180


INSTALL_TIMEOUT = 900


DEPLOY_TIMEOUT = 900


BOOTSTRAP_LABEL = "VM bootstrap (tmux + sshd)"


DIAGNOSE_LABEL = "Docker kernel check"


INSTALL_LABEL = "Docker install"


DEFAULT_DOWNLOAD_WAIT = 600.0


DOWNLOAD_WAIT_STEPS = [
    "Nothing to do right now — the ~607 MB Debian image is downloading on the phone.",
    "Keep the phone on Wi-Fi, plugged in, and do NOT close or force-stop Terminal.",
    "Press Enter once the Terminal shows a prompt like droid@...:~$.",
    "Never tap 'Remove guest'.",
]


MANUAL_TITLE = "OWNER ACTION REQUIRED — phase %s"


MANUAL_PROMPT = "Press Enter when the owner has finished the steps above (Ctrl-C to stop)... "


WAITING_TITLE = "WAITING — phase %s (nothing for you to do yet)"


WAITING_PROMPT = "Press Enter once the Terminal shows the droid@...:~$ prompt (Ctrl-C to stop)... "


_SENTINEL_COUNTER = itertools.count(1)


class Ctx:
    def __init__(self, args, state, profile, ports=None):
        self.args = args
        self.state = state
        self.profile = profile
        self.ports = ports
        self.adb = None
        self.sdk = None
        self.non_interactive = bool(getattr(args, "non_interactive", False))
        self.skip_ui = bool(getattr(args, "skip_ui", False))
        self.skip_docker = bool(getattr(args, "skip_docker", False))
        self.ui_timeout = float(getattr(args, "ui_timeout", 120.0) or 120.0)
        self.download_wait = float(getattr(args, "download_wait", DEFAULT_DOWNLOAD_WAIT) or 0.0)

    def target_user(self):
        if self.profile == "owner":
            return 0
        return self.state.get("guest_id")

    def guest_override(self):
        if getattr(self.args, "guest_id", None) is not None:
            value = int(self.args.guest_id)
            if value < 0:
                raise PixelError("--guest-id must be a non-negative user id")
            return value
        env = (os.environ.get("GUEST_ID") or "").strip()
        if env:
            if not env.isdigit():
                raise PixelError("GUEST_ID env %r is not a numeric user id" % env)
            return int(env)
        return None

    def rerun_command(self):
        return rerun_command_for(self.state, skip_ui=self.skip_ui, skip_docker=self.skip_docker)


def mark(ctx, name, status, detail=""):
    phases = ctx.state.setdefault("phases", {})
    rec = phases.setdefault(name, {"status": "pending", "detail": "", "attempts": 0, "updated_at": None})
    if status == "running":
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
    rec["status"] = status
    rec["detail"] = detail
    rec["updated_at"] = now_iso()
    ctx.ports.state.save_state(ctx.state)


def print_manual(ctx, name, detail, steps, rerun=None, title=None, prompt=None):
    heading = title or MANUAL_TITLE
    if "%s" in heading:
        heading = heading % name
    prompt_text = prompt or MANUAL_PROMPT
    lines = ["", "=" * 72, heading, "  %s" % detail, "=" * 72]
    for idx, step in enumerate(steps, 1):
        lines.append("  %d. %s" % (idx, step))
    lines.append("")
    lines.append("  rerun: " + (rerun if rerun is not None else ctx.rerun_command() + " to resume"))
    lines.append("  " + prompt_text)
    lines.append("=" * 72)
    print("\n".join(lines), flush=True)


def preflight_check(ctx):
    if ctx.adb is None:
        return False, "adb not initialised"
    states, _rc, _err = ctx.adb.devices()
    if states != ["device"]:
        return False, "device states=%s" % (",".join(states) or "none")
    cur = _device.current_user(ctx.adb)
    if cur != 0:
        return False, "current user is %s, owner (0) required" % cur
    return True, "owner profile active, one device ready"


def _pending_mutations(ctx):
    """Mutations that genuinely require the owner profile.

    UI-screen phases are excluded: a check that merely cannot see the Terminal
    screen right now must not demand an owner-profile switch.
    """
    pending = []
    for name in MUTATION_PHASES:
        if name in UI_SCREEN_PHASES:
            continue
        try:
            ok, _detail = PHASE_SPECS[name]["check"](ctx)
        except PixelError:
            ok = False
        if not ok:
            pending.append(name)
    return pending


def run_preflight(ctx):
    adb_path = ctx.ports.adb.find_adb()
    ctx.adb = ctx.ports.adb.Adb(adb_path)
    proc = ctx.adb.run("version", timeout=15)
    ver_line = ((proc.stdout or proc.stderr or "").strip().splitlines() or ["adb version unknown"])[0]
    ctx.ports.log("preflight: adb=%s (%s)" % (adb_path, ver_line))

    states, _rc, err = ctx.adb.devices()
    if not states:
        extra = (" (adb said: %s)" % err.strip()[:120]) if err.strip() else ""
        raise PixelError(
            "no adb device attached%s. Steps: 1) plug the phone in with a data-capable USB cable; "
            "2) unlock it; 3) in the OWNER profile enable Settings -> System -> Developer options -> "
            "USB debugging; 4) tap 'Allow' on the 'Allow USB debugging?' prompt." % extra
        )
    if len(states) > 1:
        raise PixelError(
            "%d adb devices attached; unplug extras until exactly one remains (serials are not shown on purpose)" % len(states)
        )
    state = states[0]
    if state != "device":
        if state == "unauthorized":
            raise PixelError(
                "device is unauthorized (RSA prompt not accepted). Steps: 1) unlock the phone; "
                "2) tap 'Allow' on 'Allow USB debugging?' (tick 'Always allow'); 3) if no dialog appears: "
                "adb kill-server && adb start-server, then replug."
            )
        if state == "offline":
            raise PixelError(
                "device is offline. Steps: 1) reconnect the USB cable (data-capable, USB mode File transfer); "
                "2) unlock the phone; 3) adb kill-server && adb start-server; then rerun."
            )
        raise PixelError(
            "device state is %r (expected 'device'). Steps: check cable/USB mode (File transfer), unlock the "
            "phone, or run adb kill-server && adb start-server." % state
        )

    sdk_proc = ctx.adb.shell("getprop", "ro.build.version.sdk", timeout=15)
    sdk_text = (sdk_proc.stdout or "").strip()
    if not sdk_text.isdigit():
        raise PixelError("could not read ro.build.version.sdk; the phone may still be booting — wait for the lock screen and rerun")
    ctx.sdk = int(sdk_text)
    if ctx.sdk < 35:
        ctx.ports.log("WARNING: Android SDK %d (<35): the built-in Linux Terminal may be absent on this build" % ctx.sdk)

    users = _device.fetch_users(ctx.adb)
    if not users:
        raise PixelError("could not read the Android user list (pm list users / cmd user list -v empty); unlock the phone and rerun")
    if not _device.terminal_present(ctx.adb, users):
        raise PixelError(
            "%s not found on this device (SDK %d). Unsupported build: update Android to a version whose "
            "Linux Terminal is available, or check Settings -> System -> Developer options -> "
            "'Linux development environment'. Nothing was changed." % (TERMINAL_PKG, ctx.sdk)
        )

    cur = _device.current_user(ctx.adb)
    if cur is None:
        raise PixelError("could not read the current foreground user (am get-current-user); unlock the phone and rerun")
    if cur != 0:
        pending = _pending_mutations(ctx)
        if pending:
            steps = [
                "Switch to the owner profile: Quick Settings -> user switcher tile -> owner (user 0).",
                "Keep the phone unlocked; adb mutations (USB debugging) belong to the owner profile.",
                "Then rerun: " + ctx.rerun_command(),
            ]
            if ctx.non_interactive:
                raise PixelError(
                    "current user is %d but setup still needs owner-profile mutations (%s); switch to the owner "
                    "profile and rerun (non-interactive mode will not prompt)" % (cur, ", ".join(pending))
                )
            return ("manual", "current user is %d; owner profile required for: %s" % (cur, ", ".join(pending)), steps)
    return ("done", "adb ok; 1 device state=device; sdk=%d; terminal present; current user %d" % (ctx.sdk, cur))


def check_profile_resolve(ctx):
    if ctx.profile == "owner":
        ctx.state["target_user_id"] = 0
        return True, "owner profile -> target user 0"
    override = ctx.guest_override()
    gid = override if override is not None else ctx.state.get("guest_id")
    if gid is None:
        return False, "guest id not resolved yet"
    users = _device.fetch_users(ctx.adb)
    problem = _validate_guest_id(users, gid)
    if problem:
        return False, problem
    if ctx.state.get("guest_id") != gid:
        return False, "state guest_id %r differs from selected guest %s" % (ctx.state.get("guest_id"), gid)
    return True, "guest user %s present as persistent GUEST type" % gid


def run_profile_resolve(ctx):
    if ctx.profile == "owner":
        ctx.state["target_user_id"] = 0
        return ("done", "owner profile -> target user 0")

    override = ctx.guest_override()
    users = _device.fetch_users(ctx.adb)
    if override is not None:
        problem = _validate_guest_id(users, override)
        if problem:
            raise PixelError("GUEST_ID/--guest-id override rejected: " + problem)

    env = os.environ.copy()
    if ctx.adb:
        env["ADB"] = ctx.adb.path
    setup_argv = ["bash", str(SCRIPTS / "setup-guest.sh")]
    if override is not None:
        # A validated explicit override selects one Guest without re-running
        # ambiguous discovery in the shell helper.
        setup_argv += ["--guest-id", str(override)]
    proc = ctx.ports.process.run_cmd(setup_argv, timeout=180, env=env, cwd=str(REPO_ROOT))
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    ctx.ports.log("setup-guest.sh (tail):\n" + "\n".join(combined.strip().splitlines()[-10:]))

    gid = None
    for line in (proc.stdout or "").splitlines():
        match = re.match(r"^GUEST_ID=(\d+)\s*$", line.strip())
        if match:
            gid = int(match.group(1))

    common_manual = [
        "Confirm the phone is unlocked and currently in the owner profile.",
        "Never remove or delete any profile (Settings or pm remove-user): the Guest profile is the server.",
        "Rerun: python3 scripts/pixner.py setup --profile guest to resume.",
    ]
    low = combined.lower()
    if proc.returncode != 0 or gid is None:
        if any(word in low for word in ("ephemeral", "ambiguous")):
            # Fail closed: an ephemeral / ambiguous / unknown-ephemeral guest is
            # a hard failure (exit 1), never an owner-action pause (exit 2).
            raise PixelError(
                "setup-guest.sh refused to resolve a persistent Guest (exit %s): %s. "
                "No profile was removed or created; inspect `cmd user list -v` / `dumpsys user` on the "
                "owner profile, record the output, and report to the owner before retrying."
                % (proc.returncode, combined.strip()[-300:])
            )
        if any(word in low for word in ("failed to create", "could not read", "limit")):
            return ("manual", "setup-guest.sh did not resolve a persistent Guest id (see output above)", [
                "Inspect `pm list users` / `dumpsys user` (never remove users).",
                "A Guest created through the phone UI is ephemeral (it can vanish and change id); only "
                "scripts/setup-guest.sh from the owner profile creates the persistent guest.",
            ] + common_manual)
        raise PixelError("setup-guest.sh failed (exit %s): %s" % (proc.returncode, combined.strip()[-300:]))

    users = _device.fetch_users(ctx.adb)
    problem = _validate_guest_id(users, gid)
    if problem:
        if "ephemeral" in problem.lower():
            raise PixelError(
                "setup-guest.sh reported GUEST_ID=%s but live validation says: %s; refusing to continue "
                "(nothing was removed). Inspect `cmd user list -v` / `dumpsys user` and report to the owner."
                % (gid, problem)
            )
        return ("manual", "setup-guest.sh reported GUEST_ID=%s but live validation says: %s" % (gid, problem), [
            "Live user record for %s: %s" % (gid, users.get(gid)),
            "Do not remove users; re-check with scripts/setup-guest.sh from the owner profile.",
        ] + common_manual)
    if override is not None and override != gid:
        raise PixelError("--guest-id/GUEST_ID=%s disagrees with setup-guest.sh GUEST_ID=%s; refusing to guess" % (override, gid))
    previous = ctx.state.get("guest_id")
    if previous is not None and int(previous) != gid and override != gid:
        return ("manual", "Guest id changed from %s to %s" % (previous, gid), [
            "A different Guest id was recorded earlier (%s); the live persistent Guest is now %s." % (previous, gid),
            "Confirm this is expected (a recreated Guest is a new user with no keys, Docker or VM disk).",
            "Rerun with: python3 scripts/pixner.py setup --profile guest --guest-id %d" % gid,
        ] + common_manual)
    ctx.state["guest_id"] = gid
    ctx.state["target_user_id"] = gid
    return ("done", "guest id %d resolved and validated as GUEST type" % gid)


def check_terminal_enable(ctx):
    target = ctx.target_user()
    if target is None:
        return False, "target user unresolved"
    info = _device.dumpsys_pkg_user(ctx.adb, target)
    if info["installed"] and info["enabled"]:
        return True, "%s installed=true enabled=1 for user %s" % (TERMINAL_PKG, target)
    return False, "%s not enabled for user %s (installed=%s enabled=%s)" % (
        TERMINAL_PKG, target, info["installed"], info["enabled"])


def run_terminal_enable(ctx):
    target = ctx.target_user()
    if target is None:
        raise PixelError("target user unresolved")
    proc = ctx.adb.shell("pm", "enable", "--user", str(target), TERMINAL_PKG, timeout=30)
    out = ((proc.stdout or "") + " " + (proc.stderr or "")).strip()
    ctx.ports.log("pm enable --user %s %s: rc=%s out=%r" % (target, TERMINAL_PKG, proc.returncode, out[:160]))
    if proc.returncode != 0 or re.search(r"error|exception|securityexception", out, re.I):
        raise PixelError("pm enable --user %s %s failed: %s" % (target, TERMINAL_PKG, out[:300] or "exit %s" % proc.returncode))
    ok, detail = check_terminal_enable(ctx)
    if not ok:
        raise PixelError("after pm enable: " + detail)
    listed = ctx.adb.shell("pm", "list", "packages", "--user", str(target), "-e", timeout=30)
    if not any(line.strip() == "package:" + TERMINAL_PKG for line in (listed.stdout or "").splitlines()):
        raise PixelError("%s missing from `pm list packages --user %s -e`" % (TERMINAL_PKG, target))
    return ("done", "%s installed=true enabled=1 for user %s" % (TERMINAL_PKG, target))


def check_terminal_launch(ctx):
    target = ctx.target_user()
    if target is None:
        return False, "target user unresolved"
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    if ctx.ports.adb.forward_present(ctx.adb, SSH_PORT):
        ok, detail = ctx.ports.ssh.ssh_probe(key, timeout=8)
        if ok:
            return True, "SSH reachable (%s); the VM is running" % detail
    if ctx.skip_ui:
        return False, "SSH not reachable (UI checks skipped)"
    nodes, _rc = ctx.ports.ui.ui_find(ctx.adb.path, target, contains="droid@")
    if nodes:
        return True, "terminal prompt 'droid@' visible"
    return False, "terminal prompt 'droid@' not visible yet"


def run_terminal_launch(ctx):
    target = ctx.target_user()
    if target is None:
        raise PixelError("target user unresolved")
    component = DEFAULT_ACTIVITY
    res = ctx.adb.shell("cmd", "package", "resolve-activity", "--brief", "--user", str(target), TERMINAL_PKG, timeout=30)
    for line in reversed((res.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith(TERMINAL_PKG + "/"):
            component = line
            break
    ctx.ports.log("terminal activity: %s" % component)
    start = ctx.adb.shell("am", "start", "--user", str(target), "-n", component, timeout=30)
    out = ((start.stdout or "") + " " + (start.stderr or "")).strip()
    ctx.ports.log("am start --user %s -n %s: rc=%s out=%r" % (target, component, start.returncode, out[:160]))
    if start.returncode != 0 or re.search(r"^error|exception", out, re.M | re.I):
        raise PixelError("am start failed for %s: %s" % (component, out[:300] or "exit %s" % start.returncode))

    steps = consent_manual_steps(ctx.profile)
    if ctx.skip_ui:
        return ("manual", "first launch needs the owner (--skip-ui)", steps)

    deadline = time.time() + ctx.ui_timeout
    dump_failures = 0
    taps_made = 0
    last_tap_needle = None
    download_wait_extended = False
    while time.time() < deadline:
        nodes, _rc = ctx.ports.ui.ui_find(ctx.adb.path, target, contains="droid@")
        if nodes:
            return ("done", "terminal prompt 'droid@' visible")
        needle, index, ambiguous = _tui._find_consent_tap(ctx.ports, ctx.adb.path, target)
        if ambiguous:
            return ("manual", "consent dialog is ambiguous (several matching buttons); not guessing", steps)
        if needle is not None:
            dump_failures = 0
            try:
                _tui._tap_contains(ctx.ports, ctx.adb.path, target, needle, index=index)
                ctx.ports.log("first-launch: tapped consent button containing %r" % needle)
            except UiStepError as exc:
                ctx.ports.log("first-launch: %s" % exc)
                return ("manual", "automatic consent tap failed (%s)" % exc, steps)
            taps_made += 1
            last_tap_needle = needle
            if needle.strip().lower() == "install" and not download_wait_extended:
                download_wait_extended = True
                if ctx.download_wait > 0:
                    deadline = max(deadline, time.time() + ctx.download_wait)
            time.sleep(1.0)
            continue
        # Distinguish "no consent yet" from "uiautomator cannot dump at all".
        probe = ctx.ports.ui.uitap_run(ctx.adb.path, target, "dump", timeout=90)
        if probe.returncode != 0 or "<hierarchy" not in (probe.stdout or ""):
            dump_failures += 1
            if dump_failures >= 2:
                return ("manual", "UI unavailable: uiautomator dump failed (is the screen locked / Terminal not visible?)", steps)
        else:
            dump_failures = 0
        time.sleep(2.0)

    nodes, _rc = ctx.ports.ui.ui_find(ctx.adb.path, target, contains="droid@")
    if nodes:
        return ("done", "terminal prompt 'droid@' visible")
    install_tapped = bool(last_tap_needle and last_tap_needle.strip().lower() == "install")
    if is_download_waiting(taps_made, install_tapped, dump_failures, nodes):
        return (
            "waiting",
            "the ~607 MB image is still downloading; the consent dialogs were accepted (%d tap(s))" % taps_made,
            list(DOWNLOAD_WAIT_STEPS),
        )
    return (
        "manual",
        "first-launch UI did not finish within %ds (this timeout only covers consent appearance, not the ~607 MB download)" % int(ctx.ui_timeout),
        steps,
    )


def check_terminal_settings(ctx):
    """READ-ONLY: dump once and prove SAVED values; no navigation or taps."""
    target = ctx.target_user()
    if target is None:
        return False, "target user unresolved"
    try:
        state = _tui._read_settings_state(ctx.ports, ctx.adb.path, target)
    except (UiStepError, PixelError) as exc:
        return False, "settings UI not readable: %s" % exc
    ok, detail = settings_state_ok(state)
    if ok:
        return True, detail
    return False, detail


def run_terminal_settings(ctx):
    target = ctx.target_user()
    if target is None:
        raise PixelError("target user unresolved")
    steps = settings_manual_steps(ctx.profile)
    if ctx.skip_ui:
        return ("manual", "Terminal app settings are UI-only (--skip-ui)", list(steps))
    adb_path = ctx.adb.path
    done = []
    step = 0
    try:
        _tui._open_terminal_settings(ctx.ports, adb_path, target)
        _tui._dismiss_dialogs(ctx.ports, adb_path, target)
        done.append("settings opened")
        step = 1
        memory = _tui._set_memory(ctx.ports, adb_path, target)
        done.append("memory=%s" % memory)
        step = 2
        awake = _tui._set_keep_awake(ctx.ports, adb_path, target)
        done.append("keep_awake=%s" % awake)
        step = 3
        _tui._ensure_port(ctx.ports, adb_path, target, SSH_PORT)
        done.append("port %d saved" % SSH_PORT)
        step = 4
        # Idempotent navigate-to-page-and-verify before reporting done.
        _tui._open_terminal_settings(ctx.ports, adb_path, target)
        _tui._dismiss_dialogs(ctx.ports, adb_path, target)
        state = _tui._read_settings_state(ctx.ports, adb_path, target)
        ok, detail = settings_state_ok(state)
        if not ok:
            step = 1
            raise UiStepError("saved settings not verified: %s" % detail)
        done.append("saved values verified")
    except (UiStepError, PixelError) as exc:
        remaining = list(steps[step:])
        detail = "UI automation stopped at step %d (%s); completed: %s" % (step + 1, exc, ", ".join(done) or "nothing")
        ctx.ports.log("terminal-settings: " + detail)
        return ("manual", detail, remaining)
    return ("done", "best-effort UI: " + ", ".join(done))


def check_ssh_key(ctx):
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    pub = key + ".pub"
    if os.path.isfile(key) and os.path.isfile(pub) and os.path.getsize(pub) > 20:
        ctx.state["key_path"] = key
        return True, "keypair present at %s" % key
    return False, "no usable keypair at %s" % key


def run_ssh_key(ctx):
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    created = ctx.ports.ssh.ensure_keypair(key)
    pub = Path(key + ".pub")
    if not (os.path.isfile(key) and pub.is_file()):
        raise PixelError("ssh keypair at %s is incomplete after generation" % key)
    pubtext = pub.read_text(encoding="utf-8").strip()
    if not pubtext.startswith("ssh-"):
        raise PixelError("public key at %s does not look like an OpenSSH public key" % pub)
    ctx.state["key_path"] = key
    ctx.ports.log("ssh-key: %s keypair %s (public key %d bytes; key material not logged)" % (
        "generated" if created else "existing", key, len(pubtext)))
    return ("done", "%s keypair %s" % ("generated" if created else "reused", key))


def _bootstrap_remote(ctx, key):
    for name in ("vm-bootstrap.sh", "vm-install-docker.sh", "vm-diagnose-docker.sh"):
        if not ctx.ports.ssh.scp_to(key, SCRIPTS / name, "~/"):
            raise PixelError("scp of %s to the VM failed" % name)
    res = ctx.ports.ssh.remote_long_run(
        key, "bootstrap", 'set -e\nbash "$HOME/vm-bootstrap.sh"\n',
        timeout=BOOTSTRAP_TIMEOUT, progress=ctx.ports.ssh.heartbeat_progress(BOOTSTRAP_LABEL, log_fn=ctx.ports.log),
    )
    tail = (res.get("log") or "").strip()
    ctx.ports.log("vm-bootstrap.sh in VM (tail):\n" + "\n".join(tail.splitlines()[-20:]))
    if res.get("timed_out"):
        raise PixelError(ctx.ports.ssh.remote_timeout_error(res, "vm-bootstrap.sh", "bootstrap", BOOTSTRAP_TIMEOUT, key))
    if res.get("rc") != 0:
        raise PixelError("vm-bootstrap.sh failed in the VM (exit %s): %s" % (res.get("rc"), tail[-300:]))


def _ensure_keyonly(ctx, key):
    cfg = ctx.ports.ssh.sshd_t(key)
    if cfg is not None and not sshd_missing(cfg):
        return
    ctx.ports.log("vm-bootstrap: writing key-only sshd drop-in 99-pixel-keyonly.conf")
    proc = ctx.ports.ssh.apply_keyonly(key)
    if proc.returncode != 0:
        raise PixelError("could not apply key-only sshd hardening: %s" % ((proc.stderr or proc.stdout or "").strip()[-300:]))
    cfg = ctx.ports.ssh.sshd_t(key)
    missing = sshd_missing(cfg) if cfg is not None else ["sshd -T failed"]
    if missing:
        raise PixelError("sshd -T is not key-only after hardening (missing: %s)" % ", ".join(missing))


def vm_ram_ok(key, timeout=20, ssh=None):
    """Ask the VM for `free -m` and require >= VM_RAM_MIN_MB total."""
    proc = ssh.ssh_exec(key, "free -m", timeout=timeout)
    total = parse_free_m_total(proc.stdout or "")
    if total is None:
        return False, "could not read VM RAM from 'free -m' (exit %s)" % proc.returncode
    if total >= VM_RAM_MIN_MB:
        return True, "VM RAM total %d MB (>= %d MB required)" % (total, VM_RAM_MIN_MB)
    return False, "VM RAM total %d MB is below %d MB" % (total, VM_RAM_MIN_MB)


def ram_manual_steps(ctx):
    return [
        "On the phone: open the Terminal app.",
        "Tap the gear icon (Settings).",
        "Set Memory size to 4.0 GB if it is not already set.",
        "Fully restart the Terminal app / VM: close or swipe Terminal away, reopen it, wait for the droid@...:~$ prompt.",
        "Then rerun: " + ctx.rerun_command(),
    ]


def check_vm_bootstrap(ctx):
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    if not os.path.isfile(key):
        return False, "ssh key missing (%s)" % key
    fg_ok, fg_detail = _device.require_foreground_user(ctx.adb, ctx.target_user())
    if not fg_ok:
        return False, fg_detail
    if not ctx.ports.adb.forward_present(ctx.adb, SSH_PORT):
        return False, "no adb forward tcp:%d" % SSH_PORT
    ok, detail = ctx.ports.ssh.ssh_probe(key)
    if not ok:
        return False, detail
    cfg = ctx.ports.ssh.sshd_t(key)
    if cfg is None:
        return False, "ssh works but `sudo sshd -T` failed"
    missing = sshd_missing(cfg)
    if missing:
        return False, "ssh works but sshd is not key-only (need %s)" % ", ".join(missing)
    ram_ok, ram_detail = vm_ram_ok(key, ssh=ctx.ports.ssh)
    if not ram_ok:
        return False, "ssh works but %s" % ram_detail
    return True, "ssh login ok; sshd -T passwordauthentication no; " + ram_detail


def _typed_manual_lines(key, profile="guest", rerun=None):
    try:
        pubtext = Path(key + ".pub").read_text(encoding="utf-8").strip()
    except OSError:
        pubtext = "<PUBKEY>"
    rerun_line = rerun or ("python3 scripts/pixner.py setup --profile " + profile)
    tail_step = (
        "Do not clear Terminal app data or uninstall Terminal: the VM disk lives in the owner profile."
        if profile == "owner"
        else "Never tap 'Remove guest'."
    )
    return [
        "In the Terminal (droid@...:~$ prompt) type these lines one at a time, waiting for the prompt after each:",
        "mkdir -p ~/.ssh && echo %s > ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys" % pubtext,
        "sudo apt-get update",
        "sudo apt-get install -y tmux openssh-server",
        "sudo mkdir -p /run/sshd",
        "echo Port 8022 | sudo tee /etc/ssh/sshd_config.d/8022.conf",
        "sudo sshd -t",
        "sudo systemctl restart ssh.service",
        "Then rerun: %s (it continues over SSH)." % rerun_line,
        tail_step,
    ]


def new_sentinel_token():
    """Per-invocation sentinel token (pid + counter + random suffix)."""
    return "%d_%d_%s" % (os.getpid(), next(_SENTINEL_COUNTER), os.urandom(2).hex())


def sentinel_from_nodes(nodes, token):
    return parse_sentinel("\n".join(_ui_text(n) for n in (nodes or [])), token)


def _typed_bootstrap(ctx, key, target):
    """Type the key + sshd setup into the Terminal. Returns remaining manual
    steps (list) on failure, or None once SSH works.

    Each command is sent with a unique completion sentinel
    (`<cmd>; rc=$?; echo PIXNER_DONE_<token>:$rc`); completion is proven by the
    sentinel line appearing in a UI dump, not by a fixed sleep or a visible
    prompt. A nonzero rc stops the sequence and surfaces the failure.
    """
    user = target if target is not None else 0
    manual = _typed_manual_lines(key, profile=ctx.profile, rerun=ctx.rerun_command())
    if ctx.skip_ui:
        # --skip-ui: zero UI calls on the typed-bootstrap path.
        return manual
    pub_path = Path(key + ".pub")
    if not pub_path.is_file():
        raise PixelError("public key file %s missing" % pub_path)
    pubtext = pub_path.read_text(encoding="utf-8").strip()
    if "'" in pubtext or "\n" in pubtext:
        raise PixelError("public key contains a quote or newline; cannot type it via send-line.py")

    def terminal_ready():
        nodes, _rc = ctx.ports.ui.ui_find(ctx.adb.path, user, contains="droid@")
        return bool(nodes)

    def send(line):
        if not terminal_ready():
            raise TypedStepError("Terminal prompt 'droid@' is not visible; not typing blind")
        proc = ctx.ports.ui.send_line(
            ctx.adb.path, line, focus=not ctx.ports.ui.keyboard_up(ctx.adb)
        )
        if proc.returncode != 0:
            raise TypedStepError("send-line.py failed: %s" % ((proc.stderr or proc.stdout or "").strip()[-180:]))

    def send_and_wait(line, timeout):
        token = new_sentinel_token()
        send(sentinel_command(line, token))
        deadline = time.time() + timeout
        while True:
            nodes, _rc = ctx.ports.ui.ui_find(ctx.adb.path, user, contains=sentinel_marker(token))
            rc = sentinel_from_nodes(nodes, token)
            if rc is not None:
                if rc != 0:
                    raise TypedStepError("'%s' exited rc=%d (sentinel %s)" % (line, rc, token))
                return
            if time.time() >= deadline:
                raise TypedStepError(
                    "no completion sentinel for '%s' within %ds; not sending the next command" % (line, int(timeout)))
            time.sleep(2.0)

    try:
        send_and_wait(
            "mkdir -p ~/.ssh && echo %s > ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys" % pubtext,
            30,
        )
        for _ in range(3):
            ok, _detail = ctx.ports.ssh.ssh_probe(key, timeout=8)
            if ok:
                return None
            time.sleep(3)
        send_and_wait("sudo apt-get update", 180)
        send_and_wait("sudo apt-get install -y tmux openssh-server", 420)
        send_and_wait("sudo mkdir -p /run/sshd", 30)
        send_and_wait("echo Port 8022 | sudo tee /etc/ssh/sshd_config.d/8022.conf", 30)
        send_and_wait("sudo sshd -t", 30)
        send_and_wait("sudo systemctl restart ssh.service", 60)
    except (TypedStepError, PixelError) as exc:
        return ["(typed bootstrap stopped: %s)" % exc] + manual
    deadline = time.time() + 45
    while time.time() < deadline:
        ok, _detail = ctx.ports.ssh.ssh_probe(key, timeout=8)
        if ok:
            return None
        time.sleep(4)
    return manual


def run_vm_bootstrap(ctx):
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    if not os.path.isfile(key):
        raise PixelError("ssh key missing; ssh-key phase must run first")
    target = ctx.target_user()
    fg_ok, fg_detail = _device.require_foreground_user(ctx.adb, target)
    if not fg_ok:
        return ("manual", fg_detail, foreground_manual_steps(ctx.profile, ctx.rerun_command()))
    if not ctx.adb.ensure_forward(SSH_PORT):
        raise PixelError("could not create adb forward tcp:%d (try: adb forward --remove tcp:%d)" % (SSH_PORT, SSH_PORT))
    ok, detail = ctx.ports.ssh.ssh_probe(key)
    if ok:
        ctx.ports.log("vm-bootstrap: SSH already reachable (%s); provisioning over SSH" % detail)
    else:
        if ctx.skip_ui:
            # --skip-ui: never touch the UI on the typed-bootstrap path.
            ctx.ports.log("vm-bootstrap: SSH not reachable (%s) and --skip-ui is set; typed path is manual only" % detail)
            return (
                "manual",
                "SSH is not reachable and --skip-ui is set: type the key/sshd lines in the Terminal, then rerun",
                _typed_manual_lines(key, profile=ctx.profile, rerun=ctx.rerun_command()),
            )
        ctx.ports.log("vm-bootstrap: SSH not reachable (%s); trying the typed-Terminal path" % detail)
        remaining = _typed_bootstrap(ctx, key, target)
        if remaining is not None:
            return ("manual", "key/sshd bootstrap in the Terminal is not finished yet", remaining)
        ctx.ports.log("vm-bootstrap: SSH became reachable; finishing over SSH")
    ram_ok, ram_detail = vm_ram_ok(key, ssh=ctx.ports.ssh)
    if not ram_ok:
        ctx.ports.log("vm-bootstrap: " + ram_detail + "; Docker is blocked until the VM RAM is raised")
        return ("manual", ram_detail + " — raise Terminal Memory size to 4.0 GB and restart the VM", ram_manual_steps(ctx))
    _bootstrap_remote(ctx, key)
    _ensure_keyonly(ctx, key)
    ok2, detail2 = check_vm_bootstrap(ctx)
    if not ok2:
        raise PixelError("postcondition not met after bootstrap: " + detail2)
    return ("done", "bootstrap over SSH complete; " + detail2)


def check_docker(ctx):
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    fg_ok, fg_detail = _device.require_foreground_user(ctx.adb, ctx.target_user())
    if not fg_ok:
        return False, fg_detail
    if not os.path.isfile(key) or not ctx.ports.adb.forward_present(ctx.adb, SSH_PORT):
        return False, "ssh not ready"
    ok, detail = ctx.ports.ssh.ssh_probe(key, timeout=10)
    if not ok:
        return False, detail
    proc = ctx.ports.ssh.ssh_exec(key, "docker --version && docker info --format '{{.ServerVersion}}'", timeout=25)
    if proc.returncode != 0 or "Docker version" not in (proc.stdout or ""):
        tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["no output"])[-1]
        return False, "docker CLI/daemon not answering: " + tail[:140]
    if not offline_mode():
        smoke = ctx.ports.ssh.ssh_exec(key, "docker run --rm hello-world | head -2", timeout=120)
        if "Hello from Docker" not in (smoke.stdout or ""):
            return False, "docker hello-world smoke did not print 'Hello from Docker'"
    return True, "docker CLI + daemon ok" + (" (hello-world skipped: PIXNER_OFFLINE)" if offline_mode() else "")


def run_docker(ctx):
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    target = ctx.target_user()
    fg_ok, fg_detail = _device.require_foreground_user(ctx.adb, target)
    if not fg_ok:
        return ("manual", fg_detail, foreground_manual_steps(ctx.profile, ctx.rerun_command()))
    if not ctx.adb.ensure_forward(SSH_PORT):
        raise PixelError("could not create adb forward tcp:%d" % SSH_PORT)
    ok, detail = ctx.ports.ssh.ssh_probe(key)
    if not ok:
        raise PixelError("SSH not reachable (%s); complete vm-bootstrap first" % detail)
    for name in ("vm-diagnose-docker.sh", "vm-install-docker.sh"):
        if not ctx.ports.ssh.scp_to(key, SCRIPTS / name, "~/"):
            raise PixelError("scp of %s to the VM failed" % name)

    res = ctx.ports.ssh.remote_long_run(
        key, "docker-diagnose", 'set -e\nbash "$HOME/vm-diagnose-docker.sh"\n',
        timeout=DIAGNOSE_TIMEOUT, progress=ctx.ports.ssh.heartbeat_progress(DIAGNOSE_LABEL, log_fn=ctx.ports.log),
    )
    tail = (res.get("log") or "").strip()
    ctx.ports.log("vm-diagnose-docker.sh (tail):\n" + "\n".join(tail.splitlines()[-12:]))
    if res.get("timed_out"):
        raise PixelError(ctx.ports.ssh.remote_timeout_error(res, "vm-diagnose-docker.sh", "docker-diagnose", DIAGNOSE_TIMEOUT, key))
    if res.get("rc") != 0 or "DOCKER_KERNEL_OK" not in tail:
        bad = [l for l in tail.splitlines() if "DOCKER_KERNEL" in l or l.startswith("MISS") or l.startswith("FAIL")]
        raise PixelError("Docker prerequisites missing (no DOCKER_KERNEL_OK): " + (" | ".join(bad) or tail[-200:])[:300])

    res = ctx.ports.ssh.remote_long_run(
        key, "docker-install", 'set -e\nbash "$HOME/vm-install-docker.sh"\n',
        timeout=INSTALL_TIMEOUT, progress=ctx.ports.ssh.heartbeat_progress(INSTALL_LABEL, log_fn=ctx.ports.log),
    )
    tail = (res.get("log") or "").strip()
    ctx.ports.log("vm-install-docker.sh (tail):\n" + "\n".join(tail.splitlines()[-12:]))
    if res.get("timed_out"):
        raise PixelError(ctx.ports.ssh.remote_timeout_error(res, "vm-install-docker.sh", "docker-install", INSTALL_TIMEOUT, key))
    if res.get("rc") != 0:
        raise PixelError("vm-install-docker.sh failed in the VM (exit %s): %s" % (res.get("rc"), tail[-300:]))

    if offline_mode():
        ctx.ports.log("docker: PIXNER_OFFLINE set — skipping the hello-world pull; verifying CLI + daemon only")
    else:
        smoke = ctx.ports.ssh.ssh_exec(key, "docker run --rm hello-world | head -2", timeout=150)
        if "Hello from Docker" not in (smoke.stdout or ""):
            raise PixelError("docker smoke test failed (hello-world): %s" % ((smoke.stderr or smoke.stdout or "").strip()[-300:]))

    ok2, detail2 = check_docker(ctx)
    if not ok2:
        raise PixelError("docker postcondition not met: " + detail2)
    return ("done", "DOCKER_KERNEL_OK; docker installed; " + detail2)


def _charge_targets(ctx):
    if ctx.profile == "owner":
        return [0]
    gid = ctx.target_user()
    return [0, int(gid)] if gid is not None else None


def _charge_users_ok(ctx, users):
    for uid in users:
        for key, want in CHARGE_KEYS:
            proc = ctx.adb.shell("settings", "get", "--user", str(uid), "secure", key, timeout=15)
            got = (proc.stdout or "").strip()
            if got != want:
                return False, "user %s %s=%s (want %s)" % (uid, key, got or "<unset>", want)
    return True, "charge-limit keys 0/1 set for user(s) " + ", ".join(str(u) for u in users)


def check_charge_limit(ctx):
    users = _charge_targets(ctx)
    if users is None:
        return False, "guest id unresolved"
    return _charge_users_ok(ctx, users)


def run_charge_limit(ctx):
    env = os.environ.copy()
    if ctx.adb:
        env["ADB"] = ctx.adb.path
    if ctx.profile == "owner":
        argv = ["bash", str(SCRIPTS / "set-charge-limit.sh"), "--user", "0"]
    else:
        gid = ctx.target_user()
        if gid is None:
            raise PixelError("guest id unresolved")
        env["GUEST_ID"] = str(gid)
        argv = ["bash", str(SCRIPTS / "set-charge-limit.sh")]
    proc = ctx.ports.process.run_cmd(argv, timeout=180, env=env, cwd=str(REPO_ROOT))
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    ctx.ports.log("set-charge-limit.sh (tail):\n" + "\n".join(out.splitlines()[-12:]))
    if proc.returncode != 0:
        raise PixelError("set-charge-limit.sh failed (exit %s): %s" % (proc.returncode, out[-300:]))
    users = _charge_targets(ctx)
    ok, detail = _charge_users_ok(ctx, users)
    if not ok:
        raise PixelError("charge-limit postcondition not met: " + detail)

    target = ctx.target_user()
    cur = _device.current_user(ctx.adb)
    foreground_ok = target is not None and cur == int(target)
    profile_name = "owner profile (user 0)" if ctx.profile == "owner" else "Guest profile (user %s)" % target

    battery = {}
    deadline = time.time() + 30
    while True:
        battery = parse_battery(ctx.adb.shell("dumpsys", "battery", timeout=15).stdout or "")
        if battery.get("policy") == 2 or not battery.get("ac") or time.time() >= deadline:
            break
        time.sleep(2)
    ac = bool(battery.get("ac"))
    policy = battery.get("policy")
    level = battery.get("level")
    status = battery.get("status")

    if charge_behavior_ok(foreground_ok, ac, policy, level):
        return ("done", "charge limit in effect for %s: target user %s foreground, AC powered, battery level=%s policy=2 status=%s" % (
            users, target, level, status))

    steps = [
        "Keep the phone plugged in to AC (the limit engages only while charging on AC).",
        "Bring the %s to the foreground and leave it there." % profile_name,
        "Leave it on AC until the battery reaches 80%%; rerun: " + ctx.rerun_command(),
    ]
    if not foreground_ok:
        detail = ("charge-limit keys read back 0/1 for %s, but behavior is not proven: target user %s is not in the "
                  "foreground (current user %s) — charging follows the foreground profile's copy" % (users, target, cur))
        return ("manual", detail, steps)
    if not ac:
        detail = ("charge-limit keys read back 0/1 for %s, but the phone is not on AC (level=%s policy=%s); "
                  "the limit only takes effect while charging on AC" % (users, level, policy))
        return ("manual", detail, steps)
    if level is not None and level < 80:
        detail = ("charge-limit keys read back 0/1 for %s, but the battery is at %s%% (policy=%s, not 2 yet); "
                  "it charges up to 80%% first — leave it on AC until >=80%%, then rerun" % (users, level, policy))
        return ("manual", detail, steps)
    detail = ("charge-limit keys read back 0/1 for %s and battery level=%s%% is on AC, but Charging policy is %s "
              "(not 2) after the 30s grace window. A periodic full calibration charge (roughly every 10th cycle) "
              "can cause this; leave it on AC with the %s foreground, re-check in a few minutes, and rerun "
              "verify. If policy stays non-2 past 80%% with the target foreground, report it rather than "
              "rewriting the keys." % (users, level, policy, profile_name))
    ctx.ports.log(detail)
    return ("manual", detail, steps)


def check_persistence(ctx):
    """Read-only postcondition after the owner restart: SSH works AND VM RAM
    is sufficient AND the Docker daemon responds AND ssh.service +
    docker.service are both enabled and active."""
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    if not os.path.isfile(key):
        return False, "ssh key missing (%s)" % key
    if ctx.adb is None:
        return False, "adb not initialised"
    if not ctx.ports.adb.forward_present(ctx.adb, SSH_PORT):
        return False, "no adb forward tcp:%d" % SSH_PORT
    ok, detail = ctx.ports.ssh.ssh_probe(key)
    if not ok:
        return False, detail
    ram_ok, ram_detail = vm_ram_ok(key, ssh=ctx.ports.ssh)
    if not ram_ok:
        return False, "ssh works but %s" % ram_detail
    proc = ctx.ports.ssh.ssh_exec(key, "docker info --format '{{.ServerVersion}}'", timeout=25)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["no output"])[-1]
        return False, "docker daemon does not answer: " + tail[:140]
    svc = ctx.ports.ssh.ssh_exec(key, PERSISTENCE_SERVICES_CMD, timeout=25)
    if svc.returncode != 0:
        tail = ((svc.stderr or svc.stdout or "").strip().splitlines() or ["no output"])[-1]
        return False, "could not read service state: " + tail[:140]
    svc_ok, svc_detail = parse_persistence_services(svc.stdout or "")
    if not svc_ok:
        return False, svc_detail
    return True, "ssh up; %s; docker daemon answers; ssh + docker services enabled and active" % ram_detail


def run_persistence(ctx):
    """Owner-observed restart + lock-screen sequence; cannot be automated."""
    detail = (
        "persistence is proven by the owner restarting Terminal, locking the screen ~2 minutes, "
        "unlocking and confirming the Terminal prompt is still responsive"
    )
    steps = [
        "On the phone force-stop Terminal from Android Settings (Apps -> Terminal -> Force stop), "
        "or fully close Terminal and restart the VM.",
        "Relaunch Terminal and wait for the droid@...:~$ prompt.",
        "Lock the phone screen and leave it for about 2 minutes.",
        "Unlock the phone, open Terminal and confirm the prompt is still responsive.",
        "Never tap 'Remove guest'. Then press Enter here or rerun setup to verify SSH, RAM, Docker and both services.",
    ]
    return ("manual", detail, steps)


def run_verify(ctx):
    key = ctx.ports.ssh.resolve_key_path(ctx.state)
    target = ctx.target_user()
    if target is None:
        raise PixelError("target user unresolved")
    fg_ok, fg_detail = _device.require_foreground_user(ctx.adb, target)
    if not fg_ok:
        return ("manual", fg_detail, foreground_manual_steps(ctx.profile, ctx.rerun_command()))
    env = os.environ.copy()
    env["SSH_KEY"] = key
    env["SSH_PORT"] = str(SSH_PORT)
    env["PIXNER_PROFILE"] = ctx.profile
    env["PIXNER_TARGET_USER"] = str(target)
    if ctx.adb:
        env["ADB"] = ctx.adb.path
    if ctx.profile == "guest":
        env["GUEST_ID"] = str(target)
    else:
        env.pop("GUEST_ID", None)
    proc = ctx.ports.process.run_cmd(["bash", str(SCRIPTS / "verify.sh")], timeout=420, env=env, cwd=str(REPO_ROOT))
    out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).rstrip()
    ctx.ports.log("verify.sh output:\n" + out)
    print(out, flush=True)
    if proc.returncode == 0 and "verify: ALL CHECKS PASSED" in out:
        return ("done", "verify.sh: ALL CHECKS PASSED")
    raise PixelError("verify.sh did not pass (exit %s)" % proc.returncode)


PHASE_SPECS = {
    "preflight": {"depends": (), "always": True, "check": preflight_check, "run": run_preflight},
    "profile-resolve": {"depends": ("preflight",), "check": check_profile_resolve, "run": run_profile_resolve},
    "terminal-enable": {"depends": ("preflight", "profile-resolve"), "check": check_terminal_enable, "run": run_terminal_enable},
    "terminal-first-launch": {"depends": ("preflight", "terminal-enable"), "check": check_terminal_launch, "run": run_terminal_launch},
    "terminal-settings": {"depends": ("preflight", "terminal-first-launch"), "check": check_terminal_settings, "run": run_terminal_settings},
    "ssh-key": {"depends": ("preflight",), "check": check_ssh_key, "run": run_ssh_key},
    "vm-bootstrap": {"depends": ("preflight", "ssh-key"), "check": check_vm_bootstrap, "run": run_vm_bootstrap},
    "docker": {"depends": ("preflight", "vm-bootstrap"), "check": check_docker, "run": run_docker},
    "charge-limit": {"depends": ("preflight", "profile-resolve"), "check": check_charge_limit, "run": run_charge_limit},
    "persistence": {"depends": ("preflight", "profile-resolve"), "check": check_persistence, "run": run_persistence},
    "verify": {"depends": ("preflight", "terminal-enable", "ssh-key", "vm-bootstrap", "docker", "persistence"), "always": True, "check": None, "run": run_verify},
}


def apply_outcome(ctx, name, outcome, unresolved):
    kind = outcome[0]
    if kind == "done":
        mark(ctx, name, "done", outcome[1])
        ctx.ports.log("PHASE %s: DONE — %s" % (name, outcome[1]))
        return
    if kind == "skip":
        mark(ctx, name, "skipped", outcome[1])
        ctx.ports.log("PHASE %s: SKIPPED — %s" % (name, outcome[1]))
        return
    detail, steps = outcome[1], outcome[2]
    waiting = kind == "waiting"
    mark(ctx, name, "manual", detail[:300])
    if waiting:
        ctx.ports.log("PHASE %s: WAITING — %s" % (name, detail))
        print_manual(ctx, name, detail, steps, title=WAITING_TITLE, prompt=WAITING_PROMPT)
    else:
        ctx.ports.log("PHASE %s: MANUAL ACTION NEEDED — %s" % (name, detail))
        print_manual(ctx, name, detail, steps)
    unresolved.add(name)
    if ctx.non_interactive:
        ctx.ports.log("non-interactive: not prompting for owner action")
        return
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        return
    check = PHASE_SPECS[name].get("check")
    if check is None:
        return
    try:
        ok, again = check(ctx)
    except PixelError as exc:
        ok, again = False, str(exc)
    if ok:
        mark(ctx, name, "done", "manual steps confirmed by postcondition (%s)" % again)
        ctx.ports.log("PHASE %s: postcondition verified after owner action (%s)" % (name, again))
        unresolved.discard(name)
    else:
        ctx.ports.log("PHASE %s: still not satisfied after owner action (%s)" % (name, again))


def run_setup_phases(ctx):
    state = ctx.state
    unresolved = set()
    for name in PHASES:
        spec = PHASE_SPECS[name]
        if name == "docker" and ctx.skip_docker:
            mark(ctx, name, "skipped", "skipped by --skip-docker")
            ctx.ports.log("PHASE docker: SKIPPED (--skip-docker)")
            continue
        blocked = [d for d in spec["depends"] if d in unresolved]
        if blocked:
            mark(ctx, name, "skipped", "blocked by unresolved phase(s): " + ", ".join(blocked))
            ctx.ports.log("PHASE %s: SKIPPED — blocked by %s" % (name, ", ".join(blocked)))
            unresolved.add(name)
            continue
        if not spec.get("always"):
            try:
                ok, detail = spec["check"](ctx)
            except PixelError as exc:
                ok, detail = False, "postcondition check error: %s" % exc
            if ok:
                mark(ctx, name, "done", "postcondition verified, skipped this run (%s)" % detail)
                ctx.ports.log("PHASE %s: postcondition already satisfied, skipping (%s)" % (name, detail))
                continue
            ctx.ports.log("PHASE %s: postcondition not met (%s) — running" % (name, detail))
        mark(ctx, name, "running", "")
        try:
            outcome = spec["run"](ctx)
        except PixelError as exc:
            msg = str(exc)
            mark(ctx, name, "failed", msg[:300])
            state["last_error"] = ("%s: %s" % (name, msg))[:500]
            ctx.ports.state.save_state(state)
            ctx.ports.log("PHASE %s: FAILED — %s" % (name, msg))
            return 1
        apply_outcome(ctx, name, outcome, unresolved)

    manual_left = [n for n in PHASES if state["phases"].get(n, {}).get("status") == "manual"]
    if manual_left:
        ctx.ports.log("setup paused: manual phases outstanding: " + ", ".join(manual_left))
        ctx.ports.log("rerun to resume: " + ctx.rerun_command())
        return 2
    if state["phases"].get("verify", {}).get("status") != "done":
        ctx.ports.log("setup finished but verify did not complete; inspect with: pixner.py status")
        return 1
    ctx.ports.log("setup complete: all phases done and verify passed")
    return 0


def cmd_setup(args, deps):
    if args.dry_run:
        return dry_run_setup(args, deps)
    with deps.state.StateLock():
        log_path = deps.state.state_dir() / "runs" / (stamp() + ".log")
        deps.log.open(log_path)
        deps.log("pixner setup profile=%s log=%s" % (args.profile, log_path))
        state = deps.state.load_state()
        phases = state.get("phases") or {}
        all_phases_done = all(
            (phases.get(name) or {}).get("status") == "done" for name in PHASES
        )
        if not all_phases_done:
            deps.log("setup takes roughly 20-30 minutes, most of it waiting on the phone; "
                "it stops and prints exactly what to tap when it needs you")
        state["profile_mode"] = args.profile
        state["last_error"] = None
        ctx = Ctx(args, state, args.profile, ports=deps)
        try:
            rc = run_setup_phases(ctx)
        except PixelError as exc:
            state["last_error"] = str(exc)[:500]
            deps.state.save_state(state)
            deps.log("FAILED: %s" % exc)
            rc = 1
        finally:
            deps.state.save_state(state)
            deps.log.close()
        return rc


DRY_PLAN = {
    "preflight": [
        "adb version",
        "adb devices  (parse count + state only; serials never printed or stored)",
        "adb shell getprop ro.build.version.sdk  (warn if < 35); ro.build.id",
        "adb shell pm list packages [--user <n>]  (aggregate; require com.android.virtualization.terminal, else stop)",
        "adb shell cmd user list -v; dumpsys user; pm list users",
        "adb shell am get-current-user  (must be 0/owner for mutations; else OWNER ACTION 'switch to owner profile')",
    ],
    "profile-resolve": [
        "owner: target user = 0 (no device mutation)",
        "guest: bash scripts/setup-guest.sh  (reuse persistent Guest or pm create-user --guest Guest; last line GUEST_ID=<n>)",
        "guest: validate GUEST_ID/--guest-id/$GUEST_ID against live user list (GUEST type, not ephemeral); store guest_id only",
    ],
    "terminal-enable": [
        "adb shell dumpsys package --user <target> com.android.virtualization.terminal  (postcondition check)",
        "adb shell pm enable --user <target> com.android.virtualization.terminal",
        "adb shell dumpsys package --user <target> com.android.virtualization.terminal  (installed=true enabled=1)",
        "adb shell pm list packages --user <target> -e  (must list the package)",
    ],
    "terminal-first-launch": [
        "adb shell cmd package resolve-activity --brief --user <target> com.android.virtualization.terminal  (fallback .new2.ui.MainActivity)",
        "adb shell am start --user <target> -n <component>",
        "python3 scripts/ui-tap.py --user <target> dump / find --contains Install|Allow|...  (bounded poll, --ui-timeout)",
        "tap only a uniquely resolved consent button via ui-tap.py tap; never force-stop Terminal",
        "--skip-ui: no UI polling; phase=manual with owner steps",
    ],
    "terminal-settings": [
        "python3 scripts/ui-tap.py --user <target> dump/find/tap  (best-effort; ambiguity -> manual)",
        "Memory size -> option '4.0 GB' (or closest >= 4 GB label)",
        "Keep awake -> '1 day'",
        "Security -> Port control -> Add port -> 8022",
        "any failure -> phase=manual with remaining owner steps",
    ],
    "ssh-key": [
        "resolve SSH_KEY env else ~/.ssh/id_ed25519_pixner (if present) else ~/.ssh/id_ed25519_pixel6 (if present) else ~/.ssh/id_ed25519_pixel (if present) else ~/.ssh/id_ed25519_pixner (generated)",
        "if missing: ssh-keygen -t ed25519 -f <key> -C pixner -N ''  (never overwrites; key material never logged)",
    ],
    "vm-bootstrap": [
        "adb forward --remove tcp:8022; adb forward tcp:8022 tcp:8022",
        "ssh -p 8022 -i <key> -o BatchMode=yes -o IdentitiesOnly=yes droid@127.0.0.1 id  (host-key mismatch -> ssh-keygen -R '[127.0.0.1]:8022' once, retry)",
        "if SSH up: scp scripts/vm-*.sh droid@127.0.0.1:~/ ; nohup bash ~/vm-bootstrap.sh (done-marker poll); write 99-pixel-keyonly.conf; sshd -T",
        "else typed path: python3 scripts/send-line.py --user <target> [--focus] '<line>'  (pubkey line, apt-get update, install tmux openssh-server, /run/sshd, Port 8022 drop-in, restart ssh)",
        "postcondition: ssh login + sudo sshd -T passwordauthentication no",
    ],
    "docker": [
        "scp scripts/vm-diagnose-docker.sh scripts/vm-install-docker.sh droid@127.0.0.1:~/",
        "ssh: nohup bash ~/vm-diagnose-docker.sh (done-marker poll; tail must contain DOCKER_KERNEL_OK, else stop)",
        "ssh: nohup bash ~/vm-install-docker.sh (done-marker poll)",
        "ssh: docker run --rm hello-world | head -2  (skipped when PIXNER_OFFLINE)",
    ],
    "charge-limit": [
        "guest: GUEST_ID=<guest_id> bash scripts/set-charge-limit.sh  (user 0 + guest, fixed key order)",
        "owner: bash scripts/set-charge-limit.sh --user 0",
        "poll adb shell dumpsys battery up to 30s for 'Charging policy: 2' (warn if still transitioning)",
    ],
    "persistence": [
        "owner: force-stop Terminal (or fully close/restart the VM), relaunch Terminal, lock screen ~2 minutes, unlock, confirm the droid@...:~$ prompt",
        "postcondition (read-only): ssh works + free -m >= 3000 MB + docker info answers + systemctl is-enabled/is-active ssh and docker both enabled+active",
        "non-interactive setup exits 2 at this phase by design (manual outcome)",
    ],
    "verify": [
        "SSH_KEY=<key> GUEST_ID=<guest_id> SSH_PORT=8022 ADB=<adb> bash scripts/verify.sh  (must end 'verify: ALL CHECKS PASSED')",
    ],
}


def dry_run_setup(args, deps):
    profile = args.profile
    target = "0" if profile == "owner" else "<guest_id>"
    override = args.guest_id if args.guest_id is not None else (os.environ.get("GUEST_ID") or "").strip()
    if profile == "guest" and override:
        target = str(override)
    lines = [
        "[dry-run] pixner setup --profile %s" % profile,
        "[dry-run] no adb/ssh commands are executed; no device state, state file or log file is written",
        "[dry-run] state file (not written): %s" % deps.state.state_path(),
        "[dry-run] target user: %s   non_interactive=%s skip_ui=%s skip_docker=%s ui_timeout=%ss download_wait=%ss" % (
            target, bool(args.non_interactive), bool(args.skip_ui), bool(args.skip_docker), int(args.ui_timeout),
            int(getattr(args, "download_wait", DEFAULT_DOWNLOAD_WAIT) or 0)),
        "[dry-run] planned phases:",
    ]
    for index, name in enumerate(PHASES, 1):
        note = ""
        if name == "docker" and args.skip_docker:
            note = "   [SKIPPED: --skip-docker]"
        if name in ("terminal-first-launch", "terminal-settings") and args.skip_ui:
            note = "   [MANUAL ONLY: --skip-ui]"
        lines.append("  %2d. %s%s" % (index, name, note))
        plan = DRY_PLAN[name]
        if name == "docker" and args.skip_docker:
            continue
        if name == "charge-limit":
            plan = [DRY_PLAN[name][0], DRY_PLAN[name][2]] if profile == "guest" else DRY_PLAN[name][1:]
        if name == "profile-resolve":
            plan = DRY_PLAN[name] if profile == "guest" else DRY_PLAN[name][:1]
        for cmd in plan:
            lines.append("       - " + cmd)
    lines.append("[dry-run] manual phases would print numbered OWNER ACTION steps and prompt only when interactive.")
    print("\n".join(lines), flush=True)
    return 0
