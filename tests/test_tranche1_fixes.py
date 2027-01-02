"""Device-free regression tests for the Tranche 1 fail-closed / privacy fixes.

Covers:
  * ephemeral tri-state parsing and Guest validation (P0-1), plus a static
    check that setup-guest.sh's unknown-ephemeral branches exit 1;
  * the charge-limit behavioral-proof helper (P0-2);
  * 0700/0600 artifact permissions under umask 022 and the ui-tap dump path /
    cleanup (P1-7);
  * deploy .env guards: tar excludes, .dockerignore gate, mode check, bare
    Dockerfile --env-file (P1-8), with a sentinel secret never printed;
  * the TUI exit-code wording table (UX-5).

Nothing here talks to a phone, adb or the network.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import stat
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


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class TestEphemeralTriState(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_tranche1")

    def _ephemeral(self, text, uid=10):
        return self.pixner.parse_users(text)[uid]["ephemeral"]

    def test_flag_ephemeral_is_true(self):
        self.assertIs(
            self._ephemeral("UserInfo{10:Guest:4096} flags=FLAG_GUEST|FLAG_EPHEMERAL type=full.GUEST"),
            True,
        )
        self.assertIs(
            self._ephemeral("UserInfo{10:Guest:4096} flags=FLAG_EPHEMERAL_ON_CREATE"),
            True,
        )

    def test_is_ephemeral_true_and_false_do_not_collide(self):
        self.assertIs(self._ephemeral("UserInfo{10:Guest:4096} isEphemeral=true"), True)
        self.assertIs(self._ephemeral("UserInfo{10:Guest:4096} isEphemeral: true"), True)
        # Substring trap: "isEphemeral=false" must NOT read as true.
        self.assertIs(self._ephemeral("UserInfo{10:Guest:4096} isEphemeral=false"), False)
        self.assertIs(self._ephemeral("UserInfo{10:Guest:4096} is_ephemeral=false"), False)

    def test_missing_marker_is_unknown_not_false(self):
        self.assertIsNone(self._ephemeral("UserInfo{10:Guest:4096} flags=FLAG_GUEST type=full.GUEST"))
        self.assertIsNone(self._ephemeral("UserInfo{10:Guest:4096}"))
        self.assertEqual(self.pixner.parse_users(""), {})

    def test_validate_guest_rejects_unknown_and_true(self):
        base = {"id": 10, "name": "Guest", "flags": "FLAG_GUEST", "is_guest": True}
        for eph in (None, True):
            with self.subTest(ephemeral=eph):
                rec = dict(base, ephemeral=eph)
                problem = self.pixner._validate_guest_id({10: rec}, 10)
                self.assertIsNotNone(problem)
                self.assertIn("ephemeral", problem)

    def test_validate_guest_accepts_explicit_false(self):
        rec = {"id": 10, "name": "Guest", "flags": "FLAG_GUEST", "is_guest": True, "ephemeral": False}
        self.assertIsNone(self.pixner._validate_guest_id({10: rec}, 10))

    def test_validate_guest_rejects_non_guest_and_missing(self):
        persistent_non_guest = {
            "id": 0, "name": "Owner", "flags": "", "is_guest": False, "ephemeral": False,
        }
        self.assertIsNotNone(self.pixner._validate_guest_id({0: persistent_non_guest}, 0))
        with self.assertRaises(self.pixner.PixelError):
            self.pixner._validate_guest_id({}, 10)

    def test_setup_guest_unknown_branches_exit_1(self):
        text = (SCRIPTS / "setup-guest.sh").read_text(encoding="utf-8")
        blocks = re.findall(r"\n\s*unknown\)\n(.*?)\n\s*;;", text, re.S)
        self.assertEqual(len(blocks), 2, "expected two unknown-ephemeral branches")
        for block in blocks:
            self.assertRegex(block, r"\bexit\s+1\b")
        # The old warn-and-continue wording must be gone.
        self.assertNotIn("continuing to reuse existing Guest", text)


class TestChargeBehavior(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_tranche1_charge")

    def test_matrix(self):
        cases = [
            # foreground, ac, policy, pct -> expected
            (True, True, 2, 80, True),
            (True, True, 2, 60, True),    # policy 2 is the proof; pct is informational
            (False, True, 2, 80, False),  # wrong foreground profile
            (True, False, 2, 80, False),  # not on AC
            (True, True, 1, 90, False),   # still policy 1 at/above 80
            (True, True, 1, 55, False),   # still charging up to 80
            (True, True, None, 80, False),  # policy unobservable
            (True, False, None, 80, False),
            (False, False, None, None, False),
        ]
        for fg, ac, policy, pct, expected in cases:
            with self.subTest(fg=fg, ac=ac, policy=policy, pct=pct):
                self.assertIs(
                    self.pixner.charge_behavior_ok(fg, ac, policy, pct), expected
                )


class TestPrivateArtifacts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_tranche1_perm")
        cls.ui_tap = _load(SCRIPTS / "ui-tap.py", "ui_tap_tranche1_perm")

    def _under_umask_022(self):
        return _Umask(0o022)

    def test_state_and_log_are_private_under_umask_022(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": str(state)}):
                with self._under_umask_022():
                    self.pixner.save_state(self.pixner.new_state())
                    self.assertEqual(_mode(state), 0o700)
                    self.assertEqual(_mode(state / "state.json"), 0o600)
                    log_path = state / "runs" / "run.log"
                    self.pixner.log.open(log_path)
                    try:
                        with contextlib.redirect_stderr(io.StringIO()):
                            self.pixner.log("hello")
                    finally:
                        self.pixner.log.close()
                    self.assertEqual(_mode(state / "runs"), 0o700)
                    self.assertEqual(_mode(log_path), 0o600)

    def test_harden_state_tree_fixes_existing_wide_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "oldstate"
            runs = state / "runs"
            runs.mkdir(parents=True)
            old_file = runs / "old.log"
            old_file.write_text("x", encoding="utf-8")
            os.chmod(state, 0o755)
            os.chmod(runs, 0o755)
            os.chmod(old_file, 0o644)
            with self._under_umask_022():
                self.pixner.harden_state_tree(state)
            self.assertEqual(_mode(state), 0o700)
            self.assertEqual(_mode(runs), 0o700)
            self.assertEqual(_mode(old_file), 0o600)

    def test_doctor_output_file_is_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            out = Path(tmp) / "doctor.txt"
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": str(state)}):
                with mock.patch.object(_infra_adb, "find_adb", side_effect=self.pixner.PixelError("no adb")):
                    with self._under_umask_022():
                        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                            rc = self.pixner.cmd_doctor(SimpleNamespace(out=str(out)))
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())
            self.assertEqual(_mode(out), 0o600)

    def test_write_private_file_is_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact.txt"
            with self._under_umask_022():
                self.pixner.write_private_file(path, "data")
            self.assertEqual(_mode(path), 0o600)

    def test_ui_tap_failure_dump_is_private_under_umask_022(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": str(state)}):
                with self._under_umask_022():
                    path = self.ui_tap.save_failure("<dump/>")
            path = Path(path)
            self.assertTrue(path.is_file())
            self.assertEqual(_mode(path), 0o600)
            self.assertEqual(_mode(path.parent), 0o700)
            self.assertEqual(_mode(state), 0o700)

    def test_ui_tap_dump_path_is_private_tmp_not_sdcard(self):
        path = self.ui_tap.dump_path()
        self.assertTrue(path.startswith("/data/local/tmp/pixner-ui-"))
        self.assertTrue(path.endswith(".xml"))
        self.assertNotIn("/sdcard", path)
        source = (SCRIPTS / "ui-tap.py").read_text(encoding="utf-8")
        self.assertNotIn("DUMP_PATH", source)
        self.assertNotIn('"/sdcard/ui.xml"', source)

    def test_ui_tap_dump_removes_device_file_on_success_and_failure(self):
        path = self.ui_tap.dump_path()

        def fake_run(adb, args, timeout=None):
            if args[:2] == ["shell", "uiautomator"]:
                return SimpleNamespace(stdout="UI hierchary dumped to: %s" % path, stderr="", returncode=0)
            if args[:2] == ["exec-out", "cat"]:
                return SimpleNamespace(stdout="<hierarchy/>", stderr="", returncode=0)
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        calls = []

        def recording(adb, args, timeout=None):
            calls.append(list(args))
            return fake_run(adb, args, timeout)

        with mock.patch.object(_helper_clis, "run_adb", side_effect=recording):
            self.assertEqual(self.ui_tap.dump_ui("adb"), "<hierarchy/>")
        dump_calls = [c for c in calls if c[:2] == ["shell", "uiautomator"]]
        self.assertTrue(dump_calls)
        self.assertEqual(dump_calls[0][-1], path)
        self.assertIn(["shell", "rm", "-f", path], calls)

        # Failure path still removes the device-side dump; failure artifact is private.
        calls.clear()

        def failing(adb, args, timeout=None):
            calls.append(list(args))
            if args[:2] == ["shell", "uiautomator"]:
                return SimpleNamespace(stdout="UI hierchary dumped to: %s" % path, stderr="", returncode=0)
            if args[:2] == ["exec-out", "cat"]:
                return SimpleNamespace(stdout="", stderr="boom", returncode=1)
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": str(state)}):
                with mock.patch.object(_helper_clis, "run_adb", side_effect=failing):
                    with self.assertRaises(self.ui_tap.UiTapError):
                        self.ui_tap.dump_ui("adb")
            self.assertIn(["shell", "rm", "-f", path], calls)
            dumps = list((state / "ui-failures").glob("*.xml"))
            self.assertEqual(len(dumps), 1)
            self.assertEqual(_mode(dumps[0]), 0o600)
            self.assertEqual(_mode(dumps[0].parent), 0o700)


class _Umask:
    def __init__(self, mask):
        self.mask = mask
        self.old = None

    def __enter__(self):
        self.old = os.umask(self.mask)
        return self

    def __exit__(self, *exc):
        if self.old is not None:
            os.umask(self.old)
        return False


class TestDeployEnvGuards(unittest.TestCase):
    SECRET = "SENTINEL_" + "do-not-print-9f3a2c"

    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_tranche1_deploy")

    def _app(self, tmp, dockerignore=None, env=True):
        src = Path(tmp) / "app"
        src.mkdir()
        if env:
            (src / ".env").write_text("API_KEY=%s\n" % self.SECRET, encoding="utf-8")
        if dockerignore is not None:
            (src / ".dockerignore").write_text(dockerignore, encoding="utf-8")
        return src

    def test_tar_excludes_dotenv_variants_and_never_carries_values(self):
        argv = self.pixner.deploy_tar_argv("/tmp/app")
        pairs = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "--exclude"]
        self.assertIn("._*", pairs)
        self.assertIn(".git", pairs)
        self.assertIn(".env", pairs)
        self.assertIn(".env.*", pairs)
        self.assertNotIn(self.SECRET, " ".join(argv))

    def test_dockerignore_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._app(tmp, dockerignore=None)
            msg = self.pixner.check_env_dockerignore(src, True)
            self.assertIsNotNone(msg)
            self.assertIn(".dockerignore", msg)
            self.assertIn(".env.*", msg)
            self.assertNotIn(self.SECRET, msg)

        with tempfile.TemporaryDirectory() as tmp:
            src = self._app(tmp, dockerignore=".env\n")
            msg = self.pixner.check_env_dockerignore(src, True)
            self.assertIsNotNone(msg)
            self.assertIn(".env.*", msg)

        with tempfile.TemporaryDirectory() as tmp:
            src = self._app(tmp, dockerignore=".env\n.env.*\nnode_modules\n")
            self.assertIsNone(self.pixner.check_env_dockerignore(src, True))

        with tempfile.TemporaryDirectory() as tmp:
            src = self._app(tmp, dockerignore=".env\n.env.*\n!.env.example\n")
            msg = self.pixner.check_env_dockerignore(src, True)
            self.assertIsNotNone(msg)
            self.assertIn(".env.*", msg)

        with tempfile.TemporaryDirectory() as tmp:
            src = self._app(tmp, dockerignore=".env\n.env.*\n!.env\n")
            self.assertIsNotNone(self.pixner.check_env_dockerignore(src, True))

    def test_no_env_means_no_dockerignore_requirement(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._app(tmp, dockerignore=None, env=False)
            self.assertIsNone(self.pixner.check_env_dockerignore(src, False))
            self.assertIsNone(self.pixner.check_env_dockerignore(src, (src / ".env").is_file()))

    def test_dockerignore_parser_direct(self):
        p = self.pixner.dockerignore_env_missing
        self.assertEqual(sorted(p("")), [".env", ".env.*"])
        self.assertEqual(p("# comment\n/.env\n**/.env.*\n"), [])
        self.assertEqual(p(".env*\n"), [])
        self.assertEqual(p(".env\n"), [".env.*"])
        self.assertEqual(p(".env\n.env.*\n!.env.local\n"), [".env.*"])

    def test_env_mode_check_and_remote_command(self):
        cmd = self.pixner.deploy_env_chmod_cmd("web")
        self.assertIn("chmod 600", cmd)
        self.assertIn("stat -c %a", cmd)
        self.assertIn("$HOME/apps/web/.env", cmd)
        self.assertNotIn(self.SECRET, cmd)
        self.assertTrue(self.pixner.env_mode_ok(0, "600\n"))
        self.assertFalse(self.pixner.env_mode_ok(0, "644\n"))
        self.assertFalse(self.pixner.env_mode_ok(0, ""))
        self.assertFalse(self.pixner.env_mode_ok(1, "600\n"))

    def test_bare_dockerfile_passes_env_file_only_when_env_exists(self):
        with_env = self.pixner.bare_docker_script("web", "pixner/web", 8024, 80, True)
        without_env = self.pixner.bare_docker_script("web", "pixner/web", 8024, 80, False)
        self.assertIn('--env-file "$HOME/apps/web/.env"', with_env)
        self.assertNotIn("--env-file", without_env)
        self.assertIn("--restart unless-stopped", with_env)
        self.assertIn("-p 8024:80 pixner/web", with_env)
        self.assertNotIn(self.SECRET, with_env)
        self.assertNotIn(self.SECRET, without_env)


class TestTuiExitWords(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tui = _load(SCRIPTS / "pixner-tui.py", "pixner_tui_tranche1")

    def test_known_codes(self):
        self.assertEqual(self.tui.exit_words(0), "finished")
        self.assertEqual(self.tui.exit_words(1), "failed")
        self.assertIn("paused", self.tui.exit_words(2))
        self.assertIn("OWNER ACTION", self.tui.exit_words(2))
        self.assertEqual(self.tui.exit_words(127), "could not start (command not found)")
        self.assertEqual(self.tui.exit_words(130), "interrupted")

    def test_unknown_code_default(self):
        self.assertEqual(
            self.tui.exit_words(99), "finished with an unexpected exit code"
        )
        self.assertEqual(
            self.tui.exit_words("bogus"), "finished with an unexpected exit code"
        )

    def test_none_is_treated_as_1(self):
        self.assertEqual(self.tui.exit_words(None), "failed")
        self.assertEqual(self.tui.exit_code(None), 1)
        self.assertEqual(self.tui.exit_code("bad"), 1)


if __name__ == "__main__":
    unittest.main()
