# REMOVED.md — dead-code and extraction ledger

Tracks code that was deleted (or deliberately kept) during the clean-architecture
refactor, with the reason and its replacement. "Phase A" is the shared kernel +
pure domain extraction (`scripts/pixner_app/`); later phases add feature layers.

Every removal below was verified with `grep` to have zero remaining references
in the repo (including `tests/`) before deletion. `scripts/pixner.py`'s module
namespace is unchanged for all names that tests, `ui-tap.py` and `pixner-tui.py`
use: extracted names are imported back into the `pixner` module, and
`scripts/pixner_common.py` is now a thin re-export shim over
`scripts/pixner_app/connect.py`.

## Ledger

| Item | Was for | Removed | Replacement | Phase |
|---|---|---|---|---|
| `pixner.py` `run_bytes()` | Binary-output `subprocess.run` wrapper (timeout/FileNotFound -> 124/127) | Yes | `run_cmd()` (text) for command output; `subprocess.run(..., capture_output=True)` directly where bytes are needed (e.g. `spool_deploy_tar`, `ssh_stream_file`). Zero references in repo/tests. | Phase A |
| `Ctx.users` | Cached Android user dict on the setup context | Yes | Local `users` in `run_preflight()` / `fetch_users(adb)` at the call site; never read anywhere after assignment. | Phase A |
| `Ctx.current_user` | Cached foreground user id on the setup context | Yes | Local `cur` in `run_preflight()` / `current_user(adb)` at the call site; never read anywhere after assignment. | Phase A |
| `pixner_common.SKIP_DIAGNOSE_ENV` | Python constant naming `PIXNER_SKIP_DIAGNOSE` | Yes (from Python; env var still honoured in bash) | `scripts/vm-install-docker.sh` reads `PIXNER_SKIP_DIAGNOSE` / `PIXEL_VPS_SKIP_DIAGNOSE` directly; no Python module ever read this constant. Removed from `connect.py` and the shim too. | Phase A |
| `pixner_common.SKIP_DIAGNOSE_ENV_ALIAS` | Python constant naming the legacy `PIXEL_VPS_SKIP_DIAGNOSE` alias | Yes (from Python; env var still honoured in bash) | Same as above: bash reads the env vars directly; zero Python readers. | Phase A |
| `ui-tap.py` `KNOWN_ADB_LOCATIONS` | Module-level alias of the adb candidate paths | Yes | Single definition in `pixner_app.connect.KNOWN_ADB_LOCATIONS`, used by the shared `find_adb()`; `ui-tap.py` delegates through `pixner_common.find_adb()`. | Phase A |
| `pixner-tui.py` `SERIAL_TOKEN_RE` | Module-level alias of the serial-shaped-token regex | Yes | `pixner_app.connect.SERIAL_TOKEN_RE` (exposed via `pixner_common`); the TUI uses `redact_serials()` instead of the pattern directly. | Phase A |
| `pixner-tui.py` `REDACTED` | Module-level alias of the `[redacted]` replacement token | Yes | `pixner_app.connect.REDACTED` via `pixner_common.redact_serials()`. | Phase A |
| Duplicated `_chmod_best_effort()` in `pixner.py` and `ui-tap.py` | Best-effort `os.chmod` wrapper copied in both scripts | Yes | One implementation in `pixner_app.connect`; `pixner.py` imports it, `ui-tap.py` aliases `pixner_common._chmod_best_effort`. | Phase A |
| Duplicated `harden_state_tree()` in `pixner.py` and `ui-tap.py` | One-time 0700/0600 correction of an existing state tree, copied in both scripts | Yes | One implementation in `pixner_app.connect` (same walk/chmod semantics, path expanded before walking); `pixner.py` imports it, `ui-tap.py` aliases `pixner_common.harden_state_tree`. | Phase A |
| `docs/assets/banner.png` | Untracked local raster banner candidate (ignored by `.gitignore`) | No — **PENDING** | File left in place untouched. Owner decision pending: may be uploaded as the GitHub social preview (social previews are uploaded in repo settings, not committed). `.gitignore` still ignores `*.png`. | Pending |

## Kept (deliberately, with reason)

| Item | Why kept |
|---|---|
| `ssh_exec(..., allow_reset=None)` / `ssh_probe(..., allow_reset=None)` | Not zero-caller: `ssh_probe()` forwards `allow_reset` to `ssh_exec()`, `cmd_doctor()` calls `ssh_probe(..., allow_reset=False)`, and the test doubles in `tests/test_tranche3_fixes.py` and `tests/test_tranche4_fixes.py` mirror the keyword in their `ssh_exec` / `ssh_probe` signatures. Kept for signature compatibility (the old automatic `ssh-keygen -R` reset is already gone; host-key mismatch fails closed). **Kept-risky.** |
| `pixner_app/connect.py` `Protocols` / `DTOs` | Deferred until there are real consumers: Phase A has no typed inter-layer interfaces yet, and adding empty `Protocol`/DTO classes now would just be new dead code. They belong with the feature-layer boundaries in a later phase. |
| `scripts/ui-tap.py` node selection (`find_nodes`, `iter_nodes`, `node_center`, `_matches`, `_parse_bounds`, `BOUNDS_RE`) | Moved (not deleted) to `pixner_app.domain.ui_xml`; `ui-tap.py` imports them back and keeps `UiTapError` (now defined in `pixner_app.connect` and aliased as `ui_tap.UiTapError`) so its module namespace and CLI are unchanged. |

## Phase A moves (code motion, not deletion)

These symbols were extracted verbatim (same strings, messages and behaviour) and
re-imported into `pixner.py` so its module namespace is unchanged.

| Destination | Symbols |
|---|---|
| `scripts/pixner_app/connect.py` | Everything previously in `pixner_common.py` (minus the two dead `SKIP_DIAGNOSE_*` constants), plus shared errors (`PixelError`, `UiStepError`, `TypedStepError`, `UiTapError`), `SSH_PORT`/`SSH_HOST`/`SSH_TARGET`, `now_iso`/`stamp`, `_chmod_best_effort`, `ensure_private_dir`, `harden_state_tree`, `write_private_file` |
| `scripts/pixner_app/domain/android.py` | `USERINFO_RE`, `EPHEMERAL_TRUE_RE`, `EPHEMERAL_FALSE_RE`, `SSHD_EXPECTED`, `SERVICE_UNITS`, `classify_ephemeral_text`, `parse_users`, `parse_battery`, `parse_free_m_total`, `parse_service_states`, `parse_persistence_services`, `sshd_missing`, `sentinel_command`, `sentinel_marker`, `parse_sentinel` |
| `scripts/pixner_app/domain/policy.py` | `PHASES`, `MUTATION_PHASES`, `UI_SCREEN_PHASES`, `PROFILES`, `CHARGE_KEYS`, `VM_RAM_MIN_MB`, `profile_label`, `profile_mode_for_state`, `resolve_verify_profile`, `settings_manual_steps`, `consent_manual_steps`, `profile_switch_steps`, `foreground_manual_steps`, `rerun_command_for`, `_validate_guest_id`, `is_download_waiting`, `charge_behavior_ok`, `doctor_verdict`, `fast_doctor_verdict`, `_phase_satisfied`, `status_next_step` |
| `scripts/pixner_app/domain/deploy.py` | `TAR_EXCLUDES`, `ENV_IGNORE_PATTERNS`, `SWAPPED_MARK`, `ROLLED_BACK_MARK`, `sha256_file`, `deploy_tar_argv`, `_normalize_ignore_pattern`, `dockerignore_env_missing`, `check_env_dockerignore`, `deploy_env_chmod_cmd`, `env_mode_from_stat`, `env_mode_ok`, `docker_env_file_flag`, `bare_docker_build_script`, `bare_docker_run_script`, `bare_docker_script`, `compose_project`, `compose_build_script`, `compose_up_script`, `deploy_token`, `deploy_staging_name`, `deploy_prev_name`, `parse_digest`, `deploy_stage_dir`, `deploy_upload_cmd`, `deploy_extract_cmd`, `deploy_cleanup_cmd`, `deploy_swap_cmd`, `parse_swap_output`, `parse_prev_dirs`, `rollback_swap_cmd`, `rollback_plan`, `rollback_restart_script`, `remove_script`, `_validate_app_name` |
| `scripts/pixner_app/domain/ui_xml.py` | From `pixner.py`: `_UI_BOUNDS_RE`, `_PORT_ENTRY_RID_RE`, `_PORT_EXCLUDE_RID_RE`, `_MEMORY_VALUE_RE`, `_KEEP_AWAKE_RE`, `_rid`, `_rid_matches`, `_is_dialog_elem`, `_ui_tree_maps`, `_node_text`, `_dialog_present`, `_row_summary`, `_toggle_failed`, `_port_saved_with_parents`, `settings_state_from_xml`, `settings_state_ok`, `_dialog_confirm_button`. From `ui-tap.py`: `BOUNDS_RE`, `_parse_bounds`, `node_center`, `iter_nodes`, `_matches`, `find_nodes` |
| `scripts/pixner_common.py` | Thin re-export shim from `pixner_app.connect` (same public names for tests, `ui-tap.py`, `pixner-tui.py`) |

## Phase B — infrastructure + application extraction

No symbols were deleted in Phase B. Every definition that moved out of
`scripts/pixner.py` is re-exported by the temporary `pixner.py` shim along
with thin wrapper functions for the dependency-injected entry points, so the
`pixner` module namespace keeps all pre-existing names and every CLI
subcommand/exit code is unchanged. `banner.png` remains PENDING (untouched),
and `allow_reset` remains kept-risky (unchanged).

| Item | Was for | Removed | Replacement | Phase |
|---|---|---|---|---|
| `pixner.py` `run_cmd` | Host subprocess runner (timeout -> 124, FileNotFound -> 127) | Moved | `pixner_app.infrastructure.process.run_cmd`; re-exported by `pixner.py` | Phase B |
| `pixner.py` `SCHEMA`, `state_path`, `new_state`, `load_state`, `save_state`, `StateLock` | Schema-1 JSON state, atomic 0600 save, non-blocking flock | Moved | `pixner_app.infrastructure.state.*`; re-exported by `pixner.py` | Phase B |
| `pixner.py` `Adb`, `find_adb`, `forward_present` | adb resolution + serial-discarding wrapper + forward check | Moved | `pixner_app.infrastructure.adb.*`; re-exported by `pixner.py` | Phase B |
| `pixner.py` `KEYONLY_CONF`, `resolve_key_path`, `ssh_base`, `_host_key_mismatch`, `HOST_KEY_RECOVERY_COMMAND`, `host_key_mismatch_message`, `ssh_exec`, `ssh_probe`, `sshd_t`, `scp_to`, `apply_keyonly`, `ensure_keypair`, `ssh_stream_file`, heartbeat helpers (`format_elapsed`, `format_budget`, `heartbeat_started`, `heartbeat_line`, `heartbeat_progress`), `deploy_label`, `already_running_message`, `timeout_check_hint`, `remote_timeout_error`, remote flock helpers + `remote_long_run` | SSH argv/key precedence, fail-closed host key, scp, key-only hardening, heartbeat text, detached remote jobs with flock/attach | Moved | `pixner_app.infrastructure.ssh.*`; re-exported by `pixner.py` | Phase B |
| `pixner.py` `uitap_run`, `ui_find`, `ui_tap`, `ui_dump_xml`, `keyboard_up` + the `send-line.py` invocation that was inline in `_typed_bootstrap` | ui-tap subprocess calls, keyboard check, Terminal input subprocess | Moved | `pixner_app.infrastructure.ui.*` (`send_line` is now the explicit TerminalInputPort function; argv/timeout unchanged); re-exported by `pixner.py` | Phase B |
| `pixner.py` `fetch_users`, `current_user`, `require_foreground_user`, `terminal_present`, `dumpsys_pkg_user` | adb device-query use-cases (need domain parsers/`TERMINAL_PKG`) | Moved | `pixner_app.application.device.*` (shared application helper, connect+domain only); re-exported by `pixner.py` | Phase B |
| `pixner.py` `_pick_unique_index`, `_tap_contains`, `_read_settings_state`, `_dismiss_dialogs`, `_open_terminal_settings`, `_pick_memory_option`, `_set_memory`, `_set_keep_awake`, `_ensure_port`, `_find_consent_tap` | High-level Terminal UI automation flows over UiPort + domain/ui_xml | Moved | `pixner_app.application.terminal_ui.*` (shared by setup + deploy; connect+domain only); re-exported by `pixner.py` | Phase B |
| `pixner.py` setup constants (`BOOTSTRAP_TIMEOUT`, `DIAGNOSE_TIMEOUT`, `INSTALL_TIMEOUT`, `DEPLOY_TIMEOUT`, label/timeout constants, `DEFAULT_DOWNLOAD_WAIT`, `DOWNLOAD_WAIT_STEPS`, `MANUAL_TITLE`, `MANUAL_PROMPT`, `WAITING_TITLE`, `WAITING_PROMPT`, `_SENTINEL_COUNTER`, `DRY_PLAN`, `PHASE_SPECS`, `SCRIPTS`, `REPO_ROOT`) | Setup budgets/labels/plan data | Moved | `pixner_app.application.setup.*`; re-exported by `pixner.py` | Phase B |
| `pixner.py` `Ctx`, `mark`, `print_manual`, `preflight_check`, `_pending_mutations`, `run_preflight`, `check_profile_resolve`, `run_profile_resolve`, `check_terminal_enable`, `run_terminal_enable`, `check_terminal_launch`, `run_terminal_launch`, `check_terminal_settings`, `run_terminal_settings`, `check_ssh_key`, `run_ssh_key`, `_bootstrap_remote`, `_ensure_keyonly`, `vm_ram_ok`, `ram_manual_steps`, `check_vm_bootstrap`, `_typed_manual_lines`, `new_sentinel_token`, `sentinel_from_nodes`, `_typed_bootstrap`, `run_vm_bootstrap`, `check_docker`, `run_docker`, `_charge_targets`, `_charge_users_ok`, `check_charge_limit`, `run_charge_limit`, `check_persistence`, `run_persistence`, `run_verify`, `apply_outcome`, `run_setup_phases`, `cmd_setup`, `dry_run_setup` | 11-phase setup state machine, phase handlers, dry-run plan | Moved | `pixner_app.application.setup.*`; `Ctx` wired by a `pixner.py` subclass; `vm_ram_ok`/`cmd_setup`/`dry_run_setup` wrapped to inject ports; re-exported by `pixner.py` | Phase B |
| `pixner.py` `cmd_verify`, `cmd_status`, `cmd_doctor` | verify delegation, state summary, redacted doctor bundle | Moved | `pixner_app.application.diagnostics.*`; wrapped by `pixner.py` to inject ports | Phase B |
| `pixner.py` `_host_http`, `_in_vm_http`, `_deploy_guest_id`, `deploy_target_for`, `spool_deploy_tar`, `_validate_deploy_args`, `_app_preflight`, `_deploy_cleanup_staging`, `_deploy_locked`, `_restart_note`, `_app_has_compose`, `_rollback_locked`, `_remove_locked`, `cmd_deploy`, `_cmd_app_simple`, `cmd_rollback`, `cmd_remove` | deploy/rollback/remove orchestration over domain/deploy | Moved | `pixner_app.application.deploy.*`; entry points wrapped by `pixner.py` to inject ports; re-exported by `pixner.py` | Phase B |
| `pixner.py` `_ui_text` | Node-dict text join helper | Moved | `pixner_app.domain.ui_xml._ui_text`; re-exported by `pixner.py` | Phase B |
| `pixner.py` setup-only constants `TERMINAL_PKG`, `DEFAULT_ACTIVITY`, `PERSISTENCE_SERVICES_CMD` | Android package/activity + persistence services command | Moved | `pixner_app.domain.android`; re-exported by `pixner.py` | Phase B |
| `pixner.py` `CONSENT_NEEDLES`, `FORBIDDEN_TAP_WORDS` | Consent tap allow-list / forbidden tap words | Moved | `pixner_app.domain.policy`; re-exported by `pixner.py` | Phase B |
| `scripts/pixner.py` argparse (`build_parser`, `main`) | Presentation | Kept in place (Lane C) | Still in `pixner.py`; parser `func=` wired to `pixner.py` wrapper functions so `args.func is p.cmd_*` holds | Phase B |
| Ports `AdbPort`, `StateStore`, `ProcessPort`, `SshPort`, `UiPort`, `TerminalInputPort` | Protocols for the objects actually passed across layer boundaries | Added (not removed) | `pixner_app.connect`; implemented structurally by the infrastructure modules injected via the ports bundle (`Clock` omitted: modules use stdlib `time`, which tests patch directly) | Phase B |

## Phase C — presentation + composition + thin shims + final sweep

No domain/application/infrastructure logic was deleted in Phase C; those
modules were untouched except for the imports needed by the new layer rules.
The user-facing scripts became thin executable shims over
`pixner_app.composition`, and the former `pixner.py` / `pixner-tui.py` /
`ui-tap.py` / `send-line.py` bodies moved into the presentation layer.

| Item | Was for | Removed | Replacement | Phase |
|---|---|---|---|---|
| `pixner.py` `build_parser` / `main` (argparse + exit mapping) | Presentation CLI | Moved | `pixner_app.presentation.cli` (`build_parser(commands, default_download_wait)`, `main(...)`); handlers injected by composition; `pixner.py` shim delegates via `composition.main` (same prog/help/exit codes) | Phase C |
| `pixner-tui.py` body (curses + text TUI, `build_command`, `dashboard_lines`, `quick_doctor`, `run_text`, `Tui`, `run_curses`, CLI `main`) | Terminal UI | Moved | `pixner_app.presentation.tui`; `pixner-tui.py` shim re-exports lazily through `composition.tui_module` and runs `composition.tui_main` | Phase C |
| `ui-tap.py` CLI + remaining helpers (`find_adb`/`run_adb`/`state_dir`/`save_failure`/`dump_path`/`dump_ui`/`tap_xy`/`do_find`/`do_tap`/`build_parser`/`main`) | UI helper CLI | Moved | `pixner_app.presentation.helper_clis` (ui-tap section); node selection stays in `domain.ui_xml` and is injected via `configure_ui_handlers()` from composition; `ui-tap.py` shim exposes `composition.ui_tap_api` | Phase C |
| `send-line.py` CLI + helpers (`adb_shell`, `validate_line`, `screen_size`, `keyboard_shown`, `focus_terminal`, `send_line`, `main`) | Terminal line-typing CLI | Moved | `pixner_app.presentation.helper_clis` (send-line section); `send-line.py` shim exposes `composition.send_line_api` | Phase C |
| `pixner.py` composition body (ports bundle, `Ctx` subclass, wrappers, `_Log`/hooks) | Composition root + compat namespace | Moved | `pixner_app.composition` — the single wiring point; `pixner.py` is a ~32-line shim resolving missing attributes lazily from composition | Phase C |
| `composition._in_vm_http` | Phase B port-injecting shim wrapper | Yes (deleted) | `pixner_app.application.deploy._in_vm_http(key, port, ssh)` (canonical); zero `p.`/`self.pixner.`/`composition.` references remain (grep empty) | Phase C |
| `composition._app_has_compose` | Phase B port-injecting shim wrapper | Yes (deleted) | `pixner_app.application.deploy._app_has_compose(key, name, ssh)`; zero attr references remain | Phase C |
| `composition._deploy_guest_id` | Phase B port-injecting shim wrapper | Yes (deleted) | `pixner_app.application.deploy._deploy_guest_id(adb, state=None, deps=None)`; zero attr references remain | Phase C |
| `composition._app_preflight` | Phase B port-injecting shim wrapper | Yes (deleted) | `pixner_app.application.deploy._app_preflight(args, name, verb, rerun, deps)`; zero attr references remain | Phase C |
| `composition._deploy_cleanup_staging` | Phase B port-injecting shim wrapper | Yes (deleted) | `pixner_app.application.deploy._deploy_cleanup_staging(key, staging, deps)`; zero attr references remain | Phase C |
| `composition._cmd_app_simple` | Phase B port-injecting shim wrapper | Yes (deleted) | `pixner_app.application.deploy._cmd_app_simple(args, verb, fn, detail, deps)`; zero attr references remain | Phase C |
| `composition.dry_run_setup` | Phase B port-injecting shim wrapper | Yes (deleted) | `pixner_app.application.setup.dry_run_setup(args, deps)` (called via `cmd_setup`); zero attr references remain | Phase C |
| `composition` unused module aliases `_app_deploy_mod`, `_app_diag_mod`, `_app_setup_mod`, `_app_terminal_ui_mod` and imports only used by the deleted wrappers | Leftover Phase B import aliases | Yes (deleted) | Direct imports of the functions still used (`cmd_setup`, `vm_ram_ok`, etc.); grep for the four aliases is empty | Phase C |

### Phase C kept (deliberate)

| Item | Why kept |
|---|---|
| `AGENTS.md` ↔ `docs/runbook.md` duplicated procedures (phases, charge-limit order, reboot hint, exit codes) | Deliberate operational duplication: `AGENTS.md` is the self-contained end-to-end checklist an agent follows on the phone; `docs/runbook.md` is the fuller human reference with rationale, output samples and troubleshooting. Consolidating one into the other would make the agent checklist incomplete or bury safety-critical ground rules; existing static tests pin the reboot hint/phase/flag wording in both. |
| `docs/assets/banner.png` | **PENDING** — untracked local file, left in place untouched; owner decision whether to upload it as the GitHub social preview. |
| `ssh_exec(..., allow_reset=None)` / `ssh_probe(..., allow_reset=None)` | Kept-risky (unchanged from Phase A/B): `cmd_doctor` passes `allow_reset=False`, `ssh_probe` forwards it, and test doubles mirror the keyword; no zero-caller proof. |
| `scripts/pixner_common.py` | Kept as a compatibility shim over `pixner_app.connect` (tests load it directly; external callers may import it). |
| `connect` Protocols (`ProcessPort`, `AdbPort`, `StateStore`, `SshPort`, `UiPort`, `TerminalInputPort`) | Declared port contracts actually implemented/injected across layers; not imported at runtime by application modules (duck-typed ports bundle), so zero direct code references is intentional. `Clock` deliberately omitted (stdlib `time` is used and patched directly). |
| `pixner.py` / `pixner-tui.py` / `ui-tap.py` / `send-line.py` shims larger than a one-liner | Each is ~20-35 lines: stdlib `sys`/`pathlib` path bootstrap + `import pixner_app.composition` + PEP 562 `__getattr__` delegating to composition's compatibility namespace (required so tests/callers using the historical module namespace keep working without a 150-line re-export list). |
| `pixner_app/presentation/tui.py` kept `if __name__ == "__main__"` tail | Verbatim move; harmless when imported (only executes if the module itself is run as a script). |

### Phase C stale-doc / test notes

- `tests/test_architecture.py` added (11 tests): AST-based layer-rule and shim-import checks, plus self-tests proving the checker rejects forbidden imports. Test total is now 187 (176 existing + 11 new).
- Test edits are patch-target/import retargets only: `ui-tap` patch targets moved to `presentation.helper_clis` (`run_adb`, `dump_ui`), `pixner-tui` `quick_doctor` patch target moved to `presentation.tui`, `pixner` `log` replacement target moved to `composition.log`; all assertions/strings/fakes unchanged.
- Docs fixed: `CHANGELOG.md` (`scripts/pixel-vps.py` → `scripts/pixner.py`, `~/.local/state/pixel-vps` → `pixner`, test count 23 → 187), `docs/runbook.md` §13 rows for `pixner-tui.py` and `guest-common.sh` + `pixner_app` layout note, `scripts/verify.sh` duplicated `id_ed25519_pixner` comment typo (comment only), `AGENTS.md` fast-path `pixner_app` layer paragraph. No consolidation of AGENTS/runbook.
