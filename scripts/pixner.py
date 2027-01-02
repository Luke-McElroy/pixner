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

Phase B: this file is the composition root + temporary compatibility shim.
The implementation lives in pixner_app.{connect,domain,infrastructure,application};
every moved name is re-exported here so existing callers/tests keep working.
Presentation (argparse) extraction is Lane C.

Stdlib only; Python >= 3.9.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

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
    DEFAULT_ACTIVITY,
    EPHEMERAL_FALSE_RE,
    EPHEMERAL_TRUE_RE,
    PERSISTENCE_SERVICES_CMD,
    SERVICE_UNITS,
    SSHD_EXPECTED,
    TERMINAL_PKG,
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
    CONSENT_NEEDLES,
    FORBIDDEN_TAP_WORDS,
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
    _ui_text,
    _ui_tree_maps,
    settings_state_from_xml,
    settings_state_ok,
)
from pixner_app.infrastructure import adb as _infra_adb  # noqa: E402
from pixner_app.infrastructure import process as _infra_process  # noqa: E402
from pixner_app.infrastructure import ssh as _infra_ssh  # noqa: E402
from pixner_app.infrastructure import state as _infra_state  # noqa: E402
from pixner_app.infrastructure import ui as _infra_ui  # noqa: E402
from pixner_app.infrastructure.adb import (  # noqa: E402
    Adb,
    find_adb,
    forward_present,
)
from pixner_app.infrastructure.process import run_cmd  # noqa: E402
from pixner_app.infrastructure.ssh import (  # noqa: E402
    HOST_KEY_RECOVERY_COMMAND,
    KEYONLY_CONF,
    REMOTE_LAUNCHED_MARK,
    REMOTE_LOCKED_MARK,
    _RUN_TOKEN_COUNTER,
    _host_key_mismatch,
    _poll_remote_job,
    _remote_launch_command,
    _remote_run_token,
    _remote_runner_script,
    already_running_message,
    apply_keyonly,
    deploy_label,
    ensure_keypair,
    format_budget,
    format_elapsed,
    heartbeat_line,
    heartbeat_progress,
    heartbeat_started,
    host_key_mismatch_message,
    remote_long_run,
    remote_timeout_error,
    resolve_key_path,
    scp_to,
    ssh_base,
    ssh_exec,
    ssh_probe,
    ssh_stream_file,
    sshd_t,
    timeout_check_hint,
)
from pixner_app.infrastructure.state import (  # noqa: E402
    SCHEMA,
    StateLock,
    load_state,
    new_state,
    save_state,
    state_path,
)
from pixner_app.infrastructure.ui import (  # noqa: E402
    keyboard_up,
    send_line,
    ui_dump_xml,
    ui_find,
    ui_tap,
    uitap_run,
)
from pixner_app.application import deploy as _app_deploy_mod  # noqa: E402
from pixner_app.application import diagnostics as _app_diag_mod  # noqa: E402
from pixner_app.application import setup as _app_setup_mod  # noqa: E402
from pixner_app.application import terminal_ui as _app_terminal_ui_mod  # noqa: E402
from pixner_app.application.device import (  # noqa: E402
    current_user,
    dumpsys_pkg_user,
    fetch_users,
    require_foreground_user,
    terminal_present,
)
from pixner_app.application.terminal_ui import (  # noqa: E402
    _dismiss_dialogs,
    _ensure_port,
    _find_consent_tap,
    _open_terminal_settings,
    _pick_memory_option,
    _pick_unique_index,
    _read_settings_state,
    _set_keep_awake,
    _set_memory,
    _tap_contains,
)
from pixner_app.application.setup import (  # noqa: E402
    BOOTSTRAP_LABEL,
    BOOTSTRAP_TIMEOUT,
    DEFAULT_DOWNLOAD_WAIT,
    DEPLOY_TIMEOUT,
    DIAGNOSE_LABEL,
    DIAGNOSE_TIMEOUT,
    DOWNLOAD_WAIT_STEPS,
    DRY_PLAN,
    INSTALL_LABEL,
    INSTALL_TIMEOUT,
    MANUAL_PROMPT,
    MANUAL_TITLE,
    PHASE_SPECS,
    WAITING_PROMPT,
    WAITING_TITLE,
    _SENTINEL_COUNTER,
    _bootstrap_remote,
    _charge_targets,
    _charge_users_ok,
    _ensure_keyonly,
    _pending_mutations,
    _typed_bootstrap,
    _typed_manual_lines,
    apply_outcome,
    check_charge_limit,
    check_docker,
    check_persistence,
    check_profile_resolve,
    check_ssh_key,
    check_terminal_enable,
    check_terminal_launch,
    check_terminal_settings,
    check_vm_bootstrap,
    mark,
    new_sentinel_token,
    preflight_check,
    print_manual,
    ram_manual_steps,
    run_charge_limit,
    run_docker,
    run_persistence,
    run_preflight,
    run_profile_resolve,
    run_setup_phases,
    run_ssh_key,
    run_terminal_enable,
    run_terminal_launch,
    run_terminal_settings,
    run_verify,
    run_vm_bootstrap,
    sentinel_from_nodes,
)
from pixner_app.application.setup import Ctx as _AppCtx  # noqa: E402
from pixner_app.application.setup import (  # noqa: E402
    cmd_setup as _app_cmd_setup,
    dry_run_setup as _app_dry_run_setup,
    vm_ram_ok as _app_vm_ram_ok,
)
from pixner_app.application.diagnostics import (  # noqa: E402
    cmd_doctor as _app_cmd_doctor,
    cmd_status as _app_cmd_status,
    cmd_verify as _app_cmd_verify,
)
from pixner_app.application.deploy import (  # noqa: E402
    _app_has_compose as _app_has_compose_impl,
    _app_preflight as _app_preflight_impl,
    _cmd_app_simple as _app_cmd_app_simple_impl,
    _deploy_cleanup_staging as _app_deploy_cleanup_staging_impl,
    _deploy_guest_id as _app_deploy_guest_id_impl,
    _deploy_locked as _app_deploy_locked_impl,
    _host_http,
    _in_vm_http as _app_in_vm_http_impl,
    _remove_locked as _app_remove_locked_impl,
    _restart_note,
    _rollback_locked as _app_rollback_locked_impl,
    _validate_deploy_args,
    cmd_deploy as _app_cmd_deploy_impl,
    cmd_remove as _app_cmd_remove_impl,
    cmd_rollback as _app_cmd_rollback_impl,
    deploy_target_for as _app_deploy_target_for_impl,
    spool_deploy_tar,
)


# ---------------------------------------------------------------------------
# logging (presentation-owned; injected into the ssh infrastructure as a hook)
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


class _LogPort:
    """Dynamic log port: forwards to the module-global log (patch-friendly)."""

    def __call__(self, msg):
        return log(msg)

    def __getattr__(self, name):
        return getattr(log, name)


_LOG_PORT = _LogPort()
_infra_ssh.log = _LOG_PORT


def _process_run_cmd(*args, **kwargs):
    return _infra_process.run_cmd(*args, **kwargs)


# Infrastructure modules stay connect-only; the composition root injects the
# process runner (same pattern as the logger hook).
_infra_adb.run_cmd = _process_run_cmd
_infra_ssh.run_cmd = _process_run_cmd
_infra_ui.run_cmd = _process_run_cmd

_PORTS = SimpleNamespace(
    adb=_infra_adb,
    process=_infra_process,
    ssh=_infra_ssh,
    state=_infra_state,
    ui=_infra_ui,
    log=_LOG_PORT,
)


# ---------------------------------------------------------------------------
# compatibility wrapper functions (public shim surface)
# ---------------------------------------------------------------------------
def state_dir():
    # Shared resolution in pixner_common: PIXNER_STATE_DIR is primary,
    # PIXEL_VPS_STATE_DIR is a legacy alias, and an existing pre-rename
    # ~/.local/state/pixel-vps/state.json is reused until the new dir has one.
    return pixner_common.state_dir()


def offline_mode():
    # Shared in pixner_common: PIXNER_OFFLINE primary, PIXEL_VPS_OFFLINE alias.
    return pixner_common.offline_mode()


class Ctx(_AppCtx):
    """Composition-root Ctx: wires the application Ctx to concrete ports."""

    def __init__(self, args, state, profile):
        super().__init__(args, state, profile, ports=_PORTS)


def vm_ram_ok(key, timeout=20):
    return _app_vm_ram_ok(key, timeout=timeout, ssh=_infra_ssh)


def _in_vm_http(key, port):
    return _app_in_vm_http_impl(key, port, ssh=_infra_ssh)


def _app_has_compose(key, name):
    return _app_has_compose_impl(key, name, _infra_ssh)


def _deploy_guest_id(adb, state=None):
    return _app_deploy_guest_id_impl(adb, state, deps=_PORTS)


def deploy_target_for(state, adb=None):
    return _app_deploy_target_for_impl(state, adb, deps=_PORTS)


def _app_preflight(args, name, verb, rerun):
    return _app_preflight_impl(args, name, verb, rerun, _PORTS)


def _deploy_cleanup_staging(key, staging):
    return _app_deploy_cleanup_staging_impl(key, staging, _PORTS)


def _deploy_locked(args):
    return _app_deploy_locked_impl(args, _PORTS)


def _rollback_locked(args):
    return _app_rollback_locked_impl(args, _PORTS)


def _remove_locked(args):
    return _app_remove_locked_impl(args, _PORTS)


def cmd_deploy(args):
    return _app_cmd_deploy_impl(args, _PORTS)


def cmd_rollback(args):
    return _app_cmd_rollback_impl(args, _PORTS)


def cmd_remove(args):
    return _app_cmd_remove_impl(args, _PORTS)


def _cmd_app_simple(args, verb, fn, detail):
    return _app_cmd_app_simple_impl(args, verb, fn, detail, _PORTS)


def cmd_setup(args):
    return _app_cmd_setup(args, _PORTS)


def dry_run_setup(args):
    return _app_dry_run_setup(args, _PORTS)


def cmd_verify(args):
    return _app_cmd_verify(args, _PORTS)


def cmd_status(args):
    return _app_cmd_status(args, _PORTS)


def cmd_doctor(args):
    return _app_cmd_doctor(args, _PORTS)


# ---------------------------------------------------------------------------
# CLI (presentation; argparse extraction is Lane C)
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
