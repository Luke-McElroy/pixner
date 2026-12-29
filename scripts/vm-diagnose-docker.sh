#!/usr/bin/env bash
# vm-diagnose-docker.sh — read-only probe: can this VM kernel run Docker?
#
# RUN INSIDE THE VM as droid (passwordless sudo; the veth test needs root).
#
# WHY: early Android 17 pre-release reports predicted the guest kernel would be
# missing namespace/cgroup/netfilter options Docker needs. The shipping Pixel 6
# build (CP3A.261005.002.A2, kernel 6.12.93-android16) has every option below
# built in (=y) and all runtime probes pass. Always run this first on a new
# build: if options are missing, Docker CE will not run, and the only known
# remedy would be a custom guest kernel (not verified on Pixel 6).
#
# Prints a final DOCKER_KERNEL_OK or DOCKER_KERNEL_MISSING summary; exit 0 / 1.
set -euo pipefail

SUDO=()
if [[ "${EUID}" -ne 0 ]]; then
  SUDO=(sudo)
fi

# CONFIG_* options Docker's daemon and default networking need (names without
# the CONFIG_ prefix):
REQUIRED_CONFIGS=(
  NAMESPACES
  PID_NS IPC_NS UTS_NS NET_NS USER_NS
  CGROUPS CGROUP_DEVICE CGROUP_PIDS CGROUP_FREEZER MEMCG
  SYSVIPC POSIX_MQUEUE
  OVERLAY_FS VETH BRIDGE BRIDGE_NETFILTER
  NF_TABLES IP_NF_FILTER IP_NF_NAT
  SECCOMP FUSE_FS
)

missing=()

echo "== system =="
uname -a
if [[ -r /etc/os-release ]]; then
  head -n 3 /etc/os-release
fi
free -m
echo "nproc: $(nproc)"

echo
echo "== kernel config (/proc/config.gz) =="
if [[ ! -r /proc/config.gz ]]; then
  echo "MISS  /proc/config.gz unreadable (CONFIG_IKCONFIG_PROC?) — cannot verify CONFIG_* options"
  missing+=("/proc/config.gz")
else
  kconfig="$(zcat /proc/config.gz)"
  for name in "${REQUIRED_CONFIGS[@]}"; do
    line="$(printf '%s\n' "${kconfig}" | grep -E "^CONFIG_${name}=" || true)"
    if [[ "${line}" == *"=y" ]]; then
      printf 'ok    %s\n' "${line}"
    elif [[ -n "${line}" ]]; then
      # =m: present as a module. Counts as present, but on a minimal guest
      # rootfs the module may not be loadable — flag it for attention.
      printf 'warn  %s (module, not =y)\n' "${line}"
    else
      printf 'MISS  CONFIG_%s\n' "${name}"
      missing+=("CONFIG_${name}")
    fi
  done
fi

echo
echo "== namespace probes =="
# util-linux names: pid -> --pid, mnt -> --mount (there is no --mnt flag).
for spec in "pid --pid" "mnt --mount" "net --net" "uts --uts"; do
  label="${spec%% *}"
  flag="${spec#* }"
  if "${SUDO[@]}" unshare "${flag}" --fork true 2>/dev/null; then
    printf 'ok    unshare %s (%s)\n' "${label}" "${flag}"
  else
    printf 'FAIL  unshare %s (%s)\n' "${label}" "${flag}"
    missing+=("unshare_${label}")
  fi
done

echo
echo "== veth pair probe =="
# Unique names per run (PID suffix; Linux interface names are max 15 chars) so
# concurrent runs cannot collide on "diagveth0". The EXIT trap removes the pair
# even if the script is interrupted between create and delete; nothing else is
# written to the system.
VETH_A="dgv$$a"
VETH_B="dgv$$b"
# shellcheck disable=SC2329 # invoked via EXIT trap below
cleanup_veth() {
  "${SUDO[@]}" ip link del "${VETH_A}" 2>/dev/null || true
}
trap cleanup_veth EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Clean up first in case a previous run with the same PID died mid-probe.
"${SUDO[@]}" ip link del "${VETH_A}" 2>/dev/null || true
if "${SUDO[@]}" ip link add "${VETH_A}" type veth peer name "${VETH_B}" 2>/dev/null; then
  printf 'ok    created veth pair %s <-> %s\n' "${VETH_A}" "${VETH_B}"
  if "${SUDO[@]}" ip link del "${VETH_A}" 2>/dev/null; then
    printf 'ok    deleted veth pair\n'
  else
    printf 'FAIL  could not delete veth pair %s\n' "${VETH_A}"
    missing+=("veth_cleanup")
  fi
else
  printf 'FAIL  could not create veth pair (CONFIG_VETH / CAP_NET_ADMIN)\n'
  missing+=("VETH_LINK_TEST")
fi

echo
echo "== cgroups (/proc/cgroups) =="
cat /proc/cgroups

echo
echo "== cgroup mounts =="
# findmnt exits non-zero when nothing matches, so it is safe inside `if`.
if findmnt -t cgroup2; then
  echo "ok    cgroup2 is mounted"
else
  echo "FAIL  no cgroup2 mount found"
  missing+=("cgroup2_mount")
fi

echo
if [[ "${#missing[@]}" -eq 0 ]]; then
  echo "DOCKER_KERNEL_OK"
  exit 0
fi
printf 'DOCKER_KERNEL_MISSING: %s\n' "${missing[*]}"
cat >&2 <<'NOTE'
vm-diagnose-docker: one or more prerequisites are missing. Docker CE will not
run on this kernel as-is; the only known remedy is a custom guest kernel,
which has NOT been verified on Pixel 6. Do not try to force the install.
NOTE
exit 1
