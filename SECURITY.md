# Security notes

`pixel-vps` turns a phone into a small private server. That changes what is at
stake on the device and what must never end up in this repo. Read this before
committing anything, and again before exposing the VM to any network.

## What this repo must never contain

- **Private keys or key material**: `id_*`, `*.pem`, `*.key`, `authorized_keys`
  contents, SSH fingerprints, `known_hosts` entries. The host key used by the
  runbook is `~/.ssh/id_ed25519_pixel` and it lives only on the host.
- **Device serials** (the value in the first column of `adb devices`). Use the
  placeholder `<serial>` in notes and scripts.
- **Tokens, passwords, `.env` files**, API keys for anything running on the VM.
- **Screenshots** of the phone: they can show the serial number, notifications,
  the typed public key, terminal scrollback and pasted commands. `.gitignore`
  ignores image files and output directories; keep screenshots in a temp dir.

The scripts and docs use placeholders: `<guest_id>`, `<serial>`,
`~/.ssh/id_ed25519_pixel`, `droid`, "the owner".

### Local state and CI

- **State lives outside the repo.** The orchestrator keeps its state at
  `~/.local/state/pixel-vps/` (`state.json`, logs, doctor bundles,
  `ui-failures/` dumps; override with `PIXEL_VPS_STATE_DIR`). It records phase
  status, ids and paths only — no keys, tokens or serials. `.gitignore` also
  ignores `.local-state/`, `state.json`, `runs/`, `doctor-*.txt` and
  `ui-failures/` defensively in case a copy lands in the working tree.
- **Doctor bundles are redacted.** `pixel-vps.py doctor` prints and writes a
  health snapshot with serials omitted (`adb` output is reduced to counts and
  states; forward lists drop the serial column), private keys never printed
  and public keys never logged whole. Still read a bundle before sharing it.
- **CI guards the repo.** `.github/workflows/ci.yml` runs on every push and
  pull request: `bash -n` and shellcheck (`severity=warning`, configured in
  `.shellcheckrc`), `py_compile`, the device-free unittest suite under
  `tests/`, and a **gitleaks** secret scan (full history). The local suite
  also scans repo text for private-key PEM headers and serial-shaped tokens.
  No CI step talks to a device.

### If a key is ever committed

Treat it as compromised and rotate immediately:

1. Generate a new key pair on the host
   (`ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_pixel -C "pixel-vps"`).
2. Replace the contents of `~/.ssh/authorized_keys` inside the VM with the new
   public key (`chmod 600`, owned by `droid`, ~100 bytes).
3. Remove the old public key from any other `authorized_keys` it was installed
   in.
4. If the key was pushed to a remote, rewrite history (or at minimum remove the
   file and force-push) and assume the old private key is public forever.

Deleting the file in a later commit is **not** enough: git history keeps it.

## SSH reachability

- Inside the VM, `sshd` listens on port `8022`. That port is reachable only
  through the Terminal app's **Port control** forwarder, which publishes it on
  the *phone's* loopback, and from there only through
  `adb forward tcp:8022 tcp:8022` over the USB cable.
- The VM itself is NAT-tethered behind Android: it has a private `10.x` address
  that changes on every boot and is not routable from the LAN. With no
  `adb forward` active, nothing on the network can reach sshd.
- Authentication is public-key only in practice: the host key generated in the
  runbook is the only key in `droid`'s `authorized_keys`, and `droid` has no
  password set. Keep it that way. If you expose the VM beyond USB (see below),
  also set `PasswordAuthentication no` in `/etc/ssh/sshd_config.d/` and restart
  `ssh.service`.
- **Tailscale (or any other overlay/VPN) inside the VM** makes SSH reachable
  from your tailnet. That is the documented option for remote access, but it
  widens the trust boundary from "USB cable" to "every device on the tailnet".
  Enable tailnet ACLs and SSH hardening before doing this; it was not part of
  the verified baseline.

## The key on the host

The runbook generates `~/.ssh/id_ed25519_pixel` with no passphrase for
unattended setup. That means anyone who can read your host's `~/.ssh` can log
into the phone's VM. If the host is shared, add a passphrase
(`ssh-keygen -p -f ~/.ssh/id_ed25519_pixel`) and use `ssh-agent`, and never
commit or sync that key.

## The phone itself

- **USB debugging is enabled in the owner profile.** Anyone who can unlock the
  owner profile and plug the phone into a computer can run `adb` against it.
  Keep a strong screen lock, keep the phone physically secure, and consider
  turning USB debugging off when you are not administering the server.
- **The Guest profile is a profile on the same phone.** It is not a sandbox
  against someone holding the unlocked device: whoever can switch to Guest can
  open the Terminal app and reach the VM. The protection is the phone's lock
  screen, not the profile boundary. The VM's disk sits in the Guest user's
  storage and is encrypted at rest by the phone's file-based encryption, which
  is why a cold boot needs the owner to unlock once before the Guest can run.
- **Never tap "Remove guest".** It deletes the Guest profile and with it the VM
  disk, SSH key, Docker images and containers. There is no undo and no backup.
  Profile switching should only ever happen through the Quick Settings tile.
- **The VM is isolated from Android** by Android's virtualization framework
  (the Terminal app's VM), not by a root firewall. Keep the VM image updated
  like any Debian server (`sudo apt update && sudo apt upgrade`); a container
  escape would still be contained by the hypervisor boundary, but a kernel or
  userspace bug inside the VM is a normal Debian security problem.
- **No root.** This setup never unlocks the bootloader or roots the phone. Do
  not introduce steps that require it.

## Containers on the phone

- Containers run as root inside the VM, which is root inside the VM only. Treat
  them like containers on any VPS: pin images, don't publish sshd or Docker's
  socket to the network, and don't store long-lived cloud credentials in them
  unless the phone lock and disk encryption are part of your threat model.
- Containers do not come back after a VM restart unless they were started with
  `--restart unless-stopped`. That is a data-loss footgun for stateful
  services: mount volumes you can back up, and back them up.

## Reporting problems

Open an issue describing the problem without pasting serials, keys, tokens or
screenshots. Log lines that include a device serial or key fingerprint should
be redacted first.
