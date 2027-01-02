"""Device-free regression tests for the Tranche 3 fixes.

Covers: remote job lock + attach on rerun (P1-6), heartbeat lines (UX-2),
persistence phase (P1-5), typed-bootstrap sentinel + --skip-ui gate (P2-2),
host-key fail-closed + key precedence (P2-4) and WAITING framing (UX-9).

Fake adb/ssh objects and pure helpers only; nothing touches a phone, adb,
ssh or the network.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
from pixner_app.application import deploy as _app_deploy
from pixner_app.application import device as _app_device
from pixner_app.application import setup as _app_setup
from pixner_app.application import terminal_ui as _app_terminal_ui
from pixner_app.infrastructure import adb as _infra_adb
from pixner_app.infrastructure import process as _infra_process
from pixner_app.infrastructure import ssh as _infra_ssh
from pixner_app.infrastructure import state as _infra_state
from pixner_app.infrastructure import ui as _infra_ui


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    scripts_dir = str(path.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec.loader.exec_module(module)
    return module


def _args(**kw):
    base = dict(
        non_interactive=True, skip_ui=False, skip_docker=False, ui_timeout=1.0,
        guest_id=None, download_wait=0.0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


class FakeAdb:
    def __init__(self, cur=10, path="adb"):
        self.path = path
        self.cur = cur
        self.forward_calls = []

    def shell(self, *args, **kwargs):
        if tuple(args[:2]) == ("am", "get-current-user"):
            out = "%s\n" % self.cur if self.cur is not None else "unknown\n"
            return SimpleNamespace(stdout=out, stderr="", returncode=0)
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    def ensure_forward(self, port):
        self.forward_calls.append(port)
        return True


def _guest_ctx(pixner, cur=10, gid=10, **kw):
    state = pixner.new_state()
    state["profile_mode"] = "guest"
    state["guest_id"] = gid
    ctx = pixner.Ctx(_args(**kw), state, "guest")
    ctx.adb = FakeAdb(cur=cur)
    return ctx


def _ns(rc=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# P1-6 remote lock
# ---------------------------------------------------------------------------
class FakeRemote:
    """Fake ssh_exec for remote_long_run: one atomic launch command, then
    exit-marker polling and log tailing."""

    def __init__(self, locked_dir=None, exit_after=None, rc=0):
        self.locked_dir = locked_dir
        self.exit_after = exit_after
        self.rc = rc
        self.launched_jobs = 0
        self.launch_probes = 0
        self.exit_polls = 0
        self.commands = []

    def __call__(self, key_path, remote_cmd, timeout=20, input=None, allow_reset=None):
        self.commands.append(remote_cmd)
        if "flock -n 9" in remote_cmd:
            self.launch_probes += 1
            if self.locked_dir:
                return _ns(0, "PIXNER_LOCKED %s\n" % self.locked_dir)
            self.launched_jobs += 1
            return _ns(0, "PIXNER_LAUNCHED\n")
        if "/exit" in remote_cmd and "cat" in remote_cmd:
            self.exit_polls += 1
            if self.exit_after is not None and self.exit_polls >= self.exit_after:
                return _ns(0, "%d\n" % self.rc)
            return _ns(0, "")
        if "/log" in remote_cmd and "tail" in remote_cmd:
            return _ns(0, "job output line\n")
        return _ns(0, "")


class TestRemoteLock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t3_lock")

    def test_lock_free_launches_once(self):
        p = self.pixner
        fake = FakeRemote(exit_after=1, rc=0)
        with mock.patch.object(_infra_ssh, "ssh_exec", fake):
            res = p.remote_long_run("/tmp/key", "docker-install", "echo hi", timeout=2, poll=0.01)
        self.assertEqual(fake.launched_jobs, 1)
        self.assertEqual(res["rc"], 0)
        self.assertFalse(res["timed_out"])
        self.assertFalse(res["already_running"])
        self.assertIn("job output line", res["log"])
        # unique per-attempt run dir is created on the remote, fixed lock used
        launch_cmd = [c for c in fake.commands if "flock -n 9" in c][0]
        self.assertIn("$root/docker-install.lock", launch_cmd)
        self.assertIn("$root/runs/docker-install-", launch_cmd)
        self.assertIn("ln -sfn \"$d/log\"", launch_cmd)

    def test_lock_held_never_launches_second_job(self):
        p = self.pixner
        existing = "/home/droid/.pixner/runs/docker-install-old"
        fake = FakeRemote(locked_dir=existing, exit_after=None)
        with mock.patch.object(_infra_ssh, "ssh_exec", fake):
            res = p.remote_long_run("/tmp/key", "docker-install", "echo hi", timeout=0.15, poll=0.02)
        self.assertEqual(fake.launched_jobs, 0)
        self.assertEqual(fake.launch_probes, 1)
        self.assertTrue(res["timed_out"])
        self.assertTrue(res["already_running"])
        self.assertEqual(res["message"], "remote job 'docker-install' already running — wait, then rerun setup to verify")
        self.assertEqual(res["run_dir"], existing)
        # it attached to the live job's exit marker instead of relaunching
        self.assertTrue(any(existing + "/exit" in c for c in fake.commands))

    def test_lock_held_attaches_and_returns_completed_job(self):
        p = self.pixner
        existing = "/home/droid/.pixner/runs/docker-install-old"
        fake = FakeRemote(locked_dir=existing, exit_after=2, rc=0)
        with mock.patch.object(_infra_ssh, "ssh_exec", fake):
            res = p.remote_long_run("/tmp/key", "docker-install", "echo hi", timeout=2, poll=0.01)
        self.assertEqual(fake.launched_jobs, 0)
        self.assertEqual(res["rc"], 0)
        self.assertFalse(res["timed_out"])
        self.assertTrue(res["already_running"])

    def test_timeout_leftover_detected_on_rerun(self):
        p = self.pixner
        first = FakeRemote(exit_after=None)
        with mock.patch.object(_infra_ssh, "ssh_exec", first):
            res1 = p.remote_long_run("/tmp/key", "docker-install", "echo hi", timeout=0.12, poll=0.02)
        self.assertTrue(res1["timed_out"])
        self.assertFalse(res1["already_running"])
        self.assertEqual(first.launched_jobs, 1)
        leftover = "/home/droid/.pixner/runs/docker-install-timed-out"
        second = FakeRemote(locked_dir=leftover, exit_after=1, rc=0)
        with mock.patch.object(_infra_ssh, "ssh_exec", second):
            res2 = p.remote_long_run("/tmp/key", "docker-install", "echo hi", timeout=2, poll=0.01)
        self.assertEqual(second.launched_jobs, 0)
        self.assertTrue(res2["already_running"])
        self.assertEqual(res2["rc"], 0)
        self.assertFalse(res2["timed_out"])

    def test_progress_ticks_when_30s_bucket_changes(self):
        p = self.pixner

        class Clock:
            def __init__(self):
                self.now = 0.0

            def time(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds

        clock = Clock()
        fake = FakeRemote(exit_after=76, rc=0)
        calls = []
        with mock.patch.object(_infra_ssh, "ssh_exec", fake), \
             mock.patch.object(p.time, "time", clock.time), \
             mock.patch.object(p.time, "sleep", clock.sleep):
            res = p.remote_long_run(
                "/tmp/key", "docker-install", "echo hi", timeout=95, poll=1,
                progress=lambda elapsed, timeout: calls.append((elapsed, timeout)),
            )
        self.assertEqual(res["rc"], 0)
        self.assertEqual(calls, [(0.0, 95), (30.0, 95), (60.0, 95)])


# ---------------------------------------------------------------------------
# UX-2 heartbeat
# ---------------------------------------------------------------------------
class TestHeartbeat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t3_hb")

    def test_elapsed_and_budget_formatting(self):
        p = self.pixner
        self.assertEqual(p.format_elapsed(45), "45s")
        self.assertEqual(p.format_elapsed(190), "3m 10s")
        self.assertEqual(p.format_elapsed(0), "0s")
        self.assertEqual(p.format_budget(900), "15m")
        self.assertEqual(p.format_budget(600), "10m")
        self.assertEqual(p.format_budget(180), "3m")

    def test_heartbeat_exact_strings(self):
        p = self.pixner
        self.assertEqual(
            p.heartbeat_line("Docker install", 45, 900),
            "Docker install: still running in the VM — 45s elapsed (budget 15m). "
            "Keep the phone plugged in and leave Terminal open.",
        )
        self.assertEqual(
            p.heartbeat_line("Docker install", 190, 900),
            "Docker install: still running in the VM — 3m 10s elapsed (budget 15m). "
            "Keep the phone plugged in and leave Terminal open.",
        )
        self.assertEqual(
            p.heartbeat_line("Docker install", 720, 900),
            "Docker install: still running in the VM — 12m 0s elapsed, close to the 15m budget. "
            "If it passes the budget I will leave it running and tell you how to check it.",
        )

    def test_started_strings_scale_with_budget(self):
        p = self.pixner
        self.assertEqual(
            p.heartbeat_line("Docker install", 0, 900),
            "Docker install: started in the VM — this normally takes 3-10 minutes. "
            "Keep the phone plugged in and leave Terminal open.",
        )
        self.assertEqual(
            p.heartbeat_line("VM bootstrap (tmux + sshd)", 0, 600),
            "VM bootstrap (tmux + sshd): started in the VM — this normally takes 1-3 minutes. "
            "Keep the phone plugged in and leave Terminal open.",
        )
        self.assertEqual(
            p.heartbeat_line("Docker kernel check", 0, 180),
            "Docker kernel check: started in the VM — this normally takes under a minute. "
            "Keep the phone plugged in and leave Terminal open.",
        )
        self.assertNotIn("Guest profile", p.heartbeat_line("building and starting web", 45, 900))


# ---------------------------------------------------------------------------
# UX-2 timeout messages
# ---------------------------------------------------------------------------
class TestTimeoutMessages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t3_timeout")

    def test_timeout_hint_shape(self):
        p = self.pixner
        msg = p.timeout_check_hint("vm-install-docker.sh", "docker-install", 900, "/tmp/key")
        self.assertIn("vm-install-docker.sh is still running in the VM after 900s.", msg)
        self.assertIn("Nothing was lost — it keeps going.", msg)
        self.assertIn("ssh -p 8022 -i /tmp/key droid@127.0.0.1 'tail -n 40 ~/.pixner/docker-install.log'", msg)
        self.assertIn("then rerun setup to verify.", msg)

    def test_bootstrap_timeout_error_uses_hint(self):
        p = self.pixner
        ctx = _guest_ctx(p)
        res = {"rc": None, "log": "", "timed_out": True, "already_running": False, "message": None}
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/key"), \
             mock.patch.object(p.os.path, "isfile", return_value=True), \
             mock.patch.object(_app_device, "require_foreground_user", return_value=(True, "ok")), \
             mock.patch.object(_infra_ssh, "ssh_probe", return_value=(True, "ssh ok")), \
             mock.patch.object(_app_setup, "vm_ram_ok", return_value=(True, "VM RAM total 3875 MB (>= 3000 MB required)")), \
             mock.patch.object(_infra_ssh, "scp_to", return_value=True), \
             mock.patch.object(_infra_ssh, "remote_long_run", return_value=res):
            with self.assertRaises(p.PixelError) as cm:
                p.run_vm_bootstrap(ctx)
        msg = str(cm.exception)
        self.assertIn("vm-bootstrap.sh is still running in the VM after 600s", msg)
        self.assertIn("~/.pixner/bootstrap.log", msg)
        self.assertIn("/tmp/key", msg)
        self.assertIn("tail -n 40", msg)

    def test_docker_timeout_errors_use_hint(self):
        p = self.pixner
        ctx = _guest_ctx(p)
        base = dict(rc=None, log="", timed_out=True, already_running=False, message=None)
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/key"), \
             mock.patch.object(_app_device, "require_foreground_user", return_value=(True, "ok")), \
             mock.patch.object(_infra_ssh, "ssh_probe", return_value=(True, "ssh ok")), \
             mock.patch.object(_infra_ssh, "scp_to", return_value=True), \
             mock.patch.object(_infra_ssh, "remote_long_run", return_value=dict(base)):
            with self.assertRaises(p.PixelError) as cm:
                p.run_docker(ctx)
        msg = str(cm.exception)
        self.assertIn("vm-diagnose-docker.sh is still running in the VM after 180s", msg)
        self.assertIn("~/.pixner/docker-diagnose.log", msg)
        self.assertIn("/tmp/key", msg)

        ok_res = dict(base, rc=0, log="DOCKER_KERNEL_OK", timed_out=False)
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/key"), \
             mock.patch.object(_app_device, "require_foreground_user", return_value=(True, "ok")), \
             mock.patch.object(_infra_ssh, "ssh_probe", return_value=(True, "ssh ok")), \
             mock.patch.object(_infra_ssh, "scp_to", return_value=True), \
             mock.patch.object(_infra_ssh, "remote_long_run", side_effect=[ok_res, dict(base)]):
            with self.assertRaises(p.PixelError) as cm:
                p.run_docker(ctx)
        msg = str(cm.exception)
        self.assertIn("vm-install-docker.sh is still running in the VM after 900s", msg)
        self.assertIn("~/.pixner/docker-install.log", msg)

    def test_deploy_timeout_hint_names_deploy_job(self):
        p = self.pixner
        msg = p.remote_timeout_error({}, "docker compose up -d --build", "deploy-web", 900, "/tmp/key")
        self.assertIn("docker compose up -d --build is still running in the VM after 900s", msg)
        self.assertIn("~/.pixner/deploy-web.log", msg)
        self.assertIn("/tmp/key", msg)
        already = p.remote_timeout_error(
            {"already_running": True, "message": p.already_running_message("deploy-web")},
            "docker build/run", "deploy-web", 900, "/tmp/key",
        )
        self.assertIn("remote job 'deploy-web' already running — wait, then rerun setup to verify", already)
        self.assertIn("~/.pixner/deploy-web.log", already)


# ---------------------------------------------------------------------------
# P1-5 persistence
# ---------------------------------------------------------------------------
class TestPersistence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t3_persist")

    def test_phase_order(self):
        phases = self.pixner.PHASES
        self.assertLess(phases.index("charge-limit"), phases.index("persistence"))
        self.assertLess(phases.index("persistence"), phases.index("verify"))

    def test_parse_persistence_services(self):
        p = self.pixner
        ok, detail = p.parse_persistence_services(
            "PIXNER[ssh] enabled=enabled active=active\nPIXNER[docker] enabled=enabled active=active\n")
        self.assertTrue(ok, detail)
        ok, detail = p.parse_persistence_services(
            "PIXNER[ssh] enabled=disabled active=active\nPIXNER[docker] enabled=enabled active=active\n")
        self.assertFalse(ok)
        self.assertIn("ssh.service", detail)
        ok, detail = p.parse_persistence_services(
            "PIXNER[ssh] enabled=enabled active=active\nPIXNER[docker] enabled=enabled active=inactive\n")
        self.assertFalse(ok)
        self.assertIn("docker.service", detail)
        ok, detail = p.parse_persistence_services("PIXNER[ssh] enabled=enabled active=active\n")
        self.assertFalse(ok)
        self.assertIn("docker.service missing", detail)

    def _check(self, services="PIXNER[ssh] enabled=enabled active=active\nPIXNER[docker] enabled=enabled active=active\n",
               ram_ok=True, docker_rc=0, docker_out="29.0.0", probe_ok=True):
        p = self.pixner
        ctx = _guest_ctx(p)

        def fake_exec(key, cmd, timeout=20, input=None, allow_reset=None):
            if "docker info" in cmd:
                return _ns(docker_rc, docker_out, "" if docker_rc == 0 else "Cannot connect to the Docker daemon")
            if "systemctl is-enabled" in cmd:
                return _ns(0, services, "")
            return _ns(0, "", "")

        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/key"), \
             mock.patch.object(p.os.path, "isfile", return_value=True), \
             mock.patch.object(_infra_adb, "forward_present", return_value=True), \
             mock.patch.object(_infra_ssh, "ssh_probe", return_value=(probe_ok, "ssh ok" if probe_ok else "ssh failed")), \
             mock.patch.object(_app_setup, "vm_ram_ok", return_value=(
                 ram_ok, "VM RAM total 3875 MB (>= 3000 MB required)" if ram_ok else "VM RAM total 959 MB is below 3000 MB")), \
             mock.patch.object(_infra_ssh, "ssh_exec", fake_exec):
            return p.check_persistence(ctx)

    def test_check_persistence_matrix(self):
        ok, detail = self._check()
        self.assertTrue(ok, detail)
        self.assertIn("enabled and active", detail)

        ok, detail = self._check(services=(
            "PIXNER[ssh] enabled=disabled active=active\n"
            "PIXNER[docker] enabled=enabled active=active\n"))
        self.assertFalse(ok)
        self.assertIn("ssh.service", detail)

        ok, detail = self._check(services=(
            "PIXNER[ssh] enabled=enabled active=active\n"
            "PIXNER[docker] enabled=enabled active=inactive\n"))
        self.assertFalse(ok)
        self.assertIn("docker.service", detail)

        ok, detail = self._check(ram_ok=False)
        self.assertFalse(ok)
        self.assertIn("959", detail)

        ok, detail = self._check(docker_rc=1, docker_out="")
        self.assertFalse(ok)
        self.assertIn("docker daemon", detail)

    def test_verify_sh_has_enabled_checks_and_keeps_keep_awake_note(self):
        text = (SCRIPTS / "verify.sh").read_text(encoding="utf-8")
        self.assertIn("systemctl is-enabled", text)
        self.assertIn("${unit}.service is not enabled", text)
        self.assertIn("for unit in ssh docker", text)
        self.assertIn("sudo systemctl enable ${unit}.service", text)
        self.assertIn("Keep awake", text)

    def test_run_persistence_is_manual_with_owner_steps(self):
        p = self.pixner
        ctx = _guest_ctx(p)
        kind, detail, steps = p.run_persistence(ctx)
        self.assertEqual(kind, "manual")
        joined = " ".join(steps)
        self.assertIn("Force stop", joined)
        self.assertIn("2 minutes", joined)
        self.assertIn("prompt", joined.lower())


# ---------------------------------------------------------------------------
# P2-2 typed bootstrap sentinel + --skip-ui
# ---------------------------------------------------------------------------
class TestSentinelAndSkipUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t3_sentinel")

    def test_sentinel_format_and_parse(self):
        p = self.pixner
        self.assertEqual(
            p.sentinel_command("sudo apt-get update", "tok"),
            "sudo apt-get update; rc=$?; echo PIXNER_DONE_tok:$rc",
        )
        self.assertEqual(p.sentinel_marker("tok"), "PIXNER_DONE_tok:")
        self.assertEqual(p.parse_sentinel("x\nPIXNER_DONE_tok:0\ndroid@", "tok"), 0)
        self.assertEqual(p.parse_sentinel("PIXNER_DONE_tok:1", "tok"), 1)
        self.assertEqual(p.parse_sentinel("PIXNER_DONE_tok:-1", "tok"), -1)
        self.assertIsNone(p.parse_sentinel("PIXNER_DONE_other:0", "tok"))
        self.assertEqual(
            p.sentinel_from_nodes([{"text": "PIXNER_DONE_tok:2", "content-desc": ""}], "tok"), 2)
        tokens = {p.new_sentinel_token() for _ in range(5)}
        self.assertEqual(len(tokens), 5)

    def test_typed_bootstrap_stops_on_nonzero_sentinel(self):
        p = self.pixner
        ctx = _guest_ctx(p)
        sent = []
        sentinel_polls = {"n": 0}

        def fake_ui_find(adb_path, user, contains=None, **kw):
            if contains == "droid@":
                return [{"text": "droid@x:~$", "content-desc": ""}], 0
            if contains and contains.startswith("PIXNER_DONE_"):
                sentinel_polls["n"] += 1
                token = contains[len("PIXNER_DONE_"):].rstrip(":")
                if sentinel_polls["n"] < 2:
                    return [], 1  # sentinel delayed
                return [{"text": "PIXNER_DONE_%s:1" % token, "content-desc": ""}], 0
            return [], 1

        def fake_run_cmd(argv, timeout=30, input=None, env=None, cwd=None):
            sent.append(list(argv))
            return _ns(0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            key = os.path.join(tmp, "id_ed25519_pixner")
            Path(key).write_text("fake", encoding="utf-8")
            Path(key + ".pub").write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
            with mock.patch.object(_infra_ui, "ui_find", side_effect=fake_ui_find), \
                 mock.patch.object(_infra_process, "run_cmd", side_effect=fake_run_cmd), \
                 mock.patch.object(_infra_ui, "keyboard_up", return_value=True), \
                 mock.patch.object(p.time, "sleep", lambda s: None):
                remaining = p._typed_bootstrap(ctx, key, 10)
        self.assertIsNotNone(remaining)
        self.assertIn("typed bootstrap stopped", remaining[0])
        self.assertIn("rc=1", remaining[0])
        self.assertGreaterEqual(sentinel_polls["n"], 2)
        self.assertEqual(len(sent), 1, "next command must NOT be sent after nonzero rc")
        payload = sent[0][-1]
        self.assertIn("PIXNER_DONE_", payload)
        self.assertNotIn("apt-get update", payload)
        self.assertNotIn("--user", sent[0], "dead --user fallback must be gone")

    def test_skip_ui_vm_bootstrap_makes_zero_ui_calls(self):
        p = self.pixner
        ctx = _guest_ctx(p, skip_ui=True)
        boom = AssertionError("UI/send-line call made under --skip-ui")
        with tempfile.TemporaryDirectory() as tmp:
            key = os.path.join(tmp, "id_ed25519_pixner")
            Path(key).write_text("fake", encoding="utf-8")
            Path(key + ".pub").write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
            with mock.patch.object(_infra_ssh, "resolve_key_path", return_value=key), \
                 mock.patch.object(_app_device, "require_foreground_user", return_value=(True, "ok")), \
                 mock.patch.object(_infra_ssh, "ssh_probe", return_value=(False, "ssh failed")), \
                 mock.patch.object(_infra_ui, "ui_find", side_effect=boom), \
                 mock.patch.object(_infra_ui, "uitap_run", side_effect=boom), \
                 mock.patch.object(_infra_ui, "ui_tap", side_effect=boom), \
                 mock.patch.object(_infra_process, "run_cmd", side_effect=boom), \
                 mock.patch.object(_infra_ui, "keyboard_up", side_effect=boom):
                outcome = p.run_vm_bootstrap(ctx)
        self.assertEqual(outcome[0], "manual")
        joined = " ".join(outcome[2])
        self.assertIn("sudo apt-get update", joined)
        self.assertIn("--skip-ui", outcome[1] + " " + p.rerun_command_for(ctx.state, skip_ui=True) or "")
        # direct helper is gated too
        with mock.patch.object(_infra_ui, "ui_find", side_effect=boom):
            lines = p._typed_bootstrap(ctx, key, 10)
        self.assertTrue(any("sudo apt-get update" in line for line in lines))


# ---------------------------------------------------------------------------
# P2-4 SSH identity
# ---------------------------------------------------------------------------
class TestHostKeyAndKeyResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t3_identity")

    def test_host_key_mismatch_fails_closed_with_recovery_command(self):
        p = self.pixner
        calls = []

        def fake_run_cmd(argv, timeout=30, input=None, env=None, cwd=None):
            calls.append(list(argv))
            return _ns(255, "", "REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed.")

        with mock.patch.object(_infra_process, "run_cmd", side_effect=fake_run_cmd):
            with self.assertRaises(p.PixelError) as cm:
                p.ssh_exec("/tmp/key", "id -un")
        msg = str(cm.exception)
        self.assertIn("ssh-keygen -R '[127.0.0.1]:8022'", msg)
        self.assertIn("fresh VM", msg)
        self.assertIn("disk loss", msg)
        self.assertFalse(any("ssh-keygen" in " ".join(argv) for argv in calls),
                         "must not run ssh-keygen automatically")
        self.assertEqual(len(calls), 1, "no automatic retry after a host-key mismatch")

    def test_key_precedence_env_over_state_over_default(self):
        p = self.pixner
        with mock.patch.dict(os.environ, {"SSH_KEY": "/tmp/envkey"}, clear=False):
            self.assertEqual(p.resolve_key_path({"key_path": "/tmp/statekey"}), "/tmp/envkey")
        with mock.patch.dict(os.environ, {"SSH_KEY": ""}, clear=False):
            self.assertEqual(p.resolve_key_path({"key_path": "/tmp/statekey"}), "/tmp/statekey")
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                with mock.patch.object(p.Path, "home", return_value=home):
                    self.assertEqual(
                        p.resolve_key_path(None),
                        str(home / ".ssh" / "id_ed25519_pixner"),
                    )
                    ssh_dir = home / ".ssh"
                    ssh_dir.mkdir()
                    (ssh_dir / "id_ed25519_pixel").write_text("k", encoding="utf-8")
                    self.assertEqual(p.resolve_key_path(None), str(ssh_dir / "id_ed25519_pixel"))
                    (ssh_dir / "id_ed25519_pixel6").write_text("k", encoding="utf-8")
                    self.assertEqual(p.resolve_key_path(None), str(ssh_dir / "id_ed25519_pixel6"))
                    (ssh_dir / "id_ed25519_pixner").write_text("k", encoding="utf-8")
                    self.assertEqual(p.resolve_key_path(None), str(ssh_dir / "id_ed25519_pixner"))

    def test_cmd_verify_uses_state_key_path(self):
        p = self.pixner
        seen = {}

        def fake_run_cmd(argv, timeout=30, input=None, env=None, cwd=None):
            seen.update(env or {})
            return _ns(0, "verify: ALL CHECKS PASSED\n", "")

        args = SimpleNamespace(profile=None, guest_id=None)
        state = {"profile_mode": "guest", "guest_id": 10, "key_path": "/tmp/statekey"}
        with mock.patch.object(_infra_state, "load_state", return_value=state), \
             mock.patch.object(_infra_adb, "find_adb", return_value="/tmp/adb"), \
             mock.patch.object(_infra_process, "run_cmd", side_effect=fake_run_cmd), \
             mock.patch.object(_infra_state, "state_dir", return_value=Path("/tmp/pixner-test-state")), \
             mock.patch.object(p.log, "open", lambda path: None), \
             mock.patch.object(p.log, "close", lambda: None), \
             mock.patch.dict(os.environ, {"SSH_KEY": ""}, clear=False):
            rc = p.cmd_verify(args)
        self.assertEqual(rc, 0)
        self.assertEqual(seen.get("SSH_KEY"), "/tmp/statekey")


# ---------------------------------------------------------------------------
# UX-9 WAITING framing
# ---------------------------------------------------------------------------
class TestWaitingFraming(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t3_waiting")

    def test_is_download_waiting_truth_table(self):
        p = self.pixner
        for taps in (0, 1, 2):
            for install in (False, True):
                for failures in (0, 1):
                    for prompt in ([], [{"text": "droid@x:~$"}]):
                        expected = bool(taps >= 1 and install and failures == 0 and not prompt)
                        self.assertEqual(
                            p.is_download_waiting(taps, install, failures, prompt),
                            expected,
                            (taps, install, failures, prompt),
                        )

    def test_download_wait_steps_constant(self):
        self.assertEqual(self.pixner.DOWNLOAD_WAIT_STEPS, [
            "Nothing to do right now — the ~607 MB Debian image is downloading on the phone.",
            "Keep the phone on Wi-Fi, plugged in, and do NOT close or force-stop Terminal.",
            "Press Enter once the Terminal shows a prompt like droid@...:~$.",
            "Never tap 'Remove guest'.",
        ])

    def test_apply_outcome_waiting_marks_manual_unresolved_and_uses_waiting_strings(self):
        p = self.pixner
        ctx = _guest_ctx(p, non_interactive=True)
        unresolved = set()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(_infra_state, "save_state"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            p.apply_outcome(
                ctx, "terminal-first-launch",
                ("waiting", "the ~607 MB image is still downloading; the consent dialogs were accepted (1 tap(s))",
                 list(p.DOWNLOAD_WAIT_STEPS)),
                unresolved,
            )
        self.assertEqual(ctx.state["phases"]["terminal-first-launch"]["status"], "manual")
        self.assertIn("terminal-first-launch", unresolved)
        text = out.getvalue()
        self.assertIn("WAITING — phase terminal-first-launch (nothing for you to do yet)", text)
        self.assertIn(p.WAITING_PROMPT, text)
        self.assertNotIn("OWNER ACTION REQUIRED", text)
        self.assertIn("the ~607 MB image is still downloading; the consent dialogs were accepted (1 tap(s))", text)
        self.assertIn("PHASE terminal-first-launch: WAITING —", err.getvalue())

    def test_apply_outcome_waiting_enter_rechecks_and_ctrl_c_stops(self):
        p = self.pixner
        ctx = _guest_ctx(p, non_interactive=False)
        unresolved = set()
        with mock.patch.object(_infra_state, "save_state"), \
             mock.patch.dict(p.PHASE_SPECS["terminal-first-launch"], {"check": lambda ctx: (True, "prompt ok")}), \
             mock.patch("builtins.input", side_effect=[""]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            p.apply_outcome(ctx, "terminal-first-launch", ("waiting", "waiting for image", ["s"]), unresolved)
        self.assertEqual(ctx.state["phases"]["terminal-first-launch"]["status"], "done")
        self.assertNotIn("terminal-first-launch", unresolved)

        ctx2 = _guest_ctx(p, non_interactive=False)
        unresolved2 = set()
        with mock.patch.object(_infra_state, "save_state"), \
             mock.patch("builtins.input", side_effect=KeyboardInterrupt), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            p.apply_outcome(ctx2, "terminal-first-launch", ("waiting", "waiting for image", ["s"]), unresolved2)
        self.assertEqual(ctx2.state["phases"]["terminal-first-launch"]["status"], "manual")
        self.assertIn("terminal-first-launch", unresolved2)

    def test_print_manual_defaults(self):
        p = self.pixner
        ctx = _guest_ctx(p)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            p.print_manual(ctx, "docker", "some detail", ["step one"])
        text = out.getvalue()
        self.assertIn("OWNER ACTION REQUIRED — phase docker", text)
        self.assertIn(p.MANUAL_PROMPT, text)
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            p.print_manual(ctx, "docker", "some detail", ["step one"], title=p.WAITING_TITLE, prompt=p.WAITING_PROMPT)
        self.assertIn("WAITING — phase docker (nothing for you to do yet)", out2.getvalue())


if __name__ == "__main__":
    unittest.main()
