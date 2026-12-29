#!/usr/bin/env bash
# verify.sh — end-to-end re-verification of the pixner stack, run on the
# host while the phone is plugged in and the Guest profile's Terminal app is
# open (VM running, Port control 8022 enabled).
#
# Read-only on the phone's content; the only side effects are host-side:
#   * (re)creates the adb forward tcp:8022 -> tcp:8022
#   * SSH may add 127.0.0.1 to ~/.ssh/known_hosts (StrictHostKeyChecking=accept-new)
#   * `docker run --rm hello-world` pulls and removes a tiny container in the VM
#     (skipped/substituted with a local image under PIXNER_OFFLINE=1;
#      PIXEL_VPS_OFFLINE is accepted as a legacy alias)
#
# Device serials are never printed: only counts/states and redacted messages.
#
# Env overrides:
#   SSH_KEY            private key for droid@127.0.0.1   (default: first of
#                      ~/.ssh/id_ed25519_pixner, ~/.ssh/id_ed25519_pixel6,
#                      ~/.ssh/id_ed25519_pixel, ~/.ssh/id_ed25519_pixner)
#   SSH_PORT           host-side forwarded port          (default: 8022)
#   GUEST_ID           guest user id if already known    (default: auto-detect)
#                      — when set it is validated: must exist and be a GUEST-type user
#   PIXNER_OFFLINE     1 = skip the hello-world network pull (uses the local
#                      image if present, otherwise prints a SKIP line)
#                      (PIXEL_VPS_OFFLINE is accepted as a legacy alias)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/find-adb.sh
source "${SCRIPT_DIR}/find-adb.sh"

TERMINAL_PKG="com.android.virtualization.terminal"
SSH_PORT="${SSH_PORT:-8022}"
if [[ -z "${SSH_KEY:-}" ]]; then
  # Resolution order: ~/.ssh/id_ed25519_pixner > id_ed25519_pixel6 >
  # id_ed25519_pixel > id_ed25519_pixner (default path; may not exist yet).
  for candidate in id_ed25519_pixner id_ed25519_pixel6 id_ed25519_pixel; do
    if [[ -f "${HOME}/.ssh/${candidate}" ]]; then
      SSH_KEY="${HOME}/.ssh/${candidate}"
      break
    fi
  done
  SSH_KEY="${SSH_KEY:-${HOME}/.ssh/id_ed25519_pixner}"
fi
GUEST_ID="${GUEST_ID:-}"
# Profile mode: owner (user 0 only, skips all Guest discovery/checks) or guest.
PROFILE="${PIXNER_PROFILE:-guest}"
PIXNER_TARGET_USER="${PIXNER_TARGET_USER:-}"
# PIXNER_OFFLINE is primary; PIXEL_VPS_OFFLINE is a legacy alias.
PIXNER_OFFLINE="${PIXNER_OFFLINE:-${PIXEL_VPS_OFFLINE:-0}}"
SSH_READY_BUDGET_SECONDS=60

PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$*"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s\n' "$*"; }
info() { printf '      %s\n' "$*"; }
note() { printf 'INFO  %s\n' "$*"; }
skip() { printf 'SKIP  %s\n' "$*"; }

finish() {
  printf '\nverify summary: %d passed, %d failed\n' "${PASS}" "${FAIL}"
  if [[ "${FAIL}" -ne 0 ]]; then
    printf 'verify: NOT ALL CHECKS PASSED\n'
    exit 1
  fi
  printf 'verify: ALL CHECKS PASSED\n'
}

# expect_match <label> <text> <extended-regex>
expect_match() {
  local label="$1" text="$2" pattern="$3"
  if printf '%s\n' "${text}" | grep -Eq "${pattern}"; then
    pass "${label}"
  else
    fail "${label} (pattern not found: ${pattern})"
  fi
}

case "${PROFILE}" in
  guest|owner) ;;
  *)
    fail "PIXNER_PROFILE=${PROFILE} is invalid (want guest or owner)"
    finish
    ;;
esac

# connection_refused_hint — profile-aware instructions when the VM is not up.
connection_refused_hint() {
  info "hint: nothing is listening on the host-side forward — the VM (Terminal app) is not running."
  info "      If the phone rebooted or the screen went off, that is expected and nothing was lost. On the phone:"
  if [[ "${PROFILE}" == "owner" ]]; then
    info "        1) unlock the phone"
    info "        2) open Terminal and wait for the droid@...:~$ prompt"
  else
    info "        1) unlock the OWNER profile first (the Guest will not run until you do)"
    info "        2) switch to the Guest profile (Quick Settings user tile)"
    info "        3) open Terminal and wait for the droid@...:~\$ prompt"
  fi
  info "      then rerun: python3 scripts/pixner.py verify"
}

# --- 1. adb + single authorized device ------------------------------------
if ! ADB_BIN="$(find_adb)"; then
  fail "adb not found (set ADB=/path/to/adb or install platform-tools)"
  finish
fi
pass "adb: ${ADB_BIN}"

adb_shell() { "${ADB_BIN}" shell "$@" | tr -d '\r'; }

# `adb devices` without -l: only the state column is used; the serial column
# is never printed.
devices_raw="$("${ADB_BIN}" devices 2>/dev/null || true)"
device_states="$(printf '%s\n' "${devices_raw}" | awk 'NR > 1 && NF > 0 && $1 !~ /^\*/ { print $2 }' | awk 'NF > 0')"
device_count="$(printf '%s\n' "${device_states}" | awk 'NF > 0' | wc -l | tr -d ' ')"
if [[ "${device_count}" -ne 1 ]]; then
  fail "expected exactly one adb device, found ${device_count} (plug in the phone, accept the RSA prompt, unplug extras)"
  if [[ "${device_count}" -gt 0 ]]; then
    info "attached transport states (serials redacted): $(printf '%s\n' "${device_states}" | awk 'NF > 0' | sort | uniq -c | awk '{printf "%sx%s ", $1, $2}')"
  fi
  finish
fi
device_state="$(printf '%s\n' "${device_states}" | awk 'NF > 0 { print; exit }')"
if [[ "${device_state}" != "device" ]]; then
  fail "device state is '${device_state}' (unauthorized? unlock the phone and accept the RSA prompt)"
  finish
fi
pass "one device attached, state=device"

# --- 2. Guest profile + Terminal enabled for it ---------------------------
# find_guest_ids is kept in sync with scripts/setup-guest.sh: it reads
# `UserInfo{<id>:<name>:<flags> ...}` records from cmd user list -v /
# dumpsys user / pm list users and treats a record as GUEST when the literal
# token GUEST appears (flags/type, e.g. type=full.GUEST) or the name is
# "Guest".
find_guest_ids() {
  local listing="$1" line id name ids=""
  while IFS= read -r line; do
    [[ "${line}" == *"UserInfo{"* ]] || continue
    id="$(printf '%s\n' "${line}" | sed -n 's/.*UserInfo{\([0-9][0-9]*\):.*/\1/p')"
    [[ -n "${id}" ]] || continue
    name="$(printf '%s\n' "${line}" | sed -n 's/.*UserInfo{[0-9][0-9]*:\([^:}]*\).*/\1/p')"
    if [[ "${line}" == *GUEST* ]] || printf '%s' "${name}" | grep -qiE '^guest([[:space:]]|$)'; then
      if ! printf '%s\n' "${ids}" | grep -qx "${id}"; then
        if [[ -n "${ids}" ]]; then
          ids="${ids}"$'\n'"${id}"
        else
          ids="${id}"
        fi
      fi
    fi
  done <<< "${listing}"
  if [[ -n "${ids}" ]]; then
    printf '%s\n' "${ids}" | sort -n
  fi
}

# user_block <listing> <id> — lines of the record(s) for one user id.
user_block() {
  local listing="$1" id="$2"
  printf '%s\n' "${listing}" | awk -v uid="${id}" '
    index($0, "UserInfo{" uid ":") > 0 {
      match($0, /^[[:space:]]*/); base = RLENGTH
      inside = 1
      print
      next
    }
    inside {
      if ($0 ~ /^[[:space:]]*$/) { inside = 0; next }
      match($0, /^[[:space:]]*/); ind = RLENGTH
      if (ind <= base || index($0, "UserInfo{") > 0) { inside = 0; next }
      print
    }
  '
}

# is_guest_id <listing> <id> — the id must exist as a UserInfo record AND its
# record(s) must look GUEST-type (GUEST token in flags/type or name "Guest").
is_guest_id() {
  local listing="$1" id="$2" block line name
  [[ "${id}" =~ ^[0-9]+$ ]] || return 1
  block="$(user_block "${listing}" "${id}")"
  [[ -n "${block}" ]] || return 1
  if printf '%s\n' "${block}" | grep -q 'GUEST'; then
    return 0
  fi
  line="$(printf '%s\n' "${block}" | grep -m 1 "UserInfo{${id}:" || true)"
  name="$(printf '%s\n' "${line}" | sed -n 's/.*UserInfo{[0-9][0-9]*:\([^:}]*\).*/\1/p')"
  printf '%s' "${name}" | grep -qiE '^guest([[:space:]]|$)'
}

guest_id_valid=0
TARGET_USER=""
if [[ "${PROFILE}" == "owner" ]]; then
  # Owner mode: validate user 0 only; never discover or check any Guest.
  TARGET_USER=0
  GUEST_ID=""
  pass "profile mode: owner — validating user 0 only (all Guest discovery/checks skipped)"
else
  list_verbose="$(adb_shell cmd user list -v 2>/dev/null || true)"
  list_dump="$(adb_shell dumpsys user 2>/dev/null || true)"
  list_pm="$(adb_shell pm list users 2>/dev/null || true)"
  combined="${list_verbose}"$'\n'"${list_dump}"$'\n'"${list_pm}"

  if [[ -n "${GUEST_ID}" ]]; then
    if is_guest_id "${combined}" "${GUEST_ID}"; then
      pass "Guest profile present: user ${GUEST_ID} (GUEST_ID override validated as a GUEST-type user)"
      guest_id_valid=1
    else
      fail "GUEST_ID=${GUEST_ID} override is not a valid GUEST-type user on this device (missing, not a guest, or user listings unreadable) — refusing to trust it"
      info "unset GUEST_ID to auto-detect, or run scripts/setup-guest.sh to get the real GUEST_ID=<n>"
      GUEST_ID=""
    fi
  else
    guest_ids="$(find_guest_ids "${combined}" || true)"
    guest_count=0
    if [[ -n "${guest_ids}" ]]; then
      guest_count="$(printf '%s\n' "${guest_ids}" | awk 'NF > 0' | wc -l | tr -d ' ')"
    fi
    if [[ "${guest_count}" -eq 1 ]]; then
      GUEST_ID="${guest_ids}"
      guest_id_valid=1
      pass "Guest profile present: user ${GUEST_ID}"
    elif [[ "${guest_count}" -gt 1 ]]; then
      GUEST_ID=""
      fail "multiple GUEST-type users found (${guest_count}) — ambiguous; pass GUEST_ID=<n> explicitly (ids: $(printf '%s' "${guest_ids}" | tr '\n' ' ' | sed 's/ $//'))"
    else
      GUEST_ID=""
      fail "no GUEST-type user found — run scripts/setup-guest.sh from the owner profile"
    fi
  fi

  if [[ "${guest_id_valid}" -eq 1 ]]; then
    if [[ -n "${PIXNER_TARGET_USER}" && "${PIXNER_TARGET_USER}" != "${GUEST_ID}" ]]; then
      fail "PIXNER_TARGET_USER=${PIXNER_TARGET_USER} disagrees with the Guest user ${GUEST_ID} — refusing to guess"
      GUEST_ID=""
      guest_id_valid=0
    else
      TARGET_USER="${GUEST_ID}"
    fi
  fi
fi

pkg_dump="$(adb_shell dumpsys package "${TERMINAL_PKG}" 2>/dev/null || true)"

pkg_check_user=""
if [[ "${PROFILE}" == "owner" ]]; then
  pkg_check_user=0
elif [[ -n "${GUEST_ID}" && "${guest_id_valid}" -eq 1 ]]; then
  pkg_check_user="${GUEST_ID}"
fi

if [[ -n "${pkg_check_user}" ]]; then
  user_state="$(printf '%s\n' "${pkg_dump}" | awk -v uid="${pkg_check_user}" '
    $0 ~ "^[[:space:]]*User " uid ":" { inside = 1; print; next }
    inside && $0 ~ "^[[:space:]]*User [0-9]+:" { inside = 0 }
    inside { print }
  ')"
  if [[ -n "${user_state}" ]] \
    && printf '%s\n' "${user_state}" | grep -Eq '(^|[[:space:]])installed=true([[:space:]]|$)' \
    && printf '%s\n' "${user_state}" | grep -Eq '(^|[[:space:]])enabled=1([[:space:]]|$)'; then
    if [[ "${PROFILE}" == "owner" ]]; then
      pass "terminal package installed=true enabled=1 for user 0 (owner profile)"
    else
      pass "terminal package installed=true enabled=1 for user ${pkg_check_user}"
    fi
  else
    if [[ "${PROFILE}" == "owner" ]]; then
      fail "terminal package not enabled for user 0 (owner profile); run scripts/pixner.py setup --profile owner"
    else
      fail "terminal package not enabled for user ${pkg_check_user} (run scripts/setup-guest.sh)"
    fi
  fi

  enabled_pkgs="$(adb_shell pm list packages --user "${pkg_check_user}" -e 2>/dev/null || true)"
  expect_match "terminal package listed by pm list packages --user ${pkg_check_user} -e" \
    "${enabled_pkgs}" "^package:${TERMINAL_PKG}\$"
fi

# --- 2b. Terminal app version (dumpsys package versionName) ---------------
term_version="$(printf '%s\n' "${pkg_dump}" | sed -n 's/.*versionName=\([^[:space:]]*\).*/\1/p' | head -n 1)"
if [[ -n "${term_version}" ]]; then
  pass "terminal version: ${term_version} (${TERMINAL_PKG})"
else
  fail "could not read versionName for ${TERMINAL_PKG} from dumpsys package (unsupported device, or package absent)"
fi

# --- 2c. profile-bound SSH gate: target profile must be foreground --------
# No adb forward and no SSH attempt are made when the target profile is not
# the foreground user (the VM belongs to that profile).
current_user="$(adb_shell am get-current-user 2>/dev/null | tr -d '[:space:]' || true)"
foreground_ok=0
if [[ -z "${TARGET_USER}" ]]; then
  fail "target user is unknown — cannot prove the VM profile is foreground (no adb forward/SSH attempted)"
elif [[ -n "${current_user}" && "${current_user}" == "${TARGET_USER}" ]]; then
  foreground_ok=1
  pass "foreground profile: user ${TARGET_USER} matches the target profile"
else
  fail "foreground user is ${current_user:-unknown} but the target profile is user ${TARGET_USER} — no adb forward/SSH attempted"
  if [[ "${PROFILE}" == "owner" ]]; then
    info "hint: on the phone unlock it (owner profile, user 0), open Terminal, then rerun: python3 scripts/pixner.py verify"
  else
    info "hint: unlock the OWNER profile first, then switch to the Guest profile (Quick Settings user tile),"
    info "      open Terminal, then rerun: python3 scripts/pixner.py verify"
  fi
fi

# --- 3. charge limit on user 0 and the Guest profile (if present) ---------
adaptive="$(adb_shell settings get --user 0 secure adaptive_charging_enabled 2>/dev/null || true)"
mode="$(adb_shell settings get --user 0 secure charge_optimization_mode 2>/dev/null || true)"
if [[ "${mode}" == "1" && "${adaptive}" == "0" ]]; then
  pass "charge limit set on user 0 (adaptive_charging_enabled=0, charge_optimization_mode=1)"
else
  fail "charge limit not set on user 0 (adaptive_charging_enabled=${adaptive}, charge_optimization_mode=${mode}); run scripts/set-charge-limit.sh"
fi

if [[ -n "${GUEST_ID}" && "${guest_id_valid}" -eq 1 ]]; then
  guest_adaptive="$(adb_shell settings get --user "${GUEST_ID}" secure adaptive_charging_enabled 2>/dev/null || true)"
  guest_mode="$(adb_shell settings get --user "${GUEST_ID}" secure charge_optimization_mode 2>/dev/null || true)"
  if [[ "${guest_mode}" == "1" && "${guest_adaptive}" == "0" ]]; then
    pass "charge limit set on guest user ${GUEST_ID} (adaptive_charging_enabled=0, charge_optimization_mode=1)"
  else
    fail "charge limit not set on guest user ${GUEST_ID} (adaptive_charging_enabled=${guest_adaptive}, charge_optimization_mode=${guest_mode}); run scripts/set-charge-limit.sh"
  fi
fi

# --- 4. battery summary (informational, but must parse) -------------------
battery="$("${ADB_BIN}" shell dumpsys battery 2>/dev/null | tr -d '\r' | awk '
  /AC powered|status:|level:|Charging state:|Charging policy:/ { print }
' || true)"
if [[ -n "${battery}" ]]; then
  pass "dumpsys battery responded"
  while IFS= read -r line; do
    [[ -n "${line}" ]] && info "${line}"
  done <<< "${battery}"
  info "(steady state on AC with the limit active: level near 80, status 4, Charging state 4, Charging policy 2)"
else
  fail "dumpsys battery returned nothing"
fi

# --- 4a. charge-limit behavior proof (key readback alone is not proof) -----
# The limit is proven only when the target profile is in the foreground, the
# phone is on AC, and dumpsys battery reports `Charging policy: 2`. Missing AC
# or an unreadable policy is a FAIL here, not a pass.
if [[ -n "${GUEST_ID}" && "${guest_id_valid}" -eq 1 ]]; then
  charge_target_user="${GUEST_ID}"
  charge_target_profile="Guest profile (user ${GUEST_ID})"
else
  charge_target_user="0"
  charge_target_profile="owner profile (user 0)"
fi
ac_state="$(printf '%s\n' "${battery}" | awk -F: '/AC powered/ { gsub(/[[:space:]]/, "", $2); print tolower($2); exit }')"
charge_policy="$(printf '%s\n' "${battery}" | sed -n 's/.*Charging policy:[[:space:]]*\([0-9][0-9]*\).*/\1/p' | head -n 1)"
charge_level="$(printf '%s\n' "${battery}" | sed -n 's/.*level:[[:space:]]*\([0-9][0-9]*\).*/\1/p' | head -n 1)"
charge_foreground_ok=0
if [[ -n "${current_user}" && "${current_user}" == "${charge_target_user}" ]]; then
  charge_foreground_ok=1
fi
if [[ "${charge_foreground_ok}" -eq 1 && "${ac_state}" == "true" && "${charge_policy}" == "2" ]]; then
  pass "charge limit in effect: ${charge_target_profile} foreground, AC powered, Charging policy 2 (level ${charge_level:-unknown}%)"
else
  if [[ "${charge_foreground_ok}" -eq 1 ]]; then
    foreground_text="yes"
  else
    foreground_text="no (current user ${current_user:-unknown})"
  fi
  fail "charge limit not proven in effect: ${charge_target_profile} foreground=${foreground_text}, AC=${ac_state:-unobservable}, Charging policy=${charge_policy:-unobservable}, level=${charge_level:-unknown}"
  info "hint: leave plugged in with ${charge_target_profile} foreground, charge to 80%, rerun verify"
  if [[ "${charge_level}" =~ ^[0-9]+$ ]] && (( 10#${charge_level} < 80 )); then
    info "hint: below 80% the phone is still charging up to the limit; keys read back 0/1 is not proof by itself"
  fi
fi

# --- 4b. report-only app settings (host cannot read them reliably) --------
# These are NOT pass/fail checks and are excluded from the summary counts.
note "INFORMATIONAL (not counted): Terminal 'Keep awake' is a Terminal-app setting the host cannot read reliably via adb — confirm it is ON in Terminal > settings (gear); the setup 'persistence' phase (restart + lock screen) is the proof it survives."
note "INFORMATIONAL (not counted): Terminal 'Port control' 8022 is a Terminal-app setting the host cannot read reliably via adb — the end-to-end proof is the SSH-over-adb-forward checks below."

# --- 5. adb forward (only when the target profile is foreground) ----------
if [[ "${foreground_ok}" -ne 1 ]]; then
  info "skipping adb forward and SSH checks: the target profile is not in the foreground (no SSH attempt made)"
else
# Remove first: a stale forward on the same local port would otherwise make
# `adb forward` fail to bind/listen.
"${ADB_BIN}" forward --remove "tcp:${SSH_PORT}" >/dev/null 2>&1 || true
if "${ADB_BIN}" forward "tcp:${SSH_PORT}" "tcp:${SSH_PORT}" >/dev/null 2>&1; then
  forward_list="$("${ADB_BIN}" forward --list 2>/dev/null | tr -d '\r' || true)"
  if printf '%s\n' "${forward_list}" | grep -q "tcp:${SSH_PORT} tcp:${SSH_PORT}"; then
    pass "adb forward tcp:${SSH_PORT} -> tcp:${SSH_PORT} active"
  else
    fail "adb forward returned success but forward --list does not show tcp:${SSH_PORT} -> tcp:${SSH_PORT}"
    info "forward --list output redacted (it embeds the device serial)"
  fi
else
  fail "adb forward tcp:${SSH_PORT} tcp:${SSH_PORT} failed (stale forward? try: adb forward --remove tcp:${SSH_PORT})"
fi

# --- 6. SSH into the VM through the forward -------------------------------
if [[ ! -r "${SSH_KEY}" ]]; then
  fail "SSH key not readable: ${SSH_KEY} (set SSH_KEY=/path/to/private_key)"
else
  info "ssh -p ${SSH_PORT} -i ${SSH_KEY} droid@127.0.0.1"
  ssh_base=(ssh -p "${SSH_PORT}" -i "${SSH_KEY}"
    -o BatchMode=yes
    -o IdentitiesOnly=yes
    -o ConnectTimeout=10
    -o StrictHostKeyChecking=accept-new)

  # VM cold boot can take ~10-30s: poll `ssh ... true` up to ~60s total.
  # Auth/host-key failures cannot be fixed by waiting, so fail fast on those.
  ssh_start=$SECONDS
  ssh_attempts=0
  ssh_probe_rc=0
  ssh_probe_out=""
  ssh_ready=0
  while :; do
    ssh_attempts=$((ssh_attempts + 1))
    ssh_probe_rc=0
    ssh_probe_out="$("${ssh_base[@]}" droid@127.0.0.1 'true' 2>&1)" || ssh_probe_rc=$?
    if [[ "${ssh_probe_rc}" -eq 0 ]]; then
      ssh_ready=1
      break
    fi
    case "${ssh_probe_out}" in
      *"Permission denied"*|*"Host key verification failed"*|*"REMOTE HOST IDENTIFICATION HAS CHANGED"*|*"Too many authentication failures"*)
        break
        ;;
    esac
    if (( SECONDS - ssh_start >= SSH_READY_BUDGET_SECONDS )); then
      break
    fi
    sleep 3
  done

  if [[ "${ssh_ready}" -ne 1 ]]; then
    fail "ssh to droid@127.0.0.1:${SSH_PORT} not reachable after ${ssh_attempts} attempt(s) / $((SECONDS - ssh_start))s (rc ${ssh_probe_rc})"
    while IFS= read -r line; do
      [[ -n "${line}" ]] && info "${line}"
    done <<< "${ssh_probe_out}"
    case "${ssh_probe_out}" in
      *"Connection closed"*|*"Connection reset"*)
        info "hint: the forwarder or sshd is not up — Terminal > settings > Port control must have 8022 ON,"
        info "      the VM must be running, and inside the VM 'ss -tln' must show :8022"
        ;;
      *"Permission denied"*|*"publickey"*)
        info "hint: authorized_keys is empty or belongs to a different key — inside the VM check"
        info "      'wc -c ~/.ssh/authorized_keys' (expect ~101 bytes), owner droid, mode 600"
        ;;
      *"Connection refused"*)
        connection_refused_hint
        ;;
    esac
  else
    info "ssh reachable after ${ssh_attempts} attempt(s) / $((SECONDS - ssh_start))s"

    if [[ "${PIXNER_OFFLINE}" == "1" ]]; then
      # Offline: never pull. Use an already-present hello-world image, or skip.
      remote_cmd='id; tmux -V; docker --version; if docker image inspect hello-world >/dev/null 2>&1; then docker run --rm --pull=never hello-world | head -2; else echo PIXNER_HELLO_SKIPPED; fi'
    else
      remote_cmd='id; tmux -V; docker --version; docker run --rm hello-world | head -2'
    fi

    ssh_rc=0
    ssh_out="$("${ssh_base[@]}" droid@127.0.0.1 "${remote_cmd}" 2>&1)" || ssh_rc=$?

    if [[ "${ssh_rc}" -eq 0 ]]; then
      pass "ssh command completed"
      while IFS= read -r line; do
        [[ -n "${line}" ]] && info "${line}"
      done <<< "${ssh_out}"
      expect_match "droid uid 1000" "${ssh_out}" 'uid=1000\(droid\)'
      expect_match "tmux installed" "${ssh_out}" 'tmux [0-9]'
      expect_match "docker CLI present" "${ssh_out}" 'Docker version [0-9]'
      if [[ "${PIXNER_OFFLINE}" == "1" ]]; then
        if printf '%s\n' "${ssh_out}" | grep -q 'Hello from Docker'; then
          pass "hello-world ran from the already-present local image (PIXNER_OFFLINE=1; no pull)"
        elif printf '%s\n' "${ssh_out}" | grep -q 'PIXNER_HELLO_SKIPPED'; then
          skip "hello-world skipped: PIXNER_OFFLINE=1 and no local hello-world image is present (no network pull attempted)"
        else
          fail "hello-world did not run under PIXNER_OFFLINE=1 and the local image was reported present (see ssh output above)"
        fi
      else
        expect_match "hello-world ran" "${ssh_out}" 'Hello from Docker'
      fi
    else
      fail "ssh command failed (exit ${ssh_rc})"
      while IFS= read -r line; do
        [[ -n "${line}" ]] && info "${line}"
      done <<< "${ssh_out}"
      case "${ssh_out}" in
        *"Connection closed"*|*"Connection reset"*)
          info "hint: the forwarder or sshd is not up — Terminal > settings > Port control must have 8022 ON,"
          info "      the VM must be running, and inside the VM 'ss -tln' must show :8022"
          ;;
        *"Permission denied"*|*"publickey"*)
          info "hint: authorized_keys is empty or belongs to a different key — inside the VM check"
          info "      'wc -c ~/.ssh/authorized_keys' (expect ~101 bytes), owner droid, mode 600"
          ;;
        *"Connection refused"*)
          connection_refused_hint
          ;;
      esac
      info "after a reboot: unlock the phone, open Terminal in the profile that runs the server, then rerun verify"
    fi

    # --- 6b. effective sshd config must be key-only ----------------------
    keyonly_rc=0
    keyonly_out="$("${ssh_base[@]}" droid@127.0.0.1 'sudo -n sshd -T' 2>&1)" || keyonly_rc=$?
    if [[ "${keyonly_rc}" -ne 0 ]]; then
      fail "could not read effective sshd config via 'sudo -n sshd -T' (exit ${keyonly_rc})"
      while IFS= read -r line; do
        [[ -n "${line}" ]] && info "${line}"
      done <<< "${keyonly_out}"
    else
      keyonly_out="$(printf '%s\n' "${keyonly_out}" | tr -d '\r')"
      expect_match "sshd effective PasswordAuthentication no" "${keyonly_out}" '^passwordauthentication no$'
      expect_match "sshd effective KbdInteractiveAuthentication no" "${keyonly_out}" '^kbdinteractiveauthentication no$'
      expect_match "sshd effective PubkeyAuthentication yes" "${keyonly_out}" '^pubkeyauthentication yes$'
      expect_match "sshd effective PermitRootLogin no" "${keyonly_out}" '^permitrootlogin no$'
      expect_match "sshd effective AuthenticationMethods publickey" "${keyonly_out}" '^authenticationmethods publickey$'
    fi

    # --- 6b2. services enabled for autostart (defense in depth) -----------
    # The setup `persistence` phase proves a restart+lock-screen cycle; this
    # check makes a disabled unit a visible FAIL even on a one-off verify.
    svc_rc=0
    svc_out="$("${ssh_base[@]}" droid@127.0.0.1 'for u in ssh docker; do printf "PIXNER[%s] enabled=%s\n" "$u" "$(systemctl is-enabled $u 2>&1)"; done' 2>&1)" || svc_rc=$?
    if [[ "${svc_rc}" -ne 0 ]]; then
      fail "could not read service enablement (systemctl is-enabled ssh / docker, exit ${svc_rc})"
      while IFS= read -r line; do
        [[ -n "${line}" ]] && info "${line}"
      done <<< "${svc_out}"
    else
      svc_out="$(printf '%s\n' "${svc_out}" | tr -d '\r')"
      for unit in ssh docker; do
        unit_state="$(printf '%s\n' "${svc_out}" | sed -n "s/^PIXNER\[${unit}\] enabled=//p" | head -n 1 | tr -d '[:space:]')"
        if [[ "${unit_state}" == "enabled" ]]; then
          pass "${unit}.service is enabled (autostarts on VM boot)"
        else
          fail "${unit}.service is not enabled (state=${unit_state:-missing}) — it will not autostart after a VM restart"
          info "hint: inside the VM run: sudo systemctl enable ${unit}.service (then rerun verify; the setup 'persistence' phase proves it survives a restart)"
        fi
      done
    fi

    # --- 6c. VM RAM >= 3000 MB total (report actual) ----------------------
    ram_rc=0
    ram_out="$("${ssh_base[@]}" droid@127.0.0.1 'free -m' 2>&1)" || ram_rc=$?
    ram_total="$(printf '%s\n' "${ram_out}" | tr -d '\r' | awk '/^Mem:/ { print $2; exit }')"
    if [[ "${ram_rc}" -ne 0 || ! "${ram_total}" =~ ^[0-9]+$ ]]; then
      fail "could not read VM RAM from 'free -m' (exit ${ram_rc})"
      while IFS= read -r line; do
        [[ -n "${line}" ]] && info "${line}"
      done <<< "${ram_out}"
    elif (( 10#${ram_total} >= 3000 )); then
      pass "VM RAM total ${ram_total} MB (>= 3000 MB required)"
    else
      fail "VM RAM total ${ram_total} MB is below 3000 MB — set Memory size ~4 GB in Terminal settings and restart the VM"
    fi
  fi
fi
fi

finish
