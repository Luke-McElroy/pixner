"""Device-free regression tests for the Tranche 4 fixes + final coverage audit.

Coverage map (finding -> test class(es); every finding has >= 1 test that would
fail on the pre-fix code):
  P0-1  fail-closed ephemeral guest ............ test_tranche1_fixes.TestEphemeralTriState
  P0-2  behavioral charge proof ................ test_tranche1_fixes.TestChargeBehavior
  P1-1  RAM restart gate ....................... test_tranche2_fixes.TestRamGate
  P1-2  owner-profile verify/manual text ....... test_tranche2_fixes.TestVerifyShProfiles
  P1-3  profile-bound SSH/foreground gate ...... test_tranche2_fixes.TestProfileBoundSsh
  P1-4  saved Terminal settings verified ....... test_tranche2_fixes.TestSettingsVerification
  P1-5  persistence phase + enabled checks ..... test_tranche3_fixes.TestPersistence
  P1-6  remote flock + attach on rerun ......... test_tranche3_fixes.TestRemoteLock
  P1-7  private artifacts + dump cleanup ....... test_tranche1_fixes.TestPrivateArtifacts
  P1-8  deploy .env gate/chmod/--env-file ...... test_tranche1_fixes.TestDeployEnvGuards,
                                                  test_tranche4_fixes.TestDeployStaging
  P2-1  ambiguity refusal ...................... test_tranche2_fixes.TestGuestCommon,
                                                  test_tranche4_fixes.TestUiTapAmbiguity
  P2-2  typed-bootstrap sentinel + --skip-ui ... test_tranche3_fixes.TestSentinelAndSkipUi
  P2-3  staged deploy / real rollback / remove . test_tranche4_fixes.TestDeployStaging,
                                                  TestRollback, TestRemove, TestCliSurface
  P2-4  fail-closed host key + key precedence .. test_tranche3_fixes.TestHostKeyAndKeyResolution
  P2-5  fast doctor + TUI profile dispatch ..... test_tranche4_fixes.TestFastDoctor,
                                                  test_tui.TuiHelperTests
  P2-6  shared pixner_common + PIXEL_VPS_* ..... test_tranche4_fixes.TestPixnerCommon
  P2-7  serial-token redaction ................. test_tui.TuiHelperTests,
                                                  test_scripts_static.TestNoSecrets,
                                                  test_tranche4_fixes.TestPixnerCommon
  UX-1  time-budget log conditional ............ test_tranche3_fixes.TestHeartbeat
          (test_started_strings_scale_with_budget)
  UX-2  heartbeat lines ........................ test_tranche3_fixes.TestHeartbeat
  UX-3  reboot hints static (owner->Guest->...). test_tranche4_fixes.TestRebootHintStatic
  UX-4  status next-step ....................... test_tranche2_fixes.TestStatusNextStep
  UX-5  dashboard glosses ...................... test_tranche2_fixes.TestTuiGlossesAndRefresh,
                                                  test_tui.TuiHelperTests
  UX-6  exit words ............................. test_tranche1_fixes.TestTuiExitWords
  UX-7  --text status refresh .................. test_tranche2_fixes.TestTuiGlossesAndRefresh
          (test_run_text_refreshes_status_after_child)
  UX-8  README links + press-Enter static ...... test_scripts_static.TestReadmeLinks,
                                                  test_tranche4_fixes.TestDocsStatic
  UX-9  WAITING framing ........................ test_tranche3_fixes.TestWaitingFraming
  UX-10 doctor verdict ......................... test_tranche2_fixes.TestDoctorVerdict,
                                                  test_tranche4_fixes.TestFastDoctor

Style: pure helpers + fake ssh/scp/remote objects; nothing touches a phone,
adb, ssh, docker or the network.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import stat
import subprocess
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
import pixner_app.composition as _composition
from pixner_app.infrastructure import adb as _infra_adb
from pixner_app.infrastructure import process as _infra_process
from pixner_app.infrastructure import ssh as _infra_ssh
from pixner_app.infrastructure import state as _infra_state
from pixner_app.infrastructure import ui as _infra_ui
from pixner_app.presentation import helper_clis as _helper_clis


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


def _ns(rc=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


SECRET = "SENTINEL_" + "do-not-print-4b7e1d"


# ---------------------------------------------------------------------------
# P2-6 shared helpers + PIXEL_VPS_* aliases
# ---------------------------------------------------------------------------
class TestPixnerCommon(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.common = _load(SCRIPTS / "pixner_common.py", "pixner_common_t4")
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t4_common")
        cls.ui_tap = _load(SCRIPTS / "ui-tap.py", "ui_tap_t4_common")

    def test_state_dir_alias_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary = os.path.join(tmp, "primary")
            legacy = os.path.join(tmp, "legacy")
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": primary, "PIXEL_VPS_STATE_DIR": legacy}):
                self.assertEqual(self.common.state_dir(), Path(primary))
                self.assertEqual(self.pixner.state_dir(), Path(primary))
                self.assertEqual(self.ui_tap.state_dir(), primary)
            # Pre-rename alias alone still works in both scripts.
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": "", "PIXEL_VPS_STATE_DIR": legacy}):
                self.assertEqual(self.common.state_dir(), Path(legacy))
                self.assertEqual(self.pixner.state_dir(), Path(legacy))
                self.assertEqual(self.ui_tap.state_dir(), legacy)

    def test_state_dir_migration_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old = home / ".local" / "state" / "pixel-vps"
            new = home / ".local" / "state" / "pixner"
            old.mkdir(parents=True)
            env = {"HOME": tmp, "PIXNER_STATE_DIR": "", "PIXEL_VPS_STATE_DIR": ""}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(self.common.state_dir(), new)
                (old / "state.json").write_text("{}", encoding="utf-8")
                self.assertEqual(self.common.state_dir(), old)
                self.assertEqual(self.pixner.state_dir(), old)
                self.assertEqual(self.ui_tap.state_dir(), str(old))
                new.mkdir(parents=True)
                (new / "state.json").write_text("{}", encoding="utf-8")
                self.assertEqual(self.common.state_dir(), new)

    def test_offline_alias(self):
        cases = [
            ({"PIXNER_OFFLINE": "1", "PIXEL_VPS_OFFLINE": ""}, True),
            ({"PIXNER_OFFLINE": "", "PIXEL_VPS_OFFLINE": "1"}, True),
            ({"PIXNER_OFFLINE": "0", "PIXEL_VPS_OFFLINE": "1"}, False),
            ({"PIXNER_OFFLINE": "", "PIXEL_VPS_OFFLINE": ""}, False),
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env):
                    self.assertEqual(self.common.offline_mode(), expected)
                    self.assertEqual(self.pixner.offline_mode(), expected)

    def test_find_adb_shared(self):
        with tempfile.TemporaryDirectory() as tmp:
            adb = Path(tmp) / "adb"
            adb.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(adb, 0o755)
            with mock.patch.dict(os.environ, {"ADB": str(adb)}):
                self.assertEqual(self.common.find_adb(), str(adb))
                self.assertEqual(self.pixner.find_adb(), str(adb))
                self.assertEqual(self.ui_tap.find_adb(), str(adb))
            bad = Path(tmp) / "not-executable"
            bad.write_text("x", encoding="utf-8")
            with mock.patch.dict(os.environ, {"ADB": str(bad)}):
                with self.assertRaises(self.common.AdbLookupError) as cm:
                    self.common.find_adb()
                self.assertEqual(cm.exception.kind, "env")
                with self.assertRaises(self.pixner.PixelError):
                    self.pixner.find_adb()
                with self.assertRaises(self.ui_tap.UiTapError):
                    self.ui_tap.find_adb()
            with self.assertRaises(self.ui_tap.UiTapError):
                self.ui_tap.find_adb(str(Path(tmp) / "missing-adb"))

    def test_serial_redaction_shared(self):
        serial = "SN" + "0123456789ABCDEF"[:14]
        self.assertEqual(len(serial), 16)
        red = self.common.redact_serials("device %s attached" % serial)
        self.assertNotIn(serial, red)
        self.assertIn("[redacted]", red)
        self.assertEqual(
            self.pixner.pixner_common.SERIAL_TOKEN_RE.pattern,
            self.common.SERIAL_TOKEN_RE.pattern,
        )


# ---------------------------------------------------------------------------
# P2-5 fast doctor
# ---------------------------------------------------------------------------
BATTERY_TEXT = "AC powered: true\nlevel: 80\nstatus: 4\nCharging state: 4\nCharging policy: 2\n"


class _FakeDoctorAdb:
    def __init__(self, path, states=("device",)):
        self.path = path
        self.states = list(states)
        self.calls = []

    def run(self, *args, timeout=30):
        self.calls.append(("run",) + args)
        return _ns(0, "Android Debug Bridge version 1.0.41\n")

    def shell(self, *args, timeout=30):
        self.calls.append(("shell",) + args)
        if tuple(args) == ("am", "get-current-user"):
            return _ns(0, "0\n")
        if tuple(args) == ("getprop", "ro.build.version.sdk"):
            return _ns(0, "34\n")
        if tuple(args) == ("getprop", "ro.build.id"):
            return _ns(0, "CP3A.TEST\n")
        if tuple(args) == ("dumpsys", "battery"):
            return _ns(0, BATTERY_TEXT)
        if tuple(args[:2]) == ("dumpsys", "package"):
            return _ns(0, "installed=true enabled=1 versionName=1.0\n")
        return _ns(0, "")

    def devices(self, timeout=15):
        return (list(self.states), 0, "")

    def forward_list(self):
        self.calls.append(("forward_list",))
        return []


class TestFastDoctor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t4_fastdoctor")

    def _run(self, args, adb_cls=None, find_side_effect=None):
        p = self.pixner
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PIXNER_STATE_DIR": str(Path(tmp) / "state")}
            with mock.patch.dict(os.environ, env), \
                 contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                if find_side_effect is not None:
                    find = mock.patch.object(_infra_adb, "find_adb", side_effect=find_side_effect)
                else:
                    find = mock.patch.object(_infra_adb, "find_adb", return_value="/tmp/fake-adb")
                with find, \
                     mock.patch.object(_infra_adb, "Adb", side_effect=(adb_cls or _FakeDoctorAdb)), \
                     mock.patch.object(_infra_process, "run_cmd", return_value=_ns(0, "Android Debug Bridge version 1.0.41\n")):
                    rc = p.cmd_doctor(args)
        return rc, buf.getvalue()

    def test_fast_verdict_matrix(self):
        v = self.pixner.fast_doctor_verdict
        self.assertEqual(
            v(False, False),
            "verdict: unknown — doctor could not read the device (adb not found)",
        )
        self.assertEqual(
            v(True, False),
            "verdict: no phone attached — plug it in, unlock it, and accept the USB debugging prompt, then rerun doctor",
        )
        self.assertEqual(
            v(True, True),
            "verdict: partial (--fast) — phone attached, battery read; full doctor for ssh/docker",
        )

    def test_fast_doctor_skips_ssh_and_docker_sections(self):
        p = self.pixner
        adb = _FakeDoctorAdb("/tmp/fake-adb")
        boom = AssertionError("--fast must not call ssh/docker/package probes")
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            env = {"PIXNER_STATE_DIR": str(Path(tmp) / "state")}
            with mock.patch.dict(os.environ, env), \
                 contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()), \
                 mock.patch.object(_infra_adb, "find_adb", return_value="/tmp/fake-adb"), \
                 mock.patch.object(_infra_adb, "Adb", side_effect=lambda path: adb), \
                 mock.patch.object(_infra_process, "run_cmd", return_value=_ns(0, "Android Debug Bridge version 1.0.41\n")), \
                 mock.patch.object(_infra_ssh, "ssh_probe", side_effect=boom), \
                 mock.patch.object(_app_device, "fetch_users", side_effect=boom), \
                 mock.patch.object(_app_device, "dumpsys_pkg_user", side_effect=boom):
                rc = p.cmd_doctor(SimpleNamespace(out=None, fast=True))
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        self.assertIn("ssh: skipped (--fast)", text)
        self.assertIn("docker: skipped (--fast)", text)
        self.assertIn("devices: count=1 states=device", text)
        self.assertIn("battery: level: 80", text)
        self.assertIn("battery: Charging policy: 2", text)
        self.assertNotIn("docker ps:", text)
        self.assertNotIn("sshd -T", text)
        self.assertNotIn("current user:", text)
        lines = [l for l in text.strip().splitlines() if l.strip()]
        self.assertEqual(
            lines[-1],
            "verdict: partial (--fast) — phone attached, battery read; full doctor for ssh/docker",
        )
        self.assertNotIn(("forward_list",), adb.calls)

    def test_fast_doctor_no_device(self):
        p = self.pixner
        rc, text = self._run(
            SimpleNamespace(out=None, fast=True),
            adb_cls=lambda path: _FakeDoctorAdb(path, states=()),
        )
        self.assertEqual(rc, 0)
        lines = [l for l in text.strip().splitlines() if l.strip()]
        self.assertEqual(
            lines[-1],
            "verdict: no phone attached — plug it in, unlock it, and accept the USB debugging prompt, then rerun doctor",
        )

    def test_fast_doctor_no_adb_still_exits_zero(self):
        rc, text = self._run(
            SimpleNamespace(out=None, fast=True),
            find_side_effect=self.pixner.PixelError("no adb"),
        )
        self.assertEqual(rc, 0)
        lines = [l for l in text.strip().splitlines() if l.strip()]
        self.assertEqual(
            lines[-1],
            "verdict: unknown — doctor could not read the device (adb not found)",
        )

    def test_full_doctor_still_reports_current_user_and_ssh(self):
        p = self.pixner
        rc, text = self._run(
            SimpleNamespace(out=None, fast=False),
            adb_cls=lambda path: _FakeDoctorAdb(path),
        )
        self.assertEqual(rc, 0)
        self.assertIn("current user: 0", text)
        # Environment-dependent branch: with a host key present doctor probes
        # the forward; without one (CI runners) it reports the missing key.
        # Either way ssh is down and the verdict below must say so.
        self.assertTrue(
            any(
                s in text
                for s in (
                    "ssh: no adb forward tcp:8022 present",
                    "ssh: no key at",
                )
            ),
            text,
        )
        self.assertNotIn("skipped (--fast)", text)
        lines = [l for l in text.strip().splitlines() if l.strip()]
        self.assertEqual(
            lines[-1],
            'verdict: ssh is down — the VM is not reachable from this computer; see the hint under "ssh:" above',
        )


# ---------------------------------------------------------------------------
# P2-3 deploy staging / streaming / swap
# ---------------------------------------------------------------------------
class _FakeDeployAdb:
    def __init__(self):
        self.path = "/tmp/fake-adb"
        self.forwards = []

    def devices(self):
        return (["device"], 0, "")

    def shell(self, *args, timeout=30):
        if tuple(args) == ("am", "get-current-user"):
            return _ns(0, "10\n")
        return _ns(0, "")

    def ensure_forward(self, port):
        self.forwards.append(port)
        return True


def _make_app(tmp, name="app", compose=False, env=True):
    src = Path(tmp) / name
    src.mkdir()
    if compose:
        (src / "docker-compose.yml").write_text(
            "services:\n  app:\n    build: .\n    ports:\n      - '8024:80'\n",
            encoding="utf-8",
        )
    else:
        (src / "Dockerfile").write_text("FROM scratch\nCOPY . /app\n", encoding="utf-8")
    if env:
        (src / ".env").write_text("API_KEY=%s\n" % SECRET, encoding="utf-8")
        (src / ".dockerignore").write_text(".env\n.env.*\n", encoding="utf-8")
    return src


class _DeployHarness:
    """Fake ssh/scp/remote_long_run layer for _deploy_locked / _rollback_locked."""

    def __init__(self, p, app_dir, moved=True, build_rc=0, start_rc=0,
                 digest_override=None, env_mode="600", build_timed_out=False):
        self.p = p
        self.app_dir = Path(app_dir)
        self.moved = moved
        self.build_rc = build_rc
        self.start_rc = start_rc
        self.digest_override = digest_override
        self.env_mode = env_mode
        self.build_timed_out = build_timed_out
        self.commands = []
        self.jobs = []          # (job_name, script)
        self.stream_calls = []  # (cmd, path, existed, mode, digest)
        self.scp_calls = []     # (local, remote)
        self.cleanups = []
        self.swap_ts = None

    # -- fakes -----------------------------------------------------------
    def ssh_exec(self, key, cmd, timeout=20, input=None, allow_reset=None):
        self.commands.append(cmd)
        if cmd == "true":
            return _ns(0)
        if "tar -xzf" in cmd:
            return _ns(0)
        if "sha256sum" in cmd and ".staging-" in cmd:
            lines = []
            for fname in self._check_files():
                lines.append("%s  %s" % (self.p.sha256_file(self.app_dir / fname), fname))
            return _ns(0, "\n".join(lines) + "\n")
        if "chmod 600" in cmd:
            return _ns(0, self.env_mode + "\n")
        if "PIXNER_SWAPPED" in cmd:
            prev = self.p.deploy_prev_name("web", self._ts_from_cmd(cmd))
            return _ns(0, "PIXNER_SWAPPED moved=%d prev=%s\n" % (1 if self.moved else 0, prev))
        if cmd.startswith('rm -rf "$HOME/apps/.staging-'):
            self.cleanups.append(cmd)
            return _ns(0)
        return _ns(0)

    def _check_files(self):
        names = []
        for cand in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            if (self.app_dir / cand).is_file():
                names.append(cand)
                break
        if (self.app_dir / "Dockerfile").is_file():
            names.append("Dockerfile")
        return names

    def _ts_from_cmd(self, cmd):
        # deploy_swap_cmd embeds prev="<name>.prev-<ts>"
        for line in cmd.splitlines():
            if line.strip().startswith('prev="'):
                base = line.split('prev="', 1)[1].rstrip('"')
                return base.rsplit(".prev-", 1)[1]
        return "ts"

    def ssh_stream_file(self, key, cmd, local_path, timeout=300):
        path = Path(local_path)
        digest = self.p.sha256_file(path)
        self.stream_calls.append((cmd, str(path), path.exists(), _mode(path), digest))
        out_digest = self.digest_override if self.digest_override is not None else digest
        return subprocess.CompletedProcess(
            ["ssh"], 0, ("%s  /tmp/upload.tar\n" % out_digest).encode(), b""
        )

    def scp_to(self, key, local, remote_dir="~/"):
        self.scp_calls.append((str(local), remote_dir))
        return True

    def remote_long_run(self, key, name, script, timeout=900, poll=4, progress=None):
        self.jobs.append((name, script))
        if len(self.jobs) == 1:
            rc = self.build_rc
            timed_out = self.build_timed_out
            log_text = "build failed line\n" if rc else "build ok\n"
        else:
            rc = self.start_rc
            timed_out = False
            log_text = "start failed line\n" if rc else "start ok\n"
        return {"rc": rc, "log": log_text, "timed_out": timed_out,
                "already_running": False, "run_dir": None, "message": None}


class TestDeployStaging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t4_deploy")

    def _run_deploy(self, harness, app_dir, state=None, compose=False):
        p = self.pixner
        saved = {}

        def fake_save(st):
            saved.clear()
            saved.update(st)

        args = SimpleNamespace(
            dir=str(app_dir), port=8024, name="web", container_port=80,
            skip_port_control_ui=True, non_interactive=True,
        )
        adb = _FakeDeployAdb()
        state = dict(state or {})
        logs = []
        out = io.StringIO()
        with mock.patch.object(_app_deploy, "_app_preflight", return_value=("/tmp/key", state, "guest", 10, adb)), \
             mock.patch.object(_infra_state, "load_state", side_effect=lambda: state), \
             mock.patch.object(_infra_state, "save_state", side_effect=fake_save), \
             mock.patch.object(_infra_ssh, "ssh_exec", side_effect=harness.ssh_exec), \
             mock.patch.object(_infra_ssh, "ssh_stream_file", side_effect=harness.ssh_stream_file), \
             mock.patch.object(_infra_ssh, "scp_to", side_effect=harness.scp_to), \
             mock.patch.object(_infra_ssh, "remote_long_run", side_effect=harness.remote_long_run), \
             mock.patch.object(_app_deploy, "_in_vm_http", return_value="200"), \
             mock.patch.object(_app_deploy, "_host_http", return_value="200"), \
             mock.patch.object(_composition, "log", side_effect=lambda msg: logs.append(str(msg))), \
             contextlib.redirect_stdout(out):
            rc = p._deploy_locked(args)
        return rc, out.getvalue(), logs, saved, harness

    def test_spool_deploy_tar_is_private_file_not_bytes(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            src = _make_app(tmp)
            path, digest = p.spool_deploy_tar(src)
            try:
                self.assertIsInstance(path, Path)
                self.assertTrue(path.is_file())
                self.assertEqual(_mode(path), 0o600)
                self.assertEqual(len(digest), 64)
                self.assertEqual(digest, p.sha256_file(path))
                listing = subprocess.run(
                    ["tar", "-tzf", str(path)], capture_output=True, text=True, timeout=30
                ).stdout.splitlines()
                self.assertIn("./Dockerfile", listing)
                self.assertNotIn("./.env", listing)
                self.assertFalse(any(line.endswith("/.env") for line in listing))
            finally:
                path.unlink()

    def test_deploy_stages_streams_verifies_and_swaps(self):
        p = self.pixner
        old_record = {"name": "web", "port": 8024, "dir": "web", "mode": "dockerfile",
                      "container_port": 80, "image": "pixner/web:old", "updated_at": "old"}
        state = {"schema": 1, "phases": {}, "deploy": old_record}
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(tmp)
            harness = _DeployHarness(p, app, moved=True)
            rc, stdout, logs, saved, _h = self._run_deploy(harness, app, state=state)
        self.assertEqual(rc, 0, stdout)

        # 1. tar spooled to a private temp FILE and streamed from that file; deleted after.
        self.assertEqual(len(harness.stream_calls), 1)
        cmd, path, existed, mode, _digest = harness.stream_calls[0]
        self.assertTrue(existed, "tar file must exist while streaming")
        self.assertEqual(mode, 0o600)
        self.assertIn('$HOME/apps/.staging-web-', cmd)
        self.assertTrue(path.endswith(".tar.gz"))
        self.assertFalse(os.path.exists(path), "temp tar must be deleted in finally")
        self.assertNotIn(SECRET, " ".join(harness.commands))
        # 2. extracted + build files hashed in staging.
        self.assertTrue(any("tar -xzf" in c and ".staging-web-" in c for c in harness.commands))
        self.assertTrue(any("sha256sum" in c and ".staging-web-" in c for c in harness.commands))
        # 3. .env transferred into staging (not the live dir) and chmod 600 verified there.
        self.assertEqual(len(harness.scp_calls), 1)
        self.assertTrue(harness.scp_calls[0][1].startswith("$HOME/apps/.staging-web-"))
        self.assertTrue(harness.scp_calls[0][1].endswith("/.env"))
        self.assertTrue(any("chmod 600" in c and ".staging-web-" in c for c in harness.commands))
        # 4. build happened in staging with a versioned bare tag; swap; start from live dir.
        self.assertEqual(len(harness.jobs), 2)
        self.assertEqual(harness.jobs[0][0], "deploy-web")
        self.assertIn("cd \"$HOME/apps/.staging-web-", harness.jobs[0][1])
        self.assertRegex(harness.jobs[0][1], r"docker build -t pixner/web:[0-9T]+-[0-9a-f]+ \.")
        self.assertNotIn(".staging-", harness.jobs[1][1])
        self.assertIn("docker run -d --name web --restart unless-stopped", harness.jobs[1][1])
        self.assertIn('--env-file "$HOME/apps/web/.env"', harness.jobs[1][1])
        self.assertIn('-p 8024:80 pixner/web:', harness.jobs[1][1])
        swap_cmds = [c for c in harness.commands if "PIXNER_SWAPPED" in c]
        self.assertEqual(len(swap_cmds), 1)
        self.assertIn('mv "$name" "$prev"', swap_cmds[0])
        self.assertIn('mv "$stage" "$name"', swap_cmds[0])
        self.assertEqual(harness.cleanups, [])
        # 5. honest next steps: rollback + remove commands printed.
        self.assertIn("deploy: rollback: python3 scripts/pixner.py rollback --name web", stdout)
        self.assertIn("deploy: remove: python3 scripts/pixner.py remove --name web", stdout)
        self.assertIn("previous version kept at ~/apps/web.prev-", stdout)
        self.assertIn("mode 600 verified", stdout)
        # 6. state records current + prev additively; secret never stored/printed.
        self.assertEqual(saved["deploy"]["name"], "web")
        self.assertTrue(saved["deploy"]["image"].startswith("pixner/web:"))
        entry = saved["app_deploys"]["web"]
        self.assertEqual(entry["current"]["image"], saved["deploy"]["image"])
        self.assertEqual(entry["prev"]["image"], "pixner/web:old")
        blob = stdout + "\n".join(logs) + "\n".join(harness.commands) + "\n".join(str(j) for j in harness.jobs) + repr(saved)
        self.assertNotIn(SECRET, blob)

    def test_first_deploy_prints_no_rollback_line_but_remove_line(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(tmp)
            harness = _DeployHarness(p, app, moved=False)
            rc, stdout, _logs, saved, _h = self._run_deploy(harness, app, state={"schema": 1, "phases": {}})
        self.assertEqual(rc, 0)
        self.assertNotIn("deploy: rollback:", stdout)
        self.assertNotIn("rollback --name web", stdout)
        self.assertIn("deploy: remove: python3 scripts/pixner.py remove --name web", stdout)
        self.assertIn("first deploy; no previous version kept", stdout)
        self.assertEqual(saved["app_deploys"]["web"]["prev"], None)

    def test_hash_mismatch_aborts_before_swap_and_cleans_staging(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(tmp)
            harness = _DeployHarness(p, app, digest_override="0" * 64)
            with self.assertRaises(p.PixelError) as cm:
                self._run_deploy(harness, app, state={"schema": 1, "phases": {}})
            self.assertFalse(os.path.exists(harness.stream_calls[0][1]))
        msg = str(cm.exception)
        self.assertIn("sha256 mismatch for the uploaded archive", msg)
        self.assertIn("current deployment at ~/apps/web was not touched", msg)
        self.assertIn("staging cleaned", msg)
        self.assertEqual(len(harness.jobs), 0)
        self.assertFalse(any("PIXNER_SWAPPED" in c for c in harness.commands))
        self.assertEqual(len(harness.cleanups), 1)
        self.assertIn(".staging-web-", harness.cleanups[0])

    def test_failed_build_leaves_current_intact_and_cleans_staging(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(tmp)
            harness = _DeployHarness(p, app, build_rc=1)
            with self.assertRaises(p.PixelError) as cm:
                self._run_deploy(harness, app, state={"schema": 1, "phases": {}})
        msg = str(cm.exception)
        self.assertIn("failed in staging (exit 1)", msg)
        self.assertIn("current deployment at ~/apps/web was not touched", msg)
        self.assertIn("staging cleaned", msg)
        self.assertEqual(len(harness.jobs), 1, "must not start the container after a failed build")
        self.assertFalse(any("PIXNER_SWAPPED" in c for c in harness.commands))
        self.assertEqual(len(harness.cleanups), 1)

    def test_build_timeout_leaves_staging_and_current_intact(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(tmp)
            harness = _DeployHarness(p, app, build_timed_out=True)
            with self.assertRaises(p.PixelError) as cm:
                self._run_deploy(harness, app, state={"schema": 1, "phases": {}})
        msg = str(cm.exception)
        self.assertIn("still running in the VM after 900s", msg)
        self.assertIn("Staging dir ~/apps/.staging-web-", msg)
        self.assertIn("current deployment at ~/apps/web was not touched", msg)
        self.assertFalse(any("PIXNER_SWAPPED" in c for c in harness.commands))
        self.assertEqual(harness.cleanups, [], "timed-out staging is left in place on purpose")

    def test_env_mode_failure_in_staging_aborts_before_build(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(tmp)
            harness = _DeployHarness(p, app, env_mode="644")
            with self.assertRaises(p.PixelError) as cm:
                self._run_deploy(harness, app, state={"schema": 1, "phases": {}})
        msg = str(cm.exception)
        self.assertIn("expected mode 600", msg)
        self.assertIn("staging cleaned", msg)
        self.assertNotIn(SECRET, msg)
        self.assertEqual(len(harness.jobs), 0)
        self.assertEqual(len(harness.cleanups), 1)

    def test_compose_project_pinned_and_built_in_staging(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            app = _make_app(tmp, compose=True, env=False)
            harness = _DeployHarness(p, app, moved=False)
            rc, stdout, _logs, saved, _h = self._run_deploy(harness, app, state={"schema": 1, "phases": {}}, compose=True)
        self.assertEqual(rc, 0, stdout)
        build = harness.jobs[0][1]
        start = harness.jobs[1][1]
        self.assertIn('cd "$HOME/apps/.staging-web-', build)
        self.assertIn("docker compose -p web build", build)
        self.assertIn('cd "$HOME/apps/web"', start)
        self.assertIn("docker compose -p web up -d --no-build", start)
        self.assertEqual(saved["deploy"]["mode"], "compose")
        self.assertIsNone(saved["deploy"]["image"])
        self.assertEqual(p.compose_project("my.app"), "my-app")

    def test_pure_helpers(self):
        p = self.pixner
        self.assertEqual(p.deploy_staging_name("web", "tok"), ".staging-web-tok")
        self.assertEqual(p.deploy_prev_name("web", "20260101T000000"), "web.prev-20260101T000000")
        self.assertEqual(
            p.parse_swap_output("PIXNER_SWAPPED moved=1 prev=web.prev-20260101T000000\n"),
            (True, "web.prev-20260101T000000"),
        )
        self.assertEqual(p.parse_swap_output("PIXNER_SWAPPED moved=0 prev=web.prev-x\n"), (False, "web.prev-x"))
        self.assertEqual(p.parse_swap_output(""), (False, None))
        self.assertEqual(p.parse_digest("abc " + "a" * 64 + "  file\n"), "a" * 64)
        self.assertIsNone(p.parse_digest("nothing"))
        order = p.parse_prev_dirs("web.prev-20260102T000000\nweb.prev-20260101T000000\nother.prev-1\n", "web")
        self.assertEqual(order, ["web.prev-20260101T000000", "web.prev-20260102T000000"])
        self.assertIn('echo "no previous version to roll back to"', p.rollback_swap_cmd("web", "web.prev-1", "ts"))


# ---------------------------------------------------------------------------
# P2-3 rollback
# ---------------------------------------------------------------------------
class _RollbackHarness(_DeployHarness):
    def __init__(self, p, prev_dirs=None, has_compose=False, has_env=True, swap_rc=0, restart_rc=0, aside_moved=True):
        super().__init__(p, "/tmp", moved=True, start_rc=restart_rc)
        self.prev_dirs = prev_dirs if prev_dirs is not None else []
        self.has_compose = has_compose
        self.has_env = has_env
        self.swap_rc = swap_rc
        self.aside_moved = aside_moved
        self.rollback_cmds = []
        self.restart_scripts = []

    def ssh_exec(self, key, cmd, timeout=20, input=None, allow_reset=None):
        self.commands.append(cmd)
        if "ls -1d" in cmd:
            return _ns(0, "\n".join(self.prev_dirs) + ("\n" if self.prev_dirs else ""))
        if "PIXNER_ROLLED_BACK" in cmd:
            self.rollback_cmds.append(cmd)
            return _ns(
                self.swap_rc,
                "PIXNER_ROLLED_BACK restored=web aside=web.prev-ts moved=%d\n" % (1 if self.aside_moved else 0),
                "no previous version to roll back to" if self.swap_rc == 3 else "",
            )
        if "docker-compose.yml" in cmd:
            return _ns(0, "yes\n" if self.has_compose else "")
        if "test -f" in cmd and ".env" in cmd:
            return _ns(0, "yes\n" if self.has_env else "no\n")
        return _ns(0)

    def remote_long_run(self, key, name, script, timeout=900, poll=4, progress=None):
        self.restart_scripts.append((name, script))
        return {"rc": self.start_rc, "log": "" if self.start_rc == 0 else "restart failed\n",
                "timed_out": False, "already_running": False, "run_dir": None, "message": None}


class TestRollback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t4_rollback")

    def _run(self, harness, state, in_vm="200"):
        p = self.pixner
        saved = {}

        def fake_save(st):
            saved.clear()
            saved.update(st)

        args = SimpleNamespace(name="web")
        adb = _FakeDeployAdb()
        state = dict(state)
        logs = []
        out = io.StringIO()
        clock = {"t": 0.0}

        def fake_time():
            clock["t"] += 10.0
            return clock["t"]

        with mock.patch.object(_app_deploy, "_app_preflight", return_value=("/tmp/key", state, "guest", 10, adb)), \
             mock.patch.object(_infra_state, "load_state", side_effect=lambda: state), \
             mock.patch.object(_infra_state, "save_state", side_effect=fake_save), \
             mock.patch.object(_infra_ssh, "ssh_exec", side_effect=harness.ssh_exec), \
             mock.patch.object(_infra_ssh, "remote_long_run", side_effect=harness.remote_long_run), \
             mock.patch.object(_app_deploy, "_in_vm_http", return_value=in_vm), \
             mock.patch.object(p.time, "sleep", lambda s: None), \
             mock.patch.object(p.time, "time", side_effect=fake_time), \
             mock.patch.object(_composition, "log", side_effect=lambda msg: logs.append(str(msg))), \
             contextlib.redirect_stdout(out):
            rc = p._rollback_locked(args)
        return rc, out.getvalue(), logs, saved, adb

    def _state(self, cur_image="pixner/web:new", prev_image="pixner/web:old"):
        return {
            "schema": 1,
            "phases": {},
            "deploy": {"name": "web", "port": 8024, "mode": "dockerfile",
                       "container_port": 80, "image": cur_image},
            "app_deploys": {"web": {
                "current": {"name": "web", "port": 8024, "mode": "dockerfile",
                            "container_port": 80, "image": cur_image},
                "prev": {"name": "web", "port": 8024, "mode": "dockerfile",
                         "container_port": 80, "image": prev_image},
            }},
        }

    def test_no_prev_errors_clearly(self):
        p = self.pixner
        harness = _RollbackHarness(p, prev_dirs=[])
        with self.assertRaises(p.PixelError) as cm:
            self._run(harness, self._state())
        self.assertIn("no previous version to roll back to", str(cm.exception))
        self.assertEqual(harness.rollback_cmds, [])
        self.assertEqual(harness.restart_scripts, [])

    def test_rollback_restores_newest_prev_and_restarts(self):
        p = self.pixner
        harness = _RollbackHarness(
            p,
            prev_dirs=["web.prev-20260101T000000", "web.prev-20260102T000000"],
            has_compose=False, has_env=True,
        )
        rc, stdout, _logs, saved, adb = self._run(harness, self._state())
        self.assertEqual(rc, 0, stdout)
        self.assertEqual(len(harness.rollback_cmds), 1)
        swap = harness.rollback_cmds[0]
        self.assertIn('prev="web.prev-20260102T000000"', swap)
        self.assertIn('if [ -e "$name" ]; then mv "$name" "$aside"; moved=1; fi', swap)
        self.assertIn('mv "$prev" "$name"', swap)
        self.assertIn('echo "no previous version to roll back to"', swap)
        self.assertEqual(len(harness.restart_scripts), 1)
        job, script = harness.restart_scripts[0]
        self.assertEqual(job, "deploy-web")
        self.assertIn("docker run -d --name web", script)
        self.assertIn("pixner/web:old", script)
        self.assertIn('--env-file "$HOME/apps/web/.env"', script)
        self.assertIn("rollback: restored ~/apps/web.prev-20260102T000000 -> ~/apps/web", stdout)
        self.assertIn("rollback: the version that was live is kept at ~/apps/web.prev-", stdout)
        self.assertIn("rollback: started", stdout)
        self.assertIn("http://127.0.0.1:8024/ -> 200", stdout)
        self.assertIn("rollback: remove: python3 scripts/pixner.py remove --name web", stdout)
        self.assertIn("python3 scripts/pixner.py rollback --name web", stdout)
        self.assertIn(8024, adb.forwards)
        # state now: current = old, prev = whatever was live before this rollback
        self.assertEqual(saved["deploy"]["image"], "pixner/web:old")
        entry = saved["app_deploys"]["web"]
        self.assertEqual(entry["current"]["image"], "pixner/web:old")
        self.assertEqual(entry["prev"]["image"], "pixner/web:new")

    def test_rollback_compose_uses_up_no_build(self):
        p = self.pixner
        state = self._state()
        state["deploy"]["mode"] = "compose"
        state["deploy"]["image"] = None
        state["app_deploys"]["web"]["current"] = {"name": "web", "port": 8024, "mode": "compose", "container_port": None, "image": None}
        state["app_deploys"]["web"]["prev"] = {"name": "web", "port": 8024, "mode": "compose", "container_port": None, "image": None}
        harness = _RollbackHarness(p, prev_dirs=["web.prev-20260101T000000"], has_compose=True, has_env=False)
        rc, stdout, _logs, _saved, _adb = self._run(harness, state)
        self.assertEqual(rc, 0, stdout)
        _job, script = harness.restart_scripts[0]
        self.assertIn('cd "$HOME/apps/web"', script)
        self.assertIn("docker compose -p web up -d --no-build", script)

    def test_rollback_plan_pure_fallback_and_errors(self):
        p = self.pixner
        plan = p.rollback_plan(
            {"mode": "dockerfile", "port": 8024, "container_port": 80, "image": "pixner/web:old"},
            None, False, "web",
        )
        self.assertEqual(plan, {"mode": "dockerfile", "port": 8024, "cport": 80, "image": "pixner/web:old"})
        plan = p.rollback_plan(None, {"port": 8025, "container_port": 3000}, True, "web")
        self.assertEqual(plan, {"mode": "compose", "port": 8025, "cport": 3000, "image": None})
        with self.assertRaises(p.PixelError) as cm:
            p.rollback_plan(None, None, False, "web")
        self.assertIn("no recorded port", str(cm.exception))
        with self.assertRaises(p.PixelError) as cm:
            p.rollback_plan({"mode": "dockerfile", "port": 8024}, None, False, "web")
        self.assertIn("--container-port", str(cm.exception))

    def test_rollback_restart_script_variants(self):
        p = self.pixner
        compose = p.rollback_restart_script("web", {"mode": "compose", "port": 8024, "cport": None, "image": None}, False)
        self.assertIn("docker compose -p web up -d --no-build", compose)
        self.assertIn('cd "$HOME/apps/web"', compose)
        bare_img = p.rollback_restart_script("web", {"mode": "dockerfile", "port": 8024, "cport": 80, "image": "pixner/web:old"}, True)
        self.assertIn("docker run -d --name web", bare_img)
        self.assertIn("pixner/web:old", bare_img)
        self.assertIn('--env-file "$HOME/apps/web/.env"', bare_img)
        bare_noimg = p.rollback_restart_script("web", {"mode": "dockerfile", "port": 8024, "cport": 80, "image": None}, False)
        self.assertIn("docker build -t pixner/web .", bare_noimg)

    def test_rollback_without_live_dir_does_not_offer_rollback_again(self):
        p = self.pixner
        harness = _RollbackHarness(p, prev_dirs=["web.prev-20260101T000000"], aside_moved=False)
        rc, stdout, _logs, saved, _adb = self._run(harness, self._state())
        self.assertEqual(rc, 0, stdout)
        self.assertIn("no live dir existed to keep aside", stdout)
        self.assertNotIn("rollback again", stdout)
        self.assertIsNone(saved["app_deploys"]["web"]["prev"])

    def test_rollback_no_answer_fails(self):
        p = self.pixner
        harness = _RollbackHarness(p, prev_dirs=["web.prev-20260101T000000"])
        with self.assertRaises(p.PixelError) as cm:
            self._run(harness, self._state(), in_vm=None)
        self.assertIn("does not answer inside the VM", str(cm.exception))


# ---------------------------------------------------------------------------
# P2-3 remove (honest rename of the old stop/remove-only action)
# ---------------------------------------------------------------------------
class TestRemove(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t4_remove")

    def _run(self, state, has_compose=False, remove_rc=0):
        p = self.pixner
        commands = []
        args = SimpleNamespace(name="web")
        adb = _FakeDeployAdb()

        def fake_exec(key, cmd, timeout=20, input=None, allow_reset=None):
            commands.append(cmd)
            if "docker-compose.yml" in cmd:
                return _ns(0, "yes\n" if has_compose else "")
            if "docker compose -p" in cmd or "docker rm -f web" in cmd:
                return _ns(remove_rc, "", "" if remove_rc == 0 else "Error response from daemon")
            return _ns(0)

        out = io.StringIO()
        logs = []
        with mock.patch.object(_app_deploy, "_app_preflight", return_value=("/tmp/key", dict(state), "guest", 10, adb)), \
             mock.patch.object(_infra_ssh, "ssh_exec", side_effect=fake_exec), \
             mock.patch.object(_composition, "log", side_effect=lambda msg: logs.append(str(msg))), \
             contextlib.redirect_stdout(out):
            rc = p._remove_locked(args)
        return rc, out.getvalue(), commands

    def test_remove_bare_stops_container_and_images_keeps_dirs(self):
        state = {"schema": 1, "phases": {},
                 "deploy": {"name": "web", "mode": "dockerfile", "port": 8024, "container_port": 80}}
        rc, stdout, commands = self._run(state)
        self.assertEqual(rc, 0, stdout)
        remove_cmd = [c for c in commands if "docker rm -f web" in c][0]
        self.assertIn("docker rm -f web", remove_cmd)
        self.assertIn("docker rmi -f", remove_cmd)
        self.assertIn("pixner/web", remove_cmd)
        self.assertNotIn("rm -rf", remove_cmd)
        self.assertIn("stopped and removed the running container(s) for web", stdout)
        self.assertIn("left in place", stdout)
        self.assertNotIn("rollback:", stdout)
        self.assertNotIn("rollback --name", stdout)

    def test_remove_compose_uses_compose_down_keeps_dirs(self):
        state = {"schema": 1, "phases": {},
                 "deploy": {"name": "web", "mode": "compose", "port": 8024, "container_port": None}}
        rc, stdout, commands = self._run(state)
        self.assertEqual(rc, 0, stdout)
        remove_cmd = [c for c in commands if "docker compose -p web down" in c][0]
        self.assertNotIn("rm -rf", remove_cmd)
        self.assertNotIn("rollback:", stdout)
        self.assertIn("nothing was rolled back", stdout)

    def test_remove_infers_mode_when_state_missing(self):
        rc, stdout, commands = self._run({}, has_compose=True)
        self.assertEqual(rc, 0, stdout)
        self.assertTrue(any("docker compose -p web down" in c for c in commands))

    def test_remove_failure_reports(self):
        state = {"schema": 1, "phases": {},
                 "deploy": {"name": "web", "mode": "dockerfile", "port": 8024, "container_port": 80}}
        with self.assertRaises(self.pixner.PixelError) as cm:
            self._run(state, remove_rc=1)
        self.assertIn("failed to stop/remove", str(cm.exception))

    def test_remove_script_pure(self):
        p = self.pixner
        bare = p.remove_script("web", "dockerfile")
        self.assertIn("docker rm -f web", bare)
        self.assertNotIn("rm -rf", bare)
        compose = p.remove_script("web", "compose")
        self.assertIn("docker compose -p web down", compose)
        self.assertNotIn("rm -rf", compose)


# ---------------------------------------------------------------------------
# CLI surface + state schema 1 additive
# ---------------------------------------------------------------------------
class TestCliSurface(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t4_cli")

    def test_deploy_defaults_preserved(self):
        p = self.pixner
        parser = p.build_parser()
        args = parser.parse_args(["deploy", "--dir", "/srv/app", "--port", "8024"])
        self.assertEqual(args.dir, "/srv/app")
        self.assertEqual(args.port, 8024)
        self.assertIsNone(args.name)
        self.assertIsNone(args.container_port)
        self.assertFalse(args.skip_port_control_ui)
        self.assertIs(args.func, p.cmd_deploy)
        args = parser.parse_args(["deploy", "--dir", "x", "--port", "8024", "--name", "web", "--container-port", "80"])
        self.assertEqual(args.name, "web")
        self.assertEqual(args.container_port, 80)

    def test_rollback_remove_doctor_fast_flags(self):
        p = self.pixner
        parser = p.build_parser()
        rb = parser.parse_args(["rollback", "--name", "web"])
        self.assertEqual(rb.cmd, "rollback")
        self.assertEqual(rb.name, "web")
        self.assertIs(rb.func, p.cmd_rollback)
        rm = parser.parse_args(["remove", "--name", "web"])
        self.assertEqual(rm.cmd, "remove")
        self.assertIs(rm.func, p.cmd_remove)
        doc = parser.parse_args(["doctor", "--fast"])
        self.assertTrue(doc.fast)
        self.assertIs(doc.func, p.cmd_doctor)
        self.assertFalse(parser.parse_args(["doctor"]).fast)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["rollback"])

    def test_state_schema_1_keeps_additive_deploy_records(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            import json
            state_file.write_text(json.dumps({
                "schema": 1, "profile_mode": "guest", "guest_id": 10,
                "phases": {"preflight": {"status": "done"}},
                "app_deploys": {"web": {"current": {"mode": "compose"}, "prev": None}},
                "deploy": {"name": "web", "mode": "compose"},
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": tmp}):
                state = p.load_state()
        self.assertEqual(state["schema"], 1)
        self.assertEqual(state["guest_id"], 10)
        self.assertEqual(state["app_deploys"]["web"]["current"]["mode"], "compose")


# ---------------------------------------------------------------------------
# P2-1 ambiguity refusal (ui-tap find refuses to guess)
# ---------------------------------------------------------------------------
class TestUiTapAmbiguity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui_tap = _load(SCRIPTS / "ui-tap.py", "ui_tap_t4_ambiguity")

    def test_duplicate_matches_exit_2_without_index(self):
        xml = (
            '<hierarchy><node text="OK" resource-id="a:id/ok" bounds="[0,0][10,10]"/>'
            '<node text="OK" resource-id="b:id/ok" bounds="[20,20][30,30]"/></hierarchy>'
        )
        sel = {"text": "OK", "contains": None, "resource_id": None, "content_desc": None}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(_helper_clis, "dump_ui", return_value=xml), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.ui_tap.do_find("adb", None, sel, None)
        self.assertEqual(code, 2)
        self.assertIn("refusing to guess", err.getvalue())
        self.assertEqual(len(out.getvalue().strip().splitlines()), 2)
        with mock.patch.object(_helper_clis, "dump_ui", return_value=xml), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.ui_tap.do_find("adb", None, sel, 1), 0)


# ---------------------------------------------------------------------------
# UX-3 reboot hints static
# ---------------------------------------------------------------------------
class TestRebootHintStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t4_reboot")

    def test_guest_profile_switch_steps_are_static_and_ordered(self):
        steps = self.pixner.profile_switch_steps("guest")
        joined = " | ".join(steps)
        self.assertIn("OWNER profile", steps[0])
        self.assertIn("unlock", steps[0].lower())
        self.assertLess(joined.index("OWNER profile"), joined.index("Guest profile"))
        self.assertLess(joined.index("Guest profile"), joined.index("Terminal"))
        owner = " | ".join(self.pixner.profile_switch_steps("owner"))
        self.assertIn("owner profile", owner)
        self.assertIn("Terminal", owner)

    def test_docs_keep_reboot_hint_static(self):
        runbook = (ROOT / "docs" / "runbook.md").read_text(encoding="utf-8")
        run_app = (ROOT / "docs" / "run-your-app.md").read_text(encoding="utf-8")
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("unlock owner → switch to Guest → open Terminal", runbook)
        self.assertIn("Unlock the **owner** profile first after a reboot", run_app)
        self.assertIn("unlock the **owner** profile first", agents)
        self.assertIn("needs the owner to unlock the phone first", readme)


# ---------------------------------------------------------------------------
# UX-8 + docs sync guards
# ---------------------------------------------------------------------------
class TestDocsStatic(unittest.TestCase):
    def test_readme_press_enter_wording(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("**press Enter**", readme)
        self.assertIn("OWNER ACTION", readme)

    def test_runbook_phase_enumeration_and_new_flags(self):
        runbook = (ROOT / "docs" / "runbook.md").read_text(encoding="utf-8")
        self.assertIn(
            "preflight → profile-resolve → terminal-enable → terminal-first-launch →",
            runbook,
        )
        self.assertIn("terminal-settings → ssh-key → vm-bootstrap → docker → charge-limit → persistence → verify", runbook)
        self.assertIn("--download-wait", runbook)
        self.assertIn("doctor --fast", runbook)
        self.assertIn("rollback --name", runbook)
        self.assertIn("remove --name", runbook)
        self.assertNotIn("ten postcondition-checked phases", runbook)

    def test_agents_phase_table_and_flags(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("| `persistence` |", agents)
        self.assertIn("--download-wait", agents)
        self.assertIn("doctor --fast", agents)
        self.assertIn("rollback --name", agents)
        self.assertIn("remove --name", agents)

    def test_run_your_app_rollback_semantics_updated(self):
        text = (ROOT / "docs" / "run-your-app.md").read_text(encoding="utf-8")
        self.assertIn("staging", text)
        self.assertIn("pixner.py rollback --name", text)
        self.assertIn("pixner.py remove --name", text)
        self.assertIn(".prev-", text)

    def test_changelog_has_one_group_per_tranche(self):
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        for n in (1, 2, 3, 4):
            self.assertIn("Tranche %d" % n, text)
        self.assertIn("fix(tranche1):", text)
        self.assertIn("fix(tranche2):", text)
        self.assertIn("fix(tranche3):", text)
        self.assertNotIn("ten postcondition-checked phases", text)
        self.assertIn("eleven postcondition-checked phases", text)


if __name__ == "__main__":
    unittest.main()
