#!/usr/bin/env bash
# host-check.sh — read-only preflight for the phone <-> host USB link.
#
# Checks, in order:
#   1. adb is locatable
#   2. exactly one device is attached and reaches state "device" within 15s
#      (unauthorized / offline / absent are reported distinctly)
#   3. `pm list users` answers (device is booted and adb shell works)
#   4. the built-in Linux Terminal package is present on the device (any user)
#   5. the current foreground user is 0 (owner profile; setup preflight)
#   6. `dumpsys battery` reports the charge state
#
# Nothing here writes to the phone. It is safe to run at any time and is the
# first thing to run before touching the device. Exits non-zero if any check
# fails. Device serials are never printed (only counts and states).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/find-adb.sh
source "${SCRIPT_DIR}/find-adb.sh"

TERMINAL_PKG="com.android.virtualization.terminal"
DEVICE_WAIT_SECONDS=15

PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$*"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s\n' "$*"; }
info() { printf '      %s\n' "$*"; }

finish() {
  printf '\nhost-check summary: %d passed, %d failed\n' "${PASS}" "${FAIL}"
  if [[ "${FAIL}" -ne 0 ]]; then
    exit 1
  fi
}

# --- 1. adb ---------------------------------------------------------------
if ! ADB_BIN="$(find_adb)"; then
  fail "adb not found — install platform-tools (macOS: brew install --cask android-platform-tools) or set ADB=/path/to/adb"
  finish
fi
pass "adb: ${ADB_BIN}"

# --- 2. exactly one authorized device (bounded wait) ----------------------
# `adb devices` prints a header line, then one line per transport:
#   <serial>   <state>
# The serial is never printed by this script: only the transport count and
# the state column are used. Later scripts call adb without -s, so more than
# one transport is ambiguous.
# States: "device" = ready, "unauthorized" = RSA prompt not accepted yet,
# "offline" / "authorizing" / "no permissions" = cable/mode/adb server issue.
device_count=0
device_state=""
start=$SECONDS
while :; do
  devices_raw="$("${ADB_BIN}" devices 2>/dev/null || true)"
  states="$(printf '%s\n' "${devices_raw}" | awk 'NR > 1 && NF > 0 && $1 !~ /^\*/ { print $2 }')"
  device_count="$(printf '%s\n' "${states}" | awk 'NF > 0' | wc -l | tr -d ' ')"
  device_state="$(printf '%s\n' "${states}" | awk 'NF > 0 { print; exit }')"
  if [[ "${device_count}" -eq 1 && "${device_state}" == "device" ]]; then
    break
  fi
  if [[ "${device_count}" -gt 1 ]]; then
    break
  fi
  if (( SECONDS - start >= DEVICE_WAIT_SECONDS )); then
    break
  fi
  sleep 1
done
elapsed=$((SECONDS - start))

if [[ "${device_count}" -eq 0 ]]; then
  fail "no device attached after ${elapsed}s wait: plug the phone in with a data-capable USB cable, unlock it, and make sure 'USB debugging' is enabled in the owner profile (accept the RSA prompt)"
  info "if the phone is connected: unlock it, check USB mode is File transfer, and try 'adb kill-server; adb start-server'"
  finish
fi

if [[ "${device_count}" -gt 1 ]]; then
  fail "multiple devices attached (${device_count}); host scripts address the only device, so disconnect extras"
  finish
fi

if [[ "${device_state}" != "device" ]]; then
  case "${device_state}" in
    unauthorized)
      fail "device state is 'unauthorized' after ${elapsed}s wait: unlock the phone and tap 'Allow' on the 'Allow USB debugging?' dialog (tick 'Always allow')"
      ;;
    offline)
      fail "device state is 'offline' after ${elapsed}s wait: check the cable and USB mode (File transfer), or run 'adb kill-server; adb start-server' and replug"
      ;;
    *)
      fail "device state is '${device_state}' after ${elapsed}s wait (expected 'device'): check the cable and USB mode (File transfer), or try 'adb kill-server; adb start-server'"
      ;;
  esac
  finish
fi
pass "exactly one device attached and authorized (state=device after ${elapsed}s)"

# --- 3. users list --------------------------------------------------------
# `pm list users` answers only when the device is booted and adb shell works.
# UserInfo records carry no device serial, so they are safe to show.
users_raw="$("${ADB_BIN}" shell pm list users 2>&1 | tr -d '\r' || true)"
if printf '%s\n' "${users_raw}" | grep -q 'UserInfo{'; then
  pass "pm list users answered"
  while IFS= read -r line; do
    [[ -n "${line}" ]] && info "${line}"
  done <<< "${users_raw}"
else
  fail "pm list users gave no user records — the device may still be booting, or the screen is locked and adb is not ready"
  [[ -n "${users_raw}" ]] && info "${users_raw}"
  finish
fi

# --- 4. built-in Linux Terminal package -----------------------------------
# `pm list packages` (without --user restrictions) aggregates installed
# packages on the device, including disabled ones; the Terminal package ships
# disabled for guest users, so the name check must not require enabled state.
pkg_list="$("${ADB_BIN}" shell pm list packages 2>/dev/null | tr -d '\r' || true)"
if printf '%s\n' "${pkg_list}" | grep -qx "package:${TERMINAL_PKG}"; then
  pass "Terminal package ${TERMINAL_PKG} is present on the device"
else
  fail "Terminal package ${TERMINAL_PKG} is NOT present on this device — unsupported device/Android build: the Linux Terminal requires Android 15+ with the Linux development environment (enable it via Settings -> System -> Developer options -> Linux development environment, or update Android)."
  info "without the built-in Terminal there is no Debian VM to host sshd/Docker; the rest of pixel-vps cannot proceed"
fi

# --- 5. current foreground user (owner-only setup preflight) --------------
# Developer options and USB debugging exist only on the owner profile (user 0),
# so setup phases require current user 0. verify.sh does NOT depend on this:
# it can be run while the Guest profile is foreground (pass GUEST_ID=<n>).
current_user="$("${ADB_BIN}" shell am get-current-user 2>&1 | tr -d '\r' | tr -d '[:space:]' || true)"
if [[ ! "${current_user}" =~ ^[0-9]+$ ]]; then
  fail "could not read the current foreground user (got '${current_user}')"
elif [[ "${current_user}" == "0" ]]; then
  pass "current foreground user is 0 (owner profile — required for setup)"
else
  fail "current foreground user is ${current_user}, not 0 (owner): switch the phone to the owner profile before setup — USB debugging and Developer options are owner-scoped. (scripts/verify.sh remains usable from the Guest profile when GUEST_ID=<guest_id> is set in the environment.)"
fi

# --- 6. battery -----------------------------------------------------------
# Summary only: the charge-limit keys themselves are read by set-charge-limit.sh.
battery_summary="$("${ADB_BIN}" shell dumpsys battery 2>&1 | tr -d '\r' | awk '
  /AC powered|USB powered|Wireless powered|status:|level:|Charging state:|Charging policy:/ { print }
' || true)"
if [[ -n "${battery_summary}" ]]; then
  pass "dumpsys battery responded"
  while IFS= read -r line; do
    [[ -n "${line}" ]] && info "${line}"
  done <<< "${battery_summary}"
else
  fail "dumpsys battery returned no recognizable lines"
fi

finish
