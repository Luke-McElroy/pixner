#!/usr/bin/env bash
# setup-guest.sh — idempotently ensure a Guest profile exists and that the
# built-in Linux Terminal package is enabled for it.
#
# WHY a Guest profile: on stock Android the Developer Options / USB debugging
# and the Linux Terminal app belong to the owner profile; a guest profile gets
# com.android.virtualization.terminal in the disabled state. ADB is restricted
# to the owner, so the phone is driven from the owner profile while the server
# (Terminal + Debian VM) lives in a Guest profile that is kept permanently
# (Android's guest is persistent while "All guests ephemeral" is false; the
# verified phone reports type full.GUEST, "All guests ephemeral: false").
# `pm enable --user <guest_id> ...` is the supported way to re-enable the
# Terminal for that guest.
#
# GUARDRAIL: this script never removes or deletes users, and must never be
# extended to do so — tapping "Remove guest" (or `pm remove-user`) destroys the
# VM disk, the SSH keys and the Docker images. See SECURITY.md.
#
# Output: progress lines on stdout; the LAST line is always GUEST_ID=<n>.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/find-adb.sh
source "${SCRIPT_DIR}/find-adb.sh"

TERMINAL_PKG="com.android.virtualization.terminal"

if ! ADB_BIN="$(find_adb)"; then
  printf 'setup-guest: adb not found (set ADB=/path/to/adb or install platform-tools)\n' >&2
  exit 1
fi

adb_shell() { "${ADB_BIN}" shell "$@" | tr -d '\r'; }

# find_guest_id <listing> — print the id of a GUEST-type user, else return 1.
#
# Listings parsed (all carry `UserInfo{<id>:<name>:<flags> ...}` records):
#   cmd user list -v   (flags/type field; best signal)
#   dumpsys user       (same records, sometimes with type=full.GUEST)
#   pm list users      (name only; fallback)
# A record counts as GUEST when the literal token GUEST appears in its flags /
# type (e.g. flags=...GUEST... or type=full.GUEST) or when its name is "Guest"
# (the name `pm create-user --guest Guest` assigns, and what Settings uses).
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

# --- discover an existing guest -------------------------------------------
list_verbose="$(adb_shell cmd user list -v 2>/dev/null || true)"
list_dump="$(adb_shell dumpsys user 2>/dev/null || true)"
list_pm="$(adb_shell pm list users 2>/dev/null || true)"
combined="${list_verbose}"$'\n'"${list_dump}"$'\n'"${list_pm}"

if ! printf '%s\n' "${combined}" | grep -q 'UserInfo{'; then
  printf 'setup-guest: could not read the user list; is the phone unlocked and authorized? (run scripts/host-check.sh)\n' >&2
  exit 1
fi

guest_id="$(find_guest_id "${combined}" || true)"

if [[ -n "${guest_id}" ]]; then
  printf 'setup-guest: reusing existing Guest profile id=%s\n' "${guest_id}"
  # Show the matched record(s) so the caller can eyeball the flags/type.
  printf '%s\n' "${combined}" | grep -m 2 "UserInfo{${guest_id}:" | sed 's/^/  /'
else
  # --guest marks the new user FLAG_GUEST (type full.GUEST); the name "Guest"
  # is what Settings uses too. Output is: "Success: created user id <n>".
  printf 'setup-guest: no Guest profile found; creating one\n'
  create_out="$(adb_shell pm create-user --guest Guest || true)"
  guest_id="$(printf '%s\n' "${create_out}" | sed -n 's/.*created user id \([0-9][0-9]*\).*/\1/p')"
  if [[ -z "${guest_id}" ]]; then
    printf 'setup-guest: failed to create Guest profile. Output was:\n  %s\n' "${create_out}" >&2
    printf 'setup-guest: do NOT remove existing users to make room; inspect `pm list users` and `dumpsys user` (profile limit or differently named profile) and ask the owner.\n' >&2
    exit 1
  fi
  printf 'setup-guest: created Guest profile id=%s\n' "${guest_id}"
fi

# --- enable the Terminal for the guest ------------------------------------
# May already be enabled on a re-run; that is harmless. Its output is often
# empty, so the real check is the package state parsed below.
printf 'setup-guest: enabling %s for user %s\n' "${TERMINAL_PKG}" "${guest_id}"
adb_shell pm enable --user "${guest_id}" "${TERMINAL_PKG}" >/dev/null || true

# --- verify 1: dumpsys package shows installed=true enabled=1 for this user
pkg_dump="$(adb_shell dumpsys package "${TERMINAL_PKG}" 2>/dev/null || true)"
user_state="$(printf '%s\n' "${pkg_dump}" | awk -v uid="${guest_id}" '
  $0 ~ "^[[:space:]]*User " uid ":" { inside = 1; print; next }
  inside && $0 ~ "^[[:space:]]*User [0-9]+:" { inside = 0 }
  inside { print }
')"

if [[ -n "${user_state}" ]] \
  && printf '%s\n' "${user_state}" | grep -Eq '(^|[[:space:]])installed=true([[:space:]]|$)' \
  && printf '%s\n' "${user_state}" | grep -Eq '(^|[[:space:]])enabled=1([[:space:]]|$)'; then
  printf 'setup-guest: dumpsys package: installed=true enabled=1 for user %s\n' "${guest_id}"
else
  printf 'setup-guest: terminal package is NOT enabled for user %s. dumpsys package state was:\n' "${guest_id}" >&2
  if [[ -n "${user_state}" ]]; then
    printf '%s\n' "${user_state}" | sed 's/^/  /' >&2
  else
    printf '  (no "User %s:" section in dumpsys package output)\n' "${guest_id}" >&2
  fi
  exit 1
fi

# --- verify 2: `pm list packages -e` (enabled only) lists it for the user
enabled_pkgs="$(adb_shell pm list packages --user "${guest_id}" -e 2>/dev/null || true)"
if printf '%s\n' "${enabled_pkgs}" | grep -qx "package:${TERMINAL_PKG}"; then
  printf 'setup-guest: pm list packages --user %s -e includes %s\n' "${guest_id}" "${TERMINAL_PKG}"
else
  printf 'setup-guest: %s missing from `pm list packages --user %s -e`\n' "${TERMINAL_PKG}" "${guest_id}" >&2
  exit 1
fi

# Note: the launcher icon only resolves once the guest is actually running;
# that is a UI step (the owner switches profile from Quick Settings). Do not
# treat a missing icon while still in the owner profile as an error here.
printf 'GUEST_ID=%s\n' "${guest_id}"
