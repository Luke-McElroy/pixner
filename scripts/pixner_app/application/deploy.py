"""pixner_app.application.deploy — deploy / rollback / remove orchestration.

Extracted from scripts/pixner.py (Phase B code motion). Pure planners and
remote-script builders live in pixner_app.domain.deploy; this module runs the
use-case over the ports bundle passed in (deps). Imports connect + domain
(+ sibling application helpers) only.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from ..connect import (
    PRIVATE_FILE_MODE,
    SSH_PORT,
    SSH_TARGET,
    PixelError,
    UiStepError,
    _chmod_best_effort,
    now_iso,
    stamp,
)
from ..domain.deploy import (
    TAR_EXCLUDES,
    _normalize_ignore_pattern,
    _validate_app_name,
    bare_docker_build_script,
    bare_docker_run_script,
    bare_docker_script,
    check_env_dockerignore,
    compose_build_script,
    compose_project,
    compose_up_script,
    deploy_cleanup_cmd,
    deploy_env_chmod_cmd,
    deploy_extract_cmd,
    deploy_prev_name,
    deploy_stage_dir,
    deploy_staging_name,
    deploy_swap_cmd,
    deploy_tar_argv,
    deploy_token,
    deploy_upload_cmd,
    env_mode_from_stat,
    env_mode_ok,
    parse_digest,
    parse_prev_dirs,
    parse_swap_output,
    remove_script,
    rollback_plan,
    rollback_restart_script,
    rollback_swap_cmd,
    sha256_file,
)
from ..domain.policy import (
    profile_label,
    profile_mode_for_state,
    profile_switch_steps,
)
from . import device as _device
from . import setup as _setup
from . import terminal_ui as _tui

SCRIPTS = Path(__file__).resolve().parents[2]
REPO_ROOT = SCRIPTS.parent


def _host_http(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=5) as resp:
            return str(resp.status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except Exception:
        return None


def _in_vm_http(key, port, ssh):
    proc = ssh.ssh_exec(key, 'curl -sS -m 5 -o /dev/null -w "%%{http_code}" http://127.0.0.1:%d/ || true' % port, timeout=20)
    match = re.search(r"(\d{3})\s*$", proc.stdout or "")
    return match.group(1) if match else None


def _deploy_guest_id(adb, state=None, deps=None):
    if state is None:
        if deps is None:
            state = {}
        else:
            try:
                state = deps.state.load_state()
            except PixelError:
                state = {}
    gid = (state or {}).get("guest_id")
    if gid is not None:
        try:
            return int(gid)
        except (TypeError, ValueError):
            pass
    env_gid = (os.environ.get("GUEST_ID") or "").strip()
    if env_gid.isdigit():
        return int(env_gid)
    if adb is None:
        return None
    users = _device.fetch_users(adb)
    guests = [uid for uid, rec in users.items() if rec.get("is_guest")]
    return guests[0] if len(guests) == 1 else None


def deploy_target_for(state, adb=None, deps=None):
    """Derive (profile, target_user) for deploy from state profile_mode/guest_id."""
    profile = profile_mode_for_state(state)
    if profile == "owner":
        return profile, 0
    return profile, _deploy_guest_id(adb, state, deps=deps)


def spool_deploy_tar(src, dest=None):
    """Tar src into a private (0600) temp FILE; return (path, sha256).

    The archive is never held in memory: tar writes the file, and the upload
    streams that file over ssh stdin. The caller deletes it (finally).
    """
    if dest is None:
        fd, dest = tempfile.mkstemp(prefix="pixner-deploy-", suffix=".tar.gz")
        os.close(fd)
    dest = Path(dest)
    _chmod_best_effort(dest, PRIVATE_FILE_MODE)
    tar_env = os.environ.copy()
    tar_env["COPYFILE_DISABLE"] = "1"
    with open(dest, "wb") as fh:
        proc = subprocess.run(deploy_tar_argv(src), stdout=fh, stderr=subprocess.PIPE,
                              timeout=180, env=tar_env)
    _chmod_best_effort(dest, PRIVATE_FILE_MODE)
    if proc.returncode != 0 or dest.stat().st_size == 0:
        tail = (proc.stderr or b"").decode("utf-8", "replace")[-200:]
        raise PixelError("tar failed: %s" % tail)
    return dest, sha256_file(dest)


def _validate_deploy_args(args):
    """Local-only validation (no device/ssh access), so bad input fails fast."""
    src = Path(os.path.expanduser(args.dir)).resolve()
    if not src.is_dir():
        raise PixelError("--dir %s is not a directory" % src)
    compose = None
    for candidate in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        if (src / candidate).is_file():
            compose = candidate
            break
    has_dockerfile = (src / "Dockerfile").is_file()
    if not compose and not has_dockerfile:
        raise PixelError("--dir %s has neither docker-compose.yml nor Dockerfile" % src)
    check_files = ([compose] if compose else []) + (["Dockerfile"] if has_dockerfile else [])
    port = int(args.port)
    if not (1024 <= port <= 65535):
        raise PixelError("--port %d invalid: Terminal Port control rejects ports below 1024 (and >65535)" % port)
    env_problem = check_env_dockerignore(src, (src / ".env").is_file())
    if env_problem:
        raise PixelError(env_problem)
    if not compose and args.container_port is None:
        raise PixelError("no docker-compose.yml in --dir: --container-port is required to publish <port>:<container-port>")
    cport = int(args.container_port) if args.container_port is not None else None
    if cport is not None and not (1 <= cport <= 65535):
        raise PixelError("--container-port %d out of range" % cport)
    name = args.name or src.name
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,40}", name):
        raise PixelError("deploy name %r invalid: use lowercase letters, digits, '_', '.', '-' (max 41 chars)" % name)
    return src, compose, check_files, port, cport, name


def _app_preflight(args, name, verb, rerun, deps):
    """Shared preflight for deploy/rollback/remove.

    Returns (key, state, profile, target, adb), or None after printing OWNER
    ACTION steps when the phone is in the wrong foreground profile (the caller
    returns exit 2). Raises PixelError for hard failures.
    """
    adb = deps.adb.Adb(deps.adb.find_adb())
    states, _rc, _err = adb.devices()
    if states != ["device"]:
        raise PixelError("%s preflight: need exactly one adb device in state 'device' (count=%d states=%s); plug in/unlock the phone and rerun" % (
            verb, len(states), ",".join(states) or "none"))
    try:
        state = deps.state.load_state()
    except PixelError:
        state = deps.state.new_state()
    profile, target = deploy_target_for(state, adb, deps=deps)
    if target is None:
        raise PixelError(
            "%s preflight: could not determine the target user (no state guest_id, no GUEST_ID, no single Guest profile); "
            "run setup or pass GUEST_ID=<n>" % verb
        )
    fg_ok, fg_detail = _device.require_foreground_user(adb, target)
    if not fg_ok:
        ctx = _setup.Ctx(args, state, profile, ports=deps)
        _setup.print_manual(ctx, "%s-foreground" % verb, fg_detail,
                     profile_switch_steps(profile) + ["Then rerun: " + rerun],
                     rerun=rerun)
        return None
    key = deps.ssh.resolve_key_path(state)
    if not os.path.isfile(key):
        raise PixelError("%s preflight: ssh key %s not found — run setup first (python3 scripts/pixner.py setup --profile %s)" % (verb, key, profile))
    if not adb.ensure_forward(SSH_PORT):
        raise PixelError("%s preflight: adb forward tcp:%d failed (stale forward? adb forward --remove tcp:%d)" % (verb, SSH_PORT, SSH_PORT))
    ok, detail = deps.ssh.ssh_probe(key)
    if not ok:
        raise PixelError("%s preflight: SSH failed (%s); open Terminal in the %s, confirm Port control 8022, then rerun (or run verify)" % (verb, detail, profile_label(profile)))
    return key, state, profile, target, adb


def _deploy_cleanup_staging(key, staging, deps):
    """Best-effort remove of a staging dir (never touches the live app dir)."""
    try:
        deps.ssh.ssh_exec(key, deploy_cleanup_cmd(staging), timeout=30)
    except PixelError:
        pass


def _deploy_locked(args, deps):
    src, compose, check_files, port, cport, name = _validate_deploy_args(args)

    deploy_rerun = "python3 scripts/pixner.py deploy --dir %s --port %d" % (args.dir, args.port)
    pre = _app_preflight(args, name, "deploy", deploy_rerun, deps)
    if pre is None:
        return 2
    key, state, profile, target, adb = pre

    token = deploy_token()
    staging = deploy_staging_name(name, token)
    stage_dir = deploy_stage_dir(name, token)
    live_remote = "~/apps/%s" % name
    live_dir = "$HOME/apps/%s" % name
    ts = stamp()
    local_env = src / ".env"
    has_env = local_env.is_file()
    job = "deploy-" + name
    tar_path = None
    staging_pending = True
    moved = False
    prev_kept = None
    image = None
    project = None
    mode = None

    def fail_staging(message):
        nonlocal staging_pending
        _deploy_cleanup_staging(key, staging, deps)
        staging_pending = False
        raise PixelError(message)

    try:
        # 1. spool the source tree to a private temp FILE (never held in RAM)
        tar_path, local_digest = spool_deploy_tar(src)

        # 2. stream the tar from that file into a NEW staging dir; verify sha256
        deps.ssh.ssh_exec(key, "true", timeout=20)  # primes known_hosts (host-key mismatch fails closed)
        up = deps.ssh.ssh_stream_file(key, deploy_upload_cmd(staging), tar_path, timeout=300)
        up_err = (up.stderr or b"").decode("utf-8", "replace").strip()[-200:]
        if up.returncode != 0:
            fail_staging(
                "uploading the source tree to staging failed: %s — the current deployment at %s was not touched; staging cleaned"
                % (up_err, live_remote))
        remote_digest = parse_digest((up.stdout or b"").decode("utf-8", "replace"))
        if remote_digest != local_digest:
            fail_staging(
                "sha256 mismatch for the uploaded archive (local %s, remote %s) — the current deployment at %s was not touched; staging cleaned"
                % (local_digest[:12], (remote_digest or "missing")[:12], live_remote))
        deps.log("deploy: uploaded tar to staging %s; sha256 verified (%s...)" % (staging, local_digest[:12]))

        # 3. extract in staging and verify the build files there
        ex = deps.ssh.ssh_exec(key, deploy_extract_cmd(staging), timeout=240)
        if ex.returncode != 0:
            fail_staging(
                "extracting the source tree in staging failed: %s — the current deployment at %s was not touched; staging cleaned"
                % ((ex.stderr or "").strip()[-200:], live_remote))
        local_hashes = {f: sha256_file(src / f) for f in check_files}
        remote = deps.ssh.ssh_exec(key, 'cd "%s" && sha256sum %s' % (stage_dir, " ".join(shlex.quote(f) for f in check_files)), timeout=30)
        if remote.returncode != 0:
            fail_staging(
                "remote sha256sum in staging failed: %s — the current deployment at %s was not touched; staging cleaned"
                % ((remote.stderr or "").strip()[-200:], live_remote))
        remote_hashes = {}
        for line in (remote.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                remote_hashes[parts[1].lstrip("*")] = parts[0]
        for fname, digest in local_hashes.items():
            if remote_hashes.get(fname) != digest:
                fail_staging(
                    "sha256 mismatch for %s in staging (local %s, remote %s) — the current deployment at %s was not touched; staging cleaned"
                    % (fname, digest[:12], (remote_hashes.get(fname) or "missing")[:12], live_remote))

        # 4. .env: copy into staging, chmod 600 + verify there (mode carries on mv)
        if has_env:
            if not deps.ssh.scp_to(key, local_env, "%s/.env" % stage_dir):
                fail_staging(
                    "could not copy .env to the VM staging dir (its values were never read or printed) — the current deployment at %s was not touched; staging cleaned"
                    % live_remote)
            mode_proc = deps.ssh.ssh_exec(key, deploy_env_chmod_cmd(name, stage_dir), timeout=30)
            if not env_mode_ok(mode_proc.returncode, mode_proc.stdout):
                fail_staging(
                    "could not set/verify .env permissions in staging (expected mode 600, chmod+stat exit %s, got %r); "
                    "refusing to continue — its values were never read or printed; the current deployment at %s was not touched; staging cleaned"
                    % (mode_proc.returncode, env_mode_from_stat(mode_proc.stdout) or "no mode output", live_remote))
            deps.log("deploy: transferred .env to staging and verified mode 600 (contents not inspected/printed)")
            env_note = "transferred .env to staging, mode 600 verified there (carried into ~/apps/%s; values not inspected)" % name
        else:
            env_note = "no .env in source dir; no env values invented"
            print("deploy: no .env found in %s — nothing was invented on the VM." % src)
            if (src / ".env.example").is_file():
                print("  If the app needs values, create %s from .env.example on the host, fill it in, then:" % local_env)
            else:
                print("  If the app needs values, create %s on the host, then:" % local_env)
            print("  scp -P %d -i %s %s droid@127.0.0.1:%s/.env" % (SSH_PORT, key, local_env, live_remote))

        # 5. build in staging: a failure here leaves the current deployment untouched
        if compose:
            mode = "compose"
            project = compose_project(name)
            build_script = compose_build_script(project, stage_dir)
            build_label = "docker compose -p %s build" % project
        else:
            mode = "dockerfile"
            image = "pixner/%s:%s" % (name, token)
            build_script = bare_docker_build_script(image, stage_dir)
            build_label = "docker build -t %s" % image
        res = deps.ssh.remote_long_run(
            key, job, build_script, timeout=_setup.DEPLOY_TIMEOUT,
            progress=deps.ssh.heartbeat_progress(deps.ssh.deploy_label(name), log_fn=deps.log),
        )
        tail = (res.get("log") or "").strip()
        deps.log("deploy: %s (staging) output (tail):\n%s" % (build_label, "\n".join(tail.splitlines()[-20:])))
        if res.get("timed_out"):
            staging_pending = False  # left in place: the remote job may still be writing
            raise PixelError(
                deps.ssh.remote_timeout_error(res, build_label, job, _setup.DEPLOY_TIMEOUT, key)
                + " Staging dir ~/apps/%s was left in place (the build may still be running); the current deployment at %s was not touched."
                % (staging, live_remote))
        if res.get("rc") != 0:
            fail_staging(
                "%s failed in staging (exit %s): %s — the current deployment at %s was not touched; staging cleaned"
                % (build_label, res.get("rc"), tail[-300:], live_remote))

        # 6. swap: current -> .prev-<ts>, staging -> live (moves inside ~/apps)
        swap = deps.ssh.ssh_exec(key, deploy_swap_cmd(name, staging, ts), timeout=60)
        if swap.returncode != 0:
            raise PixelError(
                "swap into %s failed: %s — inspect ~/apps on the VM (the previous dir, if moved, is ~/apps/%s)"
                % (live_remote, (swap.stderr or "").strip()[-200:], deploy_prev_name(name, ts)))
        moved, prev_kept = parse_swap_output(swap.stdout)
        if moved and not prev_kept:
            prev_kept = deploy_prev_name(name, ts)
        staging_pending = False  # staging was moved to the live dir

        # 7. start from the new dir (the image was already built in staging)
        if compose:
            start_script = compose_up_script(project, live_dir)
            started_note = "docker compose -p %s up -d --no-build" % project
        else:
            start_script = bare_docker_run_script(name, image, port, cport, has_env)
            started_note = "docker run -d --restart unless-stopped from %s" % image
        sres = deps.ssh.remote_long_run(
            key, job, start_script, timeout=_setup.DEPLOY_TIMEOUT,
            progress=deps.ssh.heartbeat_progress(deps.ssh.deploy_label(name), log_fn=deps.log),
        )
        stail = (sres.get("log") or "").strip()
        deps.log("deploy: %s output (tail):\n%s" % (started_note, "\n".join(stail.splitlines()[-20:])))
        rollback_hint = ""
        if moved:
            rollback_hint = " Previous version is at ~/apps/%s; roll back with: python3 scripts/pixner.py rollback --name %s" % (prev_kept, name)
        if sres.get("timed_out"):
            raise PixelError(deps.ssh.remote_timeout_error(sres, started_note, job, _setup.DEPLOY_TIMEOUT, key) + rollback_hint)
        if sres.get("rc") != 0:
            raise PixelError("starting from ~/apps/%s failed (exit %s): %s.%s" % (
                name, sres.get("rc"), stail[-300:], rollback_hint))
    finally:
        if tar_path is not None:
            try:
                os.unlink(str(tar_path))
            except OSError:
                pass
        if staging_pending:
            _deploy_cleanup_staging(key, staging, deps)

    # 8. adb forward for the app port
    if not adb.ensure_forward(port):
        raise PixelError("adb forward tcp:%d tcp:%d failed (stale forward? adb forward --remove tcp:%d)" % (port, port, port))

    # 9. Port control (best effort via ui-tap, otherwise exact owner steps)
    manual_port_steps = [
        "On the phone in the %s: Terminal app -> gear (Settings) -> Security -> Port control." % profile_label(profile),
        "Add port %d and make sure it is toggled ON (leave 8022 as is; ports below 1024 are rejected)." % port,
        "Then check from the host: curl -sS -m 5 http://127.0.0.1:%d/" % port,
    ]
    port_ui_note = ""
    if args.skip_port_control_ui:
        port_ui_note = "skipped (--skip-port-control-ui)"
    else:
        try:
            _tui._ensure_port(deps, adb.path, target, port)
            port_ui_note = "ok (saved Port control entry verified)"
        except (UiStepError, PixelError) as exc:
            port_ui_note = "UI flow did not complete: %s" % exc

    # 10. health: in-VM curl (retry up to 20s), then host curl (retry up to 30s)
    in_vm = None
    vm_deadline = time.time() + 20
    while True:
        in_vm = _in_vm_http(key, port, ssh=deps.ssh)
        if in_vm is not None or time.time() >= vm_deadline:
            break
        time.sleep(2)
    host_code = None
    deadline = time.time() + 30
    while True:
        host_code = _host_http(port)
        if host_code is not None or time.time() >= deadline:
            break
        time.sleep(2)

    evidence = [
        "deploy: name=%s dir=%s mode=%s port=%d%s" % (name, src.name, mode, port, (" container_port=%d" % cport) if cport is not None else ""),
        "deploy: staged in ~/apps/%s (tar uploaded, archive sha256 verified), extracted; sha256 verified for %s" % (staging, ", ".join(check_files)),
        "deploy: .env: %s" % env_note,
        "deploy: built: %s" % build_label,
        "deploy: swapped into ~/apps/%s%s" % (
            name, ("; previous version kept at ~/apps/%s" % prev_kept) if moved else " (first deploy; no previous version kept)"),
        "deploy: started (%s)" % started_note,
        "deploy: adb forward tcp:%d -> tcp:%d active" % (port, port),
        "deploy: port control: %s" % port_ui_note,
        "deploy: in-VM curl http://127.0.0.1:%d/ -> %s" % (port, in_vm or "no response"),
        "deploy: host curl http://127.0.0.1:%d/ -> %s" % (port, host_code or "no response"),
    ]
    if moved:
        evidence.append(
            "deploy: rollback: python3 scripts/pixner.py rollback --name %s (swaps back to the previous version now kept at ~/apps/%s)"
            % (name, prev_kept))
    else:
        evidence.append("deploy: no previous version yet — rollback becomes available after the next deploy")
    evidence.append(
        "deploy: remove: python3 scripts/pixner.py remove --name %s (stops/removes the containers; keeps ~/apps/%s and any .prev-* dir)"
        % (name, name))
    for line in evidence:
        deps.log(line)
        print(line, flush=True)

    state = deps.state.load_state()
    record = {
        "name": name,
        "port": port,
        "dir": src.name,
        "mode": mode,
        "container_port": cport,
        "image": image,
        "updated_at": now_iso(),
    }
    apps = dict(state.get("app_deploys") or {})
    entry = dict(apps.get(name) or {})
    old = entry.get("current")
    if old is None and (state.get("deploy") or {}).get("name") == name:
        old = dict(state["deploy"])
    entry["current"] = record
    if moved:
        entry["prev"] = dict(old) if old else {
            "name": name, "mode": mode, "port": port, "container_port": cport, "image": None,
        }
    else:
        entry["prev"] = None
    apps[name] = entry
    state["app_deploys"] = apps
    state["deploy"] = record
    deps.state.save_state(state)

    if in_vm is None:
        deps.log("deploy: FAILED — the app is not answering inside the VM (container exited? check: ssh -p %d -i %s %s 'docker ps -a; docker logs --tail 30 %s')" % (
            SSH_PORT, key, SSH_TARGET, name))
        return 1
    if host_code is None:
        print("", flush=True)
        _setup.print_manual(_setup.Ctx(args, state, profile, ports=deps), "deploy-port-control-%d" % port,
                     "port %d is serving inside the VM but not reachable from the host (Port control)" % port,
                     manual_port_steps,
                     rerun="python3 scripts/pixner.py deploy --dir %s --port %d  (or just curl http://127.0.0.1:%d/)" % (args.dir, port, port))
        return 2
    return 0


def _restart_note(name, plan):
    if plan["mode"] == "compose":
        return "docker compose -p %s up -d --no-build" % compose_project(name)
    return "docker run -d --restart unless-stopped from %s" % (plan.get("image") or ("pixner/%s" % name))


def _app_has_compose(key, name, ssh):
    probe = ('cd "$HOME/apps/%s" 2>/dev/null && '
             "for f in docker-compose.yml docker-compose.yaml compose.yml compose.yaml; do "
             '[ -f "$f" ] && { echo yes; exit 0; }; done; true' % name)
    proc = ssh.ssh_exec(key, probe, timeout=30)
    return "yes" in (proc.stdout or "")


def _rollback_locked(args, deps):
    name = _validate_app_name(args.name)
    rerun = "python3 scripts/pixner.py rollback --name %s" % name
    pre = _app_preflight(args, name, "rollback", rerun, deps)
    if pre is None:
        return 2
    key, state, profile, target, adb = pre

    listing = deps.ssh.ssh_exec(key, 'ls -1d "$HOME/apps/%s".prev-* 2>/dev/null || true' % name, timeout=30)
    prevs = parse_prev_dirs(listing.stdout, name)
    if not prevs:
        raise PixelError(
            "rollback: no previous version to roll back to for app %r (~/apps/%s.prev-* does not exist; deploy twice to create one)"
            % (name, name))
    prev_base = prevs[-1]
    ts = stamp()
    res = deps.ssh.ssh_exec(key, rollback_swap_cmd(name, prev_base, ts), timeout=60)
    if res.returncode == 3 or "no previous version to roll back to" in (res.stderr or ""):
        raise PixelError("rollback: no previous version to roll back to for app %r (it was already moved)" % name)
    if res.returncode != 0:
        raise PixelError("rollback: swapping ~/apps/%s back into ~/apps/%s failed: %s" % (
            prev_base, name, (res.stderr or "").strip()[-200:]))
    aside = deploy_prev_name(name, ts)
    aside_kept = "moved=1" in (res.stdout or "")
    if aside_kept:
        deps.log("rollback: restored ~/apps/%s -> ~/apps/%s; current kept at ~/apps/%s" % (prev_base, name, aside))
    else:
        deps.log("rollback: restored ~/apps/%s -> ~/apps/%s (no live dir existed to keep aside)" % (prev_base, name))

    has_compose = _app_has_compose(key, name, deps.ssh)
    env_proc = deps.ssh.ssh_exec(key, 'test -f "$HOME/apps/%s/.env" && echo yes || echo no' % name, timeout=20)
    has_env = "yes" in (env_proc.stdout or "")
    apps = dict(state.get("app_deploys") or {})
    entry = dict(apps.get(name) or {})
    cur_rec = entry.get("current")
    if cur_rec is None and (state.get("deploy") or {}).get("name") == name:
        cur_rec = dict(state["deploy"])
    prev_rec = entry.get("prev")
    plan = rollback_plan(prev_rec, cur_rec, has_compose, name)

    job = "deploy-" + name
    script = rollback_restart_script(name, plan, has_env)
    rres = deps.ssh.remote_long_run(
        key, job, script, timeout=_setup.DEPLOY_TIMEOUT,
        progress=deps.ssh.heartbeat_progress("rolling back %s" % name, log_fn=deps.log),
    )
    tail = (rres.get("log") or "").strip()
    deps.log("rollback: restart output (tail):\n" + "\n".join(tail.splitlines()[-20:]))
    if rres.get("timed_out"):
        raise PixelError(deps.ssh.remote_timeout_error(rres, "rollback restart", job, _setup.DEPLOY_TIMEOUT, key))
    if rres.get("rc") != 0:
        raise PixelError("rollback: restarting ~/apps/%s failed (exit %s): %s" % (name, rres.get("rc"), tail[-300:]))

    if not adb.ensure_forward(plan["port"]):
        raise PixelError("rollback: adb forward tcp:%d failed (stale forward? adb forward --remove tcp:%d)" % (plan["port"], plan["port"]))
    in_vm = None
    deadline = time.time() + 15
    while True:
        in_vm = _in_vm_http(key, plan["port"], ssh=deps.ssh)
        if in_vm is not None or time.time() >= deadline:
            break
        time.sleep(2)
    if in_vm is None:
        raise PixelError(
            "rollback: restored ~/apps/%s and restarted it, but the app does not answer inside the VM on port %d (check: ssh -p %d -i %s %s 'docker ps -a')"
            % (name, plan["port"], SSH_PORT, key, SSH_TARGET))

    restored = dict(prev_rec or {})
    restored.update({
        "name": name,
        "port": plan["port"],
        "mode": plan["mode"],
        "container_port": plan["cport"],
        "image": plan["image"],
        "updated_at": now_iso(),
    })
    if not restored.get("dir"):
        restored["dir"] = name
    entry["current"] = restored
    entry["prev"] = dict(cur_rec) if (aside_kept and cur_rec) else None
    apps[name] = entry
    state["app_deploys"] = apps
    state["deploy"] = restored
    deps.state.save_state(state)

    evidence = [
        "rollback: restored ~/apps/%s -> ~/apps/%s (mode=%s port=%d)" % (prev_base, name, plan["mode"], plan["port"]),
        ("rollback: the version that was live is kept at ~/apps/%s" % aside) if aside_kept
        else "rollback: no live dir existed to keep aside",
        "rollback: started (%s)" % _restart_note(name, plan),
        "rollback: adb forward tcp:%d -> tcp:%d active" % (plan["port"], plan["port"]),
        "rollback: in-VM curl http://127.0.0.1:%d/ -> %s" % (plan["port"], in_vm),
    ]
    if aside_kept:
        evidence.append(
            "rollback: rollback again (back to the version just replaced): python3 scripts/pixner.py rollback --name %s" % name)
    evidence.append("rollback: remove: python3 scripts/pixner.py remove --name %s" % name)
    for line in evidence:
        deps.log(line)
        print(line, flush=True)
    return 0


def _remove_locked(args, deps):
    name = _validate_app_name(args.name)
    rerun = "python3 scripts/pixner.py remove --name %s" % name
    pre = _app_preflight(args, name, "remove", rerun, deps)
    if pre is None:
        return 2
    key, state, profile, target, adb = pre
    apps = state.get("app_deploys") or {}
    entry = apps.get(name) or {}
    cur = entry.get("current")
    if cur is None and (state.get("deploy") or {}).get("name") == name:
        cur = state["deploy"]
    mode = (cur or {}).get("mode")
    if mode not in ("compose", "dockerfile"):
        mode = "compose" if _app_has_compose(key, name, deps.ssh) else "dockerfile"
    res = deps.ssh.ssh_exec(key, remove_script(name, mode), timeout=120)
    if res.returncode != 0:
        raise PixelError("remove: failed to stop/remove the containers for %r: %s" % (
            name, ((res.stderr or res.stdout or "").strip()[-200:])))
    evidence = [
        "remove: stopped and removed the running container(s) for %s (mode=%s)" % (name, mode),
        "remove: nothing was rolled back; ~/apps/%s and any ~/apps/%s.prev-* directories (and .env) were left in place"
        % (name, name),
        "remove: to deploy again: python3 scripts/pixner.py deploy --dir <local-dir> --port <port> --name %s" % name,
    ]
    for line in evidence:
        deps.log(line)
        print(line, flush=True)
    return 0


def cmd_deploy(args, deps):
    with deps.state.StateLock():
        log_path = deps.state.state_dir() / "runs" / (stamp() + "-deploy.log")
        deps.log.open(log_path)
        deps.log("pixner deploy dir=%s port=%s log=%s" % (args.dir, args.port, log_path))
        try:
            return _deploy_locked(args, deps)
        except PixelError as exc:
            try:
                state = deps.state.load_state()
                state["last_error"] = ("deploy: %s" % exc)[:500]
                deps.state.save_state(state)
            except Exception:
                pass
            deps.log("deploy FAILED: %s" % exc)
            return 1
        finally:
            deps.log.close()


def _cmd_app_simple(args, verb, fn, detail, deps):
    with deps.state.StateLock():
        log_path = deps.state.state_dir() / "runs" / (stamp() + "-%s.log" % verb)
        deps.log.open(log_path)
        deps.log("pixner %s %s log=%s" % (verb, detail, log_path))
        try:
            return fn(args, deps)
        except PixelError as exc:
            try:
                state = deps.state.load_state()
                state["last_error"] = ("%s: %s" % (verb, exc))[:500]
                deps.state.save_state(state)
            except Exception:
                pass
            deps.log("%s FAILED: %s" % (verb, exc))
            return 1
        finally:
            deps.log.close()


def cmd_rollback(args, deps):
    return _cmd_app_simple(args, "rollback", _rollback_locked, "name=%s" % args.name, deps)


def cmd_remove(args, deps):
    return _cmd_app_simple(args, "remove", _remove_locked, "name=%s" % args.name, deps)
