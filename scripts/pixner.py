#!/usr/bin/env python3
"""pixner.py — resumable orchestrator for turning a Pixel (Android Linux
Terminal) into a private Docker server over adb + SSH.

Subcommands
  setup    [--profile guest|owner] [--guest-id N] [--skip-ui] [--skip-docker]
           [--dry-run] [--non-interactive] [--ui-timeout SEC] [--download-wait SEC]
  verify   [--profile guest|owner] [--guest-id N]
  doctor   [--out [FILE]] [--fast]
  deploy   --dir DIR --port N [--name NAME] [--container-port N]
           [--skip-port-control-ui]
  rollback --name NAME
  remove   --name NAME
  status

Design notes
  * Every setup phase has a read-only postcondition check; a rerun skips a
    phase only if that postcondition still verifies. Phases that need the
    owner end in status "manual" and the run exits 2.
  * State lives in ${PIXNER_STATE_DIR:-~/.local/state/pixner}/state.json
    (PIXEL_VPS_STATE_DIR is still honoured as a legacy alias; see state_dir())
    and is written atomically (tmp + rename). Schema v1 fields: schema,
    profile_mode, target_user_id, guest_id, key_path, phases, last_error
    (plus additive optional deploy records: "deploy" is the last deploy and
    "app_deploys" maps an app name to {"current": ..., "prev": ...} metadata
    so rollback can restore the previous version; dir basenames/ports only).
  * setup/deploy/rollback/remove take a non-blocking fcntl.flock on
    <state>/pixner.lock.
  * deploy stages into ~/apps/.staging-<name>-<token>, verifies the uploaded
    tar's sha256, builds there, then swaps the live dir aside to
    ~/apps/<name>.prev-<timestamp> and starts from ~/apps/<name>. A failed
    build never touches the running deployment. `rollback` swaps the newest
    .prev-* back; `remove` only stops/removes containers (dirs stay).
  * --dry-run makes no adb/ssh calls and writes no state or log files.
  * Safety: no user is ever removed or switched, Terminal is never
    force-stopped, serials are never printed or stored (adb output is reduced
    to counts/states; `adb forward --list` rows lose their first column),
    private keys are never printed/logged and pubkeys are never logged whole.
  * Exit codes: 0 done, 2 manual action needed, 1 failure.

Stdlib only; Python >= 3.9.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import pixner_common  # noqa: E402  (scripts/ must be on sys.path first)


from pixner_app.connect import (  # noqa: E402
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    PixelError,
    SSH_HOST,
    SSH_PORT,
    SSH_TARGET,
    TypedStepError,
    UiStepError,
    _chmod_best_effort,
    ensure_private_dir,
    harden_state_tree,
    now_iso,
    stamp,
    write_private_file,
)
from pixner_app.domain.android import (  # noqa: E402
    EPHEMERAL_FALSE_RE,
    EPHEMERAL_TRUE_RE,
    SERVICE_UNITS,
    SSHD_EXPECTED,
    USERINFO_RE,
    classify_ephemeral_text,
    parse_battery,
    parse_free_m_total,
    parse_persistence_services,
    parse_sentinel,
    parse_service_states,
    parse_users,
    sentinel_command,
    sentinel_marker,
    sshd_missing,
)
from pixner_app.domain.deploy import (  # noqa: E402
    ENV_IGNORE_PATTERNS,
    ROLLED_BACK_MARK,
    SWAPPED_MARK,
    TAR_EXCLUDES,
    _normalize_ignore_pattern,
    _validate_app_name,
    bare_docker_build_script,
    bare_docker_run_script,
    bare_docker_script,
    check_env_dockerignore,
    compose_build_script,
    compose_project,
    compose_up_script,
    deploy_cleanup_cmd,
    deploy_env_chmod_cmd,
    deploy_extract_cmd,
    deploy_prev_name,
    deploy_stage_dir,
    deploy_staging_name,
    deploy_swap_cmd,
    deploy_tar_argv,
    deploy_token,
    deploy_upload_cmd,
    docker_env_file_flag,
    dockerignore_env_missing,
    env_mode_from_stat,
    env_mode_ok,
    parse_digest,
    parse_prev_dirs,
    parse_swap_output,
    remove_script,
    rollback_plan,
    rollback_restart_script,
    rollback_swap_cmd,
    sha256_file,
)
from pixner_app.domain.policy import (  # noqa: E402
    CHARGE_KEYS,
    MUTATION_PHASES,
    PHASES,
    PROFILES,
    UI_SCREEN_PHASES,
    VM_RAM_MIN_MB,
    _phase_satisfied,
    _validate_guest_id,
    charge_behavior_ok,
    consent_manual_steps,
    doctor_verdict,
    fast_doctor_verdict,
    foreground_manual_steps,
    is_download_waiting,
    profile_label,
    profile_mode_for_state,
    profile_switch_steps,
    rerun_command_for,
    resolve_verify_profile,
    settings_manual_steps,
    status_next_step,
)
from pixner_app.domain.ui_xml import (  # noqa: E402
    _KEEP_AWAKE_RE,
    _MEMORY_VALUE_RE,
    _PORT_ENTRY_RID_RE,
    _PORT_EXCLUDE_RID_RE,
    _UI_BOUNDS_RE,
    _dialog_confirm_button,
    _dialog_present,
    _is_dialog_elem,
    _node_text,
    _port_saved_with_parents,
    _rid,
    _rid_matches,
    _row_summary,
    _toggle_failed,
    _ui_tree_maps,
    settings_state_from_xml,
    settings_state_ok,
)

SCHEMA = 1
TERMINAL_PKG = "com.android.virtualization.terminal"
DEFAULT_ACTIVITY = TERMINAL_PKG + "/.new2.ui.MainActivity"

# Consent buttons worth tapping on first launch; nothing else is ever tapped.
CONSENT_NEEDLES = ("Install", "Allow", "While using the app", "Only this time", "Accept", "Continue")
FORBIDDEN_TAP_WORDS = ("cancel", "deny", "don't allow", "dont allow", "remove guest", "uninstall", "delete", "decline")
KEYONLY_CONF = (
    "PasswordAuthentication no\n"
    "KbdInteractiveAuthentication no\n"
    "PubkeyAuthentication yes\n"
    "PermitRootLogin no\n"
    "AuthenticationMethods publickey\n"
)


# Remote long-running jobs: budgets (seconds) and heartbeat labels.
BOOTSTRAP_TIMEOUT = 600
DIAGNOSE_TIMEOUT = 180
INSTALL_TIMEOUT = 900
DEPLOY_TIMEOUT = 900
BOOTSTRAP_LABEL = "VM bootstrap (tmux + sshd)"
DIAGNOSE_LABEL = "Docker kernel check"
INSTALL_LABEL = "Docker install"
DEFAULT_DOWNLOAD_WAIT = 600.0

# Waiting framing (first-launch image download after the Install tap).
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


# ---------------------------------------------------------------------------
# logging
# ---------------------------------------------------------------------------
class _Log:
    def __init__(self):
        self.fh = None
        self.path = None

    def open(self, path):
        ensure_private_dir(path.parent)
        self.fh = open(path, "a", encoding="utf-8")
        self.path = path
        _chmod_best_effort(path, PRIVATE_FILE_MODE)

    def close(self):
        if self.fh:
            self.fh.close()
            self.fh = None

    def __call__(self, msg):
        line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        print(line, file=sys.stderr, flush=True)
        if self.fh:
            self.fh.write(line + "\n")
            self.fh.flush()


log = _Log()


# ---------------------------------------------------------------------------
# process helpers
# ---------------------------------------------------------------------------
def run_cmd(argv, timeout=30, input=None, env=None, cwd=None):
    try:
        return subprocess.run(
            argv, input=input, capture_output=True, text=True, timeout=timeout,
            env=env, cwd=cwd, errors="replace",
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "timed out after %ss" % timeout)
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


# ---------------------------------------------------------------------------
# state / lock
# ---------------------------------------------------------------------------
def state_dir():
    # Shared resolution in pixner_common: PIXNER_STATE_DIR is primary,
    # PIXEL_VPS_STATE_DIR is a legacy alias, and an existing pre-rename
    # ~/.local/state/pixel-vps/state.json is reused until the new dir has one.
    return pixner_common.state_dir()


def state_path():
    return state_dir() / "state.json"


def new_state():
    return {
        "schema": SCHEMA,
        "profile_mode": None,
        "target_user_id": None,
        "guest_id": None,
        "key_path": None,
        "phases": {},
        "last_error": None,
    }


def load_state():
    path = state_path()
    if not path.exists():
        return new_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PixelError("state file %s is unreadable: %s" % (path, exc))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise PixelError("state file %s has unsupported schema %r (want %d)" % (path, data.get("schema") if isinstance(data, dict) else None, SCHEMA))
    merged = new_state()
    merged.update(data)
    merged["phases"] = dict(data.get("phases") or {})
    return merged


def save_state(state):
    directory = ensure_private_dir(state_dir())
    tmp = directory / (".state.json.tmp.%d" % os.getpid())
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE_MODE)
    try:
        os.fchmod(fd, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        _chmod_best_effort(tmp, PRIVATE_FILE_MODE)
        raise
    os.replace(tmp, state_path())
    _chmod_best_effort(state_path(), PRIVATE_FILE_MODE)


class StateLock:
    """Non-blocking exclusive flock held for the duration of setup/deploy."""

    def __init__(self):
        self.fh = None
        self.path = state_dir() / "pixner.lock"

    def __enter__(self):
        ensure_private_dir(self.path.parent)
        self.fh = open(self.path, "a+", encoding="utf-8")
        _chmod_best_effort(self.path, PRIVATE_FILE_MODE)
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.seek(0)
            holder = self.fh.read().strip()
            self.fh.close()
            self.fh = None
            raise PixelError(
                "another pixner setup/deploy is running (lock %s%s); wait for it to finish"
                % (self.path, (": " + holder) if holder else "")
            )
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write("pid=%d started=%s\n" % (os.getpid(), now_iso()))
        self.fh.flush()
        return self

    def __exit__(self, *exc):
        if self.fh:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self.fh.close()
            self.fh = None
        return False


# ---------------------------------------------------------------------------
# adb resolution and wrapper (never prints serials)
# ---------------------------------------------------------------------------
def find_adb():
    try:
        return pixner_common.find_adb()
    except pixner_common.AdbLookupError as exc:
        if exc.kind == "env":
            raise PixelError("$ADB is set to %r but that file is not executable" % exc.value)
        raise PixelError(
            "adb not found: install Android platform-tools (macOS: brew install --cask "
            "android-platform-tools) or export ADB=/path/to/adb"
        )


class Adb:
    def __init__(self, path):
        self.path = path

    def run(self, *args, timeout=30, input=None):
        return run_cmd([self.path] + list(args), timeout=timeout, input=input)

    def shell(self, *args, timeout=30):
        proc = self.run("shell", *args, timeout=timeout)
        proc.stdout = (proc.stdout or "").replace("\r", "")
        proc.stderr = (proc.stderr or "").replace("\r", "")
        return proc

    def devices(self, timeout=15):
        """Return (states, rc, stderr). Serial column is parsed but discarded."""
        proc = self.run("devices", timeout=timeout)
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        if lines and lines[0].lower().startswith("list of devices"):
            lines = lines[1:]
        states = []
        for line in lines:
            if line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            state = parts[1]
            if state == "no" and len(parts) > 2 and parts[2].startswith("permissions"):
                state = "no permissions"
            states.append(state)
        return states, proc.returncode, (proc.stderr or "").strip()

    def forward_list(self):
        """Return [(local, remote)] with the adb serial column stripped."""
        proc = self.run("forward", "--list", timeout=15)
        rows = []
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                rows.append((parts[1], parts[2]))
            elif len(parts) == 2:
                rows.append((parts[0], parts[1]))
        return rows

    def ensure_forward(self, port):
        self.run("forward", "--remove", "tcp:%d" % port, timeout=10)
        proc = self.run("forward", "tcp:%d" % port, "tcp:%d" % port, timeout=15)
        if proc.returncode != 0:
            return False
        return any(l == "tcp:%d" % port and r == "tcp:%d" % port for l, r in self.forward_list())


def forward_present(adb, port):
    if adb is None:
        return False
    return any(l == "tcp:%d" % port for l, _r in adb.forward_list())


# ---------------------------------------------------------------------------
# device queries
# ---------------------------------------------------------------------------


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


def offline_mode():
    # Shared in pixner_common: PIXNER_OFFLINE primary, PIXEL_VPS_OFFLINE alias.
    return pixner_common.offline_mode()


# ---------------------------------------------------------------------------
# SSH helpers (port 8022 through adb forward)
# ---------------------------------------------------------------------------
def resolve_key_path(state=None):
    """Resolve the SSH private key: env SSH_KEY > state["key_path"] > defaults.

    Default chain: id_ed25519_pixner (preferred/generated) > id_ed25519_pixel6
    > id_ed25519_pixel (pre-rename keys still work).
    """
    env = os.environ.get("SSH_KEY")
    if env:
        return os.path.expanduser(env)
    if state:
        stored = state.get("key_path")
        if stored:
            return os.path.expanduser(str(stored))
    primary = Path.home() / ".ssh" / "id_ed25519_pixner"
    if primary.exists():
        return str(primary)
    # Pre-rename keys are still picked up so existing setups keep working.
    for legacy in ("id_ed25519_pixel6", "id_ed25519_pixel"):
        alt = Path.home() / ".ssh" / legacy
        if alt.exists():
            return str(alt)
    return str(primary)


def ssh_base(key_path):
    return [
        "ssh", "-p", str(SSH_PORT), "-i", str(key_path),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
    ]


def _host_key_mismatch(text):
    return "REMOTE HOST IDENTIFICATION HAS CHANGED" in text or "Host key verification failed" in text


HOST_KEY_RECOVERY_COMMAND = "ssh-keygen -R '[127.0.0.1]:%d'" % SSH_PORT


def host_key_mismatch_message():
    """Exact one-shot recovery instructions for a changed VM host key.

    The VM host key legitimately changes after a fresh VM / VM disk loss, so we
    never rewrite known_hosts automatically: the owner runs the one command.
    """
    return (
        "SSH host key mismatch for [%s]:%d — the VM's host key changed, which is expected after a fresh VM "
        "or VM disk loss. Nothing was changed automatically. Run this one-shot recovery command on the host, "
        "then rerun: %s" % (SSH_HOST, SSH_PORT, HOST_KEY_RECOVERY_COMMAND)
    )


def ssh_exec(key_path, remote_cmd, timeout=20, input=None, allow_reset=None):
    # allow_reset is kept only for signature compatibility; the old automatic
    # `ssh-keygen -R` reset is gone (host-key mismatch now fails closed).
    proc = run_cmd(ssh_base(key_path) + [SSH_TARGET, remote_cmd], timeout=timeout, input=input)
    if proc.returncode == 255 and _host_key_mismatch(proc.stderr or ""):
        raise PixelError(host_key_mismatch_message())
    return proc


def ssh_probe(key_path, timeout=12, allow_reset=None):
    if not key_path or not os.path.isfile(key_path):
        return False, "ssh key missing (%s)" % key_path
    proc = ssh_exec(key_path, "id -un", timeout=timeout, allow_reset=allow_reset)
    if proc.returncode == 0 and "droid" in (proc.stdout or ""):
        return True, "ssh ok (droid)"
    lines = [l for l in ((proc.stderr or "") + "\n" + (proc.stdout or "")).splitlines() if l.strip()]
    last = lines[-1] if lines else "exit %s" % proc.returncode
    return False, "ssh failed: " + last[:140]


def sshd_t(key_path):
    proc = ssh_exec(key_path, "sudo sshd -T", timeout=20)
    if proc.returncode != 0:
        return None
    return proc.stdout or ""


def scp_to(key_path, local, remote_dir="~/"):
    proc = run_cmd(
        ["scp", "-P", str(SSH_PORT), "-i", str(key_path),
         "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
         "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
         str(local), "%s:%s" % (SSH_TARGET, remote_dir)],
        timeout=90,
    )
    if proc.returncode != 0:
        log("scp %s failed: %s" % (Path(local).name, (proc.stderr or proc.stdout or "").strip()[:200]))
    return proc.returncode == 0


def apply_keyonly(key_path):
    b64 = base64.b64encode(KEYONLY_CONF.encode()).decode()
    cmd = (
        "echo %s | base64 -d | sudo tee /etc/ssh/sshd_config.d/99-pixel-keyonly.conf >/dev/null && "
        "sudo chmod 644 /etc/ssh/sshd_config.d/99-pixel-keyonly.conf && sudo sshd -t && "
        "sudo systemctl restart ssh.service" % b64
    )
    return ssh_exec(key_path, cmd, timeout=60)


def format_elapsed(seconds):
    """Elapsed duration for heartbeat lines: '45s' (<60s) else '3m 10s'."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%ds" % seconds
    return "%dm %ds" % (seconds // 60, seconds % 60)


def format_budget(seconds):
    """Budget duration for heartbeat lines: '15m', '10m' (or '3m 10s' if odd)."""
    seconds = max(0, int(seconds))
    if seconds >= 60 and seconds % 60 == 0:
        return "%dm" % (seconds // 60)
    return format_elapsed(seconds)


def heartbeat_started(label, timeout):
    """t=0 line emitted after launch; the duration phrase scales with the budget."""
    if timeout <= 180:
        takes = "under a minute"
    elif timeout <= 600:
        takes = "1-3 minutes"
    else:
        takes = "3-10 minutes"
    return ("%s: started in the VM — this normally takes %s. "
            "Keep the phone plugged in and leave Terminal open." % (label, takes))


def heartbeat_line(label, elapsed, timeout):
    """Pure heartbeat text (no I/O, no clock) for one progress moment.

    elapsed <= 0 is the t=0 "started" line; elapsed >= 0.8*timeout warns that
    the job is close to the budget and that a timed-out job keeps running.
    """
    if elapsed <= 0:
        return heartbeat_started(label, timeout)
    if elapsed >= 0.8 * timeout:
        return ("%s: still running in the VM — %s elapsed, close to the %s budget. "
                "If it passes the budget I will leave it running and tell you how to check it."
                % (label, format_elapsed(elapsed), format_budget(timeout)))
    return ("%s: still running in the VM — %s elapsed (budget %s). "
            "Keep the phone plugged in and leave Terminal open."
            % (label, format_elapsed(elapsed), format_budget(timeout)))


def heartbeat_progress(label):
    """Host-side progress callback; invoked only from the local poll loop."""
    def callback(elapsed, timeout):
        log(heartbeat_line(label, elapsed, timeout))
    return callback


def deploy_label(name):
    return "building and starting %s" % name


def already_running_message(name):
    return "remote job '%s' already running — wait, then rerun setup to verify" % name


def timeout_check_hint(script, job, timeout, key):
    """Augmented timeout text: job keeps running, exact tail command + rerun."""
    return (
        "%s is still running in the VM after %ds. Nothing was lost — it keeps going. "
        "Check it with: ssh -p %d -i %s %s 'tail -n 40 ~/.pixner/%s.log', then rerun setup to verify."
        % (script, int(timeout), SSH_PORT, key, SSH_TARGET, job)
    )


def remote_timeout_error(res, script, job, timeout, key):
    hint = timeout_check_hint(script, job, timeout, key)
    if res.get("already_running"):
        return (res.get("message") or already_running_message(job)) + " " + hint
    return hint


REMOTE_LOCKED_MARK = "PIXNER_LOCKED"
REMOTE_LAUNCHED_MARK = "PIXNER_LAUNCHED"
_RUN_TOKEN_COUNTER = itertools.count(1)


def _remote_run_token():
    return "%d-%d-%s" % (os.getpid(), next(_RUN_TOKEN_COUNTER), os.urandom(3).hex())


def _remote_runner_script():
    return (
        "#!/bin/bash\n"
        "d=\"$1\"\n"
        "bash \"$d/job.sh\"\n"
        "rc=$?\n"
        "echo \"$rc\" > \"$d/exit\"\n"
    )


def _remote_launch_command(safe, token):
    """Remote shell snippet: write a unique run dir, take the fixed lock if
    free, then detach the runner (which inherits the lock fd for its lifetime).

    Never touches another run's markers: if the lock is held the new run dir is
    removed and PIXNER_LOCKED + the live run dir path is printed.
    """
    runner = _remote_runner_script()
    return (
        "set -e\n"
        "root=\"$HOME/.pixner\"\n"
        "mkdir -p \"$root/runs\"\n"
        "d=\"$root/runs/%s-%s\"\n"
        "mkdir -p \"$d\"\n"
        "cat > \"$d/job.sh\"\n"
        "cat > \"$d/runner.sh\" <<'PIXNER_RUNNER_EOF'\n"
        "%s"
        "PIXNER_RUNNER_EOF\n"
        "exec 9>\"$root/%s.lock\"\n"
        "if ! flock -n 9; then\n"
        "  rm -rf \"$d\"\n"
        "  echo \"%s $(readlink \"$root/%s.current\" 2>/dev/null || true)\"\n"
        "  exit 0\n"
        "fi\n"
        "ln -sfn \"$d\" \"$root/%s.current\"\n"
        "ln -sfn \"$d/log\" \"$root/%s.log\"\n"
        "setsid bash \"$d/runner.sh\" \"$d\" 9>&9 > \"$d/log\" 2>&1 < /dev/null &\n"
        "echo \"%s\"\n"
    ) % (safe, token, runner, safe, REMOTE_LOCKED_MARK, safe, safe, safe, REMOTE_LAUNCHED_MARK)


def _poll_remote_job(key_path, run_dir, timeout, poll, progress, already_running, message):
    deadline = time.time() + timeout
    started_at = time.time()
    rc = None
    last_bucket = 0
    if progress is not None:
        # t=0 heartbeat is host-side only; the remote job is already detached.
        progress(0.0, timeout)
    while time.time() < deadline:
        time.sleep(poll)
        elapsed = time.time() - started_at
        bucket = int(elapsed) // 30
        if progress is not None and bucket != last_bucket:
            last_bucket = bucket
            progress(elapsed, timeout)
        q = ssh_exec(key_path, 'cat "%s/exit" 2>/dev/null || true' % run_dir, timeout=15)
        out = (q.stdout or "").strip()
        tail = out.splitlines()[-1].strip() if out else ""
        if re.fullmatch(r"-?\d+", tail):
            rc = int(tail)
            break
    tail_proc = ssh_exec(key_path, 'tail -n 80 "%s/log" 2>/dev/null || true' % run_dir, timeout=20)
    return {
        "rc": rc,
        "log": tail_proc.stdout or "",
        "timed_out": rc is None,
        "already_running": already_running,
        "run_dir": run_dir,
        "message": message,
    }


def remote_long_run(key_path, name, script, timeout=900, poll=4, progress=None):
    """Run a script in the VM detached (nohup-style) under a fixed remote lock.

    * Every attempt writes into its own run dir (~/.pixner/runs/<name>-<token>)
      holding {job.sh, runner.sh, log, exit}; a fixed ~/.pixner/<name>.lock is
      held with `flock -n` for the whole job duration by the detached runner.
    * If the lock is held, NOTHING is launched and the running job's markers
      are never touched: we attach to the live run dir (readlink of
      ~/.pixner/<name>.current) and poll its exit marker until timeout.
    * Host-side timeouts never kill VM work: a timed out job keeps its lock and
      markers, and a rerun attaches to it again.
    * `progress(elapsed, timeout)` is called from the host poll loop only (t=0
      plus when int(elapsed)//30 changes); no ssh call is added per tick.
    Returns {"rc": int|None, "log": str, "timed_out": bool,
             "already_running": bool, "run_dir": str|None, "message": str|None}.
    """
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", name)
    token = _remote_run_token()
    launch = _remote_launch_command(safe, token)
    started = ssh_exec(key_path, launch, timeout=40, input=script)
    out = (started.stdout or "").strip()
    if started.returncode != 0:
        return {
            "rc": -1,
            "log": (started.stderr or started.stdout or "").strip(),
            "timed_out": False,
            "already_running": False,
            "run_dir": None,
            "message": None,
        }
    locked_dir = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith(REMOTE_LOCKED_MARK):
            locked_dir = line[len(REMOTE_LOCKED_MARK):].strip()
            break
    if locked_dir is not None:
        message = already_running_message(name)
        if not locked_dir:
            return {
                "rc": None,
                "log": "",
                "timed_out": True,
                "already_running": True,
                "run_dir": None,
                "message": message,
            }
        return _poll_remote_job(key_path, locked_dir, timeout, poll, progress, True, message)
    if REMOTE_LAUNCHED_MARK not in out:
        return {
            "rc": -1,
            "log": out or (started.stderr or "").strip(),
            "timed_out": False,
            "already_running": False,
            "run_dir": None,
            "message": None,
        }
    run_dir = "$HOME/.pixner/runs/%s-%s" % (safe, token)
    return _poll_remote_job(key_path, run_dir, timeout, poll, progress, False, None)


# ---------------------------------------------------------------------------
# ui-tap.py subprocess helpers
# ---------------------------------------------------------------------------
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


def _ui_text(node):
    return ((node.get("text") or "") + " " + (node.get("content-desc") or "")).strip()


def _pick_unique_index(nodes, needle):
    """Find a single usable match index within `nodes`, or raise UiStepError."""
    usable = [
        i for i, n in enumerate(nodes)
        if needle in _ui_text(n)
        and not any(word in _ui_text(n).lower() for word in FORBIDDEN_TAP_WORDS)
    ]
    if not usable:
        raise UiStepError("no safe node matching %r" % needle)
    if len(usable) == 1:
        return usable[0]
    exact = [i for i in usable if (nodes[i].get("text") or "").strip() == needle or (nodes[i].get("content-desc") or "").strip() == needle]
    if len(exact) == 1:
        return exact[0]
    raise UiStepError("%r is ambiguous (%d candidates)" % (needle, len(usable)))


def _tap_contains(adb_path, user, needle, index=None, expect=None, retries=0):
    rc, stdout, stderr = ui_tap(adb_path, user, needle, index=index, expect_text=expect, retries=retries)
    if rc != 0:
        detail = (stderr or stdout or "").strip().splitlines()
        raise UiStepError("tap on %r failed (rc=%d)%s" % (needle, rc, (": " + detail[-1][:140]) if detail else ""))
    return stdout.strip()


def ui_dump_xml(adb_path, user=None):
    """Return the raw uiautomator hierarchy XML (read-only; no navigation)."""
    proc = uitap_run(adb_path, user, "dump", timeout=90)
    xml_text = proc.stdout or ""
    if proc.returncode != 0 or "<hierarchy" not in xml_text:
        detail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["exit %s" % proc.returncode])[-1]
        raise UiStepError("uiautomator dump failed: %s" % detail[:160])
    return xml_text


def _read_settings_state(adb_path, user):
    return settings_state_from_xml(ui_dump_xml(adb_path, user), SSH_PORT)


def _dismiss_dialogs(adb_path, user, max_rounds=3):
    """Tap OK/Save/Done on open dialogs (topmost first). Returns True if clear."""
    for _round in range(max_rounds):
        try:
            xml_text = ui_dump_xml(adb_path, user)
            root = ET.fromstring(xml_text)
        except (UiStepError, ET.ParseError):
            return False
        if not _dialog_present(root):
            return True
        dialog_ids, _parents = _ui_tree_maps(root)
        bounds = _dialog_confirm_button(root, dialog_ids)
        if not bounds:
            return False
        x1, y1, x2, y2 = bounds
        proc = run_cmd([adb_path, "shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2)], timeout=15)
        if proc.returncode != 0:
            return False
        time.sleep(1.0)
    try:
        return not _dialog_present(ET.fromstring(ui_dump_xml(adb_path, user)))
    except (UiStepError, ET.ParseError):
        return False


def _open_terminal_settings(adb_path, user):
    nodes, _rc = ui_find(adb_path, user, resource_id="row_memory")
    if nodes:
        return
    nodes, _rc = ui_find(adb_path, user, contains="Settings")
    if not nodes:
        raise UiStepError("gear/Settings entry not found on screen")
    index = _pick_unique_index(nodes, "Settings")
    _tap_contains(adb_path, user, "Settings", index=index)
    time.sleep(1.0)
    nodes, _rc = ui_find(adb_path, user, resource_id="row_memory")
    if not nodes:
        raise UiStepError("settings page did not open (no row_memory row)")


def _pick_memory_option(adb_path, user):
    nodes, _rc = ui_find(adb_path, user, contains="GB")
    labels = []
    for node in nodes:
        match = re.search(r"(\d+(?:\.\d+)?)\s*GB", _ui_text(node))
        if match:
            labels.append((float(match.group(1)), match.group(0)))
    if not labels:
        raise UiStepError("no memory option with a '<n> GB' label on screen")
    exact = [label for value, label in labels if value == 4.0]
    if exact:
        chosen = exact[0]
    else:
        ge = sorted((value, label) for value, label in labels if value >= 4.0)
        if not ge:
            raise UiStepError("no memory option >= 4 GB offered")
        chosen = ge[0][1]
    option_nodes, _rc = ui_find(adb_path, user, contains=chosen)
    if not option_nodes:
        raise UiStepError("memory option %r disappeared" % chosen)
    index = _pick_unique_index(option_nodes, chosen)
    return chosen, index


def _set_memory(adb_path, user):
    for _attempt in range(3):
        state = _read_settings_state(adb_path, user)
        if not state["dialog_present"] and _MEMORY_VALUE_RE.match((state.get("memory") or "").strip()):
            return state["memory"]
        if state["dialog_present"]:
            _dismiss_dialogs(adb_path, user)
        row, _rc = ui_find(adb_path, user, resource_id="row_memory")
        if not row:
            row, _rc = ui_find(adb_path, user, contains="Memory size")
        if not row:
            raise UiStepError("'Memory size' row not found")
        _tap_contains(adb_path, user, "Memory size", index=_pick_unique_index(row, "Memory size"))
        time.sleep(1.0)
        label, opt_index = _pick_memory_option(adb_path, user)
        _tap_contains(adb_path, user, label, index=opt_index)
        time.sleep(1.0)
        _dismiss_dialogs(adb_path, user)
        state = _read_settings_state(adb_path, user)
        if not state["dialog_present"] and _MEMORY_VALUE_RE.match((state.get("memory") or "").strip()):
            return state["memory"]
    raise UiStepError("saved Memory size row does not show 4.0 GB after 3 attempts")


def _set_keep_awake(adb_path, user):
    for _attempt in range(2):
        state = _read_settings_state(adb_path, user)
        if not state["dialog_present"] and _KEEP_AWAKE_RE.match((state.get("keep_awake") or "").strip()):
            return state["keep_awake"]
        if state["dialog_present"]:
            _dismiss_dialogs(adb_path, user)
        row, _rc = ui_find(adb_path, user, resource_id="row_keep_awake")
        if not row:
            row, _rc = ui_find(adb_path, user, contains="Keep awake")
        if not row:
            raise UiStepError("'Keep awake' row not found")
        _tap_contains(adb_path, user, "Keep awake", index=_pick_unique_index(row, "Keep awake"))
        time.sleep(1.0)
        label = None
        for cand in ("1 day", "1day"):
            nodes, _rc = ui_find(adb_path, user, contains=cand)
            if nodes:
                label = cand
                break
        if label is None:
            raise UiStepError("no '1 day' option in the Keep awake dialog")
        nodes, _rc = ui_find(adb_path, user, contains=label)
        _tap_contains(adb_path, user, label, index=_pick_unique_index(nodes, label))
        time.sleep(1.0)
        _dismiss_dialogs(adb_path, user)
        state = _read_settings_state(adb_path, user)
        if not state["dialog_present"] and _KEEP_AWAKE_RE.match((state.get("keep_awake") or "").strip()):
            return state["keep_awake"]
    raise UiStepError("saved Keep awake row does not show '1 day' after selection")


def _ensure_port(adb_path, user, port):
    """Add `port` under Terminal settings > Security > Port control (best effort)."""
    port_s = str(port)
    for attempt in range(2):
        nodes, _rc = ui_find(adb_path, user, contains="Port control")
        if nodes:
            break
        sec, _rc = ui_find(adb_path, user, contains="Security")
        if not sec:
            raise UiStepError("'Port control'/'Security' entry not found")
        _tap_contains(adb_path, user, "Security", index=_pick_unique_index(sec, "Security"))
        time.sleep(1.0)
    else:
        raise UiStepError("'Port control' entry not found")
    state = _read_settings_state(adb_path, user)
    if state["dialog_present"]:
        _dismiss_dialogs(adb_path, user)
        state = _read_settings_state(adb_path, user)
    if not state["dialog_present"] and state.get("port_saved"):
        return True
    row, _rc = ui_find(adb_path, user, contains="Port control")
    if row:
        try:
            _tap_contains(adb_path, user, "Port control", index=_pick_unique_index(row, "Port control"))
            time.sleep(1.0)
        except UiStepError:
            pass
    state = _read_settings_state(adb_path, user)
    if state["dialog_present"]:
        _dismiss_dialogs(adb_path, user)
        state = _read_settings_state(adb_path, user)
    if not state["dialog_present"] and state.get("port_saved"):
        return True
    add = None
    for label in ("Add port", "Add a port", "Add"):
        nodes, _rc = ui_find(adb_path, user, contains=label)
        if nodes:
            try:
                add = (label, _pick_unique_index(nodes, label))
                break
            except UiStepError:
                continue
    if add is None:
        raise UiStepError("no usable 'Add port' control on the Port control page")
    _tap_contains(adb_path, user, add[0], index=add[1])
    time.sleep(1.0)
    proc = run_cmd([adb_path, "shell", "input", "text", port_s], timeout=15)
    if proc.returncode != 0:
        raise UiStepError("could not type the port number")
    time.sleep(0.6)
    confirm = None
    for label in ("Add", "Save", "OK", "Done"):
        nodes, _rc = ui_find(adb_path, user, contains=label)
        if not nodes:
            continue
        try:
            confirm = (label, _pick_unique_index(nodes, label))
            break
        except UiStepError:
            continue
    if confirm is None:
        raise UiStepError("could not find the port dialog confirm button")
    _tap_contains(adb_path, user, confirm[0], index=confirm[1])
    time.sleep(1.0)
    _dismiss_dialogs(adb_path, user)
    state = _read_settings_state(adb_path, user)
    if state["dialog_present"] or not state.get("port_saved"):
        raise UiStepError("saved Port control entry for %s not proven (resource-id row, toggle ON, no dialog)" % port_s)
    return True


def _find_consent_tap(adb_path, user):
    """Return (needle, index) for a unique safe consent button, 'ambiguous', or None."""
    ambiguous = False
    for needle in CONSENT_NEEDLES:
        nodes, rc = ui_find(adb_path, user, contains=needle)
        if rc == 1 or not nodes:
            continue
        usable = [
            i for i, n in enumerate(nodes)
            if needle in _ui_text(n)
            and not any(word in _ui_text(n).lower() for word in FORBIDDEN_TAP_WORDS)
        ]
        if not usable:
            continue
        if len(usable) == 1:
            return needle, usable[0], False
        exact = [i for i in usable if (nodes[i].get("text") or "").strip() == needle or (nodes[i].get("content-desc") or "").strip() == needle]
        if len(exact) == 1:
            return needle, exact[0], False
        ambiguous = True
    if ambiguous:
        return None, None, True
    return None, None, False


def keyboard_up(adb):
    """True only when we can see the keyboard is up; unknown counts as up so we never tap."""
    proc = adb.shell("dumpsys", "input_method", timeout=15)
    match = re.search(r"mInputShown=(true|false)", proc.stdout or "")
    if match:
        return match.group(1) == "true"
    return True


# ---------------------------------------------------------------------------
# key generation / resolution
# ---------------------------------------------------------------------------
def ensure_keypair(key_path):
    key = Path(key_path)
    pub = Path(str(key) + ".pub")
    if not key.parent.exists():
        key.parent.mkdir(parents=True, mode=0o700)
    created = False
    if not key.exists():
        proc = run_cmd(["ssh-keygen", "-t", "ed25519", "-f", str(key), "-C", "pixner", "-N", ""], timeout=30)
        if proc.returncode != 0 or not key.exists():
            raise PixelError("ssh-keygen failed: %s" % (proc.stderr or proc.stdout or "").strip()[:200])
        created = True
    if not pub.exists():
        proc = run_cmd(["ssh-keygen", "-y", "-f", str(key)], timeout=20)
        if proc.returncode != 0 or not (proc.stdout or "").startswith("ssh-"):
            raise PixelError("cannot derive public key from %s: %s" % (key, (proc.stderr or "").strip()[:200]))
        pub.write_text(proc.stdout.strip() + "\n", encoding="utf-8")
    return created


# ---------------------------------------------------------------------------
# setup context and phase helpers
# ---------------------------------------------------------------------------
class Ctx:
    def __init__(self, args, state, profile):
        self.args = args
        self.state = state
        self.profile = profile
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
    save_state(ctx.state)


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


# ---------------------------------------------------------------------------
# phase: preflight
# ---------------------------------------------------------------------------
def preflight_check(ctx):
    if ctx.adb is None:
        return False, "adb not initialised"
    states, _rc, _err = ctx.adb.devices()
    if states != ["device"]:
        return False, "device states=%s" % (",".join(states) or "none")
    cur = current_user(ctx.adb)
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
    adb_path = find_adb()
    ctx.adb = Adb(adb_path)
    proc = ctx.adb.run("version", timeout=15)
    ver_line = ((proc.stdout or proc.stderr or "").strip().splitlines() or ["adb version unknown"])[0]
    log("preflight: adb=%s (%s)" % (adb_path, ver_line))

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
        log("WARNING: Android SDK %d (<35): the built-in Linux Terminal may be absent on this build" % ctx.sdk)

    users = fetch_users(ctx.adb)
    if not users:
        raise PixelError("could not read the Android user list (pm list users / cmd user list -v empty); unlock the phone and rerun")
    if not terminal_present(ctx.adb, users):
        raise PixelError(
            "%s not found on this device (SDK %d). Unsupported build: update Android to a version whose "
            "Linux Terminal is available, or check Settings -> System -> Developer options -> "
            "'Linux development environment'. Nothing was changed." % (TERMINAL_PKG, ctx.sdk)
        )

    cur = current_user(ctx.adb)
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


# ---------------------------------------------------------------------------
# phase: profile-resolve
# ---------------------------------------------------------------------------


def check_profile_resolve(ctx):
    if ctx.profile == "owner":
        ctx.state["target_user_id"] = 0
        return True, "owner profile -> target user 0"
    override = ctx.guest_override()
    gid = override if override is not None else ctx.state.get("guest_id")
    if gid is None:
        return False, "guest id not resolved yet"
    users = fetch_users(ctx.adb)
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
    users = fetch_users(ctx.adb)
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
    proc = run_cmd(setup_argv, timeout=180, env=env, cwd=str(REPO_ROOT))
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    log("setup-guest.sh (tail):\n" + "\n".join(combined.strip().splitlines()[-10:]))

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

    users = fetch_users(ctx.adb)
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


# ---------------------------------------------------------------------------
# phase: terminal-enable
# ---------------------------------------------------------------------------
def check_terminal_enable(ctx):
    target = ctx.target_user()
    if target is None:
        return False, "target user unresolved"
    info = dumpsys_pkg_user(ctx.adb, target)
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
    log("pm enable --user %s %s: rc=%s out=%r" % (target, TERMINAL_PKG, proc.returncode, out[:160]))
    if proc.returncode != 0 or re.search(r"error|exception|securityexception", out, re.I):
        raise PixelError("pm enable --user %s %s failed: %s" % (target, TERMINAL_PKG, out[:300] or "exit %s" % proc.returncode))
    ok, detail = check_terminal_enable(ctx)
    if not ok:
        raise PixelError("after pm enable: " + detail)
    listed = ctx.adb.shell("pm", "list", "packages", "--user", str(target), "-e", timeout=30)
    if not any(line.strip() == "package:" + TERMINAL_PKG for line in (listed.stdout or "").splitlines()):
        raise PixelError("%s missing from `pm list packages --user %s -e`" % (TERMINAL_PKG, target))
    return ("done", "%s installed=true enabled=1 for user %s" % (TERMINAL_PKG, target))


# ---------------------------------------------------------------------------
# phase: terminal-first-launch
# ---------------------------------------------------------------------------
def check_terminal_launch(ctx):
    target = ctx.target_user()
    if target is None:
        return False, "target user unresolved"
    key = resolve_key_path(ctx.state)
    if forward_present(ctx.adb, SSH_PORT):
        ok, detail = ssh_probe(key, timeout=8)
        if ok:
            return True, "SSH reachable (%s); the VM is running" % detail
    if ctx.skip_ui:
        return False, "SSH not reachable (UI checks skipped)"
    nodes, _rc = ui_find(ctx.adb.path, target, contains="droid@")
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
    log("terminal activity: %s" % component)
    start = ctx.adb.shell("am", "start", "--user", str(target), "-n", component, timeout=30)
    out = ((start.stdout or "") + " " + (start.stderr or "")).strip()
    log("am start --user %s -n %s: rc=%s out=%r" % (target, component, start.returncode, out[:160]))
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
        nodes, _rc = ui_find(ctx.adb.path, target, contains="droid@")
        if nodes:
            return ("done", "terminal prompt 'droid@' visible")
        needle, index, ambiguous = _find_consent_tap(ctx.adb.path, target)
        if ambiguous:
            return ("manual", "consent dialog is ambiguous (several matching buttons); not guessing", steps)
        if needle is not None:
            dump_failures = 0
            try:
                _tap_contains(ctx.adb.path, target, needle, index=index)
                log("first-launch: tapped consent button containing %r" % needle)
            except UiStepError as exc:
                log("first-launch: %s" % exc)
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
        probe = uitap_run(ctx.adb.path, target, "dump", timeout=90)
        if probe.returncode != 0 or "<hierarchy" not in (probe.stdout or ""):
            dump_failures += 1
            if dump_failures >= 2:
                return ("manual", "UI unavailable: uiautomator dump failed (is the screen locked / Terminal not visible?)", steps)
        else:
            dump_failures = 0
        time.sleep(2.0)

    nodes, _rc = ui_find(ctx.adb.path, target, contains="droid@")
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


# ---------------------------------------------------------------------------
# phase: terminal-settings (best-effort UI automation)
# ---------------------------------------------------------------------------
def check_terminal_settings(ctx):
    """READ-ONLY: dump once and prove SAVED values; no navigation or taps."""
    target = ctx.target_user()
    if target is None:
        return False, "target user unresolved"
    try:
        state = _read_settings_state(ctx.adb.path, target)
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
        _open_terminal_settings(adb_path, target)
        _dismiss_dialogs(adb_path, target)
        done.append("settings opened")
        step = 1
        memory = _set_memory(adb_path, target)
        done.append("memory=%s" % memory)
        step = 2
        awake = _set_keep_awake(adb_path, target)
        done.append("keep_awake=%s" % awake)
        step = 3
        _ensure_port(adb_path, target, SSH_PORT)
        done.append("port %d saved" % SSH_PORT)
        step = 4
        # Idempotent navigate-to-page-and-verify before reporting done.
        _open_terminal_settings(adb_path, target)
        _dismiss_dialogs(adb_path, target)
        state = _read_settings_state(adb_path, target)
        ok, detail = settings_state_ok(state)
        if not ok:
            step = 1
            raise UiStepError("saved settings not verified: %s" % detail)
        done.append("saved values verified")
    except (UiStepError, PixelError) as exc:
        remaining = list(steps[step:])
        detail = "UI automation stopped at step %d (%s); completed: %s" % (step + 1, exc, ", ".join(done) or "nothing")
        log("terminal-settings: " + detail)
        return ("manual", detail, remaining)
    return ("done", "best-effort UI: " + ", ".join(done))


# ---------------------------------------------------------------------------
# phase: ssh-key
# ---------------------------------------------------------------------------
def check_ssh_key(ctx):
    key = resolve_key_path(ctx.state)
    pub = key + ".pub"
    if os.path.isfile(key) and os.path.isfile(pub) and os.path.getsize(pub) > 20:
        ctx.state["key_path"] = key
        return True, "keypair present at %s" % key
    return False, "no usable keypair at %s" % key


def run_ssh_key(ctx):
    key = resolve_key_path(ctx.state)
    created = ensure_keypair(key)
    pub = Path(key + ".pub")
    if not (os.path.isfile(key) and pub.is_file()):
        raise PixelError("ssh keypair at %s is incomplete after generation" % key)
    pubtext = pub.read_text(encoding="utf-8").strip()
    if not pubtext.startswith("ssh-"):
        raise PixelError("public key at %s does not look like an OpenSSH public key" % pub)
    ctx.state["key_path"] = key
    log("ssh-key: %s keypair %s (public key %d bytes; key material not logged)" % (
        "generated" if created else "existing", key, len(pubtext)))
    return ("done", "%s keypair %s" % ("generated" if created else "reused", key))


# ---------------------------------------------------------------------------
# phase: vm-bootstrap
# ---------------------------------------------------------------------------
def _bootstrap_remote(ctx, key):
    for name in ("vm-bootstrap.sh", "vm-install-docker.sh", "vm-diagnose-docker.sh"):
        if not scp_to(key, SCRIPTS / name, "~/"):
            raise PixelError("scp of %s to the VM failed" % name)
    res = remote_long_run(
        key, "bootstrap", 'set -e\nbash "$HOME/vm-bootstrap.sh"\n',
        timeout=BOOTSTRAP_TIMEOUT, progress=heartbeat_progress(BOOTSTRAP_LABEL),
    )
    tail = (res.get("log") or "").strip()
    log("vm-bootstrap.sh in VM (tail):\n" + "\n".join(tail.splitlines()[-20:]))
    if res.get("timed_out"):
        raise PixelError(remote_timeout_error(res, "vm-bootstrap.sh", "bootstrap", BOOTSTRAP_TIMEOUT, key))
    if res.get("rc") != 0:
        raise PixelError("vm-bootstrap.sh failed in the VM (exit %s): %s" % (res.get("rc"), tail[-300:]))


def _ensure_keyonly(ctx, key):
    cfg = sshd_t(key)
    if cfg is not None and not sshd_missing(cfg):
        return
    log("vm-bootstrap: writing key-only sshd drop-in 99-pixel-keyonly.conf")
    proc = apply_keyonly(key)
    if proc.returncode != 0:
        raise PixelError("could not apply key-only sshd hardening: %s" % ((proc.stderr or proc.stdout or "").strip()[-300:]))
    cfg = sshd_t(key)
    missing = sshd_missing(cfg) if cfg is not None else ["sshd -T failed"]
    if missing:
        raise PixelError("sshd -T is not key-only after hardening (missing: %s)" % ", ".join(missing))


def vm_ram_ok(key, timeout=20):
    """Ask the VM for `free -m` and require >= VM_RAM_MIN_MB total."""
    proc = ssh_exec(key, "free -m", timeout=timeout)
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
    key = resolve_key_path(ctx.state)
    if not os.path.isfile(key):
        return False, "ssh key missing (%s)" % key
    fg_ok, fg_detail = require_foreground_user(ctx.adb, ctx.target_user())
    if not fg_ok:
        return False, fg_detail
    if not forward_present(ctx.adb, SSH_PORT):
        return False, "no adb forward tcp:%d" % SSH_PORT
    ok, detail = ssh_probe(key)
    if not ok:
        return False, detail
    cfg = sshd_t(key)
    if cfg is None:
        return False, "ssh works but `sudo sshd -T` failed"
    missing = sshd_missing(cfg)
    if missing:
        return False, "ssh works but sshd is not key-only (need %s)" % ", ".join(missing)
    ram_ok, ram_detail = vm_ram_ok(key)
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


_SENTINEL_COUNTER = itertools.count(1)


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
        nodes, _rc = ui_find(ctx.adb.path, user, contains="droid@")
        return bool(nodes)

    def send(line):
        if not terminal_ready():
            raise TypedStepError("Terminal prompt 'droid@' is not visible; not typing blind")
        argv = [sys.executable, str(SCRIPTS / "send-line.py"), "--adb", ctx.adb.path]
        if not keyboard_up(ctx.adb):
            argv.append("--focus")
        argv.append(line)
        proc = run_cmd(argv, timeout=150)
        if proc.returncode != 0:
            raise TypedStepError("send-line.py failed: %s" % ((proc.stderr or proc.stdout or "").strip()[-180:]))

    def send_and_wait(line, timeout):
        token = new_sentinel_token()
        send(sentinel_command(line, token))
        deadline = time.time() + timeout
        while True:
            nodes, _rc = ui_find(ctx.adb.path, user, contains=sentinel_marker(token))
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
            ok, _detail = ssh_probe(key, timeout=8)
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
        ok, _detail = ssh_probe(key, timeout=8)
        if ok:
            return None
        time.sleep(4)
    return manual


def run_vm_bootstrap(ctx):
    key = resolve_key_path(ctx.state)
    if not os.path.isfile(key):
        raise PixelError("ssh key missing; ssh-key phase must run first")
    target = ctx.target_user()
    fg_ok, fg_detail = require_foreground_user(ctx.adb, target)
    if not fg_ok:
        return ("manual", fg_detail, foreground_manual_steps(ctx.profile, ctx.rerun_command()))
    if not ctx.adb.ensure_forward(SSH_PORT):
        raise PixelError("could not create adb forward tcp:%d (try: adb forward --remove tcp:%d)" % (SSH_PORT, SSH_PORT))
    ok, detail = ssh_probe(key)
    if ok:
        log("vm-bootstrap: SSH already reachable (%s); provisioning over SSH" % detail)
    else:
        if ctx.skip_ui:
            # --skip-ui: never touch the UI on the typed-bootstrap path.
            log("vm-bootstrap: SSH not reachable (%s) and --skip-ui is set; typed path is manual only" % detail)
            return (
                "manual",
                "SSH is not reachable and --skip-ui is set: type the key/sshd lines in the Terminal, then rerun",
                _typed_manual_lines(key, profile=ctx.profile, rerun=ctx.rerun_command()),
            )
        log("vm-bootstrap: SSH not reachable (%s); trying the typed-Terminal path" % detail)
        remaining = _typed_bootstrap(ctx, key, target)
        if remaining is not None:
            return ("manual", "key/sshd bootstrap in the Terminal is not finished yet", remaining)
        log("vm-bootstrap: SSH became reachable; finishing over SSH")
    ram_ok, ram_detail = vm_ram_ok(key)
    if not ram_ok:
        log("vm-bootstrap: " + ram_detail + "; Docker is blocked until the VM RAM is raised")
        return ("manual", ram_detail + " — raise Terminal Memory size to 4.0 GB and restart the VM", ram_manual_steps(ctx))
    _bootstrap_remote(ctx, key)
    _ensure_keyonly(ctx, key)
    ok2, detail2 = check_vm_bootstrap(ctx)
    if not ok2:
        raise PixelError("postcondition not met after bootstrap: " + detail2)
    return ("done", "bootstrap over SSH complete; " + detail2)


# ---------------------------------------------------------------------------
# phase: docker
# ---------------------------------------------------------------------------
def check_docker(ctx):
    key = resolve_key_path(ctx.state)
    fg_ok, fg_detail = require_foreground_user(ctx.adb, ctx.target_user())
    if not fg_ok:
        return False, fg_detail
    if not os.path.isfile(key) or not forward_present(ctx.adb, SSH_PORT):
        return False, "ssh not ready"
    ok, detail = ssh_probe(key, timeout=10)
    if not ok:
        return False, detail
    proc = ssh_exec(key, "docker --version && docker info --format '{{.ServerVersion}}'", timeout=25)
    if proc.returncode != 0 or "Docker version" not in (proc.stdout or ""):
        tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["no output"])[-1]
        return False, "docker CLI/daemon not answering: " + tail[:140]
    if not offline_mode():
        smoke = ssh_exec(key, "docker run --rm hello-world | head -2", timeout=120)
        if "Hello from Docker" not in (smoke.stdout or ""):
            return False, "docker hello-world smoke did not print 'Hello from Docker'"
    return True, "docker CLI + daemon ok" + (" (hello-world skipped: PIXNER_OFFLINE)" if offline_mode() else "")


def run_docker(ctx):
    key = resolve_key_path(ctx.state)
    target = ctx.target_user()
    fg_ok, fg_detail = require_foreground_user(ctx.adb, target)
    if not fg_ok:
        return ("manual", fg_detail, foreground_manual_steps(ctx.profile, ctx.rerun_command()))
    if not ctx.adb.ensure_forward(SSH_PORT):
        raise PixelError("could not create adb forward tcp:%d" % SSH_PORT)
    ok, detail = ssh_probe(key)
    if not ok:
        raise PixelError("SSH not reachable (%s); complete vm-bootstrap first" % detail)
    for name in ("vm-diagnose-docker.sh", "vm-install-docker.sh"):
        if not scp_to(key, SCRIPTS / name, "~/"):
            raise PixelError("scp of %s to the VM failed" % name)

    res = remote_long_run(
        key, "docker-diagnose", 'set -e\nbash "$HOME/vm-diagnose-docker.sh"\n',
        timeout=DIAGNOSE_TIMEOUT, progress=heartbeat_progress(DIAGNOSE_LABEL),
    )
    tail = (res.get("log") or "").strip()
    log("vm-diagnose-docker.sh (tail):\n" + "\n".join(tail.splitlines()[-12:]))
    if res.get("timed_out"):
        raise PixelError(remote_timeout_error(res, "vm-diagnose-docker.sh", "docker-diagnose", DIAGNOSE_TIMEOUT, key))
    if res.get("rc") != 0 or "DOCKER_KERNEL_OK" not in tail:
        bad = [l for l in tail.splitlines() if "DOCKER_KERNEL" in l or l.startswith("MISS") or l.startswith("FAIL")]
        raise PixelError("Docker prerequisites missing (no DOCKER_KERNEL_OK): " + (" | ".join(bad) or tail[-200:])[:300])

    res = remote_long_run(
        key, "docker-install", 'set -e\nbash "$HOME/vm-install-docker.sh"\n',
        timeout=INSTALL_TIMEOUT, progress=heartbeat_progress(INSTALL_LABEL),
    )
    tail = (res.get("log") or "").strip()
    log("vm-install-docker.sh (tail):\n" + "\n".join(tail.splitlines()[-12:]))
    if res.get("timed_out"):
        raise PixelError(remote_timeout_error(res, "vm-install-docker.sh", "docker-install", INSTALL_TIMEOUT, key))
    if res.get("rc") != 0:
        raise PixelError("vm-install-docker.sh failed in the VM (exit %s): %s" % (res.get("rc"), tail[-300:]))

    if offline_mode():
        log("docker: PIXNER_OFFLINE set — skipping the hello-world pull; verifying CLI + daemon only")
    else:
        smoke = ssh_exec(key, "docker run --rm hello-world | head -2", timeout=150)
        if "Hello from Docker" not in (smoke.stdout or ""):
            raise PixelError("docker smoke test failed (hello-world): %s" % ((smoke.stderr or smoke.stdout or "").strip()[-300:]))

    ok2, detail2 = check_docker(ctx)
    if not ok2:
        raise PixelError("docker postcondition not met: " + detail2)
    return ("done", "DOCKER_KERNEL_OK; docker installed; " + detail2)


# ---------------------------------------------------------------------------
# phase: charge-limit
# ---------------------------------------------------------------------------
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
    proc = run_cmd(argv, timeout=180, env=env, cwd=str(REPO_ROOT))
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    log("set-charge-limit.sh (tail):\n" + "\n".join(out.splitlines()[-12:]))
    if proc.returncode != 0:
        raise PixelError("set-charge-limit.sh failed (exit %s): %s" % (proc.returncode, out[-300:]))
    users = _charge_targets(ctx)
    ok, detail = _charge_users_ok(ctx, users)
    if not ok:
        raise PixelError("charge-limit postcondition not met: " + detail)

    target = ctx.target_user()
    cur = current_user(ctx.adb)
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
    log(detail)
    return ("manual", detail, steps)


# ---------------------------------------------------------------------------
# phase: persistence
# ---------------------------------------------------------------------------
PERSISTENCE_SERVICES_CMD = (
    'for u in ssh docker; do printf "PIXNER[%s] enabled=%s active=%s\\n" "$u" '
    '"$(systemctl is-enabled $u 2>&1)" "$(systemctl is-active $u 2>&1)"; done'
)


def check_persistence(ctx):
    """Read-only postcondition after the owner restart: SSH works AND VM RAM
    is sufficient AND the Docker daemon responds AND ssh.service +
    docker.service are both enabled and active."""
    key = resolve_key_path(ctx.state)
    if not os.path.isfile(key):
        return False, "ssh key missing (%s)" % key
    if ctx.adb is None:
        return False, "adb not initialised"
    if not forward_present(ctx.adb, SSH_PORT):
        return False, "no adb forward tcp:%d" % SSH_PORT
    ok, detail = ssh_probe(key)
    if not ok:
        return False, detail
    ram_ok, ram_detail = vm_ram_ok(key)
    if not ram_ok:
        return False, "ssh works but %s" % ram_detail
    proc = ssh_exec(key, "docker info --format '{{.ServerVersion}}'", timeout=25)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["no output"])[-1]
        return False, "docker daemon does not answer: " + tail[:140]
    svc = ssh_exec(key, PERSISTENCE_SERVICES_CMD, timeout=25)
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


# ---------------------------------------------------------------------------
# phase: verify
# ---------------------------------------------------------------------------
def run_verify(ctx):
    key = resolve_key_path(ctx.state)
    target = ctx.target_user()
    if target is None:
        raise PixelError("target user unresolved")
    fg_ok, fg_detail = require_foreground_user(ctx.adb, target)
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
    proc = run_cmd(["bash", str(SCRIPTS / "verify.sh")], timeout=420, env=env, cwd=str(REPO_ROOT))
    out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).rstrip()
    log("verify.sh output:\n" + out)
    print(out, flush=True)
    if proc.returncode == 0 and "verify: ALL CHECKS PASSED" in out:
        return ("done", "verify.sh: ALL CHECKS PASSED")
    raise PixelError("verify.sh did not pass (exit %s)" % proc.returncode)


# ---------------------------------------------------------------------------
# setup driver
# ---------------------------------------------------------------------------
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
        log("PHASE %s: DONE — %s" % (name, outcome[1]))
        return
    if kind == "skip":
        mark(ctx, name, "skipped", outcome[1])
        log("PHASE %s: SKIPPED — %s" % (name, outcome[1]))
        return
    detail, steps = outcome[1], outcome[2]
    waiting = kind == "waiting"
    mark(ctx, name, "manual", detail[:300])
    if waiting:
        log("PHASE %s: WAITING — %s" % (name, detail))
        print_manual(ctx, name, detail, steps, title=WAITING_TITLE, prompt=WAITING_PROMPT)
    else:
        log("PHASE %s: MANUAL ACTION NEEDED — %s" % (name, detail))
        print_manual(ctx, name, detail, steps)
    unresolved.add(name)
    if ctx.non_interactive:
        log("non-interactive: not prompting for owner action")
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
        log("PHASE %s: postcondition verified after owner action (%s)" % (name, again))
        unresolved.discard(name)
    else:
        log("PHASE %s: still not satisfied after owner action (%s)" % (name, again))


def run_setup_phases(ctx):
    state = ctx.state
    unresolved = set()
    for name in PHASES:
        spec = PHASE_SPECS[name]
        if name == "docker" and ctx.skip_docker:
            mark(ctx, name, "skipped", "skipped by --skip-docker")
            log("PHASE docker: SKIPPED (--skip-docker)")
            continue
        blocked = [d for d in spec["depends"] if d in unresolved]
        if blocked:
            mark(ctx, name, "skipped", "blocked by unresolved phase(s): " + ", ".join(blocked))
            log("PHASE %s: SKIPPED — blocked by %s" % (name, ", ".join(blocked)))
            unresolved.add(name)
            continue
        if not spec.get("always"):
            try:
                ok, detail = spec["check"](ctx)
            except PixelError as exc:
                ok, detail = False, "postcondition check error: %s" % exc
            if ok:
                mark(ctx, name, "done", "postcondition verified, skipped this run (%s)" % detail)
                log("PHASE %s: postcondition already satisfied, skipping (%s)" % (name, detail))
                continue
            log("PHASE %s: postcondition not met (%s) — running" % (name, detail))
        mark(ctx, name, "running", "")
        try:
            outcome = spec["run"](ctx)
        except PixelError as exc:
            msg = str(exc)
            mark(ctx, name, "failed", msg[:300])
            state["last_error"] = ("%s: %s" % (name, msg))[:500]
            save_state(state)
            log("PHASE %s: FAILED — %s" % (name, msg))
            return 1
        apply_outcome(ctx, name, outcome, unresolved)

    manual_left = [n for n in PHASES if state["phases"].get(n, {}).get("status") == "manual"]
    if manual_left:
        log("setup paused: manual phases outstanding: " + ", ".join(manual_left))
        log("rerun to resume: " + ctx.rerun_command())
        return 2
    if state["phases"].get("verify", {}).get("status") != "done":
        log("setup finished but verify did not complete; inspect with: pixner.py status")
        return 1
    log("setup complete: all phases done and verify passed")
    return 0


def cmd_setup(args):
    if args.dry_run:
        return dry_run_setup(args)
    with StateLock():
        log_path = state_dir() / "runs" / (stamp() + ".log")
        log.open(log_path)
        log("pixner setup profile=%s log=%s" % (args.profile, log_path))
        state = load_state()
        phases = state.get("phases") or {}
        all_phases_done = all(
            (phases.get(name) or {}).get("status") == "done" for name in PHASES
        )
        if not all_phases_done:
            log("setup takes roughly 20-30 minutes, most of it waiting on the phone; "
                "it stops and prints exactly what to tap when it needs you")
        state["profile_mode"] = args.profile
        state["last_error"] = None
        ctx = Ctx(args, state, args.profile)
        try:
            rc = run_setup_phases(ctx)
        except PixelError as exc:
            state["last_error"] = str(exc)[:500]
            save_state(state)
            log("FAILED: %s" % exc)
            rc = 1
        finally:
            save_state(state)
            log.close()
        return rc


# ---------------------------------------------------------------------------
# dry-run
# ---------------------------------------------------------------------------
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


def dry_run_setup(args):
    profile = args.profile
    target = "0" if profile == "owner" else "<guest_id>"
    override = args.guest_id if args.guest_id is not None else (os.environ.get("GUEST_ID") or "").strip()
    if profile == "guest" and override:
        target = str(override)
    lines = [
        "[dry-run] pixner setup --profile %s" % profile,
        "[dry-run] no adb/ssh commands are executed; no device state, state file or log file is written",
        "[dry-run] state file (not written): %s" % state_path(),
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


# ---------------------------------------------------------------------------
# verify / status / doctor / deploy commands
# ---------------------------------------------------------------------------
def cmd_verify(args):
    log_path = state_dir() / "runs" / (stamp() + "-verify.log")
    log.open(log_path)
    try:
        env = os.environ.copy()
        env["SSH_PORT"] = str(SSH_PORT)
        try:
            env["ADB"] = find_adb()
        except PixelError:
            pass
        state = None
        try:
            state = load_state()
        except PixelError:
            state = None
        env["SSH_KEY"] = resolve_key_path(state)
        profile = resolve_verify_profile(getattr(args, "profile", None), state)
        gid = args.guest_id
        if gid is None:
            env_gid = (os.environ.get("GUEST_ID") or "").strip()
            if env_gid.isdigit():
                gid = int(env_gid)
        if gid is None and state is not None:
            gid = state.get("guest_id")
        env["PIXNER_PROFILE"] = profile
        if profile == "owner":
            env.pop("GUEST_ID", None)
            env["PIXNER_TARGET_USER"] = "0"
        else:
            if gid is not None:
                env["GUEST_ID"] = str(gid)
                env["PIXNER_TARGET_USER"] = str(gid)
            else:
                env.pop("PIXNER_TARGET_USER", None)
        log("pixner verify profile=%s log=%s" % (profile, log_path))
        proc = run_cmd(["bash", str(SCRIPTS / "verify.sh")], timeout=420, env=env, cwd=str(REPO_ROOT))
        out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).rstrip()
        log("verify.sh output:\n" + out)
        print(out, flush=True)
        ok = proc.returncode == 0 and "verify: ALL CHECKS PASSED" in out
        log("verify: " + ("ALL CHECKS PASSED" if ok else "FAILED"))
        return 0 if ok else 1
    finally:
        log.close()


def cmd_status(args):
    state_error = None
    try:
        state = load_state()
    except PixelError as exc:
        state = None
        state_error = str(exc)
    print("state: %s" % state_path())
    if state is None:
        print("state unreadable: %s" % state_error)
        print("")
        for line in status_next_step(None, state_error):
            print(line)
        return 0
    print("schema: %s  profile_mode: %s  target_user_id: %s  guest_id: %s  key_path: %s" % (
        state.get("schema"), state.get("profile_mode"), state.get("target_user_id"),
        state.get("guest_id"), state.get("key_path")))
    phases = state.get("phases") or {}
    if not phases:
        print("phases: (none recorded yet)")
    order = [n for n in PHASES if n in phases] + [n for n in phases if n not in PHASES]
    for name in order:
        rec = phases.get(name) or {}
        print("  %-22s %-8s attempts=%s  %s  %s" % (
            name, rec.get("status", "?"), rec.get("attempts", 0), rec.get("updated_at") or "-",
            (rec.get("detail") or "")[:140]))
    if state.get("last_error"):
        print("last_error: %s" % state["last_error"])
    if state.get("deploy"):
        dep = state["deploy"]
        print("deploy: name=%s port=%s dir=%s mode=%s container_port=%s updated_at=%s" % (
            dep.get("name"), dep.get("port"), dep.get("dir"), dep.get("mode"),
            dep.get("container_port"), dep.get("updated_at")))
    print("")
    for line in status_next_step(state):
        print(line)
    return 0


def cmd_doctor(args):
    fast = bool(getattr(args, "fast", False))
    out_lines = []
    adb_found = False
    device_ok = False
    ssh_ok = False
    docker_rows = None
    charge_policy = None

    def add(text=""):
        out_lines.append(text)

    add("pixner doctor — %s" % now_iso())
    sp = state_path()
    doctor_state = None
    if sp.exists():
        try:
            st = load_state()
            doctor_state = st
            add("state: %s (schema=%s profile_mode=%s target_user_id=%s guest_id=%s key_path=%s)" % (
                sp, st.get("schema"), st.get("profile_mode"), st.get("target_user_id"),
                st.get("guest_id"), st.get("key_path")))
        except PixelError as exc:
            add("state: %s unreadable (%s)" % (sp, exc))
    else:
        add("state: %s (absent)" % sp)

    adb_path = None
    try:
        adb_path = find_adb()
        adb_found = True
        add("adb: %s" % adb_path)
        ver = run_cmd([adb_path, "version"], timeout=15)
        first = ((ver.stdout or "") + (ver.stderr or "")).strip().splitlines()
        add("adb version: %s" % (first[0] if first else "unknown"))
    except PixelError as exc:
        add("adb: NOT FOUND (%s)" % exc)

    if adb_path:
        adb = Adb(adb_path)
        states, _rc, _err = adb.devices()
        add("devices: count=%d states=%s  (serials intentionally omitted)" % (len(states), ",".join(states) or "none"))
        device_ok = states == ["device"]
        if device_ok and fast:
            # --fast: short adb/battery/device checks only; no ssh/docker work.
            battery = adb.shell("dumpsys", "battery", timeout=15).stdout or ""
            charge_policy = parse_battery(battery).get("policy")
            for line in battery.splitlines():
                if re.search(r"AC powered|USB powered|Wireless powered|status:|level:|Charging state:|Charging policy:", line):
                    add("battery: " + line.strip())
            add("ssh: skipped (--fast)")
            add("docker: skipped (--fast)")
        elif device_ok:
            sdk = (adb.shell("getprop", "ro.build.version.sdk", timeout=15).stdout or "").strip()
            build_id = (adb.shell("getprop", "ro.build.id", timeout=15).stdout or "").strip()
            add("android: sdk=%s build_id=%s" % (sdk or "?", build_id or "?"))
            cur = current_user(adb)
            add("current user: %s" % (cur if cur is not None else "unknown"))
            users = fetch_users(adb)
            for uid in sorted(users):
                rec = users[uid]
                eph = rec.get("ephemeral")
                eph_text = "unknown" if eph is None else ("true" if eph is True else "false")
                add("user %s: name=%r guest=%s ephemeral=%s flags=%r" % (
                    uid, rec.get("name"), rec.get("is_guest"), eph_text, (rec.get("flags") or "")[:60]))
            targets = sorted(set([0] + [uid for uid, rec in users.items() if rec.get("is_guest")]))
            for uid in targets:
                info = dumpsys_pkg_user(adb, uid)
                add("terminal[%s]: installed=%s enabled=%s version=%s package=%s" % (
                    uid, info["installed"], info["enabled"], info["version"] or "unknown", TERMINAL_PKG))
            battery = adb.shell("dumpsys", "battery", timeout=15).stdout or ""
            charge_policy = parse_battery(battery).get("policy")
            for line in battery.splitlines():
                if re.search(r"AC powered|USB powered|Wireless powered|status:|level:|Charging state:|Charging policy:", line):
                    add("battery: " + line.strip())
            forwards = adb.forward_list()
            add("forwards: " + (", ".join("%s->%s" % (l, r) for l, r in forwards) if forwards else "(none)"))
            key = resolve_key_path(doctor_state)
            if not os.path.isfile(key):
                add("ssh: no key at %s (probe skipped)" % key)
            elif not any(l == "tcp:%d" % SSH_PORT for l, _r in forwards):
                add("ssh: no adb forward tcp:%d present — probe skipped (doctor is read-only)" % SSH_PORT)
            else:
                try:
                    ok, detail = ssh_probe(key, timeout=10, allow_reset=False)
                except PixelError as exc:
                    ok, detail = False, str(exc)
                ssh_ok = bool(ok)
                add("ssh: %s — %s" % ("OK" if ok else "FAIL", detail))
                if ok:
                    cfg = sshd_t(key)
                    if cfg is None:
                        add("sshd -T: failed")
                    else:
                        for keyname, _want in SSHD_EXPECTED:
                            match = re.search(r"^%s\s+(\S+)" % keyname, cfg, re.M | re.I)
                            add("sshd -T: %s %s" % (keyname, match.group(1) if match else "?"))
                    dp = ssh_exec(key, "docker ps --format '{{.Names}} | {{.Status}}'", timeout=25)
                    rows = [l.strip() for l in (dp.stdout or "").splitlines() if l.strip()]
                    if dp.returncode == 0:
                        docker_rows = len(rows)
                        add("docker ps: " + ("; ".join(rows) if rows else "(no running containers)"))
                    else:
                        add("docker ps: unavailable (%s)" % ((dp.stderr or "").strip().splitlines() or ["error"])[-1][:120])
        else:
            add("device checks skipped: need exactly one device in state 'device'")

    if fast:
        add(fast_doctor_verdict(adb_found, device_ok))
    else:
        add(doctor_verdict(adb_found, device_ok, ssh_ok, docker_rows, charge_policy))
    text = "\n".join(out_lines) + "\n"
    sys.stdout.write(text)
    sys.stdout.flush()
    if args.out is not None:
        if args.out:
            path = Path(os.path.expanduser(args.out))
            write_private_file(path, text, private_parent=False)
        else:
            path = state_dir() / ("doctor-%s.txt" % stamp())
            write_private_file(path, text, private_parent=True)
        print("doctor: written to %s" % path, file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# deploy
# ---------------------------------------------------------------------------


def _host_http(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=5) as resp:
            return str(resp.status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except Exception:
        return None


def _in_vm_http(key, port):
    proc = ssh_exec(key, 'curl -sS -m 5 -o /dev/null -w "%%{http_code}" http://127.0.0.1:%d/ || true' % port, timeout=20)
    match = re.search(r"(\d{3})\s*$", proc.stdout or "")
    return match.group(1) if match else None


def _deploy_guest_id(adb, state=None):
    if state is None:
        try:
            state = load_state()
        except PixelError:
            state = {}
    gid = (state or {}).get("guest_id")
    if gid is not None:
        try:
            return int(gid)
        except (TypeError, ValueError):
            pass
    env_gid = (os.environ.get("GUEST_ID") or "").strip()
    if env_gid.isdigit():
        return int(env_gid)
    if adb is None:
        return None
    users = fetch_users(adb)
    guests = [uid for uid, rec in users.items() if rec.get("is_guest")]
    return guests[0] if len(guests) == 1 else None


def deploy_target_for(state, adb=None):
    """Derive (profile, target_user) for deploy from state profile_mode/guest_id."""
    profile = profile_mode_for_state(state)
    if profile == "owner":
        return profile, 0
    return profile, _deploy_guest_id(adb, state)


def spool_deploy_tar(src, dest=None):
    """Tar src into a private (0600) temp FILE; return (path, sha256).

    The archive is never held in memory: tar writes the file, and the upload
    streams that file over ssh stdin. The caller deletes it (finally).
    """
    if dest is None:
        fd, dest = tempfile.mkstemp(prefix="pixner-deploy-", suffix=".tar.gz")
        os.close(fd)
    dest = Path(dest)
    _chmod_best_effort(dest, PRIVATE_FILE_MODE)
    tar_env = os.environ.copy()
    tar_env["COPYFILE_DISABLE"] = "1"
    with open(dest, "wb") as fh:
        proc = subprocess.run(deploy_tar_argv(src), stdout=fh, stderr=subprocess.PIPE,
                              timeout=180, env=tar_env)
    _chmod_best_effort(dest, PRIVATE_FILE_MODE)
    if proc.returncode != 0 or dest.stat().st_size == 0:
        tail = (proc.stderr or b"").decode("utf-8", "replace")[-200:]
        raise PixelError("tar failed: %s" % tail)
    return dest, sha256_file(dest)


def ssh_stream_file(key_path, remote_cmd, local_path, timeout=300):
    """Run remote_cmd over ssh with local_path streamed on stdin (file, not RAM)."""
    argv = ssh_base(key_path) + [SSH_TARGET, remote_cmd]
    try:
        with open(local_path, "rb") as fh:
            return subprocess.run(argv, stdin=fh, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, b"", ("timed out after %ss" % timeout).encode())
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(argv, 127, b"", str(exc).encode())


def _validate_deploy_args(args):
    """Local-only validation (no device/ssh access), so bad input fails fast."""
    src = Path(os.path.expanduser(args.dir)).resolve()
    if not src.is_dir():
        raise PixelError("--dir %s is not a directory" % src)
    compose = None
    for candidate in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        if (src / candidate).is_file():
            compose = candidate
            break
    has_dockerfile = (src / "Dockerfile").is_file()
    if not compose and not has_dockerfile:
        raise PixelError("--dir %s has neither docker-compose.yml nor Dockerfile" % src)
    check_files = ([compose] if compose else []) + (["Dockerfile"] if has_dockerfile else [])
    port = int(args.port)
    if not (1024 <= port <= 65535):
        raise PixelError("--port %d invalid: Terminal Port control rejects ports below 1024 (and >65535)" % port)
    env_problem = check_env_dockerignore(src, (src / ".env").is_file())
    if env_problem:
        raise PixelError(env_problem)
    if not compose and args.container_port is None:
        raise PixelError("no docker-compose.yml in --dir: --container-port is required to publish <port>:<container-port>")
    cport = int(args.container_port) if args.container_port is not None else None
    if cport is not None and not (1 <= cport <= 65535):
        raise PixelError("--container-port %d out of range" % cport)
    name = args.name or src.name
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,40}", name):
        raise PixelError("deploy name %r invalid: use lowercase letters, digits, '_', '.', '-' (max 41 chars)" % name)
    return src, compose, check_files, port, cport, name


def _app_preflight(args, name, verb, rerun):
    """Shared preflight for deploy/rollback/remove.

    Returns (key, state, profile, target, adb), or None after printing OWNER
    ACTION steps when the phone is in the wrong foreground profile (the caller
    returns exit 2). Raises PixelError for hard failures.
    """
    adb = Adb(find_adb())
    states, _rc, _err = adb.devices()
    if states != ["device"]:
        raise PixelError("%s preflight: need exactly one adb device in state 'device' (count=%d states=%s); plug in/unlock the phone and rerun" % (
            verb, len(states), ",".join(states) or "none"))
    try:
        state = load_state()
    except PixelError:
        state = new_state()
    profile, target = deploy_target_for(state, adb)
    if target is None:
        raise PixelError(
            "%s preflight: could not determine the target user (no state guest_id, no GUEST_ID, no single Guest profile); "
            "run setup or pass GUEST_ID=<n>" % verb
        )
    fg_ok, fg_detail = require_foreground_user(adb, target)
    if not fg_ok:
        ctx = Ctx(args, state, profile)
        print_manual(ctx, "%s-foreground" % verb, fg_detail,
                     profile_switch_steps(profile) + ["Then rerun: " + rerun],
                     rerun=rerun)
        return None
    key = resolve_key_path(state)
    if not os.path.isfile(key):
        raise PixelError("%s preflight: ssh key %s not found — run setup first (python3 scripts/pixner.py setup --profile %s)" % (verb, key, profile))
    if not adb.ensure_forward(SSH_PORT):
        raise PixelError("%s preflight: adb forward tcp:%d failed (stale forward? adb forward --remove tcp:%d)" % (verb, SSH_PORT, SSH_PORT))
    ok, detail = ssh_probe(key)
    if not ok:
        raise PixelError("%s preflight: SSH failed (%s); open Terminal in the %s, confirm Port control 8022, then rerun (or run verify)" % (verb, detail, profile_label(profile)))
    return key, state, profile, target, adb


def _deploy_cleanup_staging(key, staging):
    """Best-effort remove of a staging dir (never touches the live app dir)."""
    try:
        ssh_exec(key, deploy_cleanup_cmd(staging), timeout=30)
    except PixelError:
        pass


def _deploy_locked(args):
    src, compose, check_files, port, cport, name = _validate_deploy_args(args)

    deploy_rerun = "python3 scripts/pixner.py deploy --dir %s --port %d" % (args.dir, args.port)
    pre = _app_preflight(args, name, "deploy", deploy_rerun)
    if pre is None:
        return 2
    key, state, profile, target, adb = pre

    token = deploy_token()
    staging = deploy_staging_name(name, token)
    stage_dir = deploy_stage_dir(name, token)
    live_remote = "~/apps/%s" % name
    live_dir = "$HOME/apps/%s" % name
    ts = stamp()
    local_env = src / ".env"
    has_env = local_env.is_file()
    job = "deploy-" + name
    tar_path = None
    staging_pending = True
    moved = False
    prev_kept = None
    image = None
    project = None
    mode = None

    def fail_staging(message):
        nonlocal staging_pending
        _deploy_cleanup_staging(key, staging)
        staging_pending = False
        raise PixelError(message)

    try:
        # 1. spool the source tree to a private temp FILE (never held in RAM)
        tar_path, local_digest = spool_deploy_tar(src)

        # 2. stream the tar from that file into a NEW staging dir; verify sha256
        ssh_exec(key, "true", timeout=20)  # primes known_hosts (host-key mismatch fails closed)
        up = ssh_stream_file(key, deploy_upload_cmd(staging), tar_path, timeout=300)
        up_err = (up.stderr or b"").decode("utf-8", "replace").strip()[-200:]
        if up.returncode != 0:
            fail_staging(
                "uploading the source tree to staging failed: %s — the current deployment at %s was not touched; staging cleaned"
                % (up_err, live_remote))
        remote_digest = parse_digest((up.stdout or b"").decode("utf-8", "replace"))
        if remote_digest != local_digest:
            fail_staging(
                "sha256 mismatch for the uploaded archive (local %s, remote %s) — the current deployment at %s was not touched; staging cleaned"
                % (local_digest[:12], (remote_digest or "missing")[:12], live_remote))
        log("deploy: uploaded tar to staging %s; sha256 verified (%s...)" % (staging, local_digest[:12]))

        # 3. extract in staging and verify the build files there
        ex = ssh_exec(key, deploy_extract_cmd(staging), timeout=240)
        if ex.returncode != 0:
            fail_staging(
                "extracting the source tree in staging failed: %s — the current deployment at %s was not touched; staging cleaned"
                % ((ex.stderr or "").strip()[-200:], live_remote))
        local_hashes = {f: sha256_file(src / f) for f in check_files}
        remote = ssh_exec(key, 'cd "%s" && sha256sum %s' % (stage_dir, " ".join(shlex.quote(f) for f in check_files)), timeout=30)
        if remote.returncode != 0:
            fail_staging(
                "remote sha256sum in staging failed: %s — the current deployment at %s was not touched; staging cleaned"
                % ((remote.stderr or "").strip()[-200:], live_remote))
        remote_hashes = {}
        for line in (remote.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                remote_hashes[parts[1].lstrip("*")] = parts[0]
        for fname, digest in local_hashes.items():
            if remote_hashes.get(fname) != digest:
                fail_staging(
                    "sha256 mismatch for %s in staging (local %s, remote %s) — the current deployment at %s was not touched; staging cleaned"
                    % (fname, digest[:12], (remote_hashes.get(fname) or "missing")[:12], live_remote))

        # 4. .env: copy into staging, chmod 600 + verify there (mode carries on mv)
        if has_env:
            if not scp_to(key, local_env, "%s/.env" % stage_dir):
                fail_staging(
                    "could not copy .env to the VM staging dir (its values were never read or printed) — the current deployment at %s was not touched; staging cleaned"
                    % live_remote)
            mode_proc = ssh_exec(key, deploy_env_chmod_cmd(name, stage_dir), timeout=30)
            if not env_mode_ok(mode_proc.returncode, mode_proc.stdout):
                fail_staging(
                    "could not set/verify .env permissions in staging (expected mode 600, chmod+stat exit %s, got %r); "
                    "refusing to continue — its values were never read or printed; the current deployment at %s was not touched; staging cleaned"
                    % (mode_proc.returncode, env_mode_from_stat(mode_proc.stdout) or "no mode output", live_remote))
            log("deploy: transferred .env to staging and verified mode 600 (contents not inspected/printed)")
            env_note = "transferred .env to staging, mode 600 verified there (carried into ~/apps/%s; values not inspected)" % name
        else:
            env_note = "no .env in source dir; no env values invented"
            print("deploy: no .env found in %s — nothing was invented on the VM." % src)
            if (src / ".env.example").is_file():
                print("  If the app needs values, create %s from .env.example on the host, fill it in, then:" % local_env)
            else:
                print("  If the app needs values, create %s on the host, then:" % local_env)
            print("  scp -P %d -i %s %s droid@127.0.0.1:%s/.env" % (SSH_PORT, key, local_env, live_remote))

        # 5. build in staging: a failure here leaves the current deployment untouched
        if compose:
            mode = "compose"
            project = compose_project(name)
            build_script = compose_build_script(project, stage_dir)
            build_label = "docker compose -p %s build" % project
        else:
            mode = "dockerfile"
            image = "pixner/%s:%s" % (name, token)
            build_script = bare_docker_build_script(image, stage_dir)
            build_label = "docker build -t %s" % image
        res = remote_long_run(
            key, job, build_script, timeout=DEPLOY_TIMEOUT,
            progress=heartbeat_progress(deploy_label(name)),
        )
        tail = (res.get("log") or "").strip()
        log("deploy: %s (staging) output (tail):\n%s" % (build_label, "\n".join(tail.splitlines()[-20:])))
        if res.get("timed_out"):
            staging_pending = False  # left in place: the remote job may still be writing
            raise PixelError(
                remote_timeout_error(res, build_label, job, DEPLOY_TIMEOUT, key)
                + " Staging dir ~/apps/%s was left in place (the build may still be running); the current deployment at %s was not touched."
                % (staging, live_remote))
        if res.get("rc") != 0:
            fail_staging(
                "%s failed in staging (exit %s): %s — the current deployment at %s was not touched; staging cleaned"
                % (build_label, res.get("rc"), tail[-300:], live_remote))

        # 6. swap: current -> .prev-<ts>, staging -> live (moves inside ~/apps)
        swap = ssh_exec(key, deploy_swap_cmd(name, staging, ts), timeout=60)
        if swap.returncode != 0:
            raise PixelError(
                "swap into %s failed: %s — inspect ~/apps on the VM (the previous dir, if moved, is ~/apps/%s)"
                % (live_remote, (swap.stderr or "").strip()[-200:], deploy_prev_name(name, ts)))
        moved, prev_kept = parse_swap_output(swap.stdout)
        if moved and not prev_kept:
            prev_kept = deploy_prev_name(name, ts)
        staging_pending = False  # staging was moved to the live dir

        # 7. start from the new dir (the image was already built in staging)
        if compose:
            start_script = compose_up_script(project, live_dir)
            started_note = "docker compose -p %s up -d --no-build" % project
        else:
            start_script = bare_docker_run_script(name, image, port, cport, has_env)
            started_note = "docker run -d --restart unless-stopped from %s" % image
        sres = remote_long_run(
            key, job, start_script, timeout=DEPLOY_TIMEOUT,
            progress=heartbeat_progress(deploy_label(name)),
        )
        stail = (sres.get("log") or "").strip()
        log("deploy: %s output (tail):\n%s" % (started_note, "\n".join(stail.splitlines()[-20:])))
        rollback_hint = ""
        if moved:
            rollback_hint = " Previous version is at ~/apps/%s; roll back with: python3 scripts/pixner.py rollback --name %s" % (prev_kept, name)
        if sres.get("timed_out"):
            raise PixelError(remote_timeout_error(sres, started_note, job, DEPLOY_TIMEOUT, key) + rollback_hint)
        if sres.get("rc") != 0:
            raise PixelError("starting from ~/apps/%s failed (exit %s): %s.%s" % (
                name, sres.get("rc"), stail[-300:], rollback_hint))
    finally:
        if tar_path is not None:
            try:
                os.unlink(str(tar_path))
            except OSError:
                pass
        if staging_pending:
            _deploy_cleanup_staging(key, staging)

    # 8. adb forward for the app port
    if not adb.ensure_forward(port):
        raise PixelError("adb forward tcp:%d tcp:%d failed (stale forward? adb forward --remove tcp:%d)" % (port, port, port))

    # 9. Port control (best effort via ui-tap, otherwise exact owner steps)
    manual_port_steps = [
        "On the phone in the %s: Terminal app -> gear (Settings) -> Security -> Port control." % profile_label(profile),
        "Add port %d and make sure it is toggled ON (leave 8022 as is; ports below 1024 are rejected)." % port,
        "Then check from the host: curl -sS -m 5 http://127.0.0.1:%d/" % port,
    ]
    port_ui_note = ""
    if args.skip_port_control_ui:
        port_ui_note = "skipped (--skip-port-control-ui)"
    else:
        try:
            _ensure_port(adb.path, target, port)
            port_ui_note = "ok (saved Port control entry verified)"
        except (UiStepError, PixelError) as exc:
            port_ui_note = "UI flow did not complete: %s" % exc

    # 10. health: in-VM curl (retry up to 20s), then host curl (retry up to 30s)
    in_vm = None
    vm_deadline = time.time() + 20
    while True:
        in_vm = _in_vm_http(key, port)
        if in_vm is not None or time.time() >= vm_deadline:
            break
        time.sleep(2)
    host_code = None
    deadline = time.time() + 30
    while True:
        host_code = _host_http(port)
        if host_code is not None or time.time() >= deadline:
            break
        time.sleep(2)

    evidence = [
        "deploy: name=%s dir=%s mode=%s port=%d%s" % (name, src.name, mode, port, (" container_port=%d" % cport) if cport is not None else ""),
        "deploy: staged in ~/apps/%s (tar uploaded, archive sha256 verified), extracted; sha256 verified for %s" % (staging, ", ".join(check_files)),
        "deploy: .env: %s" % env_note,
        "deploy: built: %s" % build_label,
        "deploy: swapped into ~/apps/%s%s" % (
            name, ("; previous version kept at ~/apps/%s" % prev_kept) if moved else " (first deploy; no previous version kept)"),
        "deploy: started (%s)" % started_note,
        "deploy: adb forward tcp:%d -> tcp:%d active" % (port, port),
        "deploy: port control: %s" % port_ui_note,
        "deploy: in-VM curl http://127.0.0.1:%d/ -> %s" % (port, in_vm or "no response"),
        "deploy: host curl http://127.0.0.1:%d/ -> %s" % (port, host_code or "no response"),
    ]
    if moved:
        evidence.append(
            "deploy: rollback: python3 scripts/pixner.py rollback --name %s (swaps back to the previous version now kept at ~/apps/%s)"
            % (name, prev_kept))
    else:
        evidence.append("deploy: no previous version yet — rollback becomes available after the next deploy")
    evidence.append(
        "deploy: remove: python3 scripts/pixner.py remove --name %s (stops/removes the containers; keeps ~/apps/%s and any .prev-* dir)"
        % (name, name))
    for line in evidence:
        log(line)
        print(line, flush=True)

    state = load_state()
    record = {
        "name": name,
        "port": port,
        "dir": src.name,
        "mode": mode,
        "container_port": cport,
        "image": image,
        "updated_at": now_iso(),
    }
    apps = dict(state.get("app_deploys") or {})
    entry = dict(apps.get(name) or {})
    old = entry.get("current")
    if old is None and (state.get("deploy") or {}).get("name") == name:
        old = dict(state["deploy"])
    entry["current"] = record
    if moved:
        entry["prev"] = dict(old) if old else {
            "name": name, "mode": mode, "port": port, "container_port": cport, "image": None,
        }
    else:
        entry["prev"] = None
    apps[name] = entry
    state["app_deploys"] = apps
    state["deploy"] = record
    save_state(state)

    if in_vm is None:
        log("deploy: FAILED — the app is not answering inside the VM (container exited? check: ssh -p %d -i %s %s 'docker ps -a; docker logs --tail 30 %s')" % (
            SSH_PORT, key, SSH_TARGET, name))
        return 1
    if host_code is None:
        print("", flush=True)
        print_manual(Ctx(args, state, profile), "deploy-port-control-%d" % port,
                     "port %d is serving inside the VM but not reachable from the host (Port control)" % port,
                     manual_port_steps,
                     rerun="python3 scripts/pixner.py deploy --dir %s --port %d  (or just curl http://127.0.0.1:%d/)" % (args.dir, port, port))
        return 2
    return 0


def _restart_note(name, plan):
    if plan["mode"] == "compose":
        return "docker compose -p %s up -d --no-build" % compose_project(name)
    return "docker run -d --restart unless-stopped from %s" % (plan.get("image") or ("pixner/%s" % name))


def _app_has_compose(key, name):
    probe = ('cd "$HOME/apps/%s" 2>/dev/null && '
             "for f in docker-compose.yml docker-compose.yaml compose.yml compose.yaml; do "
             '[ -f "$f" ] && { echo yes; exit 0; }; done; true' % name)
    proc = ssh_exec(key, probe, timeout=30)
    return "yes" in (proc.stdout or "")


def _rollback_locked(args):
    name = _validate_app_name(args.name)
    rerun = "python3 scripts/pixner.py rollback --name %s" % name
    pre = _app_preflight(args, name, "rollback", rerun)
    if pre is None:
        return 2
    key, state, profile, target, adb = pre

    listing = ssh_exec(key, 'ls -1d "$HOME/apps/%s".prev-* 2>/dev/null || true' % name, timeout=30)
    prevs = parse_prev_dirs(listing.stdout, name)
    if not prevs:
        raise PixelError(
            "rollback: no previous version to roll back to for app %r (~/apps/%s.prev-* does not exist; deploy twice to create one)"
            % (name, name))
    prev_base = prevs[-1]
    ts = stamp()
    res = ssh_exec(key, rollback_swap_cmd(name, prev_base, ts), timeout=60)
    if res.returncode == 3 or "no previous version to roll back to" in (res.stderr or ""):
        raise PixelError("rollback: no previous version to roll back to for app %r (it was already moved)" % name)
    if res.returncode != 0:
        raise PixelError("rollback: swapping ~/apps/%s back into ~/apps/%s failed: %s" % (
            prev_base, name, (res.stderr or "").strip()[-200:]))
    aside = deploy_prev_name(name, ts)
    aside_kept = "moved=1" in (res.stdout or "")
    if aside_kept:
        log("rollback: restored ~/apps/%s -> ~/apps/%s; current kept at ~/apps/%s" % (prev_base, name, aside))
    else:
        log("rollback: restored ~/apps/%s -> ~/apps/%s (no live dir existed to keep aside)" % (prev_base, name))

    has_compose = _app_has_compose(key, name)
    env_proc = ssh_exec(key, 'test -f "$HOME/apps/%s/.env" && echo yes || echo no' % name, timeout=20)
    has_env = "yes" in (env_proc.stdout or "")
    apps = dict(state.get("app_deploys") or {})
    entry = dict(apps.get(name) or {})
    cur_rec = entry.get("current")
    if cur_rec is None and (state.get("deploy") or {}).get("name") == name:
        cur_rec = dict(state["deploy"])
    prev_rec = entry.get("prev")
    plan = rollback_plan(prev_rec, cur_rec, has_compose, name)

    job = "deploy-" + name
    script = rollback_restart_script(name, plan, has_env)
    rres = remote_long_run(
        key, job, script, timeout=DEPLOY_TIMEOUT,
        progress=heartbeat_progress("rolling back %s" % name),
    )
    tail = (rres.get("log") or "").strip()
    log("rollback: restart output (tail):\n" + "\n".join(tail.splitlines()[-20:]))
    if rres.get("timed_out"):
        raise PixelError(remote_timeout_error(rres, "rollback restart", job, DEPLOY_TIMEOUT, key))
    if rres.get("rc") != 0:
        raise PixelError("rollback: restarting ~/apps/%s failed (exit %s): %s" % (name, rres.get("rc"), tail[-300:]))

    if not adb.ensure_forward(plan["port"]):
        raise PixelError("rollback: adb forward tcp:%d failed (stale forward? adb forward --remove tcp:%d)" % (plan["port"], plan["port"]))
    in_vm = None
    deadline = time.time() + 15
    while True:
        in_vm = _in_vm_http(key, plan["port"])
        if in_vm is not None or time.time() >= deadline:
            break
        time.sleep(2)
    if in_vm is None:
        raise PixelError(
            "rollback: restored ~/apps/%s and restarted it, but the app does not answer inside the VM on port %d (check: ssh -p %d -i %s %s 'docker ps -a')"
            % (name, plan["port"], SSH_PORT, key, SSH_TARGET))

    restored = dict(prev_rec or {})
    restored.update({
        "name": name,
        "port": plan["port"],
        "mode": plan["mode"],
        "container_port": plan["cport"],
        "image": plan["image"],
        "updated_at": now_iso(),
    })
    if not restored.get("dir"):
        restored["dir"] = name
    entry["current"] = restored
    entry["prev"] = dict(cur_rec) if (aside_kept and cur_rec) else None
    apps[name] = entry
    state["app_deploys"] = apps
    state["deploy"] = restored
    save_state(state)

    evidence = [
        "rollback: restored ~/apps/%s -> ~/apps/%s (mode=%s port=%d)" % (prev_base, name, plan["mode"], plan["port"]),
        ("rollback: the version that was live is kept at ~/apps/%s" % aside) if aside_kept
        else "rollback: no live dir existed to keep aside",
        "rollback: started (%s)" % _restart_note(name, plan),
        "rollback: adb forward tcp:%d -> tcp:%d active" % (plan["port"], plan["port"]),
        "rollback: in-VM curl http://127.0.0.1:%d/ -> %s" % (plan["port"], in_vm),
    ]
    if aside_kept:
        evidence.append(
            "rollback: rollback again (back to the version just replaced): python3 scripts/pixner.py rollback --name %s" % name)
    evidence.append("rollback: remove: python3 scripts/pixner.py remove --name %s" % name)
    for line in evidence:
        log(line)
        print(line, flush=True)
    return 0


def _remove_locked(args):
    name = _validate_app_name(args.name)
    rerun = "python3 scripts/pixner.py remove --name %s" % name
    pre = _app_preflight(args, name, "remove", rerun)
    if pre is None:
        return 2
    key, state, profile, target, adb = pre
    apps = state.get("app_deploys") or {}
    entry = apps.get(name) or {}
    cur = entry.get("current")
    if cur is None and (state.get("deploy") or {}).get("name") == name:
        cur = state["deploy"]
    mode = (cur or {}).get("mode")
    if mode not in ("compose", "dockerfile"):
        mode = "compose" if _app_has_compose(key, name) else "dockerfile"
    res = ssh_exec(key, remove_script(name, mode), timeout=120)
    if res.returncode != 0:
        raise PixelError("remove: failed to stop/remove the containers for %r: %s" % (
            name, ((res.stderr or res.stdout or "").strip()[-200:])))
    evidence = [
        "remove: stopped and removed the running container(s) for %s (mode=%s)" % (name, mode),
        "remove: nothing was rolled back; ~/apps/%s and any ~/apps/%s.prev-* directories (and .env) were left in place"
        % (name, name),
        "remove: to deploy again: python3 scripts/pixner.py deploy --dir <local-dir> --port <port> --name %s" % name,
    ]
    for line in evidence:
        log(line)
        print(line, flush=True)
    return 0


def cmd_deploy(args):
    with StateLock():
        log_path = state_dir() / "runs" / (stamp() + "-deploy.log")
        log.open(log_path)
        log("pixner deploy dir=%s port=%s log=%s" % (args.dir, args.port, log_path))
        try:
            return _deploy_locked(args)
        except PixelError as exc:
            try:
                state = load_state()
                state["last_error"] = ("deploy: %s" % exc)[:500]
                save_state(state)
            except Exception:
                pass
            log("deploy FAILED: %s" % exc)
            return 1
        finally:
            log.close()


def _cmd_app_simple(args, verb, fn, detail):
    with StateLock():
        log_path = state_dir() / "runs" / (stamp() + "-%s.log" % verb)
        log.open(log_path)
        log("pixner %s %s log=%s" % (verb, detail, log_path))
        try:
            return fn(args)
        except PixelError as exc:
            try:
                state = load_state()
                state["last_error"] = ("%s: %s" % (verb, exc))[:500]
                save_state(state)
            except Exception:
                pass
            log("%s FAILED: %s" % (verb, exc))
            return 1
        finally:
            log.close()


def cmd_rollback(args):
    return _cmd_app_simple(args, "rollback", _rollback_locked, "name=%s" % args.name)


def cmd_remove(args):
    return _cmd_app_simple(args, "remove", _remove_locked, "name=%s" % args.name)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(
        prog="pixner.py",
        description="Resumable orchestrator for turning a Pixel Android Linux Terminal into a Docker server.",
        epilog="Exit codes: 0 done, 2 manual action needed, 1 failure. Run from the repo root: python3 scripts/pixner.py <cmd>.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    setup = sub.add_parser("setup", help="resumable, postcondition-checked bring-up")
    setup.add_argument("--profile", choices=("guest", "owner"), default="guest",
                       help="guest (default): server in the Guest profile; owner: target user 0 only")
    setup.add_argument("--guest-id", type=int, default=None, help="explicit guest user id (validated against live user types)")
    setup.add_argument("--skip-ui", action="store_true", help="skip UI automation (settings/consent become owner steps)")
    setup.add_argument("--skip-docker", action="store_true", help="skip the docker phase")
    setup.add_argument("--dry-run", action="store_true", help="print the planned phases/commands; touches nothing")
    setup.add_argument("--non-interactive", action="store_true", help="never prompt; manual phases fail closed (exit 2)")
    setup.add_argument("--ui-timeout", type=float, default=120.0,
                       help="seconds to wait for first-launch consent UI to appear (default 120; does not cover the download)")
    setup.add_argument("--download-wait", type=float, default=DEFAULT_DOWNLOAD_WAIT,
                       help="seconds to keep polling for the droid@ prompt after the Install consent tap (default 600)")
    setup.set_defaults(func=cmd_setup)

    verify = sub.add_parser("verify", help="delegate to scripts/verify.sh with profile/target env")
    verify.add_argument("--profile", choices=("guest", "owner"), default=None,
                        help="profile to verify (default: inferred from state profile_mode, else guest)")
    verify.add_argument("--guest-id", type=int, default=None)
    verify.set_defaults(func=cmd_verify)

    doctor = sub.add_parser("doctor", help="read-only diagnostic bundle (no serials) to stdout and optionally a file")
    doctor.add_argument("--out", nargs="?", const="", default=None, metavar="FILE",
                        help="also write the bundle to FILE (default: <state dir>/doctor-<ts>.txt)")
    doctor.add_argument("--fast", action="store_true",
                        help="short adb/battery/device checks only; the ssh and docker sections are skipped")
    doctor.set_defaults(func=cmd_doctor)

    deploy = sub.add_parser("deploy", help="sync a directory over SSH, build/start it, forward its port, health-check")
    deploy.add_argument("--dir", required=True, help="local directory with docker-compose.yml or Dockerfile")
    deploy.add_argument("--port", type=int, required=True, help="VM/host-forwarded port (>=1024), e.g. 8023")
    deploy.add_argument("--name", default=None, help="app name (default: directory basename)")
    deploy.add_argument("--container-port", type=int, default=None, help="required with a bare Dockerfile (maps <port>:<container-port>)")
    deploy.add_argument("--skip-port-control-ui", action="store_true", help="do not try the Port control UI flow; print owner steps instead")
    deploy.set_defaults(func=cmd_deploy)

    rollback = sub.add_parser("rollback", help="restore the previous version of a deployed app (newest ~/apps/<name>.prev-*) and restart it")
    rollback.add_argument("--name", required=True, help="app name (as used with deploy --name / the default directory basename)")
    rollback.set_defaults(func=cmd_rollback)

    remove = sub.add_parser("remove", help="stop and remove the running containers for a deployed app (keeps app dirs and .env)")
    remove.add_argument("--name", required=True, help="app name (as used with deploy --name / the default directory basename)")
    remove.set_defaults(func=cmd_remove)

    status = sub.add_parser("status", help="print the state.json summary")
    status.set_defaults(func=cmd_status)
    return parser


def main(argv=None):
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (args.cmd == "setup" and getattr(args, "dry_run", False)):
        harden_state_tree(state_dir())
    try:
        return int(args.func(args) or 0)
    except PixelError as exc:
        print("pixner: %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("pixner: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
