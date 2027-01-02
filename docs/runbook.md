# pixner runbook

The complete human procedure for turning a stock Pixel 6 (Android 15+) into a
private Docker server, with the reasoning behind each step and the exact error
signatures when something goes wrong. Everything here was verified on a real,
unrooted Pixel 6 running Android 17 build `CP3A.261005.002.A2` on 2026-12-20.

If you are an AI agent, [`../AGENTS.md`](../AGENTS.md) is your checklist; this
document is the detail behind it.

---

## 1. What is actually happening

```
HOST (macOS / Linux)                    PHONE (stock Android, no root)
┌───────────────────────┐               ┌──────────────────────────────────────────────┐
│ ssh -p 8022 -i KEY    │               │ OWNER profile (user 0)                        │
│   droid@127.0.0.1     │               │   • USB debugging / adb authorized here only  │
│          │            │               │   • Developer options (owner only)            │
│   adb forward         │  USB cable    │   • charge-limit keys: per-user (owner+Guest) │
│   tcp:8022 → tcp:8022 │◄─────────────►│ GUEST profile (full.GUEST, ephemeral=false)   │
│          │            │               │   • Terminal app (com.android.virtualization  │
│   adb shell / input   │               │       .terminal) — enabled for this user     │
└───────────────────────┘               │   • Terminal "Port control": 8022 ON          │
                                        │        │ forwards phone loopback:8022          │
                                        │        ▼                                      │
                                        │   Debian VM (protected VM, AVF)               │
                                        │     systemd PID 1, user droid (uid 1000)      │
                                        │     sshd :8022   tmux   dockerd               │
                                        │     Debian 13 trixie aarch64                  │
                                        │     kernel 6.12.93-android16                  │
                                        └──────────────────────────────────────────────┘
```

Key consequences of that picture:

- **USB is the network path.** The VM is NAT-tethered behind Android: it gets a
  private `10.x` address that changes on every boot and cannot be reached from
  the LAN. The Terminal app's *Port control* publishes port 8022 on the
  *phone's* loopback; `adb forward tcp:8022 tcp:8022` then tunnels the host's
  loopback to the phone's loopback over USB.
- **The owner profile drives, the Guest profile serves.** Stock Android keeps
  Developer Options / USB debugging on the owner (user 0), and the Terminal
  app ships *disabled* for guest users. We enable it for a persistent Guest
  profile, which is where the VM and Docker live.
- **Everything is stock.** No bootloader unlock, no root, no custom image. The
  kernel restrictions Android exposes are worked around, not removed.

---

## 1a. Automation layer — the orchestrator (fast path)

`scripts/pixner.py` runs Phases 0–8 as one resumable command. The manual
phases below remain the reference and the fallback; the orchestrator executes
the same steps, it does not change them.

```bash
python3 scripts/pixner.py setup --profile guest      # recommended/default
python3 scripts/pixner.py verify                     # end-to-end check
python3 scripts/pixner.py doctor [--out FILE]        # redacted health bundle
python3 scripts/pixner.py doctor --fast              # short adb/battery/device check
python3 scripts/pixner.py status                     # last known phase state
python3 scripts/pixner.py deploy --dir <app> --port <vm_port> [--name N] [--container-port N]
python3 scripts/pixner.py rollback --name <app>      # restore the newest ~/apps/<app>.prev-*
python3 scripts/pixner.py remove --name <app>        # stop/remove the app's containers
```

`setup` phases, in order (11 postcondition-checked phases):

```
preflight → profile-resolve → terminal-enable → terminal-first-launch →
terminal-settings → ssh-key → vm-bootstrap → docker → charge-limit → persistence → verify
```

- **State and resume.** State is written atomically to
  `~/.local/state/pixner/state.json` (`PIXNER_STATE_DIR` overrides the
  directory). It holds phase status, ids, paths and deploy metadata (app
  name/port/mode/image tag plus the previous version record used by
  `rollback`) — never serials, private keys or tokens. A rerun resumes: each
  phase has a read-only postcondition check and is skipped only if that
  postcondition still verifies, so re-running after a pause or failure is
  always safe. `setup --dry-run` makes no device calls and writes nothing.
  Options: `--profile guest|owner`, `--guest-id N`, `--skip-ui`,
  `--skip-docker`, `--non-interactive`, `--ui-timeout SEC`,
  `--download-wait SEC` (poll budget after the Install consent tap, default
  600 s).
- **Exit codes.** `0` = done, `1` = failure, `2` = manual action needed. On
  `2` the run prints a numbered `OWNER ACTION REQUIRED — phase <name>` block
  with exact phone steps; do them, then **rerun the same command to resume**.
- **Doctor.** `doctor` prints (and with `--out` writes, default
  `<state dir>/doctor-<timestamp>.txt`) a redacted snapshot: state summary,
  adb path/version, device count and states (serials omitted), Android
  sdk/build, current user, users with guest/ephemeral flags, Terminal package
  state per target user, battery lines, forwards (local ports only), SSH probe,
  effective `sshd -T` settings and `docker ps`. It is read-only.
  `doctor --fast` prints only the adb/device/battery lines, the explicit
  `ssh: skipped (--fast)` / `docker: skipped (--fast)` lines and a partial
  verdict (`partial (--fast) — phone attached, battery read`); the TUI
  dashboard calls it with a 10 s budget.
- **Deploy, rollback, remove.** `deploy` spools the tar to a private temp
  file, streams it into `~/apps/.staging-<name>-<token>`, verifies the archive
  sha256 and the build-file hashes and the `.env` mode `600` there, builds in
  staging (compose project pinned with `-p <name>`; bare Dockerfiles tagged
  `pixner/<name>:<token>`), then swaps the old dir to
  `~/apps/<name>.prev-<timestamp>` and starts from `~/apps/<name>`. A failed
  or mismatched build leaves the running deployment untouched and cleans
  staging. `rollback --name <name>` restores the newest `.prev-*` (moving the
  current dir aside to a newer `.prev-*`) and restarts it; `remove --name
  <name>` stops/removes only the containers — app dirs, `.prev-*` dirs and
  `.env` stay on the VM.
- **UI automation (`scripts/ui-tap.py`, best-effort).** There is no adb API
  for Terminal settings or first-run dialogs, so the orchestrator reads a
  uiautomator XML dump and finds nodes by text / content-desc / resource-id.
  It taps only the centre of a uniquely resolved node, refuses ambiguous
  matches (exit 2), never taps destructive words (`cancel`, `deny`,
  `remove guest`, `uninstall`, `delete`, …), and re-dumps before each tap.
  When a screen cannot be driven safely it stops and prints the same manual
  steps above as a guided fallback. Failure dumps are kept under
  `<state dir>/ui-failures/`.

### What still cannot be automated

| Step | Why | What the scripts do instead |
|---|---|---|
| Enable USB debugging (Developer Options) | owner-only Settings UI; no adb path until it is on | preflight stops and prints the exact taps |
| Accept the RSA "Allow USB debugging?" dialog | Android security prompt | pause and ask the owner to unlock + tap Allow |
| Cold-boot unlock (owner, FBE) and opening Terminal after reboot | encryption needs owner credentials; foreground UI | pause with steps (unlock owner → switch to Guest → open Terminal) |
| Google sign-in on a fresh account (owner mode) | account security UI | owner does it by hand |
| Missing Linux Terminal feature/APEX | OS component is not present on the device | preflight detects absence and stops with guidance (update Android / Developer options → Linux development environment) |
| Kernel fixes for Docker | kernel is fixed by the Android build | `DOCKER_KERNEL_OK` gate stops with the missing list |
| Charge limit while powered off | OS is not running | documented caveat only (80% limit applies once booted) |
| Arbitrary charge percentages | would need root | only the native 80% limit is set |
| Recovering a deleted Guest profile / VM disk | removal destroys the VM disk | never automated; the scripts refuse to remove users |
| An always-on guarantee | OS/VM lifecycle policies, battery, USB | Keep awake + owner keeps Terminal open; no SLA |

### Profile comparison: guest (default) vs owner

| | `--profile guest` — proven default | `--profile owner` — **built, pending a fresh-device replication run** |
|---|---|---|
| Server lives in | dedicated persistent Guest profile (`full.GUEST`) | the owner profile (user 0) |
| Target user | `<guest_id>` (created/reused by `setup-guest.sh`) | `0` |
| Intended for | the standard setup, replicated on real hardware | a phone with a **fresh Google account** (no separate Guest profile needed) |
| USB debugging / adb | owner profile only | owner profile only (same) |
| Charge-limit keys | user 0 **and** the Guest, per user | user 0 only (`set-charge-limit.sh --user 0`) |
| Profile that must stay foreground | Guest, Terminal open, VM running | owner (user 0), Terminal open, VM running |
| VM disk is lost if | the Guest profile is removed or recreated | Terminal app data is cleared, Terminal is uninstalled, or the phone is factory reset |
| Hardware validation | replicated twice; real API run 2026-12-26–27 | none yet — treat as unvalidated |

---

## 2. Requirements

| Piece | Requirement |
|---|---|
| Phone | Pixel 6-class device, stock Android 15+ with the built-in Linux Terminal (`com.android.virtualization.terminal`). Verified on Pixel 6, Android 17, build `CP3A.261005.002.A2`. |
| Host | macOS or Linux with `adb` (Android platform-tools) and OpenSSH client. |
| Cable | Data-capable USB cable. |
| Network | Internet on the phone for the Debian VM image, `apt`, and Docker image pulls. |
| Tools | `ssh-keygen`, `ssh`, `scp` on the host; the repo scripts use `bash`, `python3` (stdlib only), `adb`. |

Install adb if needed:

```bash
# macOS
brew install --cask android-platform-tools
# Debian/Ubuntu
sudo apt-get install -y android-tools-adb
# or unpack platform-tools somewhere and export ADB=/path/to/adb
```

---

## 3. Phase 0 — Host preflight

1. Locate adb (order: `$ADB`, `PATH`, `~/Library/Android/sdk/platform-tools/adb`,
   `~/Downloads/platform-tools/adb`, plus a couple of other common spots):

   ```bash
   bash scripts/find-adb.sh
   ```

2. In the **owner profile**, enable USB debugging: Settings → About phone →
   tap *Build number* 7× → Settings → System → Developer options → USB
   debugging. Plug in USB, set the mode to *File transfer* if asked, and accept
   the *Allow USB debugging?* RSA prompt on the phone.

3. Run the read-only preflight:

   ```bash
   bash scripts/host-check.sh
   ```

   It reports PASS/FAIL for: adb found; exactly one device attached in state
   `device`; `pm list users` answers; current foreground user reads as `0`;
   `dumpsys battery` answers (printing AC powered / status / level / Charging
   state / Charging policy). It writes nothing to the phone.

   Why "exactly one device": every host script calls adb without `-s`, so a
   second attached transport (another phone, an emulator) makes the target
   ambiguous. Unplug extras.

**Signatures**

| What you see | Meaning | Fix |
|---|---|---|
| `FAIL adb not found` | no platform-tools | install as in section 2, or `export ADB=/path/to/adb` |
| `FAIL no device attached` | cable/debugging issue | data-capable cable; USB mode *File transfer*; USB debugging ON in owner profile; unlock the phone |
| `FAIL device state is 'unauthorized'` | RSA dialog not accepted | unlock phone, tap **Allow**, tick "Always allow". If the dialog never appears: `adb kill-server; adb start-server`, replug |
| `FAIL multiple devices attached` | extras attached | disconnect extras |
| `FAIL device state is 'offline'` | adb server glitch | `adb kill-server; adb start-server`; try another cable/port |
| current user not `0` | phone is in another profile | switch to the owner profile |

Exit criteria: `0 failed`, current user `0`.

---

## 4. Phase 1 — Create the Guest profile and enable Terminal

```bash
bash scripts/setup-guest.sh
```

What it does, and why each piece is needed:

1. **Look for an existing GUEST-type user** using `cmd user list -v` (plus
   `dumpsys user` and `pm list users` as fallbacks). Records look like
   `UserInfo{<id>:<name>:<flags> ...}`; a record counts as a guest if the
   literal `GUEST` token appears in its flags/type (the verified device reports
   the guest's type as `full.GUEST`) or its name is `Guest`.
2. **If none exists:** `pm create-user --guest Guest`, whose output is
   `Success: created user id <n>`. That `<n>` is `<guest_id>` (the verified run
   got `11`; never hardcode it — parse it every time).
3. **Enable the Terminal for that user:**
   `pm enable --user <guest_id> com.android.virtualization.terminal`.
   Stock Android ships the Terminal disabled for guests; this flips it on for
   that one user.
4. **Verify two ways** before declaring success:
   - `dumpsys package com.android.virtualization.terminal` must contain a
     `User <guest_id>:` section with `installed=true` and `enabled=1`.
   - `pm list packages --user <guest_id> -e` (enabled packages only) must
     list `package:com.android.virtualization.terminal`.
5. **Print `GUEST_ID=<n>` as the very last line.**

The script is idempotent: a second run finds and reuses the guest. It never
removes users, and it must never be changed to.

Notes:

- The launcher icon only resolves once the Guest profile is actually running.
  A missing icon while you are still in the owner profile is expected.
- **Never create the Guest through the phone UI.** A Guest created through the
  phone UI is ephemeral: in a fresh-guest replication it was auto-removed after
  switching away and the owner returning, and the guest id churned. The
  persistent path is `scripts/setup-guest.sh` from the owner profile
  (`pm create-user --guest Guest`), which persisted across owner switches and
  VM restarts. If `<guest_id>` changes between runs, re-run the script and
  report the new `GUEST_ID=<n>` — never remove any user.
- If user creation fails (output is not `Success: created user id <n>`), do not
  remove anything. Inspect `pm list users` / `dumpsys user` for an existing
  profile or a profile limit and decide with the owner.

**Guardrail — never "Remove guest".** The guest is persistent while the
system's "All guests ephemeral" setting is false (verified), which is what
makes the server survive reboots; a guest created by `setup-guest.sh` in the
owner profile persisted across owner switches and VM restarts, whereas a
UI-created guest was observed auto-removed. Tapping "Remove guest" (or
`pm remove-user`) deletes the profile and with it the VM disk, the SSH key and
all Docker images. Switch profiles only with the Quick Settings user tile.

Exit criteria: `installed=true enabled=1 for user <guest_id>`, the package is
listed by `pm list packages --user <guest_id> -e`, and the last line is
`GUEST_ID=<guest_id>`.

---

## 5. Phase 2 — Switch to Guest, first launch of Terminal

On the phone (owner):

1. Quick Settings → user switcher tile → **Guest**.
2. Open **Terminal** from the launcher.
3. First launch: accept the permission prompts and wait for the Debian VM image
   to download and boot. This needs internet; the first download is the slow
   part.

Nothing here is scriptable reliably: ADB lives in the owner profile, and the
first-launch prompts are UI. The agent can poll
`adb shell am get-current-user` to see the switch to `<guest_id>` and can take
a screenshot (`adb exec-out screencap -p > shot.png`) to confirm the shell
prompt (`droid@...:~$`).

Prefer the owner tapping the launcher icon. The fresh Guest home screen can be
bare, with no pinned Terminal icon even though the package is `installed=true
enabled=1` and the launcher intent resolves; in that case launch it with:

```bash
adb shell am start --user <guest_id> \
  -n com.android.virtualization.terminal/.new2.ui.MainActivity
```

This fallback was proven on a fresh guest (used twice, including after a VM
restart). It does not bypass the owner's taps: the owner still accepts the
permission prompts and the ~607 MB Install consent.

What the VM looks like when it is up (verified):

- Debian 13 (trixie) aarch64, kernel `6.12.93-android16`
- systemd as PID 1
- user `droid`, uid 1000, passwordless sudo
- default RAM about 959 MB

Exit criteria: screenshot shows the Debian shell prompt in Terminal.

---

## 6. Phase 3 — Terminal app settings

Open the Terminal app's **settings (gear)** inside the Guest profile:

| Setting | Value | Why |
|---|---|---|
| **Memory size** | ~4 GB | The VM defaults to ~959 MB, which is not enough for Docker images and containers. The change applies on the **next VM start**, not immediately. |
| **Keep awake** | ON | Otherwise Android freezes/kills the VM when the screen turns off. |
| **Port control** | enable port **8022** | The forwarder rejects ports below 1024, so sshd must listen on 8022 and Port control must publish 8022 on the phone's loopback. |

Restart the VM to apply the memory change: close and reopen Terminal, or
force-stop and relaunch it (swiping Terminal away from recents works).

### Typing into the Terminal app before SSH works

Before SSH is up, the only way to run commands in the VM is to type into the
Terminal UI with `adb shell input`. `scripts/send-line.py` wraps the proven
sequence for one line:

```bash
python3 scripts/send-line.py --adb "$(bash scripts/find-adb.sh)" 'free -m'
```

It sends `adb shell "input text '<cmd>'"` and then ENTER (`keyevent 66`).

**Why the keyboard matters.** `input text` only reaches the Terminal when the
app is focused and the soft keyboard is up. `--focus` taps `(540, 1200)` on the
phone's screen — which raises the keyboard *if it is down* — waits, types a
sacrificial `xxx` and presses DEL three times to clear any stray input.

**The paste-icon trap.** If the keyboard is already up, `(540, 1200)` lands on
the Terminal's paste/extra-keys button instead, which pastes the previous
command into your line and silently corrupts it. So:

- Check first: `adb shell dumpsys input_method | grep -m1 mInputShown`
  (`true` = keyboard up).
- Keyboard down → use `--focus`. Keyboard up → **do not tap**, send without
  `--focus`.
- **Screenshot after every send** (`adb exec-out screencap -p > shot.png`) and
  read it. Save screenshots outside the repo; they can contain typed keys and
  scrollback.

**Other typing rules.**

- The command is single-quoted on the device shell, so `send-line.py` rejects
  single quotes in the payload — rewrite with double quotes. A literal `%s`
  becomes a space (`input text` quirk).
- `systemctl status` opens `less`, which swallows later keystrokes. Always use
  `--no-pager`; if stuck, send `q`.
- Long lines are slow. The ~100-char public key is near the practical limit.
- `adb push` to `/sdcard/Download` does **not** appear in the VM's
  `/mnt/shared/Download` (verified: the guest-scoped virtiofs view stays
  empty). Keys and scripts must be typed or fetched from inside the VM.

Verify memory by typing `free -m` and screenshotting: the `Mem:` total should
be ~3800 MB (3875 observed) after the restart.

The app settings are machine-verifiable too, with uiautomator in the Guest
profile:

```bash
ADB_BIN="$(bash scripts/find-adb.sh)"
"$ADB_BIN" shell uiautomator dump --user <guest_id> /sdcard/ui.xml
"$ADB_BIN" exec-out cat /sdcard/ui.xml
```

The dump exposes the text values: **Memory size** (e.g. `4.0 GB`), **Keep
awake** (`Off`, or the chosen value such as `1 day`), and on Security → **Port
control** `Saved allowed ports` with `unknown (8022)` entries and the
Auto-forward toggle `checked="false"`. The Keep awake dialog offers
Off/1min/5min/10min/30min/1h/2h/6h/1day with OK/Cancel. Re-dump before every
tap — bounds are page-specific. Screenshots still matter, and Port control is
proven end-to-end only when SSH connects in Phase 5.

Exit criteria: `free -m` shows ~3800+ MB after a VM restart; the `uiautomator`
dump shows Memory size ~4.0 GB, Keep awake at a duration (e.g. `1 day`, not
`Off`), and Port control listing 8022; owner confirmation welcome.

---

## 7. Phase 4 — SSH key pair on the host, public key into the VM

On the host:

```bash
KEY="${HOME}/.ssh/id_ed25519_pixel"
[[ -f "$KEY" ]] || ssh-keygen -t ed25519 -f "$KEY" -C "pixner" -N ""
PUBKEY="$(cat "$KEY.pub")"
printf '%s\n' "$PUBKEY" | wc -c      # remember this number (~100 bytes)
```

The private key never leaves the host; `.gitignore` blocks `id_*`, `*.pem`,
`*.key`, `.ssh/` and friends if you work inside the repo.

In the Terminal (Guest profile, one line at a time, screenshot after each):

```
mkdir -p ~/.ssh && chmod 700 ~/.ssh
echo <PUBKEY> > ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys && wc -c ~/.ssh/authorized_keys
```

`<PUBKEY>` is the literal public key string from `$KEY.pub`
(`ssh-ed25519 AAAA... pixner`). Type it **without quotes**: `send-line.py`
rejects single quotes, and spaces are fine because `echo` joins its
space-separated arguments with a single space, which reproduces the key line
exactly. If the screenshot after the `echo` shows a mangled line, clear it
(DEL = `keyevent 67`) and resend; a long line occasionally loses characters
over `input text`.

`wc -c` must match the host-side byte count (~101 bytes for a typical ed25519
key with comment). An empty or truncated `authorized_keys` still lets sshd
start, but every login fails with `Permission denied (publickey,password)` —
that is the signature to remember.

Exit criteria: `wc -c` matches the host length, `ls -l ~/.ssh/authorized_keys`
shows `droid` and `-rw-------`.

---

## 8. Phase 5 — tmux, openssh-server, sshd on 8022, first SSH login

Type these into the Terminal in order (screenshot after each; wait for the
prompt after the slow ones):

```
sudo apt-get update
sudo apt-get install -y tmux openssh-server
sudo mkdir -p /run/sshd
echo Port 8022 | sudo tee /etc/ssh/sshd_config.d/8022.conf
sudo sshd -t
sudo systemctl restart ssh.service
sudo ss -tln
```

These are the same steps as `scripts/vm-bootstrap.sh` (which also installs a
public key file passed as `$1`, for when you can fetch the repo inside the VM):

```bash
# on the host, if you can curl the repo's raw files from inside the VM:
#   curl -fsSL <raw-repo-url>/scripts/vm-bootstrap.sh -o ~/vm-bootstrap.sh
#   curl -fsSL <raw-repo-url>/<your key>.pub is not needed: scp it after SSH is up
# in the VM:
#   bash ~/vm-bootstrap.sh ~/id_ed25519_pixel.pub
```

### Why each step

- **`mkdir -p /run/sshd`** — `/run` is a tmpfs; sshd refuses to start without
  its privilege-separation directory:
  `Missing privilege separation directory: /run/sshd`. The packaged
  `ssh.service` unit creates it on start; the manual fallback below needs it
  pre-created.
- **`Port 8022`, not 22** — the Terminal app's *Port control* forwarder
  rejects ports below 1024, so port 22 can never be published on the phone's
  loopback. 8022 is the port enabled in Port control, and the host forwards it
  as `tcp:8022 → tcp:8022`. The drop-in
  `/etc/ssh/sshd_config.d/8022.conf` is read because Debian's `sshd_config`
  includes `sshd_config.d/*.conf` at the top; the stock config is untouched.
  On the fresh Guest, `ss -tln` showed only `0.0.0.0:8022` and `[::]:8022`
  (no `:22`) — that is the observed fresh-guest result and is fine; do not
  chase port 22.
- **`ssh.service`, not `ssh.socket`** — on this image `ssh.service` is enabled
  and runs standalone. A `ListenStream` drop-in on `ssh.socket` has no effect
  while the service is active, so configuring the port via the socket unit
  does not work here. Do not "fix" port 22 by overriding the socket unit.
- **Restart vs bootstrap** — if `systemctl restart ssh.service` succeeds, sshd
  is running as the enabled service (it is already enabled, so it comes back
  after every VM boot). If it fails, treat it as fatal: check `sudo sshd -t`
  and fix the drop-in. `scripts/vm-bootstrap.sh` has no direct-`sshd -p`
  fallback either — a failed service restart stops it.
- **`sudo sshd -t`** — validates the config; it should print nothing.

### Verify inside the VM

`sudo ss -tln` should show `0.0.0.0:8022` and `[::]:8022`. A fresh Guest
showed only those (no `:22`), which is fine — do not chase port 22.

### Verify from the host

```bash
ADB_BIN="$(bash scripts/find-adb.sh)"
"$ADB_BIN" forward --remove tcp:8022 >/dev/null 2>&1 || true   # drop a stale forward
"$ADB_BIN" forward tcp:8022 tcp:8022
"$ADB_BIN" forward --list

ssh -p 8022 -i ~/.ssh/id_ed25519_pixel -o IdentitiesOnly=yes \
  droid@127.0.0.1 'id; tmux -V; uname -a'
```

Expect `uid=1000(droid) gid=1000(droid) ...`, `tmux 3.5a`, and the kernel line
(`6.12.93-android16` on the verified build).

**SSH error signatures**

| Signature | Cause | Fix |
|---|---|---|
| `Connection closed by 127.0.0.1` | forwarder or sshd is not up | Terminal Port control 8022 OFF, VM not running, or sshd not listening. Check `ss -tln` in the VM, confirm Port control, redo `adb forward` |
| `Connection refused` | nothing listening on the host-side forward | VM/Terminal not running or no forward. Start Terminal, recreate forward |
| `Permission denied (publickey,password)` | `authorized_keys` empty/truncated, wrong owner/mode, or the wrong host key was offered | `wc -c ~/.ssh/authorized_keys` (~101), `ls -l` (droid, 600); use `-i ~/.ssh/id_ed25519_pixel -o IdentitiesOnly=yes` |
| `adb forward` → `cannot bind listener: Address already in use` | stale forward on tcp:8022 | `adb forward --remove tcp:8022`, then re-add |
| `Host key verification failed` / `REMOTE HOST IDENTIFICATION HAS CHANGED! ... Offending ECDSA key in known_hosts` | fresh VM generated a new SSH host key; old `[127.0.0.1]:8022` entry is stale | `ssh-keygen -R '[127.0.0.1]:8022'` on the host, then reconnect (`accept-new` is fine for this loopback-only setup). Never disable host-key checking globally or add `StrictHostKeyChecking=no` as a standing setting |

### Key-only SSH hardening (automatic in `vm-bootstrap.sh`; manual steps as reference)

`scripts/vm-bootstrap.sh` now performs this hardening itself: it writes the
drop-in, asserts the effective `sshd -T` values, appends the public key to
`~/.ssh/authorized_keys` with dedupe, and fails if the service restart or an
assertion fails. The manual equivalent, kept as reference/fallback, is to
write `/etc/ssh/sshd_config.d/99-pixel-keyonly.conf` containing exactly:

```
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
PermitRootLogin no
AuthenticationMethods publickey
```

Then `sudo sshd -t`, `sudo systemctl restart ssh.service`, and `sudo sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication|permitrootlogin|authenticationmethods) '`
— expect `no` / `no` / `yes` / `no` / `publickey`. Confirm your key login still
works, and that a password-only attempt is refused with
`Permission denied (publickey)`:

```bash
ssh -p 8022 -i ~/.ssh/id_ed25519_pixel -o IdentitiesOnly=yes \
  -o PubkeyAuthentication=no -o PreferredAuthentications=password droid@127.0.0.1
```

It persists on the VM disk under `/etc/ssh/sshd_config.d/`.

From here on, use SSH for everything. Copy the VM-side scripts over:

```bash
scp -P 8022 -i ~/.ssh/id_ed25519_pixel \
  scripts/vm-bootstrap.sh scripts/vm-diagnose-docker.sh scripts/vm-install-docker.sh \
  droid@127.0.0.1:~/
```

(If `scp` fails, stream instead:
`ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1 'cat > ~/x.sh' < scripts/x.sh`.)

Exit criteria: SSH returns `uid=1000(droid)` and `tmux 3.5a`.

---

## 9. Phase 6 — Docker

### 9.1 Diagnose the kernel first

```bash
ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1 'bash ~/vm-diagnose-docker.sh'
```

Early reports from Android 17 pre-release builds predicted the guest kernel
would be missing options Docker needs. The shipping build verified here has
**all** of them built in (`=y`):

| Group | Options |
|---|---|
| Namespaces | `NAMESPACES`, `PID_NS`, `IPC_NS`, `UTS_NS`, `NET_NS`, `USER_NS` |
| cgroups | `CGROUPS`, `CGROUP_DEVICE`, `CGROUP_PIDS`, `CGROUP_FREEZER`, `MEMCG` |
| IPC | `SYSVIPC`, `POSIX_MQUEUE` |
| Filesystems | `OVERLAY_FS`, `FUSE_FS` |
| Networking | `VETH`, `BRIDGE`, `BRIDGE_NETFILTER`, `NF_TABLES`, `IP_NF_FILTER`, `IP_NF_NAT` |
| Security | `SECCOMP` |

The script additionally runs runtime probes:

- `unshare --pid`, `--mount`, `--net`, `--uts` (each with `--fork true`)
- a veth pair create + delete (`diagveth0` ↔ `diagveth1`, needs root via sudo)
- prints `/proc/cgroups` and `findmnt -t cgroup2`

and ends with either `DOCKER_KERNEL_OK` (exit 0) or
`DOCKER_KERNEL_MISSING: <items>` (exit 1).

**Always run this on a new Android build before installing Docker.** If it
reports missing items, Docker CE will not run; the only known remedy is a
custom guest kernel, which is not verified on a Pixel 6. Stop and report; do
not try workarounds.

### 9.2 Install Docker CE

```bash
ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1 'bash ~/vm-install-docker.sh'
```

What it does, in order:

1. `apt-get install -y iptables`, then
   `update-alternatives --set iptables /usr/sbin/iptables-legacy` and the same
   for `ip6tables`.

   **Why legacy:** the guest kernel's nftables support is broken for Docker's
   firewall rules — rules appear to load but NAT/filtering do not work, and
   Docker's default nft backend logs errors. The iptables-legacy backend uses
   the classic setsockopt interface, which works on this kernel. `dockerd`
   may **still** print nftables-related error lines while probing the nft
   backend at startup; those lines are harmless as long as `iptables --version`
   says legacy and `hello-world` works.
2. Installs `ca-certificates curl gnupg`, creates `/etc/apt/keyrings`, and
   stores Docker's key as the armored file `/etc/apt/keyrings/docker.asc`
   (referenced with `signed-by=`; no `apt-key`, no `trusted.gpg.d`).
3. Derives the architecture and Debian codename from the VM itself
   (`dpkg --print-architecture` → `arm64`, `/etc/os-release` `VERSION_CODENAME`
   → `trixie`) and writes
   `deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian trixie stable`
   to `/etc/apt/sources.list.d/docker.list`. Nothing is hardcoded, so a newer
   Terminal image with a newer codename still works.
4. `apt-get update` and installs
   `docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin`.
5. `usermod -aG docker droid` so the `docker` CLI works without sudo. New SSH
   sessions pick this up; the already-open Terminal shell and any SSH session
   started before the change keep the old groups (use `newgrp docker` or open
   a new session).
6. `systemctl enable --now docker` — starts now and autostarts when the VM
   boots.
7. Prints `docker --version`, `dockerd --version`, `docker compose version`
   and the service state.
8. Enforces the `DOCKER_KERNEL_OK` gate itself before installing (it runs the
   diagnostics and refuses to continue when prerequisites are missing) and
   finishes with a smoke test (`docker run --rm hello-world`).

Verified versions: Docker CE 29.10.2, `docker run --rm hello-world` pulls the
arm64 image and prints `Hello from Docker!`.

### 9.3 Smoke test

```bash
ssh -p 8022 -i ~/.ssh/id_ed25519_pixel droid@127.0.0.1 \
  'docker --version; docker run --rm hello-world | head -2; docker info --format "{{.ServerVersion}}"'
```

Pull progress goes to stderr; stdout's first two lines are `Hello from Docker!`
and `This message shows that your installation appears to be working
correctly.`

**Signatures**

| Signature | Cause | Fix |
|---|---|---|
| `DOCKER_KERNEL_MISSING` | kernel lacks prerequisites (not the verified Pixel 6 build) | stop; custom kernel needed (unverified) |
| `dockerd` logs `Failed to ... nftables` errors | nft backend probing | harmless with legacy active; confirm `sudo iptables --version` shows legacy |
| `permission denied while trying to connect to the Docker daemon socket` | shell predates `usermod -aG docker droid` | open a new SSH session or `newgrp docker` |
| `Cannot connect to the Docker daemon` | `docker.service` not running | `sudo systemctl enable --now docker`; `systemctl status --no-pager docker`; `journalctl -u docker -n 50 --no-pager` |
| `hello-world` cannot pull | VM has no internet | check `curl -sI https://registry-1.docker.io` in the VM; the VM inherits the phone's connectivity via NAT |

Exit criteria: `DOCKER_KERNEL_OK`; `docker --version` shows 29.x;
`hello-world` prints `Hello from Docker!`.

---

## 10. Phase 7 — Native 80% charge limit

```bash
bash scripts/set-charge-limit.sh          # user 0 (owner) AND the Guest profile (if present)
```

The limit is two `Settings.Secure` keys per Android user, writable over adb on
a stock phone. They are **per-user**, and charging is governed by the
**foreground user's** copy — on this server normally the Guest profile — so the
script writes the ordered pair for user 0 and then the same ordered pair for
the Guest user (guest id discovered from `cmd user list -v` / `dumpsys user` /
`pm list users`, same parse as `setup-guest.sh`/`verify.sh`; `GUEST_ID=<n>`
overrides). For **each** user, **in this order**:

```
settings put --user <id> secure adaptive_charging_enabled 0     # FIRST
settings put --user <id> secure charge_optimization_mode 1      # SECOND (1 = Limit to 80%)
```

**Why the order matters.** Adaptive Charging and the 80% limit are two
controllers for the same charge profile. While Adaptive Charging is enabled,
its logic wins and `charge_optimization_mode` does not take effect the way you
expect. Disabling Adaptive Charging first and only then selecting the limit is
what makes it hold. (The script always writes them in this order, per user, and
then reads both back.)

**Why both users (observed 2026-12-26, Guest foreground).** User 0 already had
`adaptive_charging_enabled=0` and `charge_optimization_mode=1`, yet the battery
charged 90 → 92% (`status 2`, `Charging policy 1`): the Guest's own copy still
read `charge_optimization_mode=0` with Adaptive Charging unset. Writing the
Guest's `adaptive_charging_enabled 0` and then `charge_optimization_mode 1`
flipped `dumpsys battery` to `Charging policy 2`, `Charging state 4`,
`status 4` within ~10s, and it held at 93%. A user-0-only copy leaves the phone
charging past 80% whenever the Guest is in the foreground.

What to expect (verified): on AC power the phone settles at 80% and stops
charging:

```
  AC powered: true
  level: 80
  status: 4               # NOT_CHARGING
  Charging state: 4
  Charging policy: 2
```

If the battery is already above 80 when the keys are applied it holds where it
is and does not discharge down to 80 on AC (observed: held at 93%) — expected.
Roughly every 10th cycle (about every 1–2 weeks) the phone performs a full 100%
calibration charge by design, even with the limit on; a 100% reading now and
then is not a failure. If the battery is below 80 when you enable the limit, it
will simply charge to 80 first. Charging while the phone is **powered off**
bypasses the limit and can reach 100%: the limit applies once the OS is booted,
and a 100% battery will not self-discharge back to 80% while plugged in.

Limitations: there is **no `cmd battery`** command for this, and arbitrary
percentages (70%, etc.) would require root, which is unavailable on a stock
phone. 80% is the only native choice.

With no arguments the script writes user 0 and the Guest profile if one exists
(if no Guest exists yet, user 0 only). `--user <n>` writes only that single
explicit user. It reads both keys back per user, prints a PASS line per user,
and fails (non-zero) if any targeted user's read-back differs. `verify.sh`
also reads back both user 0's and the Guest's copies.

**Signatures**

| Signature | Cause | Fix |
|---|---|---|
| `adaptive_charging_enabled=0` doesn't read back | write went to another user, or adb error | re-run the script (it writes user 0 and the Guest); check `adb shell settings get --user 0 secure adaptive_charging_enabled` and `adb shell settings get --user <guest_id> secure adaptive_charging_enabled` |
| limit not holding | keys written in reverse order, or only one user's copy set | re-run `scripts/set-charge-limit.sh`; check both users (`--user 0` and `--user <guest_id>`): `adaptive_charging_enabled` = 0 and `charge_optimization_mode` = 1 |
| battery charged past 80–90% while Guest foreground | only user 0's copy was set; the Guest's copy is the operative one | re-run `scripts/set-charge-limit.sh`; within ~10s dumpsys should show `Charging policy 2` / `status 4` |
| still charging to 100% | calibration cycle (~every 10th / ~1–2 weeks even with the limit on), battery below 80 charging up, charged while the phone was powered off (the limit applies with the OS booted), or the Guest copy of the keys was unset | if it crossed 80 with the Guest foreground, re-run `scripts/set-charge-limit.sh` and check both users' keys; otherwise leave the keys as-is; wait, or re-check once below 80 / OS booted; it will not self-discharge to 80% on AC |

Exit criteria: both keys read back `0` and `1` for every target user (user 0
and the Guest), with a PASS line per user; battery summary settles at policy 2
/ level 80 / status 4 / Charging state 4 (or holds above 80 if it started there).

---

## 11. Phase 8 — Persistence and what survives what

What was verified about persistence. **Owner-only vs per-user/guest-scoped
state:** USB debugging and Developer Options live only on the owner profile
(user 0) and survive a guest wipe/recreate. The 80% charge-limit keys are
**per-user**: user 0 holds an owner copy and the Guest profile holds a guest
copy, and the **guest copy is the operative one while the Guest is foreground**.
Do not treat the charge limit as a single owner-scoped setting: the owner copy
survives a guest wipe/recreate, but a recreated Guest is a new user with no
keys of its own — re-run `scripts/set-charge-limit.sh` to re-apply the guest
copy (it writes user 0 and the Guest in the required order). The Guest profile
holds Terminal enablement and app settings (memory, Keep awake, saved ports);
the whole VM disk (`~/.ssh/authorized_keys`, `/etc/ssh/sshd_config.d/*.conf`
drop-ins, apt packages, Docker images) is guest storage and is lost if the
Guest is removed or recreated — removing a guest loses the server and the
guest copy of the charge keys, but not the owner's copy.

| Thing | Survives phone reboot / power-off? | Notes |
|---|---|---|
| Guest profile | Yes | type `full.GUEST`; `All guests ephemeral: false`; created with `scripts/setup-guest.sh` (`pm create-user --guest`) — a Guest created through the phone UI was observed auto-removed after switching away; persists until someone taps "Remove guest" |
| VM disk (code, apt packages, Docker images, stopped containers, `~/.ssh`, `/etc/ssh/sshd_config.d/8022.conf`) | Yes | it is the guest's storage, FBE-encrypted at rest |
| `ssh.service` | Yes — autostarts when the VM boots | enabled, reads `Port 8022` drop-in; verified via force-stop/relaunch Terminal |
| `docker.service` | Yes — autostarts when the VM boots | enabled |
| running containers | Only with `--restart unless-stopped` | otherwise they stay stopped/exited |
| tmux sessions | **No** | a VM stop kills tmux; resume with `tmux new -As dev`; a tmux server inside a container or `--restart`-managed process is a different story |
| charge limit | Yes, per user | per-user `Settings.Secure` copies: user 0's owner copy survives a guest wipe/recreate; the guest copy is the operative one while the Guest is foreground and does **not** survive Guest recreation — a recreated Guest needs it re-applied with `scripts/set-charge-limit.sh` |

### The force-stop/relaunch test

This is the proxy for a real reboot:

```bash
adb shell am force-stop --user <guest_id> com.android.virtualization.terminal
```

Then (owner) reopen Terminal from the Guest launcher and wait for the prompt.
sshd and Docker should be back without any manual step. Then run the verifier:

```bash
bash scripts/verify.sh
```

It checks: adb + single device; Guest profile present; Terminal `installed=true
enabled=1` for the guest, listed by `pm list packages --user <guest_id> -e`,
plus the Terminal app version; `adaptive_charging_enabled=0` and
`charge_optimization_mode=1` on user 0 and on the guest user; prints the
battery summary; (re)creates `adb forward tcp:8022 tcp:8022`; and runs over
SSH:

```
id; tmux -V; docker --version; docker run --rm hello-world | head -2
```

Additional checks over SSH: the effective **key-only sshd settings** via
`sudo -n sshd -T` (`passwordauthentication no`,
`kbdinteractiveauthentication no`, `pubkeyauthentication yes`,
`permitrootlogin no`, `authenticationmethods publickey`) and **VM RAM** from
`free -m` (total must be ≥ 3000 MB; the actual value is printed). The SSH
probe **retries** for a while instead of failing on the first attempt, because
the VM may still be booting after a Terminal relaunch.

Environment overrides: `SSH_KEY` (default `~/.ssh/id_ed25519_pixel`),
`SSH_PORT` (default `8022`), `GUEST_ID` (default: auto-detect),
`PIXNER_OFFLINE=1` (skip the `hello-world` network pull: run the already
present local image if there is one, otherwise report the step as skipped —
never failed for lack of network). It exits non-zero on any FAIL and prints a
final `verify: ALL CHECKS PASSED` or `verify: NOT ALL CHECKS PASSED`.

### Full phone power-off resume

A real cold boot (verified sequence):

1. Plug in power and press power to boot.
2. Unlock the **owner** profile first — file-based encryption needs the owner's
   credentials after a cold boot before the Guest can run.
3. Switch to **Guest** (Quick Settings tile).
4. Open **Terminal**; the VM boots, and sshd + Docker autostart.
5. On the host, redo the forward if needed (`verify.sh` does it) and SSH in.

**Real-API baseline note (2026-12-26–27).** A live deployment of a real API
container with its own volume, env file and load test — and 41 h of idle
soak — is recorded in [`run-your-app.md`](run-your-app.md) §11, "Real API run
(2026-12-26–27)"; use that as the evidence for what a real workload looks like
on this baseline. It also confirms the per-user charge-limit fix held: the
battery settled at 80% with `Charging policy 2`. The ~10th-cycle full
calibration-charge caveat above is unchanged.

---

## 12. Networking and remote access

- The VM is NAT-tethered behind Android. Its address is private (`10.x`) and
  changes on every boot, so the LAN cannot reach it and there is no stable VM
  IP to rely on.
- The stable access path is: Terminal *Port control* publishes 8022 on the
  phone's loopback → `adb forward tcp:8022 tcp:8022` tunnels it over USB →
  `ssh -p 8022 droid@127.0.0.1`.
- If you want LAN or remote access, install **Tailscale** (or another overlay
  network) inside the VM. That was not part of the verified baseline. Before
  you do it, read the hardening notes in [`../SECURITY.md`](../SECURITY.md):
  the trust boundary moves from "the USB cable" to "your whole tailnet".

---

## 13. Scripts reference

| Script | Runs on | Purpose |
|---|---|---|
| `scripts/pixner.py` | host | resumable orchestrator: `setup` (Phases 0–8, 11 phases incl. `persistence`), `verify`, `doctor [--out] [--fast]`, `deploy --dir --port [--name] [--container-port]`, `rollback --name`, `remove --name`, `status`; state in `~/.local/state/pixner/state.json`; exit 0/1/2 |
| `scripts/pixner_common.py` | host | shared constants/helpers imported by `pixner.py`, `ui-tap.py`, `pixner-tui.py`: state-dir resolution (`PIXNER_*` + `PIXEL_VPS_*` aliases, one-time migration fallback), adb lookup, offline flag, serial-token redaction |
| `scripts/pixner-tui.py` | host | menu-driven curses/text TUI over `scripts/pixner.py` actions (Setup, Verify, Doctor, Deploy, Status, Charge limit, Host check); `--text` plain menu; never talks to the phone itself |
| `scripts/ui-tap.py` | host | uiautomator XML dump / find / tap by text, content-desc or resource-id; ambiguous match = failure; saves failure dumps under `<state dir>/ui-failures/` |
| `scripts/find-adb.sh` | host | print adb path (`$ADB` → `PATH` → SDK → Downloads); exit 1 with install hint if missing |
| `scripts/host-check.sh` | host | read-only preflight (6 checks): adb, single authorized device, `pm list users`, Terminal package present, current user `0` (FAIL for setup if not owner), `dumpsys battery`; PASS/FAIL summary; never prints serials |
| `scripts/setup-guest.sh` | host | create/reuse persistent Guest profile, enable Terminal for it, verify, print `GUEST_ID=<n>` last; refuses an ephemeral guest, stops on ambiguous/multiple guests, failed `pm enable` is fatal |
| `scripts/send-line.py` | host | type one command line into Terminal via `adb shell input`; keyboard-state fail-closed; `--focus` taps a screen-size-scaled point only when the keyboard is down; `--stdin` supported |
| `scripts/guest-common.sh` | host (sourced) | shared bash guest-discovery helpers sourced by `setup-guest.sh` and `set-charge-limit.sh` (`UserInfo{...}` lookup; never executed on its own) |
| `scripts/set-charge-limit.sh` | host | native 80% limit on user 0 **and** the Guest profile (or one explicit `--user`), per-user key order enforced, read-back + battery print |
| `scripts/verify.sh` | host | end-to-end verification: adds Terminal version, key-only `sshd -T` assertions, VM RAM ≥ 3000 MB, SSH retries, `PIXNER_OFFLINE=1`; PASS/FAIL summary; non-zero exit on failure; serials redacted |
| `scripts/vm-bootstrap.sh` | VM (droid) | apt tmux + openssh-server, optional pubkey file, Port 8022 drop-in, key-only hardening + `sshd -T` assertions, append-dedupe `authorized_keys`, restart ssh (fatal on failure, no direct-sshd fallback), `ss -tln` |
| `scripts/vm-diagnose-docker.sh` | VM (droid/sudo) | kernel config + unshare + veth + cgroup probes → `DOCKER_KERNEL_OK` / `DOCKER_KERNEL_MISSING` |
| `scripts/vm-install-docker.sh` | VM (droid) | enforces the `DOCKER_KERNEL_OK` gate, iptables-legacy, Docker apt repo, Docker CE, docker group, enable service, versions, smoke test |

All shell scripts use `#!/usr/bin/env bash`, `set -euo pipefail`, and comments
explaining the non-obvious choices (charge-limit key order, iptables-legacy,
Port 8022, the tap/paste trap). `send-line.py` uses only the Python 3 standard
library.

All host Python entry points are thin shims over `scripts/pixner_app/`:
`connect` (shared kernel), `domain` (pure parsers/policies/planners),
`infrastructure` (process/state/adb/ssh/ui adapters), `application`
(setup/diagnostics/deploy use-cases), `presentation` (CLI/TUI/helper CLIs) and
`composition` (the single wiring point). Dependencies point inward only:
domain → connect; application → connect + domain; infrastructure → connect;
presentation → connect; composition wires everything. `scripts/pixner_common.py`
re-exports `connect`.

---

## 14. Consolidated troubleshooting table

| Signature | Likely cause | Fix |
|---|---|---|
| `adb devices` empty | cable, USB mode, USB debugging off | data-capable cable, *File transfer* mode, USB debugging ON in owner profile, unlock phone |
| `unauthorized` | RSA prompt not accepted | unlock, tap Allow; `adb kill-server; adb start-server` if no dialog |
| `offline` | adb/cable glitch | restart adb server, another cable/port |
| multiple devices | extras/emulator | unplug extras |
| `pm create-user` not `Success: created user id <n>` | profile limit / existing profiles | inspect `pm list users`, `dumpsys user`; do not remove users; ask the owner |
| Guest disappears / `<guest_id>` changes between runs | Guest was created through the phone UI (ephemeral; observed auto-removed after switching away) | run `scripts/setup-guest.sh` from the owner profile (`pm create-user --guest`), parse the new `GUEST_ID=<n>`; never remove users |
| Terminal missing in Guest launcher | guest not running, package disabled for that user, or fresh Guest home screen is bare (icon not pinned) | `scripts/setup-guest.sh`; switch to Guest; if the icon is missing/not pinned, launch with `adb shell am start --user <guest_id> -n com.android.virtualization.terminal/.new2.ui.MainActivity` (owner still taps the first-run prompts) |
| `pm list packages --user <guest_id> -e` passes and Terminal runs, but `setup-guest.sh`/`verify.sh` says terminal not enabled | false negative: `dumpsys` puts `installed=true enabled=1` on the `User <id>:` header line itself, and an awk extractor once skipped that line (`next` without print). Fixed in both scripts | if it recurs, compare the extractors in `setup-guest.sh` and `verify.sh`; both must print the `User <guest_id>:` header line, and keep them consistent |
| `input text` does nothing | keyboard down / Terminal not focused | check `mInputShown`; use `--focus` only when down; screenshot |
| previous command appears pasted | tap while keyboard up hit paste icon | clear with DEL keyevents; screenshot; resend without `--focus` |
| keys ignored after `systemctl status` | in `less` | send `q`; use `--no-pager` |
| `wc -c ~/.ssh/authorized_keys` = 0 | key never typed / line mangled | retype the quote-free `echo <pubkey> > ~/.ssh/authorized_keys` line; screenshot; recheck |
| SSH `Permission denied (publickey,password)` | empty `authorized_keys`, wrong perms, wrong key offered | `wc -c` ~101, `ls -l` droid/600; `-i ~/.ssh/id_ed25519_pixel -o IdentitiesOnly=yes` |
| SSH `Connection closed by 127.0.0.1` | Port control off / VM not running / sshd not listening | check `ss -tln` in VM; Port control 8022 ON; redo forward |
| SSH `Connection refused` | nothing on host-side forward | start Terminal (VM); `verify.sh` recreates forward |
| `adb forward` cannot bind | stale forward | `adb forward --remove tcp:8022` then re-add |
| `Host key verification failed` / `REMOTE HOST IDENTIFICATION HAS CHANGED! ... Offending ECDSA key in known_hosts` | fresh VM has a new host key; old `[127.0.0.1]:8022` entry stale | `ssh-keygen -R '[127.0.0.1]:8022'` on the host, reconnect (`accept-new` fine for loopback); never disable host-key checking globally or set `StrictHostKeyChecking=no` as a standing setting |
| `Missing privilege separation directory: /run/sshd` | `/run` tmpfs, dir absent | `sudo mkdir -p /run/sshd`; restart ssh |
| sshd listens on 22 only | drop-in missing/not read | `/etc/ssh/sshd_config.d/8022.conf` = `Port 8022`; `sudo sshd -t`; restart `ssh.service`; no ssh.socket override |
| `systemctl restart ssh.service` fails | config or port conflict | `sudo sshd -t`; fix the drop-in; check `ss -tln`; fatal in `vm-bootstrap.sh` (no direct `sshd -p` fallback) |
| VM dies on screen-off | Keep awake OFF | Terminal gear → Keep awake ON |
| ~959 MB RAM / OOM | memory not raised or VM not restarted | set ~4 GB, restart VM, `free -m` ~3875 |
| pushed file missing in `/mnt/shared/Download` | guest virtiofs view is empty | type it, or `scp` after SSH |
| `DOCKER_KERNEL_MISSING` | kernel lacks option | stop; custom guest kernel needed (unverified) |
| dockerd nftables error lines | nft backend probing | harmless with iptables-legacy; verify `iptables --version` |
| docker socket permission denied | shell predates `usermod -aG docker droid` | new SSH session / `newgrp docker` |
| Cannot connect to Docker daemon | service not running | `sudo systemctl enable --now docker`; check journal |
| charge limit not holding (battery charging past 80–90%) | key order reversed, or only one user's copy set (user 0 set, Guest foreground copy unset) | rerun `scripts/set-charge-limit.sh` (writes user 0 and the Guest in order); check both users' keys: `adaptive_charging_enabled` = 0 and `charge_optimization_mode` = 1 for `--user 0` and `--user <guest_id>` |
| charges to 100% sometimes | calibration cycle (~every 10th / ~1–2 weeks even with the limit on), battery below 80 charging up, charging while powered off (the limit applies with the OS booted), or the Guest copy of the keys was unset | if it crossed 80 with the Guest foreground, rerun `scripts/set-charge-limit.sh` and check both users' keys; if both are set, leave keys as-is; re-check once below 80 / OS booted; it will not self-discharge to 80% on AC |
| SSH fails after phone reboot | owner not unlocked, Guest not started, Terminal not open | unlock owner, switch to Guest, open Terminal, `verify.sh` |
| `pkill -f` killed own shell | pattern matched caller | kill by pid only |
| tmux gone after VM restart | expected | `tmux new -As dev` |
| containers stopped after VM restart | no restart policy | `--restart unless-stopped` |
| LAN can't reach VM | NAT-tethered; `10.x` changes per boot | USB adb forward; optional Tailscale in VM |

---

## 15. Guardrails (repeat)

- Never tap "Remove guest" / never `pm remove-user` / never `pm clear`.
- Never assume `<guest_id>`; parse it from `setup-guest.sh` / `pm list users`.
- Never create the Guest through the phone UI; use `scripts/setup-guest.sh`.
- Never type into Terminal without confirming the keyboard state and checking
  a screenshot afterwards.
- Never use single quotes in `send-line.py` payloads; never `adb push` into
  the VM.
- Never install Docker before `DOCKER_KERNEL_OK`.
- Never reverse the charge-limit key order (for any user), and always set both
  user 0 and the Guest with `scripts/set-charge-limit.sh`.
- Never use `ssh.socket` overrides or `pkill -f`.
- Never root, unlock the bootloader, or flash custom images/kernels.
- Never commit keys, serials, tokens, screenshots or `.env` files.
