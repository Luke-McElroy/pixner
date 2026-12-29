<p align="center">
  <img src="docs/assets/banner.svg" width="100%" alt="pixner: a terminal window over a dark grid, showing the words Your old Pixel is a server now. Docker on stock Android, private, no monthly bill.">
</p>

<h1 align="center">pixner</h1>

<p align="center"><b>Your old Pixel is a server now.</b></p>

<p align="center">Docker on stock Android &nbsp;·&nbsp; No root &nbsp;·&nbsp; No monthly bill</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2dd4a7?style=flat&colorA=050b12&colorB=2dd4a7" alt="License: MIT"></a>
  <a href="https://github.com/Luke-McElroy/pixner/actions/workflows/ci.yml"><img src="https://github.com/Luke-McElroy/pixner/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="#proof"><img src="https://img.shields.io/badge/Android_17_%C2%B7_Debian_13-arm64-2dd4a7?style=flat&colorA=050b12&colorB=1b7f6b" alt="Android 17, Debian 13 arm64"></a>
  <a href="#proof"><img src="https://img.shields.io/badge/Docker_CE-29.10.2-2dd4a7?style=flat&colorA=050b12&colorB=3b82f6" alt="Docker CE 29.10.2"></a>
</p>

<p align="center">
  <a href="#give-this-to-your-agent">Give this to your agent</a> &nbsp;·&nbsp;
  <a href="#how-it-works">How it works</a> &nbsp;·&nbsp;
  <a href="#proof">Proof</a> &nbsp;·&nbsp;
  <a href="#check-this-repo-yourself">Check it yourself</a> &nbsp;·&nbsp;
  <a href="#explore-the-repo">Explore the repo</a>
</p>

pixner turns a spare Pixel into a private Docker server. The phone's built-in
**Linux Terminal** runs a Debian VM with SSH and Docker CE, and your computer
reaches it over the USB cable. A separate **Guest profile** holds the server,
so your owner profile stays clean. That is the recommended setup.

No root, no bootloader unlock, no custom ROM. No public IP: access is the USB
cable from your computer. No telemetry, and no account to create.

> **What it does not do.** The phone stays plugged in, and in guest mode the
> Guest profile has to stay in the foreground with Terminal running. A cold
> boot needs the owner to unlock the phone first. `--profile owner` is built
> but not yet validated on hardware. UI automation is best-effort: when a
> screen is ambiguous, the script stops and prints the exact taps.
> [The full list of limits](docs/runbook.md#what-still-cannot-be-automated) and
> [what survives a reboot](docs/runbook.md#11-phase-8--persistence-and-what-survives-what).

## Give this to your agent

The easiest way in is through a coding agent. Copy a prompt, paste it to
yours, and it reads this repo's docs and does the work. Each prompt below is
self-contained.

| You want to | Prompt |
| --- | --- |
| Turn my old Pixel into a server | [Set up (guest)](#set-up-guest) |
| Use a fresh Google account instead | [Set up (owner)](#set-up-owner) |
| Deploy my app on it | [Deploy an app](#deploy-an-app) |
| Just check if my phone can do this | [Check my phone first](#check-my-phone-first) |

<a id="set-up-guest"></a>

**Set up (guest)**

```text
Turn my old Pixel into a Docker server with pixner. Clone https://github.com/Luke-McElroy/pixner and read AGENTS.md before you touch the phone. From the repo root, run `python3 scripts/pixner.py setup --profile guest`. When it exits 2, tell me exactly which taps you need from me, wait until I have done them, then rerun the same command to resume. Do not stop until `python3 scripts/pixner.py verify` ends with the line `verify: ALL CHECKS PASSED`, and quote that tail verbatim instead of summarizing it. Never remove or delete any user profile. Never print or record the device serial. Report the guest id, the Docker version, and anything that blocked you.
```

<a id="set-up-owner"></a>

**Set up (owner)**

```text
Set up pixner on a phone with a fresh Google account, in owner mode. Clone https://github.com/Luke-McElroy/pixner and read AGENTS.md first. From the repo root, run `python3 scripts/pixner.py setup --profile owner`. When it exits 2, tell me exactly which taps you need from me, wait until I have done them, then rerun the same command to resume. This mode is unvalidated on hardware: report blockers honestly instead of working around them. Never remove or delete any user profile, and never print or record the device serial. Finish by quoting the tail of `python3 scripts/pixner.py verify`, which should end with `verify: ALL CHECKS PASSED`.
```

<a id="deploy-an-app"></a>

**Deploy an app**

```text
Deploy my app on a Pixel that pixner has already set up. Clone https://github.com/Luke-McElroy/pixner and read docs/run-your-app.md. From the repo root, run `python3 scripts/pixner.py deploy --dir <my-app> --port <port-8024-or-higher>`. Build natively for arm64 on the phone. Never print the values in any .env file. Show me the health-check output from inside the VM and from the host. If a step needs a tap from me, tell me exactly which one and wait.
```

<a id="check-my-phone-first"></a>

**Check my phone first**

```text
Check whether my phone can run pixner, read-only. Clone https://github.com/Luke-McElroy/pixner and read AGENTS.md. Run `bash scripts/host-check.sh` and `python3 scripts/pixner.py doctor`, and change nothing on the phone: no profile changes, no settings writes, no installs. Report whether the Linux Terminal package is present, the Android version, which profile is in the foreground, and the battery state. Do not print the device serial.
```

**You will know it worked when your agent:**

- quotes the final line `verify: ALL CHECKS PASSED` from `verify`, not a summary of it;
- logs in over SSH as `droid` on port 8022 with a key, and a password attempt is refused;
- runs `docker run --rm hello-world` inside the VM and it passes;
- shows the battery holding near 80% with `Charging policy 2` while the Guest profile is in the foreground (guest mode).

**Prefer to run it yourself?** You need a Pixel with the Linux Terminal
feature (Android 15+), a data-capable USB cable, and a computer running macOS
or Linux with Python 3 and `adb` (the scripts look for it, and tell you how to
install it if it is missing). Enable USB debugging in the owner profile before
you start. Plan for **20–30 minutes**, most of it waiting. You will be needed
at the phone three times: unlock it and accept the USB debugging prompt, tap
the Terminal install consent (~607 MB), and confirm the Terminal settings if
the script cannot drive them.

```bash
git clone https://github.com/Luke-McElroy/pixner.git && cd pixner
python3 scripts/pixner-tui.py                    # menu: status, Setup, Verify, Doctor, Deploy
python3 scripts/pixner.py setup --profile guest  # the same bring-up without the menu
```

Exit code `2` is not a failure. It means a screen needs a person: do the
printed **OWNER ACTION** steps on the phone, then **press Enter** — the script
re-checks and carries on from the same phase. (Driving it from an agent or a
non-interactive shell? Rerun the same command instead; it resumes from the same
phase.)

## How it works

```text
your computer ──usb/adb──> Pixel (Guest or owner) ──> Debian VM ──> Docker ──> your app
```

1. **Profile.** Setup creates a persistent Guest profile and enables the Linux Terminal package for it. USB debugging stays on the owner profile, which is the only place stock Android allows it.
2. **VM.** The first launch of Terminal downloads the ~607 MB Debian image and boots it. The owner accepts the install consent once.
3. **Access.** The VM runs sshd on port 8022, key-only. Terminal's Port control plus `adb forward` puts it on `127.0.0.1:8022` on your computer.
4. **Apps.** `deploy` syncs a directory over SSH, builds it natively for arm64, and forwards a port from 8024 up.

The full runbook, with output samples and error signatures, is
[docs/runbook.md](docs/runbook.md).

| | Cloud VPS | pixner |
| --- | --- | --- |
| Cost | ~€4–6 a month, ~€50–70 a year | €0 marginal: a phone you own, plus the electricity it draws |
| Access | public IP, reachable from anywhere | USB cable from your computer |
| Uptime | datacenter SLA | one phone, one cable |

A cloud VPS is the better tool if you need a public IP, an uptime guarantee,
or access away from your desk. pixner is for workloads you want to run at
home, on hardware you can see.

## Proof

Everything below was run on one stock, unrooted Pixel 6 (Android 17, build
`CP3A.261005.002.A2`).

- **The bring-up replicated.** Guest mode was brought up end to end from scratch on fresh persistent Guests, twice.
- **Docker runs.** Docker CE 29.10.2, with `docker run --rm hello-world` passing on arm64.
- **The VM has room to work.** ~3.9 GB of RAM after the Terminal memory setting.
- **A real API ran.** December 2026: ~49,500 requests over 4.5 hours of load with zero HTTP errors and zero timeouts, then a 41-hour idle soak. Details in [docs/run-your-app.md](docs/run-your-app.md).
- **The battery held.** Level near 80% with `Charging policy 2`.

```text
verify: ALL CHECKS PASSED
```

That is the last line `verify` printed on that phone.

What it does not prove: owner mode is unvalidated, there is no uptime SLA, and
one phone model was tested.

## Check this repo yourself

```sh
python3 -m unittest discover tests
python3 scripts/pixner.py setup --dry-run
bash -n scripts/*.sh
```

These run without a phone. They do not prove that a given phone or a given
agent will succeed; `verify` on hardware does.

## Explore the repo

- [AGENTS.md](AGENTS.md) — the agent checklist, the guardrails and the manual phases 0–8
- [docs/runbook.md](docs/runbook.md) — every step, why it works that way, and the error signatures when it does not
- [docs/run-your-app.md](docs/run-your-app.md) — deploying your own app onto a phone that is already set up
- [examples/hello-service/README.md](examples/hello-service/README.md) — the sample workload: nginx on port 8023
- [CHANGELOG.md](CHANGELOG.md) — what changed, and what is still unvalidated
- [SECURITY.md](SECURITY.md) — threat notes and secret-handling rules for a server on a phone

## Rules worth knowing

- **Never remove the Guest profile.** The VM disk, the SSH keys and the Docker images live in it, and there is no undo.
- **Charge limit is per-user.** The 80% limit is two settings keys per profile, and charging follows the copy belonging to the profile in the foreground.
- **Docker only after the kernel gate.** Setup installs Docker only if the kernel probe passes; a custom guest kernel is unverified.
- **Secrets stay out.** No device serials, keys, host usernames or screenshots in the repo, per [SECURITY.md](SECURITY.md).

## License

MIT — see [LICENSE](LICENSE).

## Community

Bugs and requests in [issues](https://github.com/Luke-McElroy/pixner/issues).
