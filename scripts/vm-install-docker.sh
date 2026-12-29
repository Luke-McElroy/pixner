#!/usr/bin/env bash
# vm-install-docker.sh — install Docker CE from Docker's official apt repo
# inside the Debian VM.
#
# RUN INSIDE THE VM as droid (passwordless sudo). The kernel diagnostics in
# vm-diagnose-docker.sh (expected beside this script) MUST pass first: this
# script runs it and aborts unless it exits 0 and prints DOCKER_KERNEL_OK.
# PIXNER_SKIP_DIAGNOSE=1 explicitly bypasses that gate (at your own risk).
# (PIXEL_VPS_SKIP_DIAGNOSE is accepted as a legacy alias.)
#
# Idempotent: safe to re-run.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${EUID}" -eq 0 ]]; then
  printf 'vm-install-docker: run as user droid, not root — the script calls sudo itself\n' >&2
  exit 1
fi

# --- 0. kernel diagnostics gate ------------------------------------------
diag_script="${SCRIPT_DIR}/vm-diagnose-docker.sh"
# PIXNER_SKIP_DIAGNOSE is primary; PIXEL_VPS_SKIP_DIAGNOSE is a legacy alias.
skip_diagnose="${PIXNER_SKIP_DIAGNOSE:-${PIXEL_VPS_SKIP_DIAGNOSE:-}}"
if [[ "${skip_diagnose}" == "1" ]]; then
  printf 'vm-install-docker: WARNING: PIXNER_SKIP_DIAGNOSE=1 — skipping vm-diagnose-docker.sh gate at your own risk\n' >&2
else
  if [[ ! -r "${diag_script}" ]]; then
    printf 'vm-install-docker: refusing to install: diagnostics script not found/readable beside this script: %s\n' "${diag_script}" >&2
    printf '  copy vm-diagnose-docker.sh next to vm-install-docker.sh (or set PIXNER_SKIP_DIAGNOSE=1 to bypass).\n' >&2
    exit 1
  fi
  printf 'vm-install-docker: running kernel diagnostics first: %s\n' "${diag_script}"
  diag_rc=0
  diag_out="$(bash "${diag_script}" 2>&1)" || diag_rc=$?
  printf '%s\n' "${diag_out}"
  if [[ "${diag_rc}" -ne 0 ]] || ! printf '%s\n' "${diag_out}" | tr -d '\r' | grep -qx 'DOCKER_KERNEL_OK'; then
    printf '\nvm-install-docker: diagnostics did not report DOCKER_KERNEL_OK (exit %s); ABORTING before installing anything.\n' "${diag_rc}" >&2
    printf '  Docker CE will not run on this kernel as-is; do not force the install. Report the missing items above to the owner.\n' >&2
    exit 1
  fi
  printf 'vm-install-docker: diagnostics passed (DOCKER_KERNEL_OK)\n'
fi

# apt_retry <apt-get args...> — 3 attempts with linear backoff (5s, 10s).
apt_retry() {
  local attempt=1 max=3 delay
  while :; do
    if sudo apt-get "$@"; then
      return 0
    fi
    if [[ "${attempt}" -ge "${max}" ]]; then
      printf 'vm-install-docker: apt-get %s failed after %d attempts\n' "$*" "${attempt}" >&2
      return 1
    fi
    delay=$((attempt * 5))
    printf 'vm-install-docker: apt-get %s failed (attempt %d/%d); retrying in %ds\n' \
      "$*" "${attempt}" "${max}" "${delay}" >&2
    sleep "${delay}"
    attempt=$((attempt + 1))
  done
}

# --- 1. iptables-legacy ---------------------------------------------------
# WHY legacy and not nft: the guest kernel's nftables support is broken for
# Docker's firewall rules (rules appear to load but NAT/filtering do not work,
# and dockerd's nft backend logs errors). Docker's iptables-legacy backend uses
# the classic getsockopt interface, which works on this kernel.
# dockerd may STILL log harmless nftables-related error lines while probing
# the nft backend at startup; those are expected and can be ignored as long as
# `docker run hello-world` succeeds.
apt_retry update
apt_retry install -y iptables
for alt in iptables ip6tables; do
  if ! sudo update-alternatives --set "${alt}" "/usr/sbin/${alt}-legacy"; then
    printf 'vm-install-docker: ERROR: could not switch %s to the legacy backend via update-alternatives — refusing to continue (the nft backend is broken on this guest kernel).\n' "${alt}" >&2
    printf '  inspect: ls -l /usr/sbin/%s-legacy; sudo update-alternatives --display %s\n' "${alt}" "${alt}" >&2
    exit 1
  fi
  printf 'vm-install-docker: %s -> %s-legacy\n' "${alt}" "${alt}"
done
for alt in iptables ip6tables; do
  alt_version="$(sudo "${alt}" --version 2>&1 || true)"
  printf 'vm-install-docker: %s --version: %s\n' "${alt}" "${alt_version}"
  if [[ "${alt_version}" != *"(legacy)"* ]]; then
    printf 'vm-install-docker: ERROR: %s does not report the (legacy) backend; refusing to continue.\n' "${alt}" >&2
    exit 1
  fi
done

# --- 2. Docker apt repository --------------------------------------------
apt_retry install -y ca-certificates curl gnupg
# Modern keyring location (.asc armored file, referenced with signed-by=);
# no apt-key (deprecated) and no legacy trusted.gpg.d.
sudo install -m 0755 -d /etc/apt/keyrings
curl_rc=0
sudo curl -fsSL --retry 3 --retry-delay 5 --connect-timeout 20 \
  https://download.docker.com/linux/debian/gpg \
  -o /etc/apt/keyrings/docker.asc || curl_rc=$?
if [[ "${curl_rc}" -ne 0 ]]; then
  printf 'vm-install-docker: ERROR: failed to download the Docker GPG key (curl exit %s)\n' "${curl_rc}" >&2
  exit 1
fi
sudo chmod a+r /etc/apt/keyrings/docker.asc

# Derive arch + codename from the VM itself (arm64 / trixie today) so the same
# script keeps working if a newer Terminal image ships a newer Debian.
ARCH="$(dpkg --print-architecture)"
# shellcheck disable=SC1091
CODENAME="$(. /etc/os-release && printf '%s\n' "${VERSION_CODENAME}")"
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian %s stable\n' \
  "${ARCH}" "${CODENAME}" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null

apt_retry update
apt_retry install -y \
  docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# --- 3. group membership --------------------------------------------------
# Lets droid use the docker CLI without sudo. Takes effect on the next login
# (a fresh SSH session, or `newgrp docker`); the already-open Terminal shell
# keeps its old groups.
sudo usermod -aG docker droid
if ! id -nG droid | tr ' ' '\n' | grep -qx docker; then
  printf 'vm-install-docker: ERROR: droid is not in the docker group after usermod — docker CLI would need sudo\n' >&2
  exit 1
fi
printf 'vm-install-docker: droid is in the docker group (a NEW login is needed for the current shell to see it)\n'

# --- 4. start now + autostart when the VM boots ---------------------------
if ! sudo systemctl enable --now docker; then
  # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
  printf 'vm-install-docker: ERROR: `systemctl enable --now docker` failed — docker would not survive a VM reboot\n' >&2
  printf '  inspect: systemctl status --no-pager docker; journalctl -u docker -n 50 --no-pager\n' >&2
  exit 1
fi
docker_state="$(systemctl is-active docker 2>/dev/null || true)"
if [[ "${docker_state}" != "active" ]]; then
  printf 'vm-install-docker: ERROR: docker.service is not active (state: %s)\n' "${docker_state}" >&2
  printf '  inspect: systemctl status --no-pager docker; journalctl -u docker -n 50 --no-pager\n' >&2
  exit 1
fi

# --- 5. versions / status -------------------------------------------------
printf '\nvm-install-docker: versions\n'
docker --version
sudo dockerd --version
docker compose version
printf 'docker service: %s\n' "${docker_state}"

# --- 6. smoke test --------------------------------------------------------
# Run through `sg docker` so the freshly added docker-group membership is
# exercised in a fresh group context (the current shell has stale groups).
printf '\nvm-install-docker: smoke test: docker run --rm hello-world\n'
smoke_rc=0
if command -v sg >/dev/null 2>&1; then
  smoke_out="$(sg docker -c 'docker run --rm hello-world' 2>&1)" || smoke_rc=$?
else
  printf 'vm-install-docker: WARNING: sg not found; running smoke test via sudo docker\n' >&2
  smoke_out="$(sudo docker run --rm hello-world 2>&1)" || smoke_rc=$?
fi
printf '%s\n' "${smoke_out}"
if [[ "${smoke_rc}" -ne 0 ]] || ! printf '%s\n' "${smoke_out}" | grep -q 'Hello from Docker'; then
  # shellcheck disable=SC2016 # literal $/backticks in single-quoted message
  printf 'vm-install-docker: ERROR: smoke test `docker run --rm hello-world` FAILED (exit %s)\n' "${smoke_rc}" >&2
  printf '  inspect: systemctl status --no-pager docker; sudo iptables --version (must be legacy); DNS/network in the VM\n' >&2
  exit 1
fi
printf 'vm-install-docker: smoke test passed (Hello from Docker)\n'
# shellcheck disable=SC2016 # literal $/backticks in single-quoted message
printf '\nvm-install-docker: done. In the current Terminal shell open a new login (or `newgrp docker`) to pick up the docker group, then:\n'
printf '  docker run --rm hello-world\n'
