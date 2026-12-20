#!/usr/bin/env bash
# vm-bootstrap.sh — bootstrap the Debian VM inside the Android Linux Terminal.
#
# RUN THIS INSIDE THE VM as user droid (uid 1000, passwordless sudo):
#   bash vm-bootstrap.sh [/path/to/id_ed25519_pixel.pub]
#
# What it does, and why:
#   * installs tmux (sessions survive SSH drops) and openssh-server
#   * installs the host's public key as ~/.ssh/authorized_keys when a pubkey
#     file path is given (the key cannot be adb-pushed: /sdcard/Download does
#     not show up in the VM's /mnt/shared/Download, so the key has to be typed
#     or fetched from inside the VM)
#   * makes sshd listen on 8022 (see the comment at the Port drop-in)
#   * restarts ssh.service and shows the listening sockets
#
# Idempotent: safe to re-run.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

SSH_PORT=8022
PUBKEY_FILE="${1:-}"

if [[ "${EUID}" -eq 0 ]]; then
  printf 'vm-bootstrap: run as user droid, not root — the script calls sudo itself\n' >&2
  exit 1
fi

# --- packages -------------------------------------------------------------
sudo apt-get update
sudo apt-get install -y tmux openssh-server

# --- ssh dirs -------------------------------------------------------------
# sshd refuses to start without its privilege-separation directory:
#   "Missing privilege separation directory: /run/sshd"
# /run is a tmpfs, so this has to exist after every VM boot; the packaged
# ssh.service unit creates it, the manual fallback below needs it pre-created.
mkdir -p "${HOME}/.ssh"
chmod 700 "${HOME}/.ssh"
sudo mkdir -p /run/sshd

# --- authorized_keys ------------------------------------------------------
if [[ -n "${PUBKEY_FILE}" ]]; then
  if [[ ! -r "${PUBKEY_FILE}" ]]; then
    printf 'vm-bootstrap: cannot read public key file: %s\n' "${PUBKEY_FILE}" >&2
    exit 1
  fi
  install -m 600 "${PUBKEY_FILE}" "${HOME}/.ssh/authorized_keys"
  chown "$(id -un):$(id -gn)" "${HOME}/.ssh/authorized_keys"
  # An ed25519 public key line is ~100 bytes (101 observed). An empty or
  # truncated file still lets sshd start but every login fails with
  # "Permission denied (publickey,password)" — fail loudly instead.
  key_bytes="$(wc -c < "${HOME}/.ssh/authorized_keys" | tr -d ' ')"
  if [[ "${key_bytes}" -lt 60 ]]; then
    printf 'vm-bootstrap: authorized_keys looks too short (%s bytes); expected ~100\n' "${key_bytes}" >&2
    exit 1
  fi
  printf 'vm-bootstrap: authorized_keys installed (%s bytes)\n' "${key_bytes}"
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

# Validate the configuration before restarting (prints nothing when valid).
sudo sshd -t

# WHY NOT ssh.socket: on this image ssh.service is enabled and runs standalone;
# an ssh.socket ListenStream drop-in has no effect while the service is active,
# so the port must be set for the service itself. Do not "fix" port 22 by
# overriding the socket unit.
if sudo systemctl restart ssh.service; then
  # Already enabled on this image; re-assert so the drop-in is read on boot.
  sudo systemctl enable ssh.service >/dev/null 2>&1 || true
  printf 'vm-bootstrap: ssh.service restarted (enabled, listens on %s)\n' "${SSH_PORT}"
else
  # Fallback: start sshd directly. Works until the next VM boot, where the
  # already-enabled ssh.service (which reads the drop-in) takes over again.
  printf 'vm-bootstrap: systemctl restart ssh.service failed; starting sshd directly\n' >&2
  sudo /usr/sbin/sshd -p "${SSH_PORT}"
fi

# Expect: LISTEN 0.0.0.0:8022 and LISTEN [::]:8022 (port 22 may also appear).
printf '\nvm-bootstrap: listening TCP sockets:\n'
sudo ss -tln
