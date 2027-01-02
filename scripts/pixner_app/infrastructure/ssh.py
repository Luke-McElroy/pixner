"""pixner_app.infrastructure.ssh — ssh/scp probing and remote flock long-run.

Extracted from scripts/pixner.py (Phase B code motion): ssh argv/key
precedence, fail-closed host-key handling, remote detached runs with flock
attach, heartbeat plumbing, key generation and tar streaming. Imports stdlib
+ pixner_app.connect (+ the sibling process runner) only.
"""
from __future__ import annotations

import base64
import itertools
import os
import re
import subprocess
import time
from pathlib import Path

from ..connect import SSH_HOST, SSH_PORT, SSH_TARGET, PixelError
run_cmd = None  # injected by the composition root (scripts/pixner.py)

# Replaced by the presentation layer with a dynamic logger proxy so log()
# calls here follow the pixner.log patch target.
log = lambda msg: None  # noqa: E731


KEYONLY_CONF = (
    "PasswordAuthentication no\n"
    "KbdInteractiveAuthentication no\n"
    "PubkeyAuthentication yes\n"
    "PermitRootLogin no\n"
    "AuthenticationMethods publickey\n"
)


def resolve_key_path(state=None):
    """Resolve the SSH private key: env SSH_KEY > state["key_path"] > defaults.

    Default chain: id_ed25519_pixner (preferred/generated) > id_ed25519_pixel6
    > id_ed25519_pixel (pre-rename keys still work).
    """
    env = os.environ.get("SSH_KEY")
    if env:
        return os.path.expanduser(env)
    if state:
        stored = state.get("key_path")
        if stored:
            return os.path.expanduser(str(stored))
    primary = Path.home() / ".ssh" / "id_ed25519_pixner"
    if primary.exists():
        return str(primary)
    # Pre-rename keys are still picked up so existing setups keep working.
    for legacy in ("id_ed25519_pixel6", "id_ed25519_pixel"):
        alt = Path.home() / ".ssh" / legacy
        if alt.exists():
            return str(alt)
    return str(primary)


def ssh_base(key_path):
    return [
        "ssh", "-p", str(SSH_PORT), "-i", str(key_path),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
    ]


def _host_key_mismatch(text):
    return "REMOTE HOST IDENTIFICATION HAS CHANGED" in text or "Host key verification failed" in text


HOST_KEY_RECOVERY_COMMAND = "ssh-keygen -R '[127.0.0.1]:%d'" % SSH_PORT


def host_key_mismatch_message():
    """Exact one-shot recovery instructions for a changed VM host key.

    The VM host key legitimately changes after a fresh VM / VM disk loss, so we
    never rewrite known_hosts automatically: the owner runs the one command.
    """
    return (
        "SSH host key mismatch for [%s]:%d — the VM's host key changed, which is expected after a fresh VM "
        "or VM disk loss. Nothing was changed automatically. Run this one-shot recovery command on the host, "
        "then rerun: %s" % (SSH_HOST, SSH_PORT, HOST_KEY_RECOVERY_COMMAND)
    )


def ssh_exec(key_path, remote_cmd, timeout=20, input=None, allow_reset=None):
    # allow_reset is kept only for signature compatibility; the old automatic
    # `ssh-keygen -R` reset is gone (host-key mismatch now fails closed).
    proc = run_cmd(ssh_base(key_path) + [SSH_TARGET, remote_cmd], timeout=timeout, input=input)
    if proc.returncode == 255 and _host_key_mismatch(proc.stderr or ""):
        raise PixelError(host_key_mismatch_message())
    return proc


def ssh_probe(key_path, timeout=12, allow_reset=None):
    if not key_path or not os.path.isfile(key_path):
        return False, "ssh key missing (%s)" % key_path
    proc = ssh_exec(key_path, "id -un", timeout=timeout, allow_reset=allow_reset)
    if proc.returncode == 0 and "droid" in (proc.stdout or ""):
        return True, "ssh ok (droid)"
    lines = [l for l in ((proc.stderr or "") + "\n" + (proc.stdout or "")).splitlines() if l.strip()]
    last = lines[-1] if lines else "exit %s" % proc.returncode
    return False, "ssh failed: " + last[:140]


def sshd_t(key_path):
    proc = ssh_exec(key_path, "sudo sshd -T", timeout=20)
    if proc.returncode != 0:
        return None
    return proc.stdout or ""


def scp_to(key_path, local, remote_dir="~/"):
    proc = run_cmd(
        ["scp", "-P", str(SSH_PORT), "-i", str(key_path),
         "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
         "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
         str(local), "%s:%s" % (SSH_TARGET, remote_dir)],
        timeout=90,
    )
    if proc.returncode != 0:
        log("scp %s failed: %s" % (Path(local).name, (proc.stderr or proc.stdout or "").strip()[:200]))
    return proc.returncode == 0


def apply_keyonly(key_path):
    b64 = base64.b64encode(KEYONLY_CONF.encode()).decode()
    cmd = (
        "echo %s | base64 -d | sudo tee /etc/ssh/sshd_config.d/99-pixel-keyonly.conf >/dev/null && "
        "sudo chmod 644 /etc/ssh/sshd_config.d/99-pixel-keyonly.conf && sudo sshd -t && "
        "sudo systemctl restart ssh.service" % b64
    )
    return ssh_exec(key_path, cmd, timeout=60)


def ensure_keypair(key_path):
    key = Path(key_path)
    pub = Path(str(key) + ".pub")
    if not key.parent.exists():
        key.parent.mkdir(parents=True, mode=0o700)
    created = False
    if not key.exists():
        proc = run_cmd(["ssh-keygen", "-t", "ed25519", "-f", str(key), "-C", "pixner", "-N", ""], timeout=30)
        if proc.returncode != 0 or not key.exists():
            raise PixelError("ssh-keygen failed: %s" % (proc.stderr or proc.stdout or "").strip()[:200])
        created = True
    if not pub.exists():
        proc = run_cmd(["ssh-keygen", "-y", "-f", str(key)], timeout=20)
        if proc.returncode != 0 or not (proc.stdout or "").startswith("ssh-"):
            raise PixelError("cannot derive public key from %s: %s" % (key, (proc.stderr or "").strip()[:200]))
        pub.write_text(proc.stdout.strip() + "\n", encoding="utf-8")
    return created


def ssh_stream_file(key_path, remote_cmd, local_path, timeout=300):
    """Run remote_cmd over ssh with local_path streamed on stdin (file, not RAM)."""
    argv = ssh_base(key_path) + [SSH_TARGET, remote_cmd]
    try:
        with open(local_path, "rb") as fh:
            return subprocess.run(argv, stdin=fh, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, b"", ("timed out after %ss" % timeout).encode())
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(argv, 127, b"", str(exc).encode())


def format_elapsed(seconds):
    """Elapsed duration for heartbeat lines: '45s' (<60s) else '3m 10s'."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%ds" % seconds
    return "%dm %ds" % (seconds // 60, seconds % 60)


def format_budget(seconds):
    """Budget duration for heartbeat lines: '15m', '10m' (or '3m 10s' if odd)."""
    seconds = max(0, int(seconds))
    if seconds >= 60 and seconds % 60 == 0:
        return "%dm" % (seconds // 60)
    return format_elapsed(seconds)


def heartbeat_started(label, timeout):
    """t=0 line emitted after launch; the duration phrase scales with the budget."""
    if timeout <= 180:
        takes = "under a minute"
    elif timeout <= 600:
        takes = "1-3 minutes"
    else:
        takes = "3-10 minutes"
    return ("%s: started in the VM — this normally takes %s. "
            "Keep the phone plugged in and leave Terminal open." % (label, takes))


def heartbeat_line(label, elapsed, timeout):
    """Pure heartbeat text (no I/O, no clock) for one progress moment.

    elapsed <= 0 is the t=0 "started" line; elapsed >= 0.8*timeout warns that
    the job is close to the budget and that a timed-out job keeps running.
    """
    if elapsed <= 0:
        return heartbeat_started(label, timeout)
    if elapsed >= 0.8 * timeout:
        return ("%s: still running in the VM — %s elapsed, close to the %s budget. "
                "If it passes the budget I will leave it running and tell you how to check it."
                % (label, format_elapsed(elapsed), format_budget(timeout)))
    return ("%s: still running in the VM — %s elapsed (budget %s). "
            "Keep the phone plugged in and leave Terminal open."
            % (label, format_elapsed(elapsed), format_budget(timeout)))


def heartbeat_progress(label, log_fn=None):
    """Host-side progress callback; invoked only from the local poll loop."""
    def callback(elapsed, timeout):
        (log_fn or log)(heartbeat_line(label, elapsed, timeout))
    return callback


def deploy_label(name):
    return "building and starting %s" % name


def already_running_message(name):
    return "remote job '%s' already running — wait, then rerun setup to verify" % name


def timeout_check_hint(script, job, timeout, key):
    """Augmented timeout text: job keeps running, exact tail command + rerun."""
    return (
        "%s is still running in the VM after %ds. Nothing was lost — it keeps going. "
        "Check it with: ssh -p %d -i %s %s 'tail -n 40 ~/.pixner/%s.log', then rerun setup to verify."
        % (script, int(timeout), SSH_PORT, key, SSH_TARGET, job)
    )


def remote_timeout_error(res, script, job, timeout, key):
    hint = timeout_check_hint(script, job, timeout, key)
    if res.get("already_running"):
        return (res.get("message") or already_running_message(job)) + " " + hint
    return hint


REMOTE_LOCKED_MARK = "PIXNER_LOCKED"


REMOTE_LAUNCHED_MARK = "PIXNER_LAUNCHED"


_RUN_TOKEN_COUNTER = itertools.count(1)


def _remote_run_token():
    return "%d-%d-%s" % (os.getpid(), next(_RUN_TOKEN_COUNTER), os.urandom(3).hex())


def _remote_runner_script():
    return (
        "#!/bin/bash\n"
        "d=\"$1\"\n"
        "bash \"$d/job.sh\"\n"
        "rc=$?\n"
        "echo \"$rc\" > \"$d/exit\"\n"
    )


def _remote_launch_command(safe, token):
    """Remote shell snippet: write a unique run dir, take the fixed lock if
    free, then detach the runner (which inherits the lock fd for its lifetime).

    Never touches another run's markers: if the lock is held the new run dir is
    removed and PIXNER_LOCKED + the live run dir path is printed.
    """
    runner = _remote_runner_script()
    return (
        "set -e\n"
        "root=\"$HOME/.pixner\"\n"
        "mkdir -p \"$root/runs\"\n"
        "d=\"$root/runs/%s-%s\"\n"
        "mkdir -p \"$d\"\n"
        "cat > \"$d/job.sh\"\n"
        "cat > \"$d/runner.sh\" <<'PIXNER_RUNNER_EOF'\n"
        "%s"
        "PIXNER_RUNNER_EOF\n"
        "exec 9>\"$root/%s.lock\"\n"
        "if ! flock -n 9; then\n"
        "  rm -rf \"$d\"\n"
        "  echo \"%s $(readlink \"$root/%s.current\" 2>/dev/null || true)\"\n"
        "  exit 0\n"
        "fi\n"
        "ln -sfn \"$d\" \"$root/%s.current\"\n"
        "ln -sfn \"$d/log\" \"$root/%s.log\"\n"
        "setsid bash \"$d/runner.sh\" \"$d\" 9>&9 > \"$d/log\" 2>&1 < /dev/null &\n"
        "echo \"%s\"\n"
    ) % (safe, token, runner, safe, REMOTE_LOCKED_MARK, safe, safe, safe, REMOTE_LAUNCHED_MARK)


def _poll_remote_job(key_path, run_dir, timeout, poll, progress, already_running, message):
    deadline = time.time() + timeout
    started_at = time.time()
    rc = None
    last_bucket = 0
    if progress is not None:
        # t=0 heartbeat is host-side only; the remote job is already detached.
        progress(0.0, timeout)
    while time.time() < deadline:
        time.sleep(poll)
        elapsed = time.time() - started_at
        bucket = int(elapsed) // 30
        if progress is not None and bucket != last_bucket:
            last_bucket = bucket
            progress(elapsed, timeout)
        q = ssh_exec(key_path, 'cat "%s/exit" 2>/dev/null || true' % run_dir, timeout=15)
        out = (q.stdout or "").strip()
        tail = out.splitlines()[-1].strip() if out else ""
        if re.fullmatch(r"-?\d+", tail):
            rc = int(tail)
            break
    tail_proc = ssh_exec(key_path, 'tail -n 80 "%s/log" 2>/dev/null || true' % run_dir, timeout=20)
    return {
        "rc": rc,
        "log": tail_proc.stdout or "",
        "timed_out": rc is None,
        "already_running": already_running,
        "run_dir": run_dir,
        "message": message,
    }


def remote_long_run(key_path, name, script, timeout=900, poll=4, progress=None):
    """Run a script in the VM detached (nohup-style) under a fixed remote lock.

    * Every attempt writes into its own run dir (~/.pixner/runs/<name>-<token>)
      holding {job.sh, runner.sh, log, exit}; a fixed ~/.pixner/<name>.lock is
      held with `flock -n` for the whole job duration by the detached runner.
    * If the lock is held, NOTHING is launched and the running job's markers
      are never touched: we attach to the live run dir (readlink of
      ~/.pixner/<name>.current) and poll its exit marker until timeout.
    * Host-side timeouts never kill VM work: a timed out job keeps its lock and
      markers, and a rerun attaches to it again.
    * `progress(elapsed, timeout)` is called from the host poll loop only (t=0
      plus when int(elapsed)//30 changes); no ssh call is added per tick.
    Returns {"rc": int|None, "log": str, "timed_out": bool,
             "already_running": bool, "run_dir": str|None, "message": str|None}.
    """
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", name)
    token = _remote_run_token()
    launch = _remote_launch_command(safe, token)
    started = ssh_exec(key_path, launch, timeout=40, input=script)
    out = (started.stdout or "").strip()
    if started.returncode != 0:
        return {
            "rc": -1,
            "log": (started.stderr or started.stdout or "").strip(),
            "timed_out": False,
            "already_running": False,
            "run_dir": None,
            "message": None,
        }
    locked_dir = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith(REMOTE_LOCKED_MARK):
            locked_dir = line[len(REMOTE_LOCKED_MARK):].strip()
            break
    if locked_dir is not None:
        message = already_running_message(name)
        if not locked_dir:
            return {
                "rc": None,
                "log": "",
                "timed_out": True,
                "already_running": True,
                "run_dir": None,
                "message": message,
            }
        return _poll_remote_job(key_path, locked_dir, timeout, poll, progress, True, message)
    if REMOTE_LAUNCHED_MARK not in out:
        return {
            "rc": -1,
            "log": out or (started.stderr or "").strip(),
            "timed_out": False,
            "already_running": False,
            "run_dir": None,
            "message": None,
        }
    run_dir = "$HOME/.pixner/runs/%s-%s" % (safe, token)
    return _poll_remote_job(key_path, run_dir, timeout, poll, progress, False, None)
