# run-your-app — agent handoff: deploy your own app on pixner

You are an AI agent on the host (macOS or Linux). The phone is **already set
up** as a private Docker server. Your job: build **your own app / Dockerfile**
inside its Debian VM, run it as a container, expose it to the host, and prove
it works with pasted output.

This doc does not repeat the setup. Prerequisites, recovery of the host↔VM link
and the "why" live elsewhere:

- [`../AGENTS.md`](../AGENTS.md) — full setup Phases 0–8, failure table, guardrails
- [`runbook.md`](runbook.md) — the human rationale for all of the above
- [`../SECURITY.md`](../SECURITY.md) — what must never land in the repo or a report
- [`../examples/hello-service/`](../examples/hello-service/) — the verified template workload (nginx, `restart: unless-stopped`, VM port 8023)

Placeholders used below: `<app>` (service/container name), `<vm_port>` (port
on the VM, ≥1024), `<container_port>` (port your app listens on inside the
container), `<guest_id>` (numeric Guest profile id — never hardcode it).

## 0. Starter prompt (owner: copy this to your agent)

```text
Deploy <app> onto my pixel-vps phone (it is already set up; do not redo setup).
- App source on the host: <path or repo URL> (branch: <branch or n/a>)
- Dockerfile: <path, or "none - write one">
- App listens on container port: <container_port>/tcp
- Desired VM/host port: <vm_port> (>=1024; 8022 and 8023 are taken)
- Env/secrets: <path to .env on host, or "none"> (never paste secret values)
- Data to persist: <container paths / volume names, or "none">

Follow pixner/docs/run-your-app.md. Do not commit or push anything, and do
not touch scripts, AGENTS.md, the runbook, pixel-hello, or the Guest profile.
Verify each stage with the commands in the doc and report the pasted evidence:
preflight output, image build + size, docker inspect status/restart policy,
clean logs, curl from inside the VM, host curl after I add the Port control
entry and you add the adb forward, persistence check, docker stats + df -h.
A claim without command output is not done. Pause and ask me for the phone
taps (Port control, Terminal relaunch). Stop and ask before anything under
"Guardrails". No serials or secret values in your report or the repo.
```

## 1. Baseline you may assume — and must re-verify

The phone was verified as this (2026-12-20 baseline, see
[`../README.md`](../README.md#verified-baseline)):

- Host Mac/Linux with `adb`, one device attached; `scripts/find-adb.sh` locates adb.
- Phone: Guest profile in the **foreground**, Terminal app open, **Keep awake
  ON**, VM running.
- VM: Debian 13 (trixie) **aarch64**, user `droid` (uid 1000) with passwordless
  sudo and in the `docker` group, ~3907 MB total RAM (4 GB Terminal setting),
  Docker CE 29.x + Compose plugin, `tmux` 3.5a.
- Key-only sshd inside the VM on port **8022**, reached from the host through
  `adb forward tcp:8022 tcp:8022`.
- Persistence: VM disk, images, volumes and containers started with
  `--restart unless-stopped` survive VM/phone restarts; tmux sessions do not.
  The VM is NAT-tethered (`10.x`, changes per boot): host access is USB
  `adb forward` only.

Do not trust the list — check it live. Run this once per shell; `KEY`, `vm`
and `ADB_BIN` stay defined for the rest of the doc.

```bash
cd /path/to/pixner          # repo root on the host
KEY="$HOME/.ssh/id_ed25519_pixel"
[ -f "$KEY" ] || KEY="$HOME/.ssh/id_ed25519_pixel6"   # this Mac actually uses the _pixel6 key
[ -f "$KEY" ] || echo "ERROR: no key at $KEY - set KEY to the host private key paired with the VM"
ADB_BIN="$(bash scripts/find-adb.sh)"
bash scripts/host-check.sh          # adb present, one authorized device, owner profile, battery
python3 scripts/pixner.py doctor    # redacted snapshot (serials omitted, includes forwards)
"$ADB_BIN" forward --remove tcp:8022 >/dev/null 2>&1 || true
"$ADB_BIN" forward tcp:8022 tcp:8022
vm() { ssh -p 8022 -i "$KEY" -o IdentitiesOnly=yes droid@127.0.0.1 "$@"; }
vm 'uname -m; free -m | head -2; nproc; df -h /; docker --version; docker compose version; tmux -V'
```

Expect `aarch64`, `Mem:` total around 3900 MB, `Docker version 29.x`,
`Docker Compose version v2.x`, `tmux 3.5a`. Scripts in `scripts/` take
`SSH_KEY="$KEY"` if your key has another name.

Do not record the device serial anywhere (`host-check.sh` and `doctor` redact
it). If the preflight fails, stop here and fix the link via
[`../AGENTS.md`](../AGENTS.md) Phase 5 / `scripts/verify.sh` — nothing below
will work without it.

### Fast path — `pixner.py deploy`

```bash
python3 scripts/pixner.py deploy --dir <app-path-on-host> --port <vm_port> \
  [--name <app>] [--container-port <container_port>]
```

`deploy` does the mechanical part of sections 3–7 for you:

- spools the directory to a private temp tar on the host (never buffered in
  memory) and streams it over SSH into a NEW staging directory
  `~/apps/.staging-<name>-<token>`; the tar excludes `._*` (AppleDouble),
  `.git`, `.env` and `.env.*`. It verifies the uploaded archive's **sha256**
  against the local file, extracts in staging, then verifies the **sha256** of
  the Compose file / `Dockerfile` there against the host;
- when a local `.env` exists, requires the app's `.dockerignore` to exclude
  both `.env` and `.env.*` (refuses to build otherwise), transfers `.env`
  into **staging** with scp, then `chmod 600`s it and verifies the mode with
  `stat` before building — its **contents are never read or printed** and the
  mode carries into `~/apps/<name>` when the directory is moved (if absent,
  nothing is invented; you get the exact scp line);
- builds **in staging**, so a failed build leaves the running deployment
  untouched (the error says so and staging is cleaned; a timed-out build keeps
  staging and says where it is). Compose runs `docker compose -p <name> build`
  (project name pinned so container/network names stay stable) and later
  `docker compose -p <name> up -d --no-build`; a bare Dockerfile builds the
  version tag `pixner/<name>:<token>` and later runs `docker run -d --restart
  unless-stopped -p <port>:<container-port>` (`--container-port` is required
  then; `--name` defaults to the directory basename);
- swaps: the current `~/apps/<name>` is moved aside to
  `~/apps/<name>.prev-<timestamp>` (older `.prev-*` dirs are pruned, the
  newest is kept), staging is moved to `~/apps/<name>`, and the container is
  started from the new dir;
- adds `adb forward tcp:<port> tcp:<port>`, then attempts the Terminal
  **Port control** entry via uiautomator (best-effort; `--skip-port-control-ui`
  prints the owner steps instead);
- health-checks the app with `curl` **inside the VM** (retries ~20 s) and from
  **the host** (retries ~30 s), and prints the exact next-step commands:
  `rollback: python3 scripts/pixner.py rollback --name <name>` only when a
  `.prev-*` version now exists after this deploy, and
  `remove: python3 scripts/pixner.py remove --name <name>` always.

`rollback --name <name>` restores the newest `~/apps/<name>.prev-<timestamp>`
(current dir moves aside to a newer `.prev-*` rather than being deleted) and
restarts the container from it; with no previous version it fails with
`no previous version to roll back to`. `remove --name <name>` is the old
stop/remove-only action, named honestly: it stops and removes the containers
(`docker compose down`, or `docker rm -f` + `docker rmi` for the app's
images) and leaves `~/apps/<name>`, its `.prev-*` dirs and `.env` in place.

It exits `0` when both curls answer, `2` when the app answers in the VM but the
host cannot reach it (add the Port control entry, then curl again or rerun),
and `1` on failure. `--dir` must contain a Compose file or a Dockerfile.

The manual steps below remain the reference and the fallback — use them when
`deploy` stops, when you want to inspect each stage by hand, or before
declaring done (§7).

## 2. Access chain and preflight

```
phone (Guest foreground, Terminal open, VM running)
  └─ Terminal "Port control" publishes 8022 (and any <vm_port> the owner adds) on the phone's loopback
      └─ host: adb forward tcp:8022 tcp:8022   (and later tcp:<vm_port>)
          └─ ssh -p 8022 -i "$KEY" -o IdentitiesOnly=yes droid@127.0.0.1
```

If the phone is not ready (fresh reboot, SSH refused/closed), **you cannot tap
the phone**. Ask the owner to, in order:

1. Unlock the **owner** profile first after a reboot or power loss (file-based encryption needs it).
2. Switch to the **Guest** profile with the Quick Settings tile.
3. Open the **Terminal** app and wait for the `droid@...:~$` prompt.

Only if the Terminal icon is missing/not pinned in Guest (owner agrees) you
may launch it over adb, then wait for the owner's prompt:

```bash
"$ADB_BIN" shell am start --user <guest_id> \
  -n com.android.virtualization.terminal/.new2.ui.MainActivity
```

**Never** tap or suggest "Remove guest" / `pm remove-user`. If `scripts/verify.sh`
does not end in `verify: ALL CHECKS PASSED`, treat the phone as not set up:
follow [`../AGENTS.md`](../AGENTS.md) Phases 5, 6 and 8 before deploying.

## 3. Get code onto the VM (SSH only)

Everything goes over SSH into `~/` on the VM. Never `adb push` to
`/sdcard` — that area does not appear in the VM's `/mnt/shared/Download`.

Pick a working directory `~/<app>` inside the VM. Three routes:

**(a) Clone/pull inside the VM** (public repos):

```bash
vm 'command -v git >/dev/null || sudo apt-get install -y git'
vm 'git clone <repo-url> ~/<app>'
# later updates:
vm 'cd ~/<app> && git pull --ff-only'
```

**(b) rsync from the host** (recommended for a local work tree; also works for
private code without storing repo credentials in the VM):

```bash
rsync -avz --delete \
  -e "ssh -p 8022 -i $KEY -o IdentitiesOnly=yes" \
  --exclude .git --exclude node_modules --exclude .venv --exclude __pycache__ \
  --exclude .env --exclude '*.log' --exclude dist --exclude build \
  <app-path-on-host>/ droid@127.0.0.1:~/<app>/
```

**(c) scp / tar fallback:**

```bash
tar -C <app-path-on-host> -czf - --exclude .git --exclude node_modules --exclude .env . \
  | vm 'mkdir -p ~/<app> && tar -C ~/<app> -xzf -'
# single file:
scp -P 8022 -i "$KEY" -o IdentitiesOnly=yes <file> droid@127.0.0.1:~/<app>/
```

**Secrets (`.env`):**

```bash
scp -P 8022 -i "$KEY" -o IdentitiesOnly=yes <app-path-on-host>/.env droid@127.0.0.1:~/<app>/.env
vm 'chmod 600 ~/<app>/.env && stat -c %a ~/<app>/.env'   # must print 600
```

- `.env` travels only over SSH/SCP to the VM home, mode `600` (verify with
  `stat -c %a` → `600`), owned by `droid`. `pixner.py deploy` does the same in
  its staging dir before the swap and aborts if the mode is not `600`.
- Never commit it, never `COPY .env` into the image, never pass secrets as
  build args (`ARG`/`--build-arg` end up in image history).
- Prefer runtime injection: `docker run --env-file ~/<app>/.env` (the bare
  Dockerfile path of `pixner.py deploy` passes `--env-file` when `.env` exists)
  or Compose `env_file:`.
- Put **both** `.env` and `.env.*` in `.dockerignore` — the build context must
  not receive any dotenv variant. `pixner.py deploy` refuses to build when a
  local `.env` exists and `.dockerignore` does not effectively exclude both
  (including any `!` negation that re-includes them).
- In logs and your report print variable **names** only, never values.

## 4. Build for arm64 — natively on the phone

The build runs on the phone's own aarch64 kernel. Base images **must** ship a
`linux/arm64` manifest; amd64-only images build (or fail) and then die at
runtime.

Check every base image before building:

```bash
vm 'docker buildx imagetools inspect <base-image> | grep -i -A3 platform'
# fallback if buildx is unavailable:
vm 'docker manifest inspect <base-image> | grep -i architecture'
```

Expect `linux/arm64` (multi-arch tags like `nginx:alpine`, `debian:trixie-slim`,
`python:3.12-slim`, `node:22-alpine` are fine). If only `amd64` is listed,
switch to an arm64-capable base (official `arm64v8/*` image or a multi-arch
image). Wrong-arch symptom at runtime: `exec /path: exec format error` in
`docker logs`.

Dockerfile hygiene for a 4 GB VM:

- Multi-stage: toolchain/deps in the build stage, slim runtime stage.
- Pin base tags (not `latest`) and keep the runtime image small.
- `.dockerignore` next to the Dockerfile keeps the build context tiny:
  `.git`, `.env`, `node_modules`, `.venv`, `__pycache__`, `dist`, `build`, `*.log`.

Build (one build at a time — the VM has ~4 GB RAM and ~4 cores):

```bash
vm 'cd ~/<app> && docker build -t <app>:<version> -t <app>:latest . && docker images <app>'
```

Record the `SIZE` column in your report. Compose equivalent: the
`build:` block in section 5 plus `vm 'cd ~/<app> && docker compose build'`.

## 5. Run it

First look at what already runs on the phone, and pick a free `<vm_port>`:

```bash
vm 'ss -tln; docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"'
```

Expect sshd on 8022 and `pixel-hello` on 8023. Port rules: **≥1024** (Terminal
Port control rejects below 1024), 8022 is SSH, 8023 is `pixel-hello`, so use
8024, 8025, … and leave both existing services alone.

**Pattern A — plain `docker run`:**

```bash
vm 'docker rm -f <app> 2>/dev/null; docker run -d --name <app> --restart unless-stopped \
  -p <vm_port>:<container_port> \
  --env-file ~/<app>/.env \
  -v <app>_data:/data \
  <app>:<version>'
```

Drop `--env-file` if the app needs no secrets, drop `-v` if it is stateless.

**Pattern B — Compose service**, modelled on
[`../examples/hello-service/docker-compose.yml`](../examples/hello-service/docker-compose.yml):

```yaml
services:
  <app>:
    build:
      context: .
      dockerfile: Dockerfile
    image: <app>:latest
    container_name: <app>
    restart: unless-stopped
    ports:
      - "<vm_port>:<container_port>"
    env_file:
      - .env
    volumes:
      - <app>_data:/data

volumes:
  <app>_data:
```

```bash
vm 'cd ~/<app> && docker compose up -d --build && docker compose ps'
```

**Bind-address note.** Bind on all VM interfaces (`<vm_port>:<container_port>`,
no `127.0.0.1:` prefix) — that is the proven host-reachable path (`pixel-hello`
on 8023, and the 2026-12-26 proof). A loopback-only bind (`127.0.0.1:<vm_port>`)
answers in-VM curls but the Terminal forwarder reaches the VM over `eth0`, so
host curls through Port control fail. All-interface binds are still unreachable
from the LAN: the only way in is USB `adb forward` + Port control.

**Volumes.** Named volumes live on the VM disk and survive container recreation
and VM restarts. `docker compose down -v`, `docker volume rm`,
`docker system prune --volumes` **destroy the data**. Back up before any
destructive operation:

```bash
vm 'docker run --rm -v <app>_data:/from:ro -v ~/backups:/to alpine \
  tar -C /from -czf /to/<app>-data-$(date +%F).tgz .'
```

## 6. Expose to the host (owner tap required)

You cannot add Port control entries. Ask the owner to do this on the phone:

> Guest profile → Terminal app → gear (Settings) → Security → **Port control**
> → add port **`<vm_port>`** (this is the same page that lists 8022).

Then, on the host:

```bash
"$ADB_BIN" forward tcp:<vm_port> tcp:<vm_port>
"$ADB_BIN" forward --list
curl -sS -m 5 http://127.0.0.1:<vm_port>/ | head -5
```

Expect your app's response. If the owner has not added the entry yet, the curl
fails even though the adb forward is active — wait for confirmation.

- Forwards vanish on `adb` server restart, replug, and reboot: re-add
  `"$ADB_BIN" forward tcp:<vm_port> tcp:<vm_port>` after each.
- Remove one with `"$ADB_BIN" forward --remove tcp:<vm_port>`.
- There is no LAN reachability: the VM's `10.x` address changes every boot.
  Tailscale inside the VM is the documented but **optional, non-baseline**
  route; read [`../SECURITY.md`](../SECURITY.md) and get the owner's explicit
  decision before proposing it.

## 7. Verify — definition of done

Run each and paste its output into the report:

```bash
vm 'docker inspect -f "{{.Name}} status={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}} {{.State.OOMKilled}}" <app>'
vm 'docker ps --filter name=<app> --format "{{.Names}} {{.Status}} {{.Ports}}"'
vm 'docker logs --tail 30 <app>'                          # no tracebacks, no secret values
vm 'curl -sS -m 5 http://127.0.0.1:<vm_port>/ | head -5'  # inside the VM
curl -sS -m 5 http://127.0.0.1:<vm_port>/ | head -5       # on the host, after section 6
vm 'docker restart <app> && sleep 3 && curl -sS -m 5 http://127.0.0.1:<vm_port>/ | head -5'
vm 'docker stats --no-stream; df -h /; docker system df'
```

Checklist — done only when every box has evidence:

- [ ] §1 preflight passed: `aarch64`, ~3900 MB RAM, Docker CE 29.x, Compose v2 — output pasted
- [ ] Build succeeded; image tagged `<app>:<version>` and `<app>:latest`; size recorded
- [ ] `docker ps` shows `Up`; `restart=unless-stopped`; `OOMKilled false`
- [ ] Logs clean, no secret values
- [ ] In-VM curl returns the expected body
- [ ] Owner added Port control `<vm_port>`; host forward listed; host curl returns the expected body
- [ ] Persistence: after `docker restart <app>` (adjust the sleep for slow apps) in-VM curl answers again. Optional and owner-assisted: Terminal force-stop/relaunch → VM reboot → container back `Up` and answering
- [ ] Resource note pasted: `docker stats --no-stream`, `df -h /`, `docker system df`

Report the app, image tag + size, `<vm_port>`, and each command's output (serials
and secret values redacted).

## 8. Update, roll back, clean up

**Update** — push new code (`git pull` or rsync from section 3), bump the tag,
rebuild, replace:

```bash
vm 'cd ~/<app> && docker build -t <app>:<new-version> -t <app>:latest .'
# Compose:
vm 'cd ~/<app> && docker compose up -d --build'
# plain docker run: remove and re-run Pattern A with <app>:<new-version>
```

Re-run section 7 after every update.

**Roll back** — with the fast path, `python3 scripts/pixner.py rollback
--name <app>` swaps the newest `~/apps/<app>.prev-*` back, keeps the version
you left at a newer `.prev-*`, and restarts it (see section 1's fast path).
By hand: the previous tagged image is still on disk — replace the running
container with `<app>:<old-version>` (Pattern A) or set `image:` back and
`docker compose up -d`, then re-verify. Keep at least one previous tag until
the new version has survived a restart test. To stop an app without rolling
back, `python3 scripts/pixner.py remove --name <app>` only removes the
containers.

**Cleanup** — only harmless leftovers:

```bash
vm 'docker image prune -f; docker builder prune -f; docker system df'
```

A large reclaimable build cache (e.g. ~2.3 GB) is harmless to leave while disk
headroom remains; pruning is optional, not required for a healthy deploy.

Never run `docker volume prune`, `docker system prune -a --volumes`,
`docker compose down -v`, or anything that stops/removes `pixel-hello` or
another app's container or volume.

## 9. Troubleshooting

| Signature | Likely cause | Fix |
|---|---|---|
| `permission denied ... docker.sock` | SSH session started before `droid` was added to `docker` group | open a new SSH session (or `newgrp docker`); do not `sudo docker` as a habit |
| `Cannot connect to the Docker daemon` | `docker.service` not running | `vm 'sudo systemctl enable --now docker; systemctl status --no-pager docker'`; check `journalctl -u docker -n 50 --no-pager` |
| `exec /...: exec format error` | base image is amd64-only | use an image with a `linux/arm64` manifest (`docker buildx imagetools inspect <base-image>`), rebuild |
| `exec format error` from a Go binary you built `CGO_ENABLED=0` for arm64 | purego / glibc-dynamic binaries: the binary is arm64 but its shipped `.so` (or the purego path) links against glibc, and Alpine/musl has none | pick base by **linkage**, not language: check the `.so`/binary's glibc version (`strings`/`readelf -V`) and use a glibc base such as `bookworm` — observed with a Turso arm64 `.so` needing glibc 2.36 against a ≥2.35 requirement. `CGO_ENABLED=0` removes libc *links* from the Go binary, not from libraries it dlopens |
| Rare single-request stalls (3.9–10.4 s) clustered at rate transitions, coinciding with ~30 s sync/pull completion; throughput unaffected | **suspected (unproven)**: lock/wait between the sync goroutine's long-poll Pull and reads on the shared handle. DNS, TCP and VM-wide stalls were ruled out by measurement | next step is timing instrumentation on the API side (timestamps around handle acquisition, sync start/end, request read), not base-image or network changes; do not state the cause as fact until then |
| `._*` AppleDouble files / stray metadata in tar-over-SSH uploads from macOS | macOS `tar`/`rsync` can carry `._*` resource-fork siblings | strip `._*` on the VM after transfer and verify `sha256sum` for Dockerfile-critical files (binary, `.so`, `.env`) before building |
| tmux pane blank while a test runs | monitor scripts that write only to files look hung | tee progress to the pane as well (files unchanged) and/or open a separate read-only watch pane; **viewing must never affect the run** |
| Host shell reports timeout / kills your poll after ~600 s | Mac-side command timeout; only the polling command dies | keep long tests VM-resident in `tmux`; poll with short, separate commands; the VM run is unaffected |
| Harness shows a counter stuck at 0 while the operation actually succeeds | cosmetic counter bug (retry path works) | trust logs/evidence over the one counter; sanity-check clocks |
| Timestamps in harness output read 1970 | epoch-derived bucket wall clock vs relative offset | trust relative offsets as authoritative; check the clock source before blaming the API |
| `port is already allocated` / bind error | `<vm_port>` already used (8022 sshd, 8023 pixel-hello) | pick another port ≥1024; check `vm 'ss -tln; docker ps'` |
| Container restarts, `OOMKilled true` | VM has ~4 GB RAM; build/deps or app too hungry | check `vm 'docker inspect -f "{{.State.OOMKilled}}" <app>'` and `vm 'sudo journalctl -k -n 30 --no-pager'`; lower app memory, build one at a time, trim image, free space (`docker system df`) |
| `no space left on device` | VM disk filled by images/build cache | `vm 'df -h /; docker system df'`; `docker builder prune -f`, `docker image prune -f`; never prune volumes |
| curl works in VM, fails on host | missing Port control entry or no adb forward | owner adds `<vm_port>` in Port control; `"$ADB_BIN" forward tcp:<vm_port> tcp:<vm_port>`; also check the loopback-bind caveat in section 5 |
| `Connection closed` / `Connection refused` on SSH | Terminal/VM not running, Port control 8022 off, or forward missing | owner: unlock owner → switch to Guest → open Terminal; redo `adb forward tcp:8022 tcp:8022`; `scripts/verify.sh` |
| `REMOTE HOST IDENTIFICATION HAS CHANGED!` | fresh VM, new host key, stale `known_hosts` entry | `ssh-keygen -R '[127.0.0.1]:8022'` on the host, reconnect; never disable host-key checking globally |
| Build context huge / uploads slowly | no `.dockerignore`; `.git`, `node_modules`, data dirs sent to the daemon | add `.dockerignore` (section 4), rebuild |
| `docker build` killed / VM sluggish | two builds or a heavy app at once on 4 GB | wait, build serially, stop non-essential containers you started (not `pixel-hello`), prune builder cache |

## 10. Guardrails

- Never tap, instruct, or imply "Remove guest", `pm remove-user` or `pm clear`. The Guest profile is the server.
- Never record the device serial in the repo/report; never put keys, `.env` contents, tokens or screenshots in the repo or a report.
- Never expose a port beyond the USB `adb forward` + Port control path without the owner's explicit decision (no LAN/Tailscale changes on your own).
- No `--privileged`, no mounting `/var/run/docker.sock` into a container unless the owner explicitly asks.
- Never `pkill -f` / `killall` inside the VM — it can match your own SSH command. Find the pid (`ss -ltnp`, `docker top`) and kill that pid.
- The 80% charge limit is per-user and already set: `scripts/set-charge-limit.sh` writes `adaptive_charging_enabled=0` then `charge_optimization_mode=1` for **both** user 0 (owner) and the Guest profile, and the foreground/Guest user's copy is the operative one. Do not touch `settings put`, `set-charge-limit.sh`, or battery state. Phone stays plugged in; screen and Keep awake are the owner's Terminal settings.
- Do not modify `scripts/`, `AGENTS.md`, `docs/runbook.md`, or other apps' containers/volumes. Do not commit or push unless the owner asks.

## 11. Worked proof (2026-12-26)

This flow was exercised end-to-end on the baseline phone that day: the pre-existing
`pixel-hello` on VM port 8023 was still serving from the host; `docker run --rm
hello-world` passed; `alpine` was pulled and confirmed to run natively on
arm64; a throwaway nginx container was started on VM port 8024, answered a
`curl` from inside the VM, and was then removed — `pixel-hello` untouched. The
doc above generalises exactly those steps; treat this as evidence that the
path works, not as a script to replay.

### Real API run (2026-12-26–27)

A second, larger exercise: a real Go API deployed on the same baseline (host
observed `scryer-api-pixel` up 41h, healthy, on VM 8024; `pixel-hello` untouched).
Treat these as observed behaviour of this phone, not as guarantees for your app.

**What ran**

| Piece | Setup |
|---|---|
| API container | Go API, `scryer-api-pixel` (199 MB image built **natively arm64**), `--restart unless-stopped`, read-only rootfs, log rotation 10 MB × 3, VM 8024 → 8080 |
| Data | named volume with a TursoDB embedded replica (19 MB on disk); `.env` mode 600, read-only token, never printed |
| Load generator | ephemeral `python:3.12-alpine` container per phase, joined to the API's Docker network; stdlib-only open-loop client (keepalive, 35 s timeout, absolute slot schedule, no backfill) |
| Monitors | tmux, writing JSONL every 30 s (health) / 60 s (stats + `df`); Mac-side read-only battery/thermal snapshots at phase boundaries only |

**Turso gate on hardware.** First boot pulled 182 KB from the Turso cloud
(Sydney): `pull_failures 0`, file-backed replica healthy on VM storage. The
expected arm64 `statfs` problem did not materialise. All 5 regions served;
an invalid region returned `400`.

**Load results**

| Phase | Result |
|---|---|
| Calibration 10 rps × 30 s × 3 | 300/300 slots each; adb path +10 ms p50 vs in-VM |
| Rehearsal 5 rps | 4,563/4,563 slots, p95 22 ms |
| Capacity, hot mix up to 100 rps | all clean; at 100 rps p95 11 ms, CPU ~34% |
| Worst mix 25 rps | p95 ≤ 40 ms |
| 2h endurance | 8,604/8,604 slots (100%), 0 errors / timeouts / dropped slots; memory 11 → 17.8 MiB; VM load ≤ 0.75; disk 9% → 10% |
| Totals (~4.5 h) | ~49,500 requests, 0 HTTP errors, 0 timeouts, 0 dropped slots, 0 API restarts, no OOM; battery 25.1–26.2 °C, thermal status 0 |

**Idle soak.** 41h up, syncing ~every 30 s. Exactly one transient pull failure
(connection EOF), self-recovered on the next cycle; checkpoint failures 0.
`healthz` `stale:true` referred to the age of the latest *origin* data while
`last_successful_pull` stayed recent — check both fields and do not conflate
them: a stale-data flag is not a broken sync.

**Interpretation — and its limits**

- 100 rps is far from the ceiling. A knee around 250–300 rps is an **untested
  extrapolation**; do not quote it as measured.
- `adb` adds a fixed ~10–20 ms to the host-side path.
- Thermals were a non-event **because load was bursty by design**; a flat
  100 rps for 24h would be a different thermal test.
- Flat memory suggests no leak, but only a week-scale run with growing data
  proves it.
- Dataset caveat: the replica held only ~2 days of data (~16 rows/region-horizon,
  ~3 KB worst-case responses). Query shape was exercised; byte volume was **not**.

**Harness not committed.** The load-test harness and its artifacts were
intentionally left on the VM (`~/<api>/loadtest/`) and in the host session's
temp dir. Preserving them in a repo is a separate deliberate decision; do not
import them as part of a doc or app change.
