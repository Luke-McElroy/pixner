#!/usr/bin/env bash
# setup-guest.sh — idempotently ensure a PERSISTENT Guest profile exists and
# that the built-in Linux Terminal package is enabled for it.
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
# SAFETY:
#   * REFUSES an ephemeral guest. A guest created through the phone UI is
#     ephemeral: Android auto-removes it when the owner returns, destroying the
#     VM disk, SSH keys and Docker images. If the existing guest (or the
#     device-wide "All guests ephemeral" setting) says ephemeral, this script
#     exits non-zero and NEVER removes it and NEVER creates a second guest.
#   * If several GUEST-type users exist it stops (ambiguous) and lists ids only.
#   * GUARDRAIL: this script never removes or deletes users, and must never be
#     extended to do so — `pm remove-user` / "Remove guest" destroys the VM
#     disk, the SSH keys and the Docker images. See SECURITY.md.
#   * FAILS CLOSED: if the existing or newly created guest's ephemeral flags
#     cannot be determined ("unknown"), the script exits non-zero before
#     enabling or reusing the Guest. Only an explicit persistent reading
#     (ephemeral=false) continues. Nothing is ever removed or created twice.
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

# find_guest_ids <listing> — print every distinct GUEST-type user id, sorted.
#
# Listings parsed (all carry `UserInfo{<id>:<name>:<flags> ...}` records):
#   cmd user list -v   (flags/type field; best signal)
#   dumpsys user       (same records, sometimes with type=full.GUEST)
#   pm list users      (name only; fallback)
# A record counts as GUEST when the literal token GUEST appears in its flags /
# type (e.g. flags=...GUEST... or type=full.GUEST) or when its name is "Guest"
# (the name `pm create-user --guest Guest` assigns, and what Settings uses).
# The same user can appear in several listings; ids are de-duplicated.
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

# user_block <listing> <id> — print the lines of the record(s) for one user id
# from a combined listing. A record starts at `UserInfo{<id>:` and runs until
# the next `UserInfo{...` record, a blank line, or an unindented line (a new
# section such as `Users:` / `UserManagerService:`), so dumpsys' indented
# flags/type/state lines for that user are included but the next listing's
# header is not.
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

# classify_ephemeral <user block> <dumpsys user output>
# Prints "true", "false" or "unknown". Strictly tri-state:
#   * an explicit FLAG_EPHEMERAL / FLAG_EPHEMERAL_ON_CREATE / ephemeral=true in
#     the user's own record => true;
#   * device-wide "All guests ephemeral: true" => true (any guest is ephemeral);
#   * device-wide "All guests ephemeral: false" or an explicit ephemeral=false
#     in the user record (with no ephemeral marker) => false;
#   * otherwise unknown — the caller treats this as fatal (fail closed) and
#     never enables or reuses the Guest on an unknown reading.
classify_ephemeral() {
  local block="$1" dump="$2"
  if printf '%s\n' "${block}" | grep -qE 'FLAG_EPHEMERAL'; then
    printf 'true\n'
    return 0
  fi
  if printf '%s\n' "${block}" | grep -Eiq '(^|[^a-zA-Z_])is_?ephemeral[[:space:]]*[:=][[:space:]]*true([^a-z]|$)'; then
    printf 'true\n'
    return 0
  fi
  if printf '%s\n' "${dump}" | grep -Eiq '(all guests ephemeral|mallguestsephemeral)[[:space:]]*[:=][[:space:]]*true([^a-z]|$)'; then
    printf 'true\n'
    return 0
  fi
  if printf '%s\n' "${dump}" | grep -Eiq '(all guests ephemeral|mallguestsephemeral)[[:space:]]*[:=][[:space:]]*false([^a-z]|$)'; then
    printf 'false\n'
    return 0
  fi
  if printf '%s\n' "${block}" | grep -Eiq '(^|[^a-zA-Z_])is_?ephemeral[[:space:]]*[:=][[:space:]]*false([^a-z]|$)'; then
    printf 'false\n'
    return 0
  fi
  printf 'unknown\n'
}

# ephemeral_snippet <user block> — show only the lines that explain the flags
# (UserInfo header, flags=, type=, state=, anything mentioning ephemeral).
# These records carry no device serial.
ephemeral_snippet() {
  printf '%s\n' "$1" | grep -iE 'UserInfo\{|flags=|type=|state=|ephemeral' | sed 's/^/  /'
}

# --- unsupported-device pre-check -----------------------------------------
# The built-in Linux Terminal is the whole point: without it there is no VM.
# Check BEFORE creating or touching any user.
pkg_list="$(adb_shell pm list packages 2>/dev/null || true)"
if ! printf '%s\n' "${pkg_list}" | grep -qx "package:${TERMINAL_PKG}"; then
  printf 'setup-guest: %s is NOT installed on this device — unsupported device/Android build.\n' "${TERMINAL_PKG}" >&2
  printf 'setup-guest: the Linux Terminal requires Android 15+ with the Linux development environment.\n' >&2
  printf 'setup-guest: enable it via Settings -> System -> Developer options -> Linux development environment (or update Android), then retry.\n' >&2
  printf 'setup-guest: no users were created, enabled, or removed.\n' >&2
  exit 1
fi

# --- discover existing guest(s) -------------------------------------------
list_verbose="$(adb_shell cmd user list -v 2>/dev/null || true)"
list_dump="$(adb_shell dumpsys user 2>/dev/null || true)"
list_pm="$(adb_shell pm list users 2>/dev/null || true)"
combined="${list_verbose}"$'\n'"${list_dump}"$'\n'"${list_pm}"

if ! printf '%s\n' "${combined}" | grep -q 'UserInfo{'; then
  printf 'setup-guest: could not read the user list; is the phone unlocked and authorized? (run scripts/host-check.sh)\n' >&2
  exit 1
fi

guest_ids="$(find_guest_ids "${combined}" || true)"
guest_count=0
if [[ -n "${guest_ids}" ]]; then
  guest_count="$(printf '%s\n' "${guest_ids}" | awk 'NF > 0' | wc -l | tr -d ' ')"
fi

if [[ "${guest_count}" -gt 1 ]]; then
  printf 'setup-guest: found %d GUEST-type users — ambiguous, refusing to guess which one is the server.\n' "${guest_count}" >&2
  while IFS= read -r id; do
    [[ -n "${id}" ]] && printf 'setup-guest:   user id=%s type=GUEST\n' "${id}" >&2
  done <<< "${guest_ids}"
  # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
  printf 'setup-guest: no user was created, enabled, or removed. Inspect `cmd user list -v` / `dumpsys user` and ask the owner which guest to use.\n' >&2
  exit 1
fi

global_ephemeral="unknown"
if printf '%s\n' "${list_dump}" | grep -Eiq '(all guests ephemeral|mallguestsephemeral)[[:space:]]*[:=][[:space:]]*true([^a-z]|$)'; then
  global_ephemeral="true"
elif printf '%s\n' "${list_dump}" | grep -Eiq '(all guests ephemeral|mallguestsephemeral)[[:space:]]*[:=][[:space:]]*false([^a-z]|$)'; then
  global_ephemeral="false"
fi

if [[ -n "${guest_ids}" ]]; then
  guest_id="${guest_ids}"
  guest_block="$(user_block "${combined}" "${guest_id}")"
  guest_ephemeral="$(classify_ephemeral "${guest_block}" "${list_dump}")"
  case "${guest_ephemeral}" in
    true)
      printf 'setup-guest: REFUSING: existing Guest profile id=%s is EPHEMERAL (FLAG_EPHEMERAL/FLAG_EPHEMERAL_ON_CREATE or "All guests ephemeral: true").\n' "${guest_id}" >&2
      ephemeral_snippet "${guest_block}" >&2 || true
      printf 'setup-guest: Android auto-removes ephemeral guests when the owner returns, which would destroy the VM disk, SSH keys and Docker images.\n' >&2
      # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
      printf 'setup-guest: NOT removing anything (never remove users) and NOT creating a second guest. A persistent guest is created from the owner profile with `pm create-user --guest Guest` while "All guests ephemeral" is false; report this to the owner and do not tap "Remove guest".\n' >&2
      exit 1
      ;;
    unknown)
      printf 'setup-guest: REFUSING: could not determine whether existing Guest profile id=%s is ephemeral (no FLAG_EPHEMERAL / isEphemeral / "All guests ephemeral" marker in the listings).\n' "${guest_id}" >&2
      ephemeral_snippet "${guest_block}" >&2 || true
      printf 'setup-guest: failing closed: not reusing or enabling this Guest, not removing anything, and not creating another.\n' >&2
      # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
      printf 'setup-guest: inspect `cmd user list -v` and `dumpsys user` on the owner profile, record the output, and report to the owner before retrying.\n' >&2
      exit 1
      ;;
    false)
      printf 'setup-guest: reusing existing Guest profile id=%s\n' "${guest_id}"
      # Show the matched record(s) so the caller can eyeball the flags/type.
      ephemeral_snippet "${guest_block}"
      printf 'setup-guest: Guest profile id=%s is persistent (ephemeral=false)\n' "${guest_id}"
      ;;
  esac
else
  if [[ "${global_ephemeral}" == "true" ]]; then
    printf 'setup-guest: REFUSING to create a Guest: the device reports "All guests ephemeral: true", so any guest created now would be ephemeral and auto-removed (losing the VM disk).\n' >&2
    printf 'setup-guest: no users were created, enabled, or removed. Turn the all-guests-ephemeral setting off (or report to the owner) before creating the persistent Guest.\n' >&2
    exit 1
  fi
  # --guest marks the new user FLAG_GUEST (type full.GUEST); the name "Guest"
  # is what Settings uses too. Output is: "Success: created user id <n>".
  printf 'setup-guest: no Guest profile found; creating a persistent one\n'
  create_out="$(adb_shell pm create-user --guest Guest || true)"
  guest_id="$(printf '%s\n' "${create_out}" | sed -n 's/.*created user id \([0-9][0-9]*\).*/\1/p')"
  if [[ -z "${guest_id}" ]]; then
    printf 'setup-guest: failed to create Guest profile. Output was:\n  %s\n' "${create_out}" >&2
    # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
    printf 'setup-guest: do NOT remove existing users to make room; inspect `pm list users` and `dumpsys user` (profile limit or differently named profile) and ask the owner.\n' >&2
    exit 1
  fi
  printf 'setup-guest: created Guest profile id=%s\n' "${guest_id}"

  # Re-read the user listings and confirm the freshly created guest is not
  # ephemeral. Never remove it if it is: just fail loudly.
  list_verbose="$(adb_shell cmd user list -v 2>/dev/null || true)"
  list_dump="$(adb_shell dumpsys user 2>/dev/null || true)"
  list_pm="$(adb_shell pm list users 2>/dev/null || true)"
  combined="${list_verbose}"$'\n'"${list_dump}"$'\n'"${list_pm}"
  guest_block="$(user_block "${combined}" "${guest_id}")"
  guest_ephemeral="$(classify_ephemeral "${guest_block}" "${list_dump}")"
  case "${guest_ephemeral}" in
    true)
      printf 'setup-guest: ERROR: the newly created Guest id=%s reports as EPHEMERAL (FLAG_EPHEMERAL / All guests ephemeral: true).\n' "${guest_id}" >&2
      ephemeral_snippet "${guest_block}" >&2 || true
      printf 'setup-guest: it would be auto-removed and lose the VM disk. NOT removing it and NOT creating another; report to the owner.\n' >&2
      exit 1
      ;;
    unknown)
      printf 'setup-guest: REFUSING: could not determine whether the newly created Guest id=%s is ephemeral (no FLAG_EPHEMERAL / isEphemeral / "All guests ephemeral" marker in the listings).\n' "${guest_id}" >&2
      ephemeral_snippet "${guest_block}" >&2 || true
      printf 'setup-guest: failing closed before enabling the Terminal or reusing this Guest. It is NOT removed and no second guest is created.\n' >&2
      # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
      printf 'setup-guest: inspect `cmd user list -v` and `dumpsys user` on the owner profile, record the output, and report to the owner before retrying.\n' >&2
      exit 1
      ;;
    false)
      printf 'setup-guest: new Guest profile id=%s is persistent (ephemeral=false)\n' "${guest_id}"
      ;;
  esac
fi

# --- enable the Terminal for the guest ------------------------------------
# A failure here is fatal: never continue to the verification step pretending
# the package was enabled. (Already-enabled on a re-run is still rc 0.)
printf 'setup-guest: enabling %s for user %s\n' "${TERMINAL_PKG}" "${guest_id}"
if ! enable_out="$(adb_shell pm enable --user "${guest_id}" "${TERMINAL_PKG}" 2>&1)"; then
  # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
  printf 'setup-guest: `pm enable --user %s %s` FAILED. Output was:\n' "${guest_id}" "${TERMINAL_PKG}" >&2
  [[ -n "${enable_out}" ]] && printf '  %s\n' "${enable_out}" >&2
  printf 'setup-guest: the Terminal package is not enabled for the guest; nothing was removed. Report the output above.\n' >&2
  exit 1
fi
[[ -n "${enable_out}" ]] && printf 'setup-guest: pm enable: %s\n' "${enable_out}"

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
  # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
  printf 'setup-guest: %s missing from `pm list packages --user %s -e`\n' "${TERMINAL_PKG}" "${guest_id}" >&2
  exit 1
fi

# Note: the launcher icon only resolves once the guest is actually running;
# that is a UI step (the owner switches profile from Quick Settings). Do not
# treat a missing icon while still in the owner profile as an error here.
printf 'GUEST_ID=%s\n' "${guest_id}"
