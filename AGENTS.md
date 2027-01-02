# AGENTS.md — operating instructions for an AI agent

You are bringing up **pixner**: turning a stock Pixel 6-class Android phone
(with the built-in Linux Terminal) into a private Docker server. You run on the
host (macOS or Linux) and drive the phone through `adb`. Follow the phases in
order, satisfy each phase's exit criteria before moving on, and pause whenever
a step needs the owner's hands on the phone.

More rationale, exact output samples and extra troubleshooting signatures are
in [`docs/runbook.md`](docs/runbook.md). This file is the end-to-end checklist.

## Ground rules — read before touching the phone

1. **Never remove or delete a user profile.** Never tap, ask the owner to tap,
   or print instructions that could lead to "Remove guest"; never run
   `pm remove-user`, `pm clear`, or anything that wipes a profile. The Guest
   profile *is* the server: removing it destroys the VM disk, SSH keys and
   Docker images. If you think a profile needs to go, stop and escalate to the
   owner instead.
2. **Never assume the guest id.** Discover it from `cmd user list -v`,
   `dumpsys user`, or `pm list users` (via `scripts/setup-guest.sh`, which
   prints `GUEST_ID=<n>` as its last line). Substitute `<guest_id>` everywhere.
3. **Never record or commit the device serial.** Host scripts address the only
   attached device; do not pass `-s`. If more than one device is attached,
   stop and ask the owner to unplug the extras.
4. **Verify every stage before proceeding.** Each phase below has explicit exit
   criteria. A command's output or a screenshot is proof; your expectation is
   not. If verification fails, use the failure-handling table — do not retry
   blindly.
5. **Screenshots are verification, not artifacts.** Save them outside the repo
   (e.g. `${TMPDIR:-/tmp}/pixner/`) and look at them after every UI action.
6. **Never type into the Terminal app unless the keyboard is up and Terminal
   has focus.** Use `scripts/send-line.py` and respect the tap/paste trap below.
7. **No root, no bootloader unlock, no `adb root`, no custom ROMs.** Everything
   here is stock Android.
8. **Do not install Docker until `vm-diagnose-docker.sh` ends in
   `DOCKER_KERNEL_OK`.** If prerequisites are missing, Docker cannot run on
   this kernel; stop and report (a custom guest kernel is unverified on Pixel 6).
9. **Charge-limit key order is fixed, per user:** for each user, write
   `adaptive_charging_enabled 0` first, then `charge_optimization_mode 1`.
   Never reverse it (see Phase 7). The keys are per-user and charging follows
   the foreground user's copy, so user 0 and the Guest profile each need their
   own ordered pair.
10. **Never kill processes by pattern** inside the VM (`pkill -f ...`): the
    pattern can match your own shell or script. Kill by pid.
11. **Do not create an `ssh.socket` override** in the VM; sshd runs as a
    standalone, already-enabled service, and a socket drop-in has no effect
    while that service is active.
12. **Keep secrets out of the repo.** No device serials, no private key
    material, no `authorized_keys` copies, no host usernames, no screenshots.
    See [`SECURITY.md`](SECURITY.md).

## Fast path (orchestrator)

`scripts/pixner.py` automates Phases 0–8 below as a resumable run. The
manual phases remain the proven fallback and the reference for what each step
does; use them when the orchestrator stops or when you want to drive by hand.

The Python implementation lives in `scripts/pixner_app/`: `connect` (shared
kernel), `domain` (pure parsers/policies/planners), `infrastructure`
(process/state/adb/ssh/ui adapters), `application` (setup/diagnostics/deploy
use-cases), `presentation` (CLI/TUI/helper CLIs) and `composition` (the single
wiring point). Dependencies point inward only: domain → connect; application →
connect + domain; infrastructure → connect; presentation → connect; composition
wires everything. `scripts/pixner.py`, `pixner-tui.py`, `ui-tap.py` and
`send-line.py` are thin shims over `composition`, and `pixner_common.py`
re-exports `connect`.

```bash
python3 scripts/pixner.py setup --profile guest     # recommended/default (proven)
python3 scripts/pixner.py verify                    # end-to-end check
python3 scripts/pixner.py doctor                    # redacted health snapshot
python3 scripts/pixner.py doctor --fast             # short adb/battery/device checks (ssh/docker skipped)
python3 scripts/pixner.py status                    # where the last run stopped
python3 scripts/pixner.py setup --dry-run           # plan only, no device calls
python3 scripts/pixner.py deploy --dir DIR --port N [--name NAME] [--container-port N]
python3 scripts/pixner.py rollback --name NAME      # swap the newest ~/apps/<name>.prev-* back
python3 scripts/pixner.py remove --name NAME        # stop/remove the app's containers (keeps dirs)
```

Setup options: `--profile guest|owner`, `--guest-id N`, `--skip-ui`,
`--skip-docker`, `--dry-run`, `--non-interactive`, `--ui-timeout SEC`,
`--download-wait SEC`.

**Exit codes:** `0` = done, `1` = failure, `2` = **manual action needed**. On
exit `2` the script prints a numbered `OWNER ACTION REQUIRED — phase <name>`
block; do those steps on the phone, then **rerun the same command to resume**.
Resume is postcondition-checked: a phase is skipped only if its read-only
postcondition still verifies, so rerunning is always safe.

**State** lives at `~/.local/state/pixner/state.json` (override with
`PIXNER_STATE_DIR`), outside the repo; it records phase status, ids and deploy
metadata (app name/port/mode/image tag and the previous version and previous
deploy record for rollback) only — never serials, private keys or tokens.
`doctor` writes a redacted bundle (default filename `doctor-<timestamp>.txt`
in that same directory, or `--out FILE`). `doctor --fast` prints only
adb/device/battery lines plus `ssh: skipped (--fast)` and a partial verdict.

**Deploy** stages into `~/apps/.staging-<name>-<token>`, verifies the uploaded
tar's sha256 and the `.env` mode `600` there, builds in staging (a failed build
leaves the running deployment untouched), then swaps the old dir to
`~/apps/<name>.prev-<timestamp>` and starts from `~/apps/<name>`. `rollback
--name <name>` restores the newest `.prev-*` and restarts it; `remove --name
<name>` only stops/removes the containers (app dirs and `.env` stay).

| Orchestrator phase | What it does | Manual equivalent |
|---|---|---|
| `preflight` | adb, single authorized device, Terminal package present on the device, current user is the owner, battery readable | Phase 0 |
| `profile-resolve` | find or create the persistent Guest profile (`setup-guest.sh`); owner mode: target user 0 only | Phase 1 |
| `terminal-enable` | enable the Terminal package for the target user and verify it | Phase 1 |
| `terminal-first-launch` | switch to the profile, launch Terminal, accept first-run dialogs (best-effort UI, else OWNER ACTION) | Phase 2 |
| `terminal-settings` | Memory size ~4 GB, Keep awake ON, Port control 8022 (best-effort UI, else OWNER ACTION) | Phase 3 |
| `ssh-key` | host keypair + type the public key into the VM, verify byte count | Phase 4 |
| `vm-bootstrap` | `vm-bootstrap.sh` over SSH: tmux, openssh, Port 8022, key-only hardening + `sshd -T` assertions, first SSH login | Phase 5 |
| `docker` | `vm-diagnose-docker.sh` gate, `vm-install-docker.sh`, smoke test | Phase 6 |
| `charge-limit` | 80% limit on user 0 and the Guest (owner mode: user 0 only) | Phase 7 |
| `persistence` | force-stop/relaunch Terminal + lock/unlock; read-only check: ssh, VM RAM ≥ 3000 MB, docker info, ssh/docker enabled+active (manual phase) | Phase 8 step 1 |
| `verify` | `verify.sh` end to end | Phase 8 |

**Owner mode (`--profile owner`) — UNVALIDATED.** Targets user 0 directly,
intended for a phone with a fresh Google account. It is **built, pending a
fresh-device replication run**: do not describe it as proven. Differences:
no Guest profile is created (`profile-resolve`/`terminal-enable` resolve to
user 0), the charge-limit keys go to user 0 only (`set-charge-limit.sh --user
0`), Terminal first launch and settings happen in the owner profile, and the
VM disk lives in the owner's Terminal app data — so clearing Terminal's app
data, uninstalling the Terminal app or a factory reset destroys the VM disk
(in guest mode the VM disk is lost when the Guest profile is removed or
recreated). Guest mode is the proven default; prefer it unless the owner asks
for owner mode.

`scripts/ui-tap.py` is the UI helper the orchestrator uses: it dumps the
uiautomator XML, finds nodes by text / content-desc / resource-id, refuses
ambiguous matches (exit 2), and taps the centre of a uniquely resolved node.
UI automation is best-effort; when it cannot proceed safely the orchestrator
prints the exact manual steps instead.

## Placeholders used below

| Placeholder | Meaning |
|---|---|
| `<guest_id>` | numeric id of the Guest profile from `GUEST_ID=<n>` (Phase 1) |
| `<serial>` | device serial shown by `adb devices` — never record it in the repo |
| `~/.ssh/id_ed25519_pixel` | host private key you create in Phase 4 |
| `droid` | the fixed VM user (uid 1000, passwordless sudo) |
| "the owner" | the human holding the phone; they perform phone-UI actions |

Host scripts live in `scripts/` and are run from the repo root. Capture the adb
path once with `ADB_BIN="$(bash scripts/find-adb.sh)"` (or let each script find
it itself).

## Driving the Terminal app with `send-line.py`

Before SSH exists, the only way to type into the Debian VM is the Terminal
app's UI. `adb shell input text` works only when Terminal is focused and the
soft keyboard is up. `scripts/send-line.py` wraps that in two steps:
`adb shell "input text '<cmd>'"` followed by ENTER (`keyevent 66`).

```bash
ADB_BIN="$(bash scripts/find-adb.sh)"

# Normal send — keyboard already up, Terminal focused, NO tap:
python3 scripts/send-line.py --adb "$ADB_BIN" 'echo hello'

# Focus send — keyboard is DOWN, so raise it first:
python3 scripts/send-line.py --adb "$ADB_BIN" --focus 'echo hello'
```

Rules, and the reasons behind them:

- **Single quotes in the payload are rejected** by the script: the payload is
  delivered inside a device-side single-quoted string, so a quote would break
  it. Rewrite the command with double quotes. Also avoid a literal `%s` in the
  payload — the device-side `input text` maps `%s` to a space.
- **The tap / paste-icon trap.** `--focus` taps `(540, 1200)`, which raises the
  keyboard *only if it is down*. If the keyboard is already up, that coordinate
  can land on the Terminal's paste/extra-keys icon and silently paste the
  previous command into the line you are about to type. Check keyboard state
  before every send:

  ```bash
  "$ADB_BIN" shell dumpsys input_method | grep -m1 mInputShown   # true = keyboard up
  ```

  Keyboard down → use `--focus`. Keyboard up → do **not** tap; send without
  `--focus`. If you cannot tell, take a screenshot and look.
- **Screenshot after every send** (and after every UI action):

  ```bash
  SHOT_DIR="${TMPDIR:-/tmp}/pixner"; mkdir -p "$SHOT_DIR"
  "$ADB_BIN" exec-out screencap -p > "$SHOT_DIR/step.png"
  ```

  Read the PNG and confirm the line arrived intact (no pasted leftovers, no
  missing characters, the prompt is back). If the line is garbage, clear it
  with DEL (`input keyevent 67`) until empty, screenshot again, then re-send.
- **Never leave the VM in a pager.** `systemctl status` opens `less`, which
  swallows subsequent keystrokes. Always use `--no-pager` (or send `q` if you
  are already stuck in one, then screenshot).
- **`input text` is slow for long lines.** The public key line (~100 chars) is
  about the practical limit; wait for it to finish, then screenshot.
- **Files pushed to `/sdcard/Download` do not appear in the VM.** The guest's
  virtiofs view of `/mnt/shared/Download` stays empty. Do not try to transfer
  keys or scripts that way; type the key, and after SSH works use `scp`/`ssh`.

## Phase 0 — Host preflight (read-only)

1. Locate adb: `bash scripts/find-adb.sh` prints the path. If it exits
   non-zero, install platform-tools (macOS: `brew install --cask
   android-platform-tools`) or set `ADB=/path/to/adb`.
2. Make sure the phone is in the **owner profile**: Developer Options and USB
   debugging exist only there. If the owner says they are in another profile,
   wait for them to switch back.
3. Run the read-only preflight:

   ```bash
   bash scripts/host-check.sh
   ```

   It must end in `host-check summary: 6 passed, 0 failed` (or at least
   `0 failed`). It checks: adb found, exactly one device attached and
   authorized, `pm list users` answers, the built-in Linux Terminal package is
   present on the device (any user), current foreground user reads as `0`
   (owner), `dumpsys battery` answers. A current user other than `0` is a
   **FAIL** for setup: the setup mutations (creating the Guest, enabling
   Terminal, charge-limit keys) need the owner profile. (`scripts/verify.sh`
   with `GUEST_ID=<n>` set is still usable while the Guest is foreground.)

**Owner hand-offs:** plug in the USB cable, set USB mode to *File transfer* if
prompted, unlock the phone, tap **Allow** on the *Allow USB debugging?* dialog.

**If it fails:** follow the messages (`no device` → cable/USB debugging;
`unauthorized` → accept the RSA dialog; `multiple devices` → unplug extras).

Exit criteria: `host-check.sh` reports 0 failed and `host-check` shows the
current user is `0`.

## Phase 1 — Create/reuse the Guest profile and enable Terminal

```bash
bash scripts/setup-guest.sh
```

The script is idempotent: if a GUEST-type user already exists it reuses it;
otherwise it runs `pm create-user --guest Guest` and parses the new id. It then
runs `pm enable --user <guest_id> com.android.virtualization.terminal` and
verifies both `dumpsys package` (`installed=true enabled=1` for that user) and
`pm list packages --user <guest_id> -e`. The hardened script **refuses an
ephemeral guest**, **stops when several GUEST-type users exist** (ambiguous;
it lists ids only), and treats a failed `pm enable` as **fatal**. It never
removes users.

Record the **last line**: `GUEST_ID=<n>`. That number is `<guest_id>` from here
on. Never hardcode it.

**If it fails at user creation:** do not remove any user. Capture the script
output and `pm list users` / `dumpsys user` and report to the owner.

**Never create the Guest through the phone UI.** A Guest created through the
phone UI is ephemeral: it was observed auto-removed after switching away and
the owner returning, and the guest id churned. The persistent path is
`scripts/setup-guest.sh` from the owner profile (`pm create-user --guest`),
which persisted across owner switches and VM restarts. If `<guest_id>` changes
between runs, re-run the script and report — never remove any user.

Exit criteria: output contains `installed=true enabled=1 for user <guest_id>`,
`pm list packages ... includes com.android.virtualization.terminal`, and the
final line is `GUEST_ID=<guest_id>`.

## Phase 2 — Switch to Guest and launch Terminal for the first time [OWNER]

Ask the owner to do the following, and wait for confirmation:

1. Switch to the **Guest profile** using the Quick Settings user-switcher tile.
2. Open the **Terminal** app from the launcher. (The launcher icon only resolves
   once the Guest profile is actually running; it is expected to be missing or
   disabled while you are still in the owner profile. A fresh Guest home screen
   may be bare with the icon not pinned — see the fallback below.)
3. On first launch: accept the permission prompts and wait for the Debian VM
   image to finish downloading and booting.

You can poll for the switch with `"$ADB_BIN" shell am get-current-user`
(expect `<guest_id>` once the Guest is in the foreground) and take a screenshot
to confirm the Terminal shows a shell prompt like `droid@...:~$`.

Prefer the owner tapping the launcher icon. Use this `am start` fallback **only**
when the icon is missing, not pinned, or not found (the package can still be
`installed=true enabled=1` with the launcher intent resolving):

```bash
"$ADB_BIN" shell am start --user <guest_id> \
  -n com.android.virtualization.terminal/.new2.ui.MainActivity
```

It was proven on a fresh guest, including after a VM restart. It does **not**
bypass the owner's taps: the owner still accepts the permission prompts and the
~607 MB Install consent.

Exit criteria: screenshot shows the Terminal prompt inside the Debian VM
(`droid@...`), owner confirms the first-run prompts are accepted.

## Phase 3 — Terminal app settings [OWNER], then verify memory

Ask the owner to open the Terminal app's **settings (gear)** and set:

| Setting | Value | Why |
|---|---|---|
| Memory size | ~4 GB | default VM RAM is ~959 MB — too small for Docker; applies on VM restart |
| Keep awake | ON | otherwise Android kills the VM when the screen goes off |
| Port control | port **8022** ON | ports below 1024 are rejected by the forwarder; 8022 is where sshd will listen |

Then have the owner **restart the VM**: close and reopen Terminal, or
force-stop and relaunch it (swiping the Terminal app away is enough).

Verify the memory change inside the VM by typing `free -m` via
`send-line.py` (respect the keyboard rules above) and screenshotting the
result: the `Mem:` row's total should be roughly 3800 MB (3875 observed), not
~959.

The app settings are machine-verifiable too, with uiautomator in the Guest
profile:

```bash
"$ADB_BIN" shell uiautomator dump --user <guest_id> /sdcard/ui.xml
"$ADB_BIN" exec-out cat /sdcard/ui.xml
```

The dump exposes the text values: **Memory size** (e.g. `4.0 GB`), **Keep
awake** (`Off`, or the chosen value such as `1 day`), and on Security → **Port
control**: `Saved allowed ports` with `unknown (8022)` entries and the
Auto-forward toggle `checked="false"`. Re-dump before every tap (bounds are
page-specific). The Keep awake dialog offers
Off/1min/5min/10min/30min/1h/2h/6h/1day with OK/Cancel. Still screenshot the
UI, and prove Port control end-to-end over SSH in Phase 5.

Exit criteria: `free -m` after the VM restart shows ~3800+ MB total; the
`uiautomator` dump shows Memory size ~4.0 GB, Keep awake at a duration (e.g.
`1 day`, not `Off`), and Port control listing 8022; owner confirmation welcome;
Terminal prompt visible.

## Phase 4 — SSH key on the host, public key typed into the VM

On the host:

```bash
KEY="${HOME}/.ssh/id_ed25519_pixel"
if [[ ! -f "${KEY}" ]]; then
  ssh-keygen -t ed25519 -f "${KEY}" -C "pixner" -N ""
fi
PUBKEY="$(cat "${KEY}.pub")"
printf '%s\n' "${PUBKEY}" | wc -c        # ~100 bytes; remember this length
```

The private key stays on the host (`.gitignore` already blocks it if you run
`git status` inside the repo). Then type the public key into the VM from the
Terminal, **one line at a time**, screenshotting after each:

1. `mkdir -p ~/.ssh && chmod 700 ~/.ssh`
2. `echo <PUBKEY> > ~/.ssh/authorized_keys` — substitute the literal public
   key string (`ssh-ed25519 AAAA... pixner`). **No quotes around it:**
   `send-line.py` rejects single quotes, and none are needed — spaces are
   fine because `echo` joins its arguments with a single space, which
   reproduces the key line exactly. This is long; screenshot right after to
   make sure it arrived intact. If it got mangled, clear the line (DEL
   keyevents) and resend.
3. `chmod 600 ~/.ssh/authorized_keys && wc -c ~/.ssh/authorized_keys`

The `wc -c` output must equal the length you measured on the host (~101 bytes
for a typical ed25519 line). An empty or truncated file still lets sshd start
but every login fails with `Permission denied (publickey,password)`.

Reminder: do not use `adb push` to `/sdcard/Download` for this — files pushed
there do not show up in the VM's `/mnt/shared/Download`.

Exit criteria: Terminal screenshot shows `~101 ~/.ssh/authorized_keys` (matching
the host-side length), and `ls -l ~/.ssh/authorized_keys` shows owner `droid`
and mode `-rw-------`.

## Phase 5 — tmux, openssh, sshd on 8022, first SSH login

Still in the Terminal (keyboard rules apply), type these in order, screenshot
after each, and wait for the prompt to return after the long ones:

1. `sudo apt-get update`
2. `sudo apt-get install -y tmux openssh-server`
3. `sudo mkdir -p /run/sshd` — sshd refuses to start without its privilege
   separation directory; `/run` is a tmpfs so it must exist before sshd does.
4. `echo Port 8022 | sudo tee /etc/ssh/sshd_config.d/8022.conf` — no quotes
   needed (the script rejects single quotes) and none wanted: `tee` writes
   `Port 8022`. Port 8022, not 22, because Terminal's Port control forwarder
   rejects ports below 1024.
5. `sudo sshd -t` — must print nothing (config valid).
6. `sudo systemctl restart ssh.service` — `ssh.service` is already enabled on
   this image and reads the drop-in. If this command fails it is **fatal**:
   check the config with `sudo sshd -t` and fix the drop-in; do not start a
   standalone `sshd` by hand. Do **not** add an `ssh.socket` override.
7. `sudo ss -tln` — expect `0.0.0.0:8022` and `[::]:8022`. A fresh Guest
   showed only those two (no `:22`); seeing only 8022 is the observed result
   and is fine — do not chase port 22.

These steps mirror `scripts/vm-bootstrap.sh`, which you can run inside the VM
instead if you can fetch it there (`curl`). The script now also performs the
key-only hardening below itself (drop-in, `sshd -T` assertions, append-dedupe
of `authorized_keys`) and has no direct-sshd fallback — a failed
`systemctl restart ssh.service` stops the bootstrap. If the VM had to be
bootstrapped by hand, that is fine — the result is what matters.

**Key-only SSH hardening — automated in `scripts/vm-bootstrap.sh`; the manual
steps below remain the fallback/reference.** After the `Port 8022` drop-in
works, write `/etc/ssh/sshd_config.d/99-pixel-keyonly.conf` containing exactly
`PasswordAuthentication no`, `KbdInteractiveAuthentication no`,
`PubkeyAuthentication yes`, `PermitRootLogin no`, `AuthenticationMethods publickey`
(one per line). Then `sudo sshd -t`, `sudo systemctl restart ssh.service`, and
`sudo sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication|permitrootlogin|authenticationmethods) '`
must show `no`/`no`/`yes`/`no`/`publickey` (also in `docs/runbook.md`).
Confirm key login still works; a password-only attempt (`ssh -o PubkeyAuthentication=no -o PreferredAuthentications=password ...`) must be refused
with `Permission denied (publickey)`. Persists on the VM disk under
`/etc/ssh/sshd_config.d/`.

Now from the host:

```bash
"$ADB_BIN" forward --remove tcp:8022 >/dev/null 2>&1 || true   # clear a stale forward
"$ADB_BIN" forward tcp:8022 tcp:8022
"$ADB_BIN" forward --list

ssh -p 8022 -i "${HOME}/.ssh/id_ed25519_pixel" -o IdentitiesOnly=yes \
  droid@127.0.0.1 'id; tmux -V; uname -a'
```

Expect `uid=1000(droid) gid=1000(droid) ...`, `tmux 3.5a`, and the kernel line
(`6.12.93-android16` on the verified build).

Failure signatures, quick form (full table at the end):

- `Connection closed by 127.0.0.1` → forwarder or sshd is not up: Port control
  8022 is off, the VM is not running, or sshd is not listening (`ss -tln` in
  the VM). Fix that before touching SSH config.
- `Permission denied (publickey,password)` → `authorized_keys` is empty,
  truncated, owned by the wrong user, or the wrong host key is being offered.
- `Connection refused` → nothing is listening on the host-side port (VM /
  Terminal not running, or no `adb forward`).
- `REMOTE HOST IDENTIFICATION HAS CHANGED! ... Offending ECDSA key in
  known_hosts` → new VM, new host key, stale `[127.0.0.1]:8022` entry: run
  `ssh-keygen -R '[127.0.0.1]:8022'` on the host and reconnect (`accept-new` is
  fine for this loopback-only setup). Never disable host-key checking globally
  or add `StrictHostKeyChecking=no` as a standing setting.

Exit criteria: the ssh command returns uid 1000 (`droid`) and the tmux
version. **From here on, do everything through SSH instead of typing.**

Transfer the VM-side scripts over SSH (new SSH sessions pick up the docker
group later; scp works right away):

```bash
scp -P 8022 -i "${HOME}/.ssh/id_ed25519_pixel" \
  scripts/vm-bootstrap.sh scripts/vm-diagnose-docker.sh scripts/vm-install-docker.sh \
  droid@127.0.0.1:~/
```

If `scp` complains, pipe the file instead:
`ssh -p 8022 -i "${HOME}/.ssh/id_ed25519_pixel" droid@127.0.0.1 'cat > ~/vm-diagnose-docker.sh' < scripts/vm-diagnose-docker.sh`.

## Phase 6 — Docker: diagnose the kernel first, then install

1. **Probe the kernel** (must pass before installing anything):

   ```bash
   ssh -p 8022 -i "${HOME}/.ssh/id_ed25519_pixel" droid@127.0.0.1 'bash ~/vm-diagnose-docker.sh'
   ```

   It prints `uname -a`, os-release, `free -m`, `nproc`, the required
   `CONFIG_*` list from `/proc/config.gz`, `unshare` pid/mnt/net/uts probes, a
   veth pair create/delete test, `/proc/cgroups` and the cgroup2 mount, then
   ends with `DOCKER_KERNEL_OK` (exit 0) or `DOCKER_KERNEL_MISSING: ...`
   (exit 1). The verified Pixel 6 build has everything as `=y` and all probes
   pass.

   **If it says `DOCKER_KERNEL_MISSING`: stop.** Docker CE will not run on that
   kernel; the only known remedy is a custom guest kernel, which is unverified
   on Pixel 6. Report the missing item list to the owner.

2. **Install Docker CE** from Docker's official apt repo:

   ```bash
   ssh -p 8022 -i "${HOME}/.ssh/id_ed25519_pixel" droid@127.0.0.1 'bash ~/vm-install-docker.sh'
   ```

   The script switches `iptables`/`ip6tables` to the **legacy** backend first
   (the guest's nftables support is broken for Docker's firewall rules),
   installs the keyring at `/etc/apt/keyrings/docker.asc`, derives arch and
   Debian codename dynamically, installs `docker-ce docker-ce-cli containerd.io
   docker-buildx-plugin docker-compose-plugin`, adds `droid` to the `docker`
   group, and `systemctl enable --now docker`. Expect harmless nftables error
   lines from dockerd at startup — the legacy backend is what is actually used.
   The script **enforces the `DOCKER_KERNEL_OK` gate itself** (it refuses to
   install unless the diagnostics pass) and ends with its own smoke test, so
   step 1 cannot be skipped by accident.

3. **Smoke test** (fresh SSH session so the new `docker` group is in effect):

   ```bash
   ssh -p 8022 -i "${HOME}/.ssh/id_ed25519_pixel" droid@127.0.0.1 \
     'docker --version; docker run --rm hello-world | head -2; docker info --format "{{.ServerVersion}}"'
   ```

   Expect `Docker version 29.x...`, then `Hello from Docker!` and the
   "This message shows that your installation appears to be working
   correctly." line. (Pull progress goes to stderr, so `| head -2` on stdout
   keeps the two Hello lines.)

Exit criteria: `DOCKER_KERNEL_OK` from the diagnostics; `docker --version`
prints a 29.x version; `hello-world` prints `Hello from Docker!`; `docker info`
answers without permission errors.

## Phase 7 — Native 80% charge limit

On the host:

```bash
bash scripts/set-charge-limit.sh            # user 0 (owner) AND the Guest profile (if present)
```

The limit is two `Settings.Secure` keys, and they are **per-user**. Charging is
governed by the **foreground user's** copy — on this server that is normally the
Guest profile — so the script writes the ordered pair for user 0 and then the
same ordered pair for the Guest user. The guest id is discovered the same way
as `scripts/setup-guest.sh`/`scripts/verify.sh` (`cmd user list -v`,
`dumpsys user`, `pm list users`; `GUEST_ID=<n>` in the environment overrides
it). If no Guest profile exists yet, the script sets user 0 only. For **each**
target user, **in this order**:

```bash
settings put --user <id> secure adaptive_charging_enabled 0          # FIRST
settings put --user <id> secure charge_optimization_mode 1           # SECOND (1 = Limit to 80%)
```

Why the order: Adaptive Charging and the 80% limit are two controllers for the
same charge profile, and while Adaptive Charging is enabled the limit does not
take effect. There is no `cmd battery` command for this, and arbitrary
percentages would need root, which a stock phone does not have.

Why both users (observed 2026-12-26, Guest foreground): user 0 already had
`adaptive_charging_enabled=0` / `charge_optimization_mode=1`, yet the battery
charged 90 → 92% (`status 2`, `Charging policy 1`) because the Guest's own copy
still had `charge_optimization_mode=0` and Adaptive Charging unset. Writing
`settings put --user <guest_id> secure adaptive_charging_enabled 0` then
`settings put --user <guest_id> secure charge_optimization_mode 1` flipped
`dumpsys battery` to `Charging policy 2`, `Charging state 4`, `status 4` within
~10s and it held. A user-0-only copy leaves the phone charging past 80% while
the Guest is foreground.

The script reads both keys back **per user** (must be `0` and `1`), prints a
PASS line per user, and prints the filtered `dumpsys battery` lines. On AC the
steady state with the limit active is `level` near 80, `status: 4` (not
charging), `Charging state: 4`, `Charging policy: 2`. If the battery is below 80
it will simply charge up to 80 first — give it time before judging; if it is
already above 80 when the keys are applied it holds there and does not discharge
down to 80 on AC (expected). Roughly every 10th cycle (about every 1–2 weeks)
does a full 100% calibration charge by design, even with the limit on. Charging
while the phone is **powered off** bypasses the limit and can reach 100%; the
limit applies once the OS is booted, and a 100% battery will not self-discharge
back to 80% on AC.

`--user <n>` remains available as an explicit override: it targets that single
user only.

Exit criteria: both keys read back `0` and `1` for **each** target user (user 0
and the Guest), each user prints PASS, and the battery print shows the limit
policy (or is charging toward 80 with the settings confirmed).

Owner-only vs per-user state: Developer Options / USB debugging exist only on
the owner profile (user 0) and survive a guest wipe/recreate. The 80% charge-limit
keys are **per-user**: there is an owner copy on user 0 and a guest copy on the
Guest profile, and the guest copy is the operative one while the Guest is
foreground. The owner copy survives a guest wipe/recreate, but a recreated Guest
is a new user with no keys of its own — re-run `scripts/set-charge-limit.sh`
after recreating a Guest (it re-applies both copies in the required order). The
Guest profile also holds Terminal enablement and app settings (memory, Keep
awake, saved ports); the whole VM disk (`~/.ssh/authorized_keys`,
`/etc/ssh/sshd_config.d/*.conf` drop-ins, apt packages, Docker images) is guest
storage and is lost if the Guest is removed/recreated — so removing a guest
loses the server and the guest copy of the charge keys, but not the owner's
copy.

## Phase 8 — Persistence check and final verification

1. **Restart the VM and prove autostart.** Force-stop the Terminal app, then
   have the owner reopen it from the Guest launcher (or the owner can just
   swipe Terminal away and reopen it):

   ```bash
   "$ADB_BIN" shell am force-stop --user <guest_id> com.android.virtualization.terminal
   ```

   [OWNER] reopens Terminal in the Guest profile and waits for the prompt.
   sshd (`ssh.service` enabled) and Docker (`docker.service` enabled) should
   come back on their own — this was verified on the baseline phone.
2. **Run the end-to-end verifier** (it re-creates the adb forward itself):

   ```bash
   bash scripts/verify.sh
   ```

   Must end with `verify: ALL CHECKS PASSED`. It checks the device, the Guest
   profile and Terminal enablement plus the Terminal app version, both user
   0's and the Guest's copies of the charge-limit keys, prints the battery
   summary, sets up `adb forward tcp:8022 tcp:8022`, and runs over SSH:
   `id; tmux -V; docker --version; docker run --rm hello-world | head -2`,
   the effective key-only sshd settings (`sshd -T`: password/kbd-interactive
   authentication `no`, pubkey `yes`, root login `no`, authentication methods
   `publickey`) and VM RAM (≥ 3000 MB, reports the actual total). The SSH
   probe retries while the VM is still coming up.
   Overrides: `SSH_KEY=...`, `SSH_PORT=...`, `GUEST_ID=...`,
   `PIXNER_OFFLINE=1` (skip the hello-world network pull: use a local
   image if present, otherwise the check is skipped, never failed for lack of
   network).
3. **Optional full power-cycle test** (owner): power the phone off, plug it in
   (press power to boot), unlock the **owner** profile first (file-based
   encryption needs it), switch to **Guest**, open **Terminal**, then run
   `bash scripts/verify.sh` again (it redoes the forward).

Exit criteria: `verify.sh` prints `verify: ALL CHECKS PASSED` after a Terminal
force-stop/relaunch.

## Final verification commands (handover report)

Run these from the repo root and paste the tail of each into your report:

```bash
bash scripts/host-check.sh          # device, users, battery
bash scripts/setup-guest.sh         # idempotent: last line GUEST_ID=<guest_id>
bash scripts/set-charge-limit.sh    # keys read back 0 and 1 for user 0 and the Guest, battery summary
bash scripts/verify.sh              # end in: verify: ALL CHECKS PASSED
```

Expected tail of `verify.sh`:

```
PASS  adb: <path>
PASS  one device attached, state=device
PASS  Guest profile present: user <guest_id>
PASS  terminal package installed=true enabled=1 for user <guest_id>
PASS  terminal package listed by pm list packages --user <guest_id> -e
PASS  terminal version: <version> (com.android.virtualization.terminal)
PASS  charge limit set on user 0 (adaptive_charging_enabled=0, charge_optimization_mode=1)
PASS  charge limit set on guest user <guest_id> (adaptive_charging_enabled=0, charge_optimization_mode=1)
PASS  dumpsys battery responded
      level: 80
      status: 4
      Charging state: 4
      Charging policy: 2
PASS  adb forward tcp:8022 -> tcp:8022 active
PASS  ssh command completed
PASS  droid uid 1000
PASS  tmux installed
PASS  docker CLI present
PASS  hello-world ran
PASS  sshd effective PasswordAuthentication no
PASS  sshd effective KbdInteractiveAuthentication no
PASS  sshd effective PubkeyAuthentication yes
PASS  sshd effective PermitRootLogin no
PASS  sshd effective AuthenticationMethods publickey
PASS  VM RAM total <N> MB (>= 3000 MB required)
verify: ALL CHECKS PASSED
```

(The tail is illustrative: new checks were added and the exact PASS count and
line order can vary, but the **final line is always `verify: ALL CHECKS
PASSED`** on success. The battery lines are informational; level/status vary
while charging. Both `verify.sh` and `set-charge-limit.sh` read back user 0's
and the Guest's keys.)

Report to the owner: guest id, whether diagnostics passed, Docker and tmux
versions, charge-limit key values, and the `verify.sh` result. Do not include
the device serial or any key material.

## Failure-handling table

| Signature | Likely cause | Fix |
|---|---|---|
| `adb devices` empty / `host-check` says no device | cable is charge-only, USB debugging off, or RSA dialog not accepted | data-capable cable, USB mode *File transfer*, enable USB debugging in the **owner** profile, unlock and accept the prompt |
| `device unauthorized` | RSA prompt not accepted | unlock the phone, tap **Allow** (tick "Always allow"); if no dialog appears: `adb kill-server && adb start-server` and replug |
| `device offline` / `no permissions` | adb server/cable glitch | `adb kill-server; adb start-server`, try another port/cable |
| multiple devices attached | extras or an emulator | unplug extras; host scripts assume exactly one device |
| current user is not `0` in Phase 0 | phone is in another profile | ask the owner to switch back to the owner profile (USB debugging is owner-only) |
| `setup-guest.sh` cannot create the user | profile limit reached, or a differently named non-guest profile exists | inspect `pm list users` / `dumpsys user`; **never remove users**; escalate to the owner |
| Guest disappears / `<guest_id>` changes between runs | Guest was created through the phone UI (ephemeral; observed auto-removed after switching away) | re-run `scripts/setup-guest.sh` from the owner profile (`pm create-user --guest`) and parse the new `GUEST_ID=<n>`; **never remove users** |
| `setup-guest.sh` refuses: the guest is ephemeral (or its ephemeral flags cannot be determined) | a UI-created/ephemeral guest is unsafe — Android auto-removes it and destroys the VM disk | **stop and escalate to the owner; never remove the user.** Explain the risk, record `pm list users` / `dumpsys user`, and let the owner decide; do not retry across it |
| `setup-guest.sh` stops: multiple GUEST-type users (ambiguous) | more than one guest profile exists (it lists ids only) | **stop; never remove any user.** Ask the owner which one is the server; do not guess an id |
| `python3 scripts/pixner.py setup` exits `2` with `OWNER ACTION REQUIRED — phase <name>` | the run needs a person on the phone (consent, settings, profile switch) | do the numbered steps on the phone, then **rerun the same command to resume**; phases with a verified postcondition are skipped |
| `host-check`/setup: Linux Terminal package is NOT present on the device | unsupported device or Android build | unsupported: needs a Pixel with the Linux Terminal feature — update Android / enable the Linux development environment in Developer Options, or use another phone; stop |
| Terminal icon missing / not pinned / disabled in Guest | Guest not running yet, or package not enabled for that user | run `scripts/setup-guest.sh`; owner switches to Guest; if the icon is missing or not pinned, launch with `am start --user <guest_id> -n com.android.virtualization.terminal/.new2.ui.MainActivity` (owner still taps the first-run prompts) |
| Terminal stuck on first-run / image download | VM image still downloading | wait, keep the phone on Wi-Fi, do not force-stop mid-download |
| `input text` appears to do nothing | keyboard is down or Terminal is not focused | check `dumpsys input_method \| grep mInputShown`; if false, send with `--focus`; screenshot |
| Previous command appears pasted into the line | tap/paste-icon trap: tap happened while the keyboard was already up | clear the line with DEL (`keyevent 67`) keyevents, screenshot, resend without `--focus` |
| Keystrokes ignored after `systemctl status` | output is in `less` | send `q`, then always use `--no-pager` |
| `wc -c ~/.ssh/authorized_keys` is 0 or wrong | key line mistyped, truncated, or never arrived | clear line, retype the quote-free `echo <pubkey> > ~/.ssh/authorized_keys` line, screenshot, `wc -c` again (~101) |
| SSH `Permission denied (publickey,password)` | empty `authorized_keys`, wrong owner/mode, or host offered the wrong key | in VM: `wc -c` ~101, `ls -l` shows `droid` + `-rw-------`; on host use `-i ~/.ssh/id_ed25519_pixel -o IdentitiesOnly=yes` |
| SSH `Connection closed by 127.0.0.1` | forwarder or sshd not up | Terminal Port control 8022 ON; VM running; in VM `ss -tln` shows `:8022`; redo `adb forward tcp:8022 tcp:8022` |
| SSH `Connection refused` | nothing listening on the host-side forwarded port | start/restart the Terminal app (VM), then `verify.sh` (recreates the forward) |
| `REMOTE HOST IDENTIFICATION HAS CHANGED! ... Offending ECDSA key in known_hosts` | fresh VM generated a new SSH host key; old `[127.0.0.1]:8022` entry stale | on the host `ssh-keygen -R '[127.0.0.1]:8022'`, reconnect (`accept-new` fine for loopback); never disable host-key checking globally or set `StrictHostKeyChecking=no` as a standing setting |
| `pm list packages --user <guest_id> -e` passes and Terminal runs, but `setup-guest.sh`/`verify.sh` says terminal not enabled | `dumpsys` puts `installed=true enabled=1` on the `User <id>:` header line itself; an awk extractor once skipped that line (`next` without print). Fixed in both scripts | if it recurs, compare the extractors in `setup-guest.sh` and `verify.sh`; both must print the `User <guest_id>:` header line, and keep them consistent |
| `adb forward` fails: cannot bind listener | stale forward on tcp:8022 | `adb forward --remove tcp:8022` then `adb forward tcp:8022 tcp:8022` |
| sshd: `Missing privilege separation directory: /run/sshd` | `/run` is tmpfs, dir absent | `sudo mkdir -p /run/sshd` then restart ssh |
| `systemctl restart ssh.service` fails | service/port conflict or config issue | fatal during bootstrap: check `sudo sshd -t`, fix the drop-in, check `ss -tln`; no direct `sshd -p` fallback (vm-bootstrap.sh has none either) |
| sshd listens on 22 only | `Port 8022` drop-in missing or not read | `/etc/ssh/sshd_config.d/8022.conf` contains `Port 8022`; `sudo sshd -t`; `sudo systemctl restart ssh.service`; do not use an ssh.socket override |
| VM dies when the screen turns off | Keep awake OFF in Terminal settings | Terminal gear → Keep awake ON |
| VM reports ~959 MB total (or OOMs) | memory size not raised, or VM not restarted | set ~4 GB in Terminal gear, restart the VM (close/reopen Terminal), verify `free -m` ~3875 |
| file pushed to `/sdcard/Download` not visible in `/mnt/shared/Download` | guest-scoped virtiofs view stays empty | expected: type keys/commands in the Terminal, then use `scp` over SSH |
| `vm-diagnose-docker.sh` prints `DOCKER_KERNEL_MISSING` | kernel lacks Docker prerequisites (not the case on the verified Pixel 6 build) | stop; Docker cannot run; custom guest kernel needed (unverified); report to owner |
| dockerd logs `Failed to ... nftables` errors | dockerd probing the nft backend | harmless with iptables-legacy active; confirm `sudo iptables --version` says legacy and `hello-world` works |
| `docker: permission denied while trying to connect to the Docker daemon socket` | shell predates `usermod -aG docker droid` | open a new SSH session (or `newgrp docker`) |
| `Cannot connect to the Docker daemon` | docker.service not running | `sudo systemctl enable --now docker`, `systemctl status --no-pager docker`, `journalctl -u docker -n 50 --no-pager` |
| charge limit did not stick (e.g. battery charging past 80–90% while the Guest is foreground) | keys written in reverse order, or only one user's copy set — user 0 set but the Guest's own copy missing | re-run `scripts/set-charge-limit.sh` (writes user 0 **and** the Guest, in order); check BOTH users: `settings get --user 0 secure charge_optimization_mode` and `settings get --user <guest_id> secure charge_optimization_mode` = 1, with `adaptive_charging_enabled` = 0 for each |
| battery charged to 100% despite the limit | calibration charge (~every 10th cycle / ~1–2 weeks, even with the limit on), it was below 80 and charging up, the Guest copy of the keys was missing, or it charged while the phone was powered off (the limit applies with the OS booted) | if it crossed 80 with the Guest foreground, re-run `set-charge-limit.sh` and check both users' keys; otherwise leave the keys as-is; it will not self-discharge to 80% on AC — re-check once below 80 / OS booted, and confirm both users' keys with `set-charge-limit.sh` |
| after phone reboot, SSH fails | VM not started yet | unlock owner first (FBE), switch to Guest, open Terminal, rerun `verify.sh` |
| owner mode (`--profile owner`): VM disk/containers gone after clearing Terminal app data, uninstalling Terminal, or a factory reset | in owner mode the VM disk lives in the owner's Terminal app data | expected loss; recreate with `python3 scripts/pixner.py setup --profile owner` and redeploy. Guest mode keeps the VM disk separate from the owner profile (lost only if the Guest is removed/recreated). Owner mode is built but not yet hardware-validated |
| `pkill -f` killed your own session/script | pattern matched the caller | kill by pid only (`ss -ltnp` / `pgrep -x sshd` then `kill <pid>`) |
| tmux sessions gone after VM restart | expected: tmux dies with the VM | `tmux new -As dev`; use `tmux ls` to list |
| containers not running after VM restart | started without a restart policy | recreate with `--restart unless-stopped` |
| LAN machine cannot reach the VM | VM is NAT-tethered behind Android; private `10.x` IP changes per boot | use the USB `adb forward` path; Tailscale inside the VM is the optional remote route (not part of the verified baseline) |

## Do-not list (quick reference)

- Do not tap "Remove guest" or run `pm remove-user` / `pm clear`.
- Do not run setup while the current user is not the owner — `host-check` and
  the orchestrator will stop you; switch to the owner profile first (the
  `verify.sh` with `GUEST_ID=<n>` check is the exception, usable from Guest).
- Do not assume `<guest_id>`; parse it.
- Do not record `<serial>` or commit keys, screenshots, `.env` files.
- Do not tap when the keyboard is already up; do not type without checking the
  screenshot.
- Do not create the Guest through the phone UI; use `scripts/setup-guest.sh`.
- Do not use single quotes in `send-line.py` payloads.
- Do not try to `adb push` into the VM.
- Do not install Docker before `DOCKER_KERNEL_OK`.
- Do not reverse the charge-limit key order (per user), and do not set only
  user 0 while the Guest is foreground — use `scripts/set-charge-limit.sh`.
- Do not use `ssh.socket` overrides or `pkill -f`.
- Do not root, unlock the bootloader, or install custom ROMs/kernels.
