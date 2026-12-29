#!/usr/bin/env bash
# vm-bootstrap.sh — bootstrap the Debian VM inside the Android Linux Terminal.
#
# RUN THIS INSIDE THE VM as user droid (uid 1000, passwordless sudo):
#   bash vm-bootstrap.sh [/path/to/id_ed25519_pixel.pub]
#
# What it does, and why:
#   * installs tmux (sessions survive SSH drops) and openssh-server, with retries
#   * installs the host's public key into ~/.ssh/authorized_keys (append +
#     dedupe; existing keys are kept; the key cannot be adb-pushed because
#     /sdcard/Download does not show up in the VM's /mnt/shared/Download, so it
#     has to be typed or fetched from inside the VM)
#   * makes sshd listen on 8022 (see the comment at the Port drop-in)
#   * hardens sshd to KEY-ONLY auth via
#     /etc/ssh/sshd_config.d/99-pixel-keyonly.conf (password auth off, root
#     login off, publickey only)
#   * restarts/enables ssh.service (fatal on failure — no non-persistent
#     direct-sshd fallback), verifies the EFFECTIVE config with `sshd -T`,
#     and shows the listening sockets
#
# Idempotent: safe to re-run.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

SSH_PORT=8022
PUBKEY_FILE="${1:-}"
KEYONLY_CONF=/etc/ssh/sshd_config.d/99-pixel-keyonly.conf
SSH_KEYS="${HOME}/.ssh/authorized_keys"

if [[ "${EUID}" -eq 0 ]]; then
  printf 'vm-bootstrap: run as user droid, not root — the script calls sudo itself\n' >&2
  exit 1
fi

# apt_retry <apt-get args...> — 3 attempts with linear backoff (5s, 10s).
apt_retry() {
  local attempt=1 max=3 delay
  while :; do
    if sudo apt-get "$@"; then
      return 0
    fi
    if [[ "${attempt}" -ge "${max}" ]]; then
      printf 'vm-bootstrap: apt-get %s failed after %d attempts\n' "$*" "${attempt}" >&2
      return 1
    fi
    delay=$((attempt * 5))
    printf 'vm-bootstrap: apt-get %s failed (attempt %d/%d); retrying in %ds\n' \
      "$*" "${attempt}" "${max}" "${delay}" >&2
    sleep "${delay}"
    attempt=$((attempt + 1))
  done
}

# --- packages -------------------------------------------------------------
apt_retry update
apt_retry install -y tmux openssh-server

# --- ssh dirs -------------------------------------------------------------
# sshd refuses to start without its privilege-separation directory:
#   "Missing privilege separation directory: /run/sshd"
# /run is a tmpfs, so this has to exist after every VM boot; the packaged
# ssh.service unit creates it, the manual case needs it pre-created.
mkdir -p "${HOME}/.ssh"
chmod 700 "${HOME}/.ssh"
sudo mkdir -p /run/sshd

# --- authorized_keys (append + dedupe; never overwrite) -------------------
# validate_pubkey_line <line> — accept ssh-ed25519 / ssh-rsa public key lines.
validate_pubkey_line() {
  local line="$1"
  local re='^(ssh-ed25519|ssh-rsa)[[:space:]]+[A-Za-z0-9+/=]+([[:space:]]+.*)?$'
  [[ "${line}" =~ ${re} ]]
}

# append_pubkey_file <file> <dest> — validate and append every key line that is
# not already present in <dest>. Existing keys are kept untouched.
append_pubkey_file() {
  local key_file="$1" dest="$2" line key_count=0 appended=0 present=0
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    [[ "${line}" =~ ^[[:space:]]*$ ]] && continue
    [[ "${line}" =~ ^[[:space:]]*# ]] && continue
    if ! validate_pubkey_line "${line}"; then
      printf 'vm-bootstrap: invalid public key line in %s — expected a line starting with ssh-ed25519 or ssh-rsa followed by base64 key data\n' "${key_file}" >&2
      return 1
    fi
    key_count=$((key_count + 1))
    if grep -qxF -- "${line}" "${dest}"; then
      present=$((present + 1))
    else
      printf '%s\n' "${line}" >> "${dest}"
      appended=$((appended + 1))
    fi
  done < "${key_file}"
  if [[ "${key_count}" -eq 0 ]]; then
    printf 'vm-bootstrap: %s contains no ssh-ed25519/ssh-rsa public key lines\n' "${key_file}" >&2
    return 1
  fi
  printf 'vm-bootstrap: authorized_keys: %d key line(s) appended, %d already present\n' "${appended}" "${present}"
}

if [[ -n "${PUBKEY_FILE}" ]]; then
  if [[ ! -r "${PUBKEY_FILE}" ]]; then
    printf 'vm-bootstrap: cannot read public key file: %s\n' "${PUBKEY_FILE}" >&2
    exit 1
  fi
  if [[ -d "${PUBKEY_FILE}" ]]; then
    printf 'vm-bootstrap: public key path is a directory, not a key file: %s\n' "${PUBKEY_FILE}" >&2
    exit 1
  fi
  # Create with restrictive permissions before appending anything.
  (umask 077; : >> "${SSH_KEYS}")
  append_pubkey_file "${PUBKEY_FILE}" "${SSH_KEYS}"
fi

if [[ -f "${SSH_KEYS}" ]]; then
  # Fix owner and mode unconditionally (sshd refuses group/world-writable keys).
  chown "$(id -un):$(id -gn)" "${SSH_KEYS}"
  chmod 600 "${SSH_KEYS}"
  # An empty or truncated file still lets sshd start but every login fails with
  # "Permission denied (publickey)" — fail loudly instead.
  if ! grep -Eq '^(ssh-ed25519|ssh-rsa)[[:space:]]+[A-Za-z0-9+/=]+' "${SSH_KEYS}"; then
    printf 'vm-bootstrap: %s has no valid ssh-ed25519/ssh-rsa key line (empty or truncated?); every SSH login would fail\n' "${SSH_KEYS}" >&2
    exit 1
  fi
  key_bytes="$(wc -c < "${SSH_KEYS}" | tr -d ' ')"
  printf 'vm-bootstrap: authorized_keys ready (%s bytes, mode 600, owner %s)\n' "${key_bytes}" "$(id -un)"
else
  printf 'vm-bootstrap: WARNING: no %s yet — pass the public key file path to install one, or SSH login will fail\n' "${SSH_KEYS}" >&2
fi

# --- sshd on port 8022 ----------------------------------------------------
# WHY 8022 and not 22:
#   * The Terminal app's "Port control" forwarder refuses ports below 1024, so
#     port 22 can never be exposed on the phone's loopback / adb-forwarded.
#   * 8022 is the port enabled in Terminal > settings > Port control and
#     forwarded on the host with `adb forward tcp:8022 tcp:8022`.
# Written as a drop-in (/etc/ssh/sshd_config.d/*.conf is Include'd by Debian's
# sshd_config) so the stock sshd_config stays untouched. sshd ends up on both
# 22 and 8022; port 22 is unreachable through the forwarder and harmless.
printf 'Port %s\n' "${SSH_PORT}" | sudo tee /etc/ssh/sshd_config.d/8022.conf >/dev/null
sudo chmod 644 /etc/ssh/sshd_config.d/8022.conf

# --- key-only hardening drop-in -------------------------------------------
# sshd_config.d is Include'd; these settings disable password / keyboard-
# interactive auth and root login, leaving publickey only. Persisted on the
# VM disk under /etc/ssh/sshd_config.d/.
sudo tee "${KEYONLY_CONF}" >/dev/null <<'KEYONLY'
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
PermitRootLogin no
AuthenticationMethods publickey
KEYONLY
sudo chmod 644 "${KEYONLY_CONF}"

# Validate the configuration before restarting (prints nothing when valid).
if ! sudo sshd -t; then
  printf 'vm-bootstrap: sshd -t rejected the configuration (drop-ins under /etc/ssh/sshd_config.d/); not restarting\n' >&2
  exit 1
fi

# WHY NOT ssh.socket: on this image ssh.service is enabled and runs standalone;
# an ssh.socket ListenStream drop-in has no effect while the service is active,
# so the port must be set for the service itself. Do not "fix" port 22 by
# overriding the socket unit.
if ! sudo systemctl enable ssh.service >/dev/null 2>&1; then
  printf 'vm-bootstrap: ERROR: systemctl enable ssh.service failed — sshd would NOT start after a VM reboot; refusing to report success\n' >&2
  printf '  inspect: systemctl status --no-pager ssh.service; systemctl is-enabled ssh.service\n' >&2
  exit 1
fi
if [[ "$(sudo systemctl is-enabled ssh.service 2>/dev/null || true)" != "enabled" ]]; then
  # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
  printf 'vm-bootstrap: ERROR: ssh.service is not enabled after `systemctl enable` (got "%s")\n' \
    "$(sudo systemctl is-enabled ssh.service 2>/dev/null || true)" >&2
  exit 1
fi

if ! sudo systemctl restart ssh.service; then
  # No direct `sshd -p` fallback: that would only work until the next VM boot
  # and would hide a broken, non-persistent service. Fail loudly instead.
  printf 'vm-bootstrap: ERROR: systemctl restart ssh.service failed; not falling back to a non-persistent direct sshd\n' >&2
  printf '  inspect: sudo sshd -t; sudo systemctl status --no-pager ssh.service; sudo journalctl -u ssh.service -n 30 --no-pager\n' >&2
  exit 1
fi
printf 'vm-bootstrap: ssh.service enabled and restarted (listens on %s)\n' "${SSH_PORT}"

# --- verify the EFFECTIVE sshd config (sshd -T) ---------------------------
# A drop-in can be silently overridden by earlier config, so assert what sshd
# will actually use, not just what we wrote.
if ! effective_sshd_config="$(sudo sshd -T 2>&1)"; then
  # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
  printf 'vm-bootstrap: ERROR: `sudo sshd -T` failed; effective configuration unknown:\n%s\n' "${effective_sshd_config}" >&2
  exit 1
fi
effective_sshd_config="$(printf '%s\n' "${effective_sshd_config}" | tr -d '\r')"

check_sshd_option() {
  local key="$1" want="$2" line got
  line="$(printf '%s\n' "${effective_sshd_config}" | grep -iE "^${key} " | head -n 1 || true)"
  if [[ -z "${line}" ]]; then
    printf 'vm-bootstrap: FAIL: sshd -T has no "%s" setting (expected %s)\n' "${key}" "${want}" >&2
    return 1
  fi
  got="$(printf '%s\n' "${line}" | awk '{print $2}')"
  if [[ "${got}" != "${want}" ]]; then
    printf 'vm-bootstrap: FAIL: effective %s is "%s", expected "%s"\n' "${key}" "${got}" "${want}" >&2
    return 1
  fi
  printf 'vm-bootstrap: sshd effective %s = %s\n' "${key}" "${got}"
}

config_ok=1
check_sshd_option passwordauthentication no || config_ok=0
check_sshd_option kbdinteractiveauthentication no || config_ok=0
check_sshd_option pubkeyauthentication yes || config_ok=0
check_sshd_option permitrootlogin no || config_ok=0
check_sshd_option authenticationmethods publickey || config_ok=0
if [[ "${config_ok}" -ne 1 ]]; then
  printf 'vm-bootstrap: ERROR: effective sshd configuration is NOT key-only (see FAIL lines above); not reporting success\n' >&2
  exit 1
fi
printf 'vm-bootstrap: effective sshd configuration is key-only (publickey only, no password, no root login)\n'

# Expect: LISTEN 0.0.0.0:8022 and LISTEN [::]:8022 (port 22 may also appear).
printf '\nvm-bootstrap: listening TCP sockets:\n'
sudo ss -tln
