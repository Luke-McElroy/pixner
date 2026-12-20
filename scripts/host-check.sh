#!/usr/bin/env bash
# host-check.sh — read-only preflight for the phone <-> host USB link.
#
# Checks, in order:
#   1. adb is locatable
#   2. exactly one device is attached and in state "device" (not unauthorized)
#   3. `pm list users` answers (device is booted and adb shell works)
#   4. the current foreground user can be read
#   5. `dumpsys battery` reports the charge state
#
# Nothing here writes to the phone. It is safe to run at any time and is the
# first thing to run before touching the device. Exits non-zero if any check
# fails.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/find-adb.sh
source "${SCRIPT_DIR}/find-adb.sh"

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

# --- 2. exactly one authorized device -------------------------------------
# `adb devices -l` prints a header line, then one line per transport:
#   <serial>   device usb:1-1 product:... model:Pixel_6 device:... transport_id:1
# Later scripts call adb without -s, so more than one transport is ambiguous.
devices_raw="$("${ADB_BIN}" devices -l 2>&1 || true)"
device_lines="$(printf '%s\n' "${devices_raw}" | awk 'NR > 1 && NF > 0')"
device_count="$(printf '%s\n' "${device_lines}" | awk 'NF > 0' | wc -l | tr -d ' ')"

if [[ "${device_count}" -eq 0 ]]; then
  fail "no device attached: plug the phone in with a data-capable USB cable, unlock it, and make sure 'USB debugging' is enabled in the owner profile (accept the RSA prompt)"
  finish
fi

if [[ "${device_count}" -gt 1 ]]; then
  fail "multiple devices attached (${device_count}); host scripts address the only device, so disconnect extras"
  while IFS= read -r line; do
    [[ -n "${line}" ]] && info "${line}"
  done <<< "${device_lines}"
  finish
fi

# State column: "device" = ready, "unauthorized" = RSA prompt not accepted yet,
# "offline"/"no permissions" = cable/mode/adb server problem.
device_state="$(printf '%s\n' "${device_lines}" | awk '{print $2}')"
if [[ "${device_state}" != "device" ]]; then
  case "${device_state}" in
    unauthorized)
      fail "device state is 'unauthorized': unlock the phone and tap 'Allow' on the 'Allow USB debugging?' dialog (tick 'Always allow')"
      ;;
    *)
      fail "device state is '${device_state}' (expected 'device'): check the cable and USB mode (File transfer), or try 'adb kill-server; adb start-server'"
      ;;
  esac
  finish
fi
pass "exactly one device attached and authorized"

# --- 3. users list --------------------------------------------------------
# `pm list users` answers only when the device is booted and adb shell works.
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

# --- 4. current foreground user -------------------------------------------
# Developer options and USB debugging exist only on the owner profile (user 0),
# so this should print 0 while we are in the preflight/guest-setup phase.
current_user="$("${ADB_BIN}" shell am get-current-user 2>&1 | tr -d '\r' | tr -d '[:space:]' || true)"
if [[ "${current_user}" =~ ^[0-9]+$ ]]; then
  pass "current foreground user: ${current_user}"
  if [[ "${current_user}" == "0" ]]; then
    info "owner profile is in the foreground (expected before the Guest profile is created)"
  else
    info "foreground user is not 0 — USB debugging lives in the owner profile; switch back to owner before running setup"
  fi
else
  fail "could not read current user (got '${current_user}')"
fi

# --- 5. battery -----------------------------------------------------------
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
