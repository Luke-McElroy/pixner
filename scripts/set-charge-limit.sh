#!/usr/bin/env bash
# set-charge-limit.sh — turn on Android's native 80% charge limit (no root).
#
# HOW IT WORKS: two Settings.Secure keys per Android user, writable over adb on
# a stock phone:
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
# WHY BOTH USER 0 AND THE GUEST PROFILE: the keys are PER-USER and charging is
# governed by the foreground user's copy. While the Guest profile is in the
# foreground (normal for this server) the Guest's copy is the operative one;
# the owner copy (user 0) applies when the owner profile is foreground. Observed
# 2026-12-26 with the Guest foreground: user 0 had adaptive_charging_enabled=0
# and charge_optimization_mode=1, but the Guest's copy still had
# charge_optimization_mode=0 with Adaptive Charging unset, and the battery
# charged 90 -> 92% (status 2, Charging policy 1). Writing the Guest's
# adaptive_charging_enabled 0 then charge_optimization_mode 1 flipped dumpsys
# to Charging policy 2 / Charging state 4 / status 4 within ~10s. So with no
# arguments this script applies the ordered pair to user 0 AND to the Guest
# profile (if one exists), in that order per user.
#
# There is NO `cmd battery` command for this on stock Android, and arbitrary
# percentages (e.g. 70%) require root, which is unavailable on a stock phone.
# 80% is the only native choice.
#
# Usage:
#   set-charge-limit.sh              # user 0 AND the Guest profile (if present)
#   set-charge-limit.sh --user <id>  # only that one user (explicit override)
#   set-charge-limit.sh --guest-id <n>  # explicitly select one Guest among several
#
# Env overrides:
#   GUEST_ID  guest user id if already known (default: auto-detect; ambiguity is refused)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/find-adb.sh
source "${SCRIPT_DIR}/find-adb.sh"
# shellcheck source=scripts/guest-common.sh
source "${SCRIPT_DIR}/guest-common.sh"

EXPLICIT_USER=""
EXPLICIT_GUEST_ID=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)
      if [[ $# -lt 2 ]]; then
        printf 'set-charge-limit: --user needs a value\n' >&2
        exit 2
      fi
      EXPLICIT_USER="$2"
      shift 2
      ;;
    --user=*)
      EXPLICIT_USER="${1#--user=}"
      shift
      ;;
    --guest-id)
      if [[ $# -lt 2 ]]; then
        printf 'set-charge-limit: --guest-id needs a value\n' >&2
        exit 2
      fi
      EXPLICIT_GUEST_ID="$2"
      shift 2
      ;;
    --guest-id=*)
      EXPLICIT_GUEST_ID="${1#--guest-id=}"
      shift
      ;;
    -h|--help)
      printf 'usage: %s [--user <id>] [--guest-id <n>]   (default: user 0 AND the Guest profile if one exists)\n' "$0"
      exit 0
      ;;
    *)
      printf 'set-charge-limit: unknown argument: %s\n' "$1" >&2
      exit 2
      ;;
  esac
done

if [[ -n "${EXPLICIT_USER}" ]] && ! [[ "${EXPLICIT_USER}" =~ ^[0-9]+$ ]]; then
  printf 'set-charge-limit: --user must be a numeric user id, got "%s"\n' "${EXPLICIT_USER}" >&2
  exit 2
fi
if [[ -n "${EXPLICIT_GUEST_ID}" ]] && ! [[ "${EXPLICIT_GUEST_ID}" =~ ^[0-9]+$ ]]; then
  printf 'set-charge-limit: --guest-id must be a numeric user id, got "%s"\n' "${EXPLICIT_GUEST_ID}" >&2
  exit 2
fi
if [[ -n "${EXPLICIT_GUEST_ID}" ]]; then
  if [[ -n "${GUEST_ID:-}" && "${GUEST_ID}" != "${EXPLICIT_GUEST_ID}" ]]; then
    printf 'set-charge-limit: GUEST_ID=%s disagrees with --guest-id %s; refusing to guess\n' "${GUEST_ID}" "${EXPLICIT_GUEST_ID}" >&2
    exit 2
  fi
  GUEST_ID="${EXPLICIT_GUEST_ID}"
fi

if ! ADB_BIN="$(find_adb)"; then
  printf 'set-charge-limit: adb not found (set ADB=/path/to/adb or install platform-tools)\n' >&2
  exit 1
fi

adb_shell() { "${ADB_BIN}" shell "$@"; }

TARGET_USERS=()
TARGET_LABELS=()

if [[ -n "${EXPLICIT_USER}" ]]; then
  printf 'set-charge-limit: targeting only user %s (explicit --user)\n' "${EXPLICIT_USER}"
  TARGET_USERS=("${EXPLICIT_USER}")
  if [[ "${EXPLICIT_USER}" == "0" ]]; then
    TARGET_LABELS=("owner")
  elif [[ -n "${GUEST_ID:-}" && "${EXPLICIT_USER}" == "${GUEST_ID}" ]]; then
    TARGET_LABELS=("guest")
  else
    TARGET_LABELS=("user ${EXPLICIT_USER}")
  fi
else
  GUEST_ID="${GUEST_ID:-}"
  if [[ -n "${GUEST_ID}" ]] && ! [[ "${GUEST_ID}" =~ ^[0-9]+$ ]]; then
    printf 'set-charge-limit: GUEST_ID must be a numeric user id, got "%s"\n' "${GUEST_ID}" >&2
    exit 2
  fi
  if [[ -z "${GUEST_ID}" ]]; then
    combined="$(read_user_listing)"
    guest_ids="$(find_guest_ids "${combined}" || true)"
    guest_count=0
    if [[ -n "${guest_ids}" ]]; then
      guest_count="$(printf '%s\n' "${guest_ids}" | awk 'NF > 0' | wc -l | tr -d ' ')"
    fi
    if [[ "${guest_count}" -gt 1 ]]; then
      printf 'set-charge-limit: found %d GUEST-type users — ambiguous, refusing to guess which one is the server.\n' "${guest_count}" >&2
      while IFS= read -r id; do
        [[ -n "${id}" ]] && printf 'set-charge-limit:   user id=%s type=GUEST\n' "${id}" >&2
      done <<< "${guest_ids}"
      printf 'set-charge-limit: rerun with GUEST_ID=<n> or --guest-id <n> to select one explicitly (no users were modified).\n' >&2
      exit 1
    fi
    if [[ "${guest_count}" -eq 1 ]]; then
      GUEST_ID="${guest_ids}"
    fi
  fi
  TARGET_USERS=(0)
  TARGET_LABELS=("owner")
  if [[ -n "${GUEST_ID}" && "${GUEST_ID}" != "0" ]]; then
    printf 'set-charge-limit: targeting user 0 (owner) and user %s (guest — operative while the Guest is foreground)\n' "${GUEST_ID}"
    TARGET_USERS+=("${GUEST_ID}")
    TARGET_LABELS+=("guest")
  else
    printf 'set-charge-limit: targeting user 0 (owner); no Guest profile found — run scripts/setup-guest.sh if this phone should have one\n'
    printf '                   (a Guest created later gets its own copy of these keys; re-run this script)\n'
  fi
fi

rc=0
idx=0
for USER_ID in "${TARGET_USERS[@]}"; do
  label="${TARGET_LABELS[${idx}]}"
  idx=$((idx + 1))

  # --- write, in the mandatory order (for this user) ----------------------
  adb_shell settings put --user "${USER_ID}" secure adaptive_charging_enabled 0
  adb_shell settings put --user "${USER_ID}" secure charge_optimization_mode 1

  # --- read both keys back for this user ----------------------------------
  adaptive="$(adb_shell settings get --user "${USER_ID}" secure adaptive_charging_enabled | tr -d '\r')"
  mode="$(adb_shell settings get --user "${USER_ID}" secure charge_optimization_mode | tr -d '\r')"
  printf '\nuser %s (%s):\n' "${USER_ID}" "${label}"
  printf '  adaptive_charging_enabled=%s (want 0)\n' "${adaptive}"
  printf '  charge_optimization_mode=%s (want 1 = Limit to 80%%)\n' "${mode}"

  user_rc=0
  if [[ "${adaptive}" != "0" ]]; then
    printf 'set-charge-limit: FAIL: user %s (%s): adaptive_charging_enabled did not read back 0\n' "${USER_ID}" "${label}" >&2
    user_rc=1
  fi
  if [[ "${mode}" != "1" ]]; then
    printf 'set-charge-limit: FAIL: user %s (%s): charge_optimization_mode did not read back 1\n' "${USER_ID}" "${label}" >&2
    user_rc=1
  fi
  if [[ "${user_rc}" -eq 0 ]]; then
    printf 'set-charge-limit: PASS: user %s (%s): adaptive_charging_enabled=0 charge_optimization_mode=1\n' "${USER_ID}" "${label}"
  else
    rc=1
  fi
done

# --- battery state --------------------------------------------------------
# Expected steady state on AC with the limit active: level near 80,
# status 4 (not charging), Charging state 4, Charging policy 2.
# Printed when user 0 is among the targets (always, unless an explicit --user
# targets only some other user).
print_battery=0
for USER_ID in "${TARGET_USERS[@]}"; do
  if [[ "${USER_ID}" == "0" ]]; then
    print_battery=1
  fi
done
if [[ "${print_battery}" -eq 1 ]]; then
  printf '\ndumpsys battery:\n'
  adb_shell dumpsys battery | tr -d '\r' | awk '
    /AC powered|status:|level:|Charging state:|Charging policy:/ { print "  " $0 }
  '
fi

if [[ "${rc}" -eq 0 ]]; then
  targets_desc=""
  for i in "${!TARGET_USERS[@]}"; do
    if [[ -n "${targets_desc}" ]]; then
      targets_desc+=", "
    fi
    targets_desc+="user ${TARGET_USERS[$i]} (${TARGET_LABELS[$i]})"
  done
  printf '\nset-charge-limit: PASS: limit enabled for %s (steady state on AC: near 80%%, status 4, Charging state 4, policy 2)\n' "${targets_desc}"
fi
exit "${rc}"
