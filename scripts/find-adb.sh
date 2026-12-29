#!/usr/bin/env bash
# find-adb.sh — locate the adb binary on the host machine.
#
# WHY this is a separate script: adb is frequently not on PATH (Android Studio
# puts it under ~/Library/Android/sdk, manual installs land in ~/Downloads).
# Every host-side script sources this file so the lookup order is identical
# everywhere and the owner can override it with $ADB. The resolved path is
# printed on stdout; if adb cannot be found the script prints an install hint
# on stderr and exits non-zero.
#
# Usage:
#   ./scripts/find-adb.sh                   # print path, exit 1 with hint if absent
#   source scripts/find-adb.sh; find_adb    # from another script
set -euo pipefail

find_adb() {
  # 1. Explicit override always wins: lets the owner pin a specific adb build.
  if [[ -n "${ADB:-}" ]]; then
    if [[ -x "${ADB}" ]]; then
      printf '%s\n' "${ADB}"
      return 0
    fi
    # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
    printf 'find-adb: $ADB is set to "%s" but that file is not executable\n' "${ADB}" >&2
    return 1
  fi

  # 2. Whatever the user's PATH resolves to.
  if command -v adb >/dev/null 2>&1; then
    command -v adb
    return 0
  fi

  # 3. Common manual-install locations, most likely first.
  local candidate
  for candidate in \
    "${HOME}/Library/Android/sdk/platform-tools/adb" \
    "${HOME}/Downloads/platform-tools/adb" \
    "${HOME}/Android/Sdk/platform-tools/adb" \
    "${HOME}/platform-tools/adb"; do
    if [[ -x "${candidate}" ]]; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done

  return 1
}

# Direct execution (not sourced): print the path, or explain how to get adb.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  if adb_path="$(find_adb)"; then
    printf '%s\n' "${adb_path}"
  else
    cat >&2 <<'HINT'
find-adb: adb not found.
Install Android platform-tools and re-run:
  macOS (Homebrew):   brew install --cask android-platform-tools
  Debian/Ubuntu:      sudo apt-get install -y android-tools-adb
Or export ADB=/absolute/path/to/adb.
HINT
    exit 1
  fi
fi
