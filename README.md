<img src="docs/assets/banner.svg" width="100%" alt="pixner — Your old Pixel is a server now. Docker on stock Android, private, no monthly bill.">

# pixner

**Turn an old Pixel into a private VPS — Docker on stock Android, no monthly bill.**

€/$0 a month. You already own the phone, so the only running cost is the electricity it draws.

Instead of renting a server, plug a Pixel into USB power and let it host your
containers. The phone's built-in **Linux Terminal** runs a Debian VM with SSH,
tmux and Docker CE — no root, no custom ROM, no public IP.

"VPS" here means *virtual private server*: the phone is the hardware, and the
built-in Android Linux Terminal runs the Debian VM that behaves like the server
you would otherwise rent. The caveats are listed under
[Honest limits](#honest-limits).

## Cloud VPS vs pixner

| | Typical cloud VPS | pixner |
|---|---|---|
| Cost | ~€4–6 a month, ~€50–70 a year | €/$0 a month, electricity only |
| Hardware | someone else's computer | an old Pixel you already own |
| Where it runs | a datacenter | on your desk, plugged into USB |
| Your data | on rented disks | stays on your desk |
| Access | public IP, reachable from anywhere | USB cable from your computer |
| Bring-up | dashboard, then an SSH key | one guided command |
| Uptime | datacenter SLA, remote power control | one phone, one cable |

Plainly: a cloud VPS is the better tool if you need a public IP, an uptime
guarantee or access while you are away from your desk. pixner is for the
workloads you want to run at home, on hardware you can see.

## What you get

- **Docker on stock Android.** Docker CE runs inside the Debian VM of the
  phone's built-in Linux Terminal. No root, no custom ROM, no bootloader unlock.
- **SSH from your computer.** `adb forward` over USB → Terminal "Port control"
  → sshd inside the VM on port 8022, key-only.
- **A separate Guest profile holds the server.** The owner profile stays clean,
  and USB debugging stays owner-only (stock Android does not allow it anywhere
  else).
- **80% charge limit for a phone that lives plugged in.** The native Android
  limit holds the battery at 80% on AC. The keys are per user, so the script
  sets them on both the owner profile and the Guest.
- **Survives reboots and power cycles.** The Guest profile, the VM disk, the
  SSH setup and the Docker autostart all come back. tmux sessions do not
  (resume with `tmux new -As dev`).
- **Guided setup that pauses.** When a screen needs a person, the script stops,
  prints the exact taps, and resumes from the same phase when you rerun it.
- **A menu for the rest.** `python3 scripts/pixner-tui.py` gives you status,
  Setup, Verify, Doctor and Deploy.
- **tmux inside the VM**, so a dropped SSH session does not kill your work.

## Quickstart

Prerequisites: a Pixel with the Linux Terminal feature (Android 15+), a
data-capable USB cable, and a computer with Python 3 and `adb`. On the phone:
unlock it, enable USB debugging in the owner profile, accept the RSA prompt.
The script guides the rest.

```bash
git clone https://github.com/Luke-McElroy/pixner.git && cd pixner
python3 scripts/pixner-tui.py        # menu: status, Setup, Verify, Doctor, Deploy
python3 scripts/pixner.py verify     # prove it end to end
```

Prefer the plain CLI? `python3 scripts/pixner.py setup --profile guest` runs
the same bring-up without the menu.

## Honest limits

- **Access is over the USB cable from your computer.** The VM sits behind
  Android's NAT with a private `10.x` address that changes every boot; it is
  not reachable from the LAN, and it has no public IP.
- **It is not a datacenter.** No public IP, no SLA, no remote power control:
  one phone on one cable, with your computer as the gateway.
- **The phone stays plugged in.** In guest mode the Guest profile must stay in
  the foreground with Terminal open and the VM running.
- **A cold boot needs a person.** After a power cut the owner unlocks the phone
  first, switches to the Guest profile and opens Terminal. The scripts recreate
  the `adb forward` themselves.
- **The VM disk can be lost.** Removing or recreating the Guest profile destroys
  it (never tap "Remove guest"). There is no undo.

The longer list:

- **Charge limit is 80% only**, and it is per-user (owner + Guest). A full
  calibration charge happens roughly every 10th cycle by design, and charging
  while the phone is powered off bypasses the limit. Arbitrary percentages
  would need root.
- **UI automation is best-effort.** The script reads the screen through
  uiautomator and taps only unambiguous matches; when a screen is ambiguous it
  stops and gives you exact manual steps.
- **Docker needs the right kernel.** The preflight probes kernel capabilities;
  if they are missing, setup stops with guidance (custom kernels are
  unverified).
- **`--profile owner` is built, pending a fresh-device replication run.** It is
  not yet validated on hardware; guest mode is the proven default.

## Prerequisites

| Piece | What you need |
|---|---|
| Phone | A Pixel **with the Linux Terminal feature** (Android 15+, package `com.android.virtualization.terminal`). The setup preflight detects a phone without it and stops with guidance. Verified baseline: Pixel 6, stock Android 17, build `CP3A.261005.002.A2`, unrooted. |
| Cable | A data-capable USB cable. USB is the only network path to the VM, and the phone stays plugged in. |
| Computer | macOS or Linux with Python 3 (standard library only) and `adb` (Android platform-tools). The scripts locate `adb` for you, or tell you how to install it / set `ADB=`. |
| Phone state | Phone unlocked, USB debugging enabled in the owner profile, RSA prompt accepted. |
| Network | The phone needs internet for the Debian VM image download, `apt` and Docker pulls. |

That is the whole phone-side setup: **enable USB debugging, unlock, accept the
RSA prompt — the script handles the rest, and pauses with exact steps if a
screen needs your tap.**

## How setup works

`setup` runs ten resumable phases, checking each phase's postcondition before
skipping it on a rerun:

```
preflight → profile-resolve → terminal-enable → terminal-first-launch →
terminal-settings → ssh-key → vm-bootstrap → docker → charge-limit → verify
```

Options: `--guest-id N`, `--skip-ui`, `--skip-docker`, `--dry-run`,
`--non-interactive`.

**When a screen needs your fingers**, the script prints a numbered
**OWNER ACTION** block (switch profile, accept the first-run prompts, set
Terminal memory/Keep awake/Port control), exits with code **2**, and waits. Do
the steps, then **rerun the same command to resume** — completed phases are
skipped. Progress lives in `~/.local/state/pixner/state.json` (outside the
repo). Exit codes: `0` done, `1` failure, `2` manual action needed.

**Exit code 2** does not mean something broke: it means a person is needed.
Rerun the same command after the taps.

`--profile owner` targets user 0 directly — the fast path for a phone with a
**fresh Google account** (no separate Guest profile). It is **built, pending a
fresh-device replication run** and is not yet validated on hardware; guest mode
is the proven default and the only profile replicated twice on real hardware.

`status` shows where a run stopped; `verify` re-runs the end-to-end checks;
`doctor [--out FILE]` writes a redacted health snapshot (no serials, no keys).

## Run your own app

`deploy` syncs a directory over SSH (tar excluding `._*`, `.git`, `.env`),
verifies the sha256 of the Compose file / Dockerfile, builds and starts it,
adds an `adb forward`, tries the Terminal Port control entry with a guided
fallback, and health-checks the app inside the VM and from the host.

```bash
python3 scripts/pixner.py deploy --dir examples/hello-service --port 8023
```

Details in [`docs/run-your-app.md`](docs/run-your-app.md); the sample workload
is [`examples/hello-service`](examples/hello-service/README.md).

## How access works

```
host (macOS/Linux)            phone (stock Android, no root)            Debian VM
ssh -p 8022 droid@127.0.0.1 ─► adb forward tcp:8022 ─► Terminal "Port control" ─► sshd :8022
```

- **USB only.** The VM is NAT-tethered behind Android: it gets a private `10.x`
  address that changes every boot and is not reachable from the LAN. The path
  is always `adb forward` + Terminal Port control + the USB cable.
- **Ports must be ≥1024.** Terminal's Port control rejects lower ports, so
  sshd listens on 8022 and app ports start at 8024 (8023 is the sample).
- **Cold boot needs a person.** After a power-off the owner unlocks first
  (file-based encryption), switches to the Guest profile and opens Terminal;
  the scripts recreate the `adb forward` themselves.

## Prefer to drive it yourself?

Every step is also a standalone script with a human runbook: run
`scripts/host-check.sh`, `scripts/setup-guest.sh`, `scripts/send-line.py`,
`scripts/set-charge-limit.sh`, `scripts/verify.sh` and the VM-side scripts by
hand. Follow [`AGENTS.md`](AGENTS.md) (the agent checklist, manual Phases 0–8)
for the script-by-script path, or [`docs/runbook.md`](docs/runbook.md) for the
full reasoning, output samples and error signatures.

## Verified baseline

Everything below was confirmed end-to-end on a real, stock, unrooted Pixel 6
(2026-12-20; guest mode replicated on a fresh guest, real API run
2026-12-26–27).

| Layer | Verified state |
|---|---|
| Phone / OS | Pixel 6, stock Android 17, build `CP3A.261005.002.A2`, no root |
| Server profile | Guest profile (type `full.GUEST`), `All guests ephemeral: false` → survives reboots until someone taps "Remove guest" |
| Terminal app | `com.android.virtualization.terminal`, `installed=true enabled=1` for the guest user (`<guest_id>`) |
| VM | Debian 13 (trixie) aarch64, kernel `6.12.93-android16`, systemd as PID 1, user `droid` (uid 1000) with passwordless sudo |
| VM resources | Default ~959 MB RAM → raised via Terminal settings to ~3875 MB observed; Keep awake ON |
| tmux | 3.5a |
| SSH | sshd on `0.0.0.0:8022` and `[::]:8022`, key-only (`PasswordAuthentication no`); host side: Terminal Port control 8022 + `adb forward tcp:8022 tcp:8022`; `ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1` |
| Kernel vs Docker | every required `CONFIG_*` present as `=y`; `unshare` pid/mnt/net/uts and veth create/delete pass |
| Docker | Docker CE 29.10.2 from the official apt repo (iptables-legacy backend); `docker run --rm hello-world` pulls arm64 and prints "Hello from Docker!" |
| Charge limit | per-user copies on both user 0 (owner) and the Guest profile; for each user `adaptive_charging_enabled=0` then `charge_optimization_mode=1` (the foreground user's copy governs charging). Holds at 80% on AC (`status 4`, `Charging state 4`, `Charging policy 2`); ~every 10th cycle does a full calibration charge |
| Persistence | VM disk persists; sshd (enabled, Port 8022) and docker (enabled) autostart with the VM (verified via force-stop/relaunch); tmux sessions do not survive a VM stop; containers autostart only with `--restart unless-stopped` |
| Networking | VM is NAT-tethered behind Android: private `10.x` address, changes each boot, not reachable from the LAN. The access path is USB `adb forward`; Tailscale in the VM is the documented remote/LAN option (not set up in the verified baseline) |

## Documentation

- [`docs/runbook.md`](docs/runbook.md) — the full human runbook: every step,
  why it works that way, and the exact error signatures when it doesn't.
- [`AGENTS.md`](AGENTS.md) — the agent-facing operating instructions, the fast
  path, guardrails, failure-handling table and final verification commands.
- [`docs/run-your-app.md`](docs/run-your-app.md) — deploying your own app +
  Dockerfile onto an already-set-up phone: fast path, build for arm64, run,
  expose to the host, verify.
- [`examples/hello-service`](examples/hello-service/README.md) — the sample
  Compose workload used by `deploy`.
- [`SECURITY.md`](SECURITY.md) — threat notes for a private server on a phone.
- [`CHANGELOG.md`](CHANGELOG.md) — what changed, and what is still unvalidated.

## Repo layout

```
pixner/
├── README.md                  this file
├── AGENTS.md                  end-to-end instructions for an AI agent
├── SECURITY.md                threat notes & secret-handling rules
├── CHANGELOG.md               notable changes
├── LICENSE                    MIT
├── .gitignore                 keys, env files, screenshots, caches, local state
├── .github/workflows/         CI: shellcheck, py_compile, unittests, gitleaks
├── docs/
│   ├── assets/                banner (SVG + PNG, 1280x640)
│   ├── runbook.md             detailed human runbook
│   └── run-your-app.md        agent handoff: deploy your own app on the phone
├── examples/
│   └── hello-service/         sample Compose workload (nginx on VM port 8023)
├── scripts/
│   ├── pixner.py              orchestrator: setup / verify / doctor / deploy / status
│   ├── pixner-tui.py          menu wrapper: status dashboard, Setup, Verify, Doctor, Deploy
│   ├── ui-tap.py              uiautomator dump / find / tap helper
│   ├── find-adb.sh            locate adb ($ADB, PATH, SDK, Downloads)
│   ├── host-check.sh          read-only preflight: 6 checks (device, users, Terminal, battery)
│   ├── setup-guest.sh         create/reuse persistent Guest profile, enable Terminal
│   ├── send-line.py           type one line into the Terminal app via adb
│   ├── set-charge-limit.sh    native 80% charge limit on user 0 and the Guest
│   ├── verify.sh              end-to-end re-verification
│   ├── vm-bootstrap.sh        [in VM] tmux, openssh, key-only sshd on 8022, pubkey
│   ├── vm-diagnose-docker.sh  [in VM] kernel capability probe for Docker
│   └── vm-install-docker.sh   [in VM] Docker CE + iptables-legacy
└── tests/                     device-free unittests (static checks + ui-tap)
```

Host-side scripts: `pixner.py`, `pixner-tui.py`, `ui-tap.py`, `find-adb.sh`,
`host-check.sh`, `setup-guest.sh`, `send-line.py`, `set-charge-limit.sh`,
`verify.sh`. VM-side scripts (run inside the Debian VM, as `droid`):
`vm-bootstrap.sh`, `vm-diagnose-docker.sh`, `vm-install-docker.sh`.
`pixner.py`, `pixner-tui.py` and `ui-tap.py` use only the Python 3 standard
library.

## License

MIT — see [`LICENSE`](LICENSE).
