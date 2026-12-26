#!/usr/bin/env bash
# verify.sh — end-to-end re-verification of the pixel-vps stack, run on the
# host while the phone is plugged in and the Guest profile's Terminal app is
# open (VM running, Port control 8022 enabled).
#
# Read-only on the phone's content; the only side effects are host-side:
#   * (re)creates the adb forward tcp:8022 -> tcp:8022
#   * SSH may add 127.0.0.1 to ~/.ssh/known_hosts (StrictHostKeyChecking=accept-new)
#   * `docker run --rm hello-world` pulls and removes a tiny container in the VM
#
# Env overrides:
#   SSH_KEY   private key for droid@127.0.0.1        (default: ~/.ssh/id_ed25519_pixel)
#   SSH_PORT  host-side forwarded port               (default: 8022)
#   GUEST_ID  guest user id if already known         (default: auto-detect)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/find-adb.sh
source "${SCRIPT_DIR}/find-adb.sh"

TERMINAL_PKG="com.android.virtualization.terminal"
SSH_PORT="${SSH_PORT:-8022}"
SSH_KEY="${SSH_KEY:-${HOME}/.ssh/id_ed25519_pixel}"
GUEST_ID="${GUEST_ID:-}"

PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$*"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s\n' "$*"; }
info() { printf '      %s\n' "$*"; }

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

# --- 1. adb + single authorized device ------------------------------------
if ! ADB_BIN="$(find_adb)"; then
  fail "adb not found (set ADB=/path/to/adb or install platform-tools)"
  finish
fi
pass "adb: ${ADB_BIN}"

adb_shell() { "${ADB_BIN}" shell "$@" | tr -d '\r'; }

devices_raw="$("${ADB_BIN}" devices -l 2>&1 || true)"
device_lines="$(printf '%s\n' "${devices_raw}" | awk 'NR > 1 && NF > 0')"
device_count="$(printf '%s\n' "${device_lines}" | awk 'NF > 0' | wc -l | tr -d ' ')"
if [[ "${device_count}" -ne 1 ]]; then
  fail "expected exactly one adb device, found ${device_count} (plug in the phone, accept the RSA prompt, unplug extras)"
  while IFS= read -r line; do
    [[ -n "${line}" ]] && info "${line}"
  done <<< "${device_lines}"
  finish
fi
device_state="$(printf '%s\n' "${device_lines}" | awk '{print $2}')"
if [[ "${device_state}" != "device" ]]; then
  fail "device state is '${device_state}' (unauthorized? unlock the phone and accept the RSA prompt)"
  finish
fi
pass "one device attached, state=device"

# --- 2. Guest profile + Terminal enabled for it ---------------------------
# find_guest_id is kept in sync with scripts/setup-guest.sh: it reads
# `UserInfo{<id>:<name>:<flags> ...}` records from cmd user list -v /
# dumpsys user / pm list users and treats a record as GUEST when the literal
# token GUEST appears (flags/type, e.g. type=full.GUEST) or the name is
# "Guest".
find_guest_id() {
  local listing="$1" line id name
  while IFS= read -r line; do
    [[ "${line}" == *"UserInfo{"* ]] || continue
    id="$(printf '%s\n' "${line}" | sed -n 's/.*UserInfo{\([0-9][0-9]*\):.*/\1/p')"
    [[ -n "${id}" ]] || continue
    name="$(printf '%s\n' "${line}" | sed -n 's/.*UserInfo{[0-9][0-9]*:\([^:}]*\).*/\1/p')"
    if [[ "${line}" == *GUEST* ]] || printf '%s' "${name}" | grep -qiE '^guest([[:space:]]|$)'; then
      printf '%s\n' "${id}"
      return 0
    fi
  done <<< "${listing}"
  return 1
}

list_verbose="$(adb_shell cmd user list -v 2>/dev/null || true)"
list_dump="$(adb_shell dumpsys user 2>/dev/null || true)"
list_pm="$(adb_shell pm list users 2>/dev/null || true)"
combined="${list_verbose}"$'\n'"${list_dump}"$'\n'"${list_pm}"

if [[ -z "${GUEST_ID}" ]]; then
  GUEST_ID="$(find_guest_id "${combined}" || true)"
fi

if [[ -n "${GUEST_ID}" ]]; then
  pass "Guest profile present: user ${GUEST_ID}"
else
  fail "no GUEST-type user found — run scripts/setup-guest.sh from the owner profile"
fi

if [[ -n "${GUEST_ID}" ]]; then
  pkg_dump="$(adb_shell dumpsys package "${TERMINAL_PKG}" 2>/dev/null || true)"
  user_state="$(printf '%s\n' "${pkg_dump}" | awk -v uid="${GUEST_ID}" '
    $0 ~ "^[[:space:]]*User " uid ":" { inside = 1; print; next }
    inside && $0 ~ "^[[:space:]]*User [0-9]+:" { inside = 0 }
    inside { print }
  ')"
  if [[ -n "${user_state}" ]] \
    && printf '%s\n' "${user_state}" | grep -Eq '(^|[[:space:]])installed=true([[:space:]]|$)' \
    && printf '%s\n' "${user_state}" | grep -Eq '(^|[[:space:]])enabled=1([[:space:]]|$)'; then
    pass "terminal package installed=true enabled=1 for user ${GUEST_ID}"
  else
    fail "terminal package not enabled for user ${GUEST_ID} (run scripts/setup-guest.sh)"
  fi

  enabled_pkgs="$(adb_shell pm list packages --user "${GUEST_ID}" -e 2>/dev/null || true)"
  expect_match "terminal package listed by pm list packages --user ${GUEST_ID} -e" \
    "${enabled_pkgs}" "^package:${TERMINAL_PKG}\$"
fi

# --- 3. charge limit on user 0 and the Guest profile (if present) ---------
adaptive="$(adb_shell settings get --user 0 secure adaptive_charging_enabled 2>/dev/null || true)"
mode="$(adb_shell settings get --user 0 secure charge_optimization_mode 2>/dev/null || true)"
if [[ "${mode}" == "1" && "${adaptive}" == "0" ]]; then
  pass "charge limit set on user 0 (adaptive_charging_enabled=0, charge_optimization_mode=1)"
else
  fail "charge limit not set on user 0 (adaptive_charging_enabled=${adaptive}, charge_optimization_mode=${mode}); run scripts/set-charge-limit.sh"
fi

if [[ -n "${GUEST_ID}" ]]; then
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

# --- 5. adb forward -------------------------------------------------------
# Remove first: a stale forward on the same local port would otherwise make
# `adb forward` fail to bind/listen.
"${ADB_BIN}" forward --remove "tcp:${SSH_PORT}" >/dev/null 2>&1 || true
if "${ADB_BIN}" forward "tcp:${SSH_PORT}" "tcp:${SSH_PORT}" >/dev/null 2>&1; then
  forward_list="$("${ADB_BIN}" forward --list 2>/dev/null | tr -d '\r' || true)"
  if printf '%s\n' "${forward_list}" | grep -q "tcp:${SSH_PORT} tcp:${SSH_PORT}"; then
    pass "adb forward tcp:${SSH_PORT} -> tcp:${SSH_PORT} active"
  else
    fail "adb forward returned success but forward --list does not show tcp:${SSH_PORT}"
    info "${forward_list}"
  fi
else
  fail "adb forward tcp:${SSH_PORT} tcp:${SSH_PORT} failed (stale forward? try: adb forward --remove tcp:${SSH_PORT})"
fi

# --- 6. SSH into the VM through the forward -------------------------------
if [[ ! -r "${SSH_KEY}" ]]; then
  fail "SSH key not readable: ${SSH_KEY} (set SSH_KEY=/path/to/private_key)"
else
  info "ssh -p ${SSH_PORT} -i ${SSH_KEY} droid@127.0.0.1"
  ssh_rc=0
  ssh_out="$(ssh -p "${SSH_PORT}" -i "${SSH_KEY}" \
      -o BatchMode=yes \
      -o IdentitiesOnly=yes \
      -o ConnectTimeout=10 \
      -o StrictHostKeyChecking=accept-new \
      droid@127.0.0.1 \
      'id; tmux -V; docker --version; docker run --rm hello-world | head -2' 2>&1)" || ssh_rc=$?

  if [[ "${ssh_rc}" -eq 0 ]]; then
    pass "ssh command completed"
    while IFS= read -r line; do
      [[ -n "${line}" ]] && info "${line}"
    done <<< "${ssh_out}"
    expect_match "droid uid 1000" "${ssh_out}" 'uid=1000\(droid\)'
    expect_match "tmux installed" "${ssh_out}" 'tmux [0-9]'
    expect_match "docker CLI present" "${ssh_out}" 'Docker version [0-9]'
    expect_match "hello-world ran" "${ssh_out}" 'Hello from Docker'
  else
    fail "ssh to droid@127.0.0.1:${SSH_PORT} failed (exit ${ssh_rc})"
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
        info "hint: nothing is listening on the host-side forward — the VM (Terminal app) is probably not running"
        ;;
    esac
  fi
fi

finish
