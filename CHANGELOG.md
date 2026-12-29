# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Terminal UI `scripts/pixner-tui.py`: a curses dashboard/menu (Setup, Verify,
  Doctor, Deploy an app, Status, Charge limit (80%), Host check, Quit) that
  shells out to `scripts/pixner.py` with `--profile guest|owner`, refreshes
  its status block from a bounded `doctor` call, and falls back to a plain
  numbered text menu without a TTY or with `--text`. Device-free tests live in
  `tests/test_tui.py`.
- Resumable orchestrator CLI `scripts/pixel-vps.py`:
  `setup [--profile guest|owner] [--guest-id N] [--skip-ui] [--skip-docker]
  [--dry-run] [--non-interactive]`, `verify`, `doctor [--out]`,
  `deploy --dir --port [--name] [--container-port]`, `rollback --name`,
  `remove --name`, and `status`. Setup runs eleven postcondition-checked phases
  (`preflight` → `profile-resolve` → `terminal-enable` →
  `terminal-first-launch` → `terminal-settings` → `ssh-key` → `vm-bootstrap` →
  `docker` → `charge-limit` → `persistence` → `verify`), keeps JSON state at
  `~/.local/state/pixel-vps/state.json`, and exits `0` done / `1` failure /
  `2` manual action needed with numbered OWNER ACTION steps (rerun the same
  command to resume).
- UI helper `scripts/ui-tap.py`: uiautomator dump/find/tap by XML text,
  content-desc or resource-id; an ambiguous match fails instead of guessing,
  with a guided manual fallback and failure dumps under
  `<state dir>/ui-failures/`.
- Owner profile mode (`--profile owner`, for a phone with a fresh Google
  account): **implemented, hardware validation pending** — it has not yet had a
  fresh-device replication run. Guest mode remains the proven default
  (replicated twice on real hardware plus the real API run).
- Device-free test suite under `tests/` (23 unittest cases): UI hierarchy
  lookup tests against a synthetic uiautomator dump fixture, plus static repo
  checks (script syntax, private-key/serial-shaped secret scan, README
  relative-link check).
- Continuous integration workflow (`.github/workflows/ci.yml`) running on every
  push and pull request: `bash -n`, shellcheck (`severity=warning` via
  `.shellcheckrc`), `py_compile`, the unittest suite, and a gitleaks secret
  scan. No step talks to a device.
- This changelog.

### Changed

- Renamed pixel-vps -> pixner: the orchestrator is now `scripts/pixner.py`,
  state defaults to `~/.local/state/pixner`, and the CLI/brand strings say
  `pixner`. Backward compatibility is kept: `PIXEL_VPS_STATE_DIR`,
  `PIXEL_VPS_OFFLINE` and `PIXEL_VPS_SKIP_DIAGNOSE` still work as fallback
  aliases for `PIXNER_STATE_DIR`, `PIXNER_OFFLINE` and
  `PIXNER_SKIP_DIAGNOSE`; an existing `~/.local/state/pixel-vps/state.json`
  is reused when the new state dir has none; host SSH key resolution is
  `SSH_KEY` env > `~/.ssh/id_ed25519_pixner` > `~/.ssh/id_ed25519_pixel6` >
  `~/.ssh/id_ed25519_pixel`, generating `id_ed25519_pixner` only when none
  exists (existing keys are never overwritten).
- Hardened host-side scripts: `host-check.sh` now runs 6 checks (including
  Linux Terminal package presence), treats a current user other than the owner
  as a FAIL for setup, and never prints serials; `setup-guest.sh` refuses an
  ephemeral guest, stops on ambiguous/multiple guests, and treats a failed
  `pm enable` as fatal; `send-line.py` fails closed on ambiguous keyboard state
  and scales its focus tap to the reported screen size; `verify.sh` adds
  key-only `sshd -T` assertions, VM RAM and Terminal-version checks, SSH
  retries, `PIXEL_VPS_OFFLINE=1`, `GUEST_ID` validation and serial redaction.
- Hardened VM-side scripts: `vm-bootstrap.sh` now performs key-only SSH
  hardening, asserts the effective settings with `sshd -T`, append-dedupes
  `authorized_keys`, and has no direct-`sshd` fallback (a failed service
  restart is fatal); `vm-install-docker.sh` enforces the `DOCKER_KERNEL_OK`
  gate itself and finishes with a smoke test.

### Fixed

- **Tranche 1 — fail-closed ephemeral + behavioral charge proof, private
  artifacts, deploy `.env` gate** (`fix(tranche1): fail-closed ephemeral +
  behavioral charge proof, private artifacts, deploy .env gate`): an unknown
  ephemeral flag is refused instead of assumed persistent; the charge limit is
  proven behaviourally (`Charging policy: 2`) rather than by key reads alone;
  state/logs/doctor bundles/failure dumps are written `0700`/`0600` under any
  umask; deploy requires `.dockerignore` to exclude `.env` and `.env.*`,
  transfers `.env` over scp, verifies mode `600`, and passes `--env-file` for
  bare Dockerfiles.
- **Tranche 2 — RAM gate, profile-aware verify/SSH binding, saved-settings
  checks, status/doctor UX** (`fix(tranche2): RAM gate, profile-aware
  verify/SSH binding, saved-settings checks, status/doctor UX`): Docker/RAM
  work stops when the VM reports < 3000 MB; owner mode targets user 0 in
  `verify.sh` and manual steps; adb-forward/SSH use is gated on the target
  profile being foreground; Terminal settings are verified from the saved
  settings dump (dialog confirmed, toggle checked); `status` prints a next
  step and `doctor` ends with a plain verdict; TUI dashboard gains plain
  glosses and `--text` refreshes status after each action.
- **Tranche 3 — remote flock + attach, heartbeat, persistence phase, sentinel
  bootstrap, fail-closed host key, WAITING framing** (`fix(tranche3): remote
  flock + attach, heartbeat, persistence phase, sentinel bootstrap,
  fail-closed host key, WAITING framing`): long VM jobs hold a fixed remote
  `flock` with per-attempt run dirs and a rerun attaches instead of
  relaunching; heartbeat lines at 30 s buckets with budget-scaled wording; a
  new `persistence` phase checks SSH/RAM/Docker and enabled+active
  ssh/docker services; typed bootstrap stops on a non-zero sentinel and
  `--skip-ui` makes zero UI calls; a changed VM host key fails closed with the
  exact `ssh-keygen -R` command; download waiting is framed as WAITING rather
  than OWNER ACTION.
- **Tranche 4 — staged deploys with real rollback/remove, fast doctor, shared
  helpers, coverage audit** (`fix(tranche4): staged deploy + real
  rollback/remove, fast doctor, shared common module`): deploy spools the tar
  to a private temp file, streams it into `~/apps/.staging-<name>-<token>`,
  verifies the uploaded sha256 and `.env` mode `600` in staging, builds a
  versioned image there (compose project pinned with `-p`), then swaps the
  live dir aside to `~/apps/<name>.prev-<timestamp>` before starting; a failed
  build leaves the current deployment untouched and cleans staging. New
  `rollback --name` swaps the newest `.prev-*` back and restarts it; the old
  stop/remove-only action is now `remove --name` (containers only, dirs and
  `.env` stay). `doctor --fast` runs short adb/battery/device checks only
  (`ssh: skipped (--fast)`); the TUI dashboard uses it with a 10 s budget and
  its charge-limit action is profile-aware. Shared constants, alias-preserving
  state-dir resolution, adb lookup and serial redaction moved to
  `scripts/pixner_common.py`; dead `port_ui_ok` removed.

### Security

- Private-key PEM headers and serial-shaped tokens are now checked in CI and by
  the local static test suite; no secrets, serials or device identifiers are
  committed (placeholders only).
- Orchestrator state, logs and doctor bundles live outside the repo
  (`~/.local/state/pixel-vps/`) and are redacted: no serials, private keys or
  token values are stored or printed.

## [0.1.0] - 2026-12-27

### Added

- Initial proven baseline: a stock, unrooted Pixel 6 runs a Debian VM inside the
  built-in Linux Terminal on a dedicated Guest profile, with tmux, SSH over
  `adb forward` + Terminal "Port control" on port 8022, Docker CE, and the
  native 80% charge limit. The owner profile stays clean and USB debugging
  stays owner-only.
- Fresh-guest replication (Guest 14) of the full baseline, including the
  `am start` fallback, ephemeral Guest UI findings, and off-state charging
  behaviour.
- Docker capability gate inside the VM (`scripts/vm-diagnose-docker.sh`,
  `scripts/vm-install-docker.sh`) with iptables-legacy, plus an end-to-end
  verification script (`scripts/verify.sh`).
- Real API workload debrief (2026-12-26 to 2026-12-27): roughly 49,500 requests
  with zero errors, timeouts or drops (100 rps clean), a 41-hour idle sync soak
  with one self-recovered pull EOF, the embedded-replica gate passing on arm64
  hardware, and the battery settling at the 80% policy under real load. Harness
  troubleshooting notes added to the runbook and app handoff.
- Documentation: `README.md`, `AGENTS.md`, `SECURITY.md`, `docs/runbook.md`,
  `docs/run-your-app.md`, and the `examples/hello-service` sample workload.

### Fixed

- Native charge limit is now applied per user (owner and Guest), not to user 0
  only; `scripts/verify.sh` checks both copies. This matches Android's
  foreground-user charging policy observed on 2026-12-26.
