#!/usr/bin/env bash
# set-charge-limit.sh — turn on Android's native 80% charge limit (no root).
#
# HOW IT WORKS: two Settings.Secure keys, writable over adb on a stock phone:
#
#   adaptive_charging_enabled = 0   FIRST
#   charge_optimization_mode  = 1   SECOND   (1 = "Limit to 80%")
#
# WHY THIS ORDER MATTERS: Adaptive Charging and the 80% limit are two
# controllers for the same charge profile. On the verified Pixel 6 build the
# adaptive logic wins while it is enabled: writing charge_optimization_mode=1
# underneath an enabled Adaptive Charging leaves the limit ineffective (it does
# not hold the way it should). Disabling Adaptive Charging first and only then
# selecting the limit is what makes it hold — confirmed on AC power at 80%:
#   dumpsys battery: status 4 (not charging), Charging state 4, Charging policy 2
# Roughly every 10th cycle the phone still does a full 100% calibration charge;
# that is by design, not a failure.
#
# There is NO `cmd battery` command for this on stock Android, and arbitrary
# percentages (e.g. 70%) require root, which is unavailable on a stock phone.
# 80% is the only native choice.
#
# Targets the owner user (user 0) by default: the setting is per-user and the
# owner is the only profile that matters for charging.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/find-adb.sh
source "${SCRIPT_DIR}/find-adb.sh"

USER_ID=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)
      if [[ $# -lt 2 ]]; then
        printf 'set-charge-limit: --user needs a value\n' >&2
        exit 2
      fi
      USER_ID="$2"
      shift 2
      ;;
    --user=*)
      USER_ID="${1#--user=}"
      shift
      ;;
    -h|--help)
      printf 'usage: %s [--user <id>]   (default user 0 = the owner profile)\n' "$0"
      exit 0
      ;;
    *)
      printf 'set-charge-limit: unknown argument: %s\n' "$1" >&2
      exit 2
      ;;
  esac
done

if ! [[ "${USER_ID}" =~ ^[0-9]+$ ]]; then
  printf 'set-charge-limit: --user must be a numeric user id, got "%s"\n' "${USER_ID}" >&2
  exit 2
fi

if [[ "${USER_ID}" != "0" ]]; then
  printf 'set-charge-limit: WARNING: targeting user %s instead of owner user 0; the charge limit normally belongs to the owner profile\n' "${USER_ID}" >&2
else
  printf 'set-charge-limit: targeting user 0 (the owner profile — the default for this setting)\n'
fi

if ! ADB_BIN="$(find_adb)"; then
  printf 'set-charge-limit: adb not found (set ADB=/path/to/adb or install platform-tools)\n' >&2
  exit 1
fi

adb_shell() { "${ADB_BIN}" shell "$@"; }

# --- write, in the mandatory order ----------------------------------------
adb_shell settings put --user "${USER_ID}" secure adaptive_charging_enabled 0
adb_shell settings put --user "${USER_ID}" secure charge_optimization_mode 1

# --- read both keys back --------------------------------------------------
adaptive="$(adb_shell settings get --user "${USER_ID}" secure adaptive_charging_enabled | tr -d '\r')"
mode="$(adb_shell settings get --user "${USER_ID}" secure charge_optimization_mode | tr -d '\r')"
printf 'adaptive_charging_enabled=%s (want 0)\n' "${adaptive}"
printf 'charge_optimization_mode=%s (want 1 = Limit to 80%%)\n' "${mode}"

# --- battery state --------------------------------------------------------
# Expected steady state on AC with the limit active: level near 80,
# status 4 (not charging), Charging state 4, Charging policy 2.
if [[ "${USER_ID}" == "0" ]]; then
  printf '\ndumpsys battery:\n'
  adb_shell dumpsys battery | tr -d '\r' | awk '
    /AC powered|status:|level:|Charging state:|Charging policy:/ { print "  " $0 }
  '
fi

rc=0
if [[ "${adaptive}" != "0" ]]; then
  printf 'set-charge-limit: FAIL: adaptive_charging_enabled did not read back 0\n' >&2
  rc=1
fi
if [[ "${mode}" != "1" ]]; then
  printf 'set-charge-limit: FAIL: charge_optimization_mode did not read back 1\n' >&2
  rc=1
fi
if [[ "${rc}" -eq 0 ]]; then
  printf '\nset-charge-limit: PASS: limit enabled (steady state on AC: near 80%%, status 4, Charging state 4, policy 2)\n'
fi
exit "${rc}"
