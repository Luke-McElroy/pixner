#!/usr/bin/env python3
"""pixner_app.composition — the single wiring point of the application.

Phase C: composition is the ONLY module allowed to import every layer
(connect, domain, infrastructure, application, presentation). It creates the
ports bundle, wires the infrastructure hooks (run_cmd/log), subclasses Ctx to
inject the ports, provides the dependency-injecting wrapper functions, and
exposes entry functions for the thin executable shims:

  * scripts/pixner.py      -> composition.main / build_parser (+ full compat API)
  * scripts/pixner-tui.py  -> composition.tui_main / tui_module
  * scripts/ui-tap.py      -> composition.ui_tap_main / ui_tap_api
  * scripts/send-line.py   -> composition.send_line_main / send_line_api

All other pixner_app layers follow the inward dependency rule:
domain -> connect; application -> connect + domain (+ same layer);
infrastructure -> connect (+ stdlib); presentation -> connect (+ stdlib,
handlers injected from here).
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parents[1]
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
    vm_ram_ok as _app_vm_ram_ok,
)
from pixner_app.application.diagnostics import (  # noqa: E402
    cmd_doctor as _app_cmd_doctor,
    cmd_status as _app_cmd_status,
    cmd_verify as _app_cmd_verify,
)
from pixner_app.application.deploy import (  # noqa: E402
    _deploy_locked as _app_deploy_locked_impl,
    _host_http,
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


from pixner_app.domain import ui_xml as _domain_ui_xml  # noqa: E402
from pixner_app.presentation import cli as _cli  # noqa: E402
from pixner_app.presentation import helper_clis as _helper_clis  # noqa: E402
from pixner_app.presentation import tui as _tui  # noqa: E402

# Presentation receives the node-selection callables by injection (it imports
# connect + stdlib only; no direct domain import).
_helper_clis.configure_ui_handlers(
    find_nodes=_domain_ui_xml.find_nodes,
    node_center=_domain_ui_xml.node_center,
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


def deploy_target_for(state, adb=None):
    return _app_deploy_target_for_impl(state, adb, deps=_PORTS)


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


def cmd_setup(args):
    return _app_cmd_setup(args, _PORTS)


def cmd_verify(args):
    return _app_cmd_verify(args, _PORTS)


def cmd_status(args):
    return _app_cmd_status(args, _PORTS)


def cmd_doctor(args):
    return _app_cmd_doctor(args, _PORTS)



# ---------------------------------------------------------------------------
# CLI / TUI / helper-CLI entry points (presentation handlers injected here)
# ---------------------------------------------------------------------------
_COMMANDS = SimpleNamespace(
    cmd_setup=cmd_setup,
    cmd_verify=cmd_verify,
    cmd_doctor=cmd_doctor,
    cmd_deploy=cmd_deploy,
    cmd_rollback=cmd_rollback,
    cmd_remove=cmd_remove,
    cmd_status=cmd_status,
)


def build_parser():
    return _cli.build_parser(_COMMANDS, DEFAULT_DOWNLOAD_WAIT)


def main(argv=None):
    return _cli.main(argv, _COMMANDS, DEFAULT_DOWNLOAD_WAIT)


def tui_main(argv=None):
    return _tui.main(argv)


def ui_tap_main(argv=None):
    return _helper_clis.ui_tap_main(argv)


def send_line_main(argv=None):
    return _helper_clis.send_line_main(argv)


tui_module = _tui

ui_tap_api = SimpleNamespace(
    _SCRIPTS_DIR=str(SCRIPTS),
    DUMP_DIR=_helper_clis.DUMP_DIR,
    DUMP_PREFIX=_helper_clis.DUMP_PREFIX,
    ADB_TIMEOUT=_helper_clis.ADB_TIMEOUT,
    PRIVATE_DIR_MODE=_helper_clis.PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE=_helper_clis.PRIVATE_FILE_MODE,
    DUMP_TIMEOUT=_helper_clis.DUMP_TIMEOUT,
    UiTapError=_helper_clis.UiTapError,
    find_adb=_helper_clis.find_adb,
    run_adb=_helper_clis.run_adb,
    state_dir=_helper_clis.state_dir,
    _chmod_best_effort=_helper_clis._chmod_best_effort,
    harden_state_tree=_helper_clis.harden_state_tree,
    save_failure=_helper_clis.save_failure,
    dump_path=_helper_clis.dump_path,
    dump_ui=_helper_clis.dump_ui,
    tap_xy=_helper_clis.tap_xy,
    _normalise=_helper_clis._normalise,
    _node_json=_helper_clis._node_json,
    _selector_from=_helper_clis._selector_from,
    _selection=_helper_clis._selection,
    do_find=_helper_clis.do_find,
    do_tap=_helper_clis.do_tap,
    build_parser=_helper_clis.build_parser,
    main=_helper_clis.ui_tap_main,
    BOUNDS_RE=_domain_ui_xml.BOUNDS_RE,
    _matches=_domain_ui_xml._matches,
    _parse_bounds=_domain_ui_xml._parse_bounds,
    find_nodes=_domain_ui_xml.find_nodes,
    iter_nodes=_domain_ui_xml.iter_nodes,
    node_center=_domain_ui_xml.node_center,
)

send_line_api = SimpleNamespace(
    ADB_TIMEOUT_SECONDS=_helper_clis.ADB_TIMEOUT_SECONDS,
    KEYCODE_ENTER=_helper_clis.KEYCODE_ENTER,
    KEYCODE_DEL=_helper_clis.KEYCODE_DEL,
    DEL_PRESSES=_helper_clis.DEL_PRESSES,
    SACRIFICIAL_TEXT=_helper_clis.SACRIFICIAL_TEXT,
    FOCUS_SETTLE_SECONDS=_helper_clis.FOCUS_SETTLE_SECONDS,
    CLEAR_SETTLE_SECONDS=_helper_clis.CLEAR_SETTLE_SECONDS,
    PRE_ENTER_SECONDS=_helper_clis.PRE_ENTER_SECONDS,
    WM_SIZE_RE=_helper_clis.WM_SIZE_RE,
    INPUT_SHOWN_RE=_helper_clis.INPUT_SHOWN_RE,
    SendLineError=_helper_clis.SendLineError,
    adb_shell=_helper_clis.adb_shell,
    validate_line=_helper_clis.validate_line,
    screen_size=_helper_clis.screen_size,
    keyboard_shown=_helper_clis.keyboard_shown,
    focus_terminal=_helper_clis.focus_terminal,
    send_line=_helper_clis.send_line,
    main=_helper_clis.send_line_main,
)
