#!/usr/bin/env bash
# vm-install-docker.sh — install Docker CE from Docker's official apt repo
# inside the Debian VM.
#
# RUN INSIDE THE VM as droid (passwordless sudo). Run vm-diagnose-docker.sh
# first: if it does not end in DOCKER_KERNEL_OK, stop and do not install.
#
# Idempotent: safe to re-run.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

if [[ "${EUID}" -eq 0 ]]; then
  printf 'vm-install-docker: run as user droid, not root — the script calls sudo itself\n' >&2
  exit 1
fi

# --- iptables-legacy ------------------------------------------------------
# WHY legacy and not nft: the guest kernel's nftables support is broken for
# Docker's firewall rules (rules appear to load but NAT/filtering do not work,
# and dockerd's nft backend logs errors). Docker's iptables-legacy backend uses
# the classic getsockopt interface, which works on this kernel.
# dockerd may STILL log harmless nftables-related error lines while probing
# the nft backend at startup; those are expected and can be ignored as long as
# `docker run hello-world` succeeds.
sudo apt-get update
sudo apt-get install -y iptables
for alt in iptables ip6tables; do
  if sudo update-alternatives --set "${alt}" "/usr/sbin/${alt}-legacy"; then
    printf 'vm-install-docker: %s -> %s-legacy\n' "${alt}" "${alt}"
  else
    printf 'vm-install-docker: WARNING: could not switch %s to legacy via update-alternatives; docker networking may be broken\n' "${alt}" >&2
  fi
done
sudo iptables --version

# --- Docker apt repository ------------------------------------------------
sudo apt-get install -y ca-certificates curl gnupg
# Modern keyring location (.asc armored file, referenced with signed-by=);
# no apt-key (deprecated) and no legacy trusted.gpg.d.
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

# Derive arch + codename from the VM itself (arm64 / trixie today) so the same
# script keeps working if a newer Terminal image ships a newer Debian.
ARCH="$(dpkg --print-architecture)"
# shellcheck disable=SC1091
CODENAME="$(. /etc/os-release && printf '%s\n' "${VERSION_CODENAME}")"
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian %s stable\n' \
  "${ARCH}" "${CODENAME}" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null

sudo apt-get update
sudo apt-get install -y \
  docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# --- group membership -----------------------------------------------------
# Lets droid use the docker CLI without sudo. Takes effect on the next login
# (a fresh SSH session, or `newgrp docker`); the already-open Terminal shell
# keeps its old groups.
sudo usermod -aG docker droid

# --- start now + autostart when the VM boots ------------------------------
sudo systemctl enable --now docker

# --- versions / status ----------------------------------------------------
printf '\nvm-install-docker: versions\n'
docker --version
sudo dockerd --version
docker compose version
printf 'docker service: %s\n' "$(systemctl is-active docker)"
printf '\nvm-install-docker: done. Smoke test (open a new login if droid was just added to the docker group):\n'
printf '  docker run --rm hello-world\n'
