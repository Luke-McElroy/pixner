#!/usr/bin/env bash
# shellcheck disable=SC2154  # adb_shell() is defined by the sourcing script
# guest-common.sh — shared Android user/guest discovery helpers (sourced, not run).
#
# Expects the sourcing script to define adb_shell(). No environment variables
# are read here; PIXNER_* / legacy PIXEL_VPS_* aliases stay in the callers.
#
# All helpers parse `UserInfo{<id>:<name>:<flags> ...}` records from
# cmd user list -v / dumpsys user / pm list users. A record counts as GUEST
# when the literal token GUEST appears (flags/type, e.g. type=full.GUEST) or
# the name is "Guest". Never hardcode a guest id, and never remove users.

# adb_shell() is provided by the sourcing script (setup-guest.sh,
# set-charge-limit.sh); this library is never executed on its own.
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

# read_user_listing — combined cmd/dumpsys/pm user listings (requires adb_shell).
read_user_listing() {
  local list_verbose list_dump list_pm
  list_verbose="$(adb_shell cmd user list -v 2>/dev/null || true)"
  list_dump="$(adb_shell dumpsys user 2>/dev/null || true)"
  list_pm="$(adb_shell pm list users 2>/dev/null || true)"
  printf '%s\n%s\n%s\n' "${list_verbose}" "${list_dump}" "${list_pm}"
}
