# pixel-vps

**An Android phone as a private, always-on Docker server.** Instead of renting a
VPS, plug a stock Pixel 6 into USB power, clone this repo, and follow the
runbook — or hand [`AGENTS.md`](AGENTS.md) to a coding agent and let it drive.
When you are done the phone hosts a Debian Linux VM with SSH, tmux, Docker CE
and a native 80% charge limit. No root, no custom ROM, no monthly bill.

"VPS" here means *virtual private server*: the phone is the hardware, and the
built-in Android Linux Terminal runs a Debian VM that behaves like the VPS you
would otherwise rent.

## What you get

- A dedicated **Guest profile** holding the built-in Linux Terminal and its
  Debian VM. The owner profile stays clean, and USB debugging stays owner-only
  (stock Android does not allow it anywhere else).
- **SSH from the host over USB**: `adb forward tcp:8022 tcp:8022` → Terminal
  "Port control" → sshd inside the VM on port 8022.
- **tmux** (survives SSH disconnects) and **Docker CE** from Docker's official
  apt repository inside the VM.
- **Native 80% charge limit** — no root — so the battery stays healthy while
  the phone sits on AC power around the clock.
- **Persistence across power cycles**: the Guest profile (non-ephemeral), the
  VM disk (packages, Docker images, stopped containers), the SSH setup and
  Docker autostart all survive reboots. tmux sessions do not (resume with
  `tmux new -As dev`).

## Requirements

| Piece | Requirement |
|---|---|
| Phone | Pixel 6-class phone on stock Android 15+ with the built-in **Linux Terminal** (`com.android.virtualization.terminal`), unrooted. Verified on a Pixel 6 running Android 17, build `CP3A.261005.002.A2`. |
| Host | macOS or Linux with `adb` (Android platform-tools). macOS: `brew install --cask android-platform-tools`. |
| Cable | A data-capable USB cable. |
| Network | The phone needs internet for the VM image download, `apt`, and pulling Docker images. |
| Owner | A few steps must be done on the phone by hand (see below); ADB cannot do them. |

## Quickstart

### Owner-side manual steps (about 5–10 minutes)

These cannot be delegated to ADB. The agent will tell you when to do each one.

1. **In the owner profile, enable USB debugging.** Settings → About phone → tap
   *Build number* 7×, then Settings → System → Developer options → enable
   **USB debugging**.
2. Plug the phone into the computer with the USB cable (choose *File transfer*
   if asked). On the phone, tap **Allow** on the *Allow USB debugging?* dialog
   and tick "Always allow".
3. When the agent asks, **switch to the Guest profile** (Quick Settings → user
   switcher tile), then open the **Terminal** app. On first launch only: accept
   the prompts and let it download the Debian VM image.
4. Still in the Terminal app, open its **settings (gear)**: raise **Memory
   size** to about **4 GB**, turn **Keep awake** ON, and under **Port control**
   enable **port 8022**. Restart the VM so the memory change applies (close and
   reopen Terminal, or force-stop and relaunch it).
5. Leave the phone plugged in, with the Terminal app open in the Guest profile.
6. Sanity check when the agent says so: `scripts/verify.sh` should end in
   `verify: ALL CHECKS PASSED`.

> **Never tap "Remove guest"** (Settings → Guests, or anywhere else). It
> deletes the Guest profile together with the VM disk, SSH keys and Docker
> images. Switch profiles only with the Quick Settings tile. See
> [`SECURITY.md`](SECURITY.md).

### Agent-side (the fun part)

Clone the repo on the host, then give [`AGENTS.md`](AGENTS.md) to your coding
agent and say:

> **set this phone up as my private Docker server**

The agent runs the preflight checks, creates and enables the Guest profile,
types the SSH key into the VM, brings up sshd on 8022, probes the kernel for
Docker, installs Docker CE, sets the charge limit, and finishes with
`scripts/verify.sh`. It will pause and ask you for the phone-side taps it
cannot do (steps 3–4 above).

The same path, written out for humans with all the reasoning, is in
[`docs/runbook.md`](docs/runbook.md).

## Verified baseline

Everything below was confirmed end-to-end on a real, stock, unrooted Pixel 6
(2026-12-20).

| Layer | Verified state |
|---|---|
| Phone / OS | Pixel 6, stock Android 17, build `CP3A.261005.002.A2`, no root |
| Server profile | Guest profile (type `full.GUEST`), `All guests ephemeral: false` → survives reboots until someone taps "Remove guest" |
| Terminal app | `com.android.virtualization.terminal`, `installed=true enabled=1` for the guest user (`<guest_id>`) |
| VM | Debian 13 (trixie) aarch64, kernel `6.12.93-android16`, systemd as PID 1, user `droid` (uid 1000) with passwordless sudo |
| VM resources | Default ~959 MB RAM → raised via Terminal settings to ~3875 MB observed; Keep awake ON |
| tmux | 3.5a |
| SSH | sshd on `0.0.0.0:8022` and `[::]:8022`; host side: Terminal Port control 8022 + `adb forward tcp:8022 tcp:8022`; `ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1` |
| Kernel vs Docker | every required `CONFIG_*` present as `=y`; `unshare` pid/mnt/net/uts and veth create/delete pass |
| Docker | Docker CE 29.10.2 from the official apt repo (iptables-legacy backend); `docker run --rm hello-world` pulls arm64 and prints "Hello from Docker!" |
| Charge limit | per-user copies on both user 0 (owner) and the Guest profile; for each user `adaptive_charging_enabled=0` then `charge_optimization_mode=1` (the foreground user's copy governs charging). Holds at 80% on AC (`status 4`, `Charging state 4`, `Charging policy 2`); ~every 10th cycle does a full calibration charge |
| Persistence | VM disk persists; sshd (enabled, Port 8022) and docker (enabled) autostart with the VM (verified via force-stop/relaunch); tmux sessions do not survive a VM stop; containers autostart only with `--restart unless-stopped` |
| Networking | VM is NAT-tethered behind Android: private `10.x` address, changes each boot, not reachable from the LAN. The access path is USB `adb forward`; Tailscale in the VM is the documented remote/LAN option (not set up in the verified baseline) |

## Documentation

- [`docs/runbook.md`](docs/runbook.md) — the full human runbook: every step,
  why it works that way, and the exact error signatures when it doesn't.
- [`AGENTS.md`](AGENTS.md) — the agent-facing operating instructions,
  guardrails, failure-handling table and final verification commands.
- [`docs/run-your-app.md`](docs/run-your-app.md) — agent handoff for deploying
  your own app + Dockerfile onto an already-set-up phone: build for arm64,
  run, expose to the host, verify.
- [`SECURITY.md`](SECURITY.md) — threat notes for a private server on a phone.

## Repo layout

```
pixel-vps/
├── README.md                  this file
├── AGENTS.md                  end-to-end instructions for an AI agent
├── SECURITY.md                threat notes & secret-handling rules
├── LICENSE                    MIT
├── .gitignore                 keys, env files, screenshots, caches
├── docs/
│   ├── runbook.md             detailed human runbook
│   └── run-your-app.md        agent handoff: deploy your own app on the phone
└── scripts/
    ├── find-adb.sh            locate adb ($ADB, PATH, SDK, Downloads)
    ├── host-check.sh          read-only preflight: device, users, battery
    ├── setup-guest.sh         create/reuse Guest profile, enable Terminal
    ├── send-line.py           type one line into the Terminal app via adb
    ├── set-charge-limit.sh    native 80% charge limit on user 0 and the Guest
    ├── verify.sh              end-to-end re-verification
    ├── vm-bootstrap.sh        [in VM] tmux, openssh, sshd on 8022, pubkey
    ├── vm-diagnose-docker.sh  [in VM] kernel capability probe for Docker
    └── vm-install-docker.sh   [in VM] Docker CE + iptables-legacy
```

Host-side scripts: `find-adb.sh`, `host-check.sh`, `setup-guest.sh`,
`send-line.py`, `set-charge-limit.sh`, `verify.sh`.
VM-side scripts (run inside the Debian VM, as `droid`): `vm-bootstrap.sh`,
`vm-diagnose-docker.sh`, `vm-install-docker.sh`.

## License

MIT — see [`LICENSE`](LICENSE).
