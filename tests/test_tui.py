"""Device-free unit tests for scripts/pixner-tui.py helpers.

None of these tests start curses, open a TTY, touch adb or run any real
pixner subcommand: quick_doctor is exercised with subprocess.run mocked.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TUI_PATH = ROOT / "scripts" / "pixner-tui.py"
ORCHESTRATOR = ROOT / "scripts" / "pixner.py"
SCRIPTS = ROOT / "scripts"


def _load_tui(path: Path):
    spec = importlib.util.spec_from_file_location("pixner_tui", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["pixner_tui"] = module
    scripts_dir = str(path.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec.loader.exec_module(module)
    return module


class TuiHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not TUI_PATH.exists():
            raise unittest.SkipTest("scripts/pixner-tui.py has not landed yet")
        cls.tui = _load_tui(TUI_PATH)

    # -- build_command ----------------------------------------------------

    def test_setup_guest_and_owner(self):
        for profile in ("guest", "owner"):
            cmd = self.tui.build_command("setup", profile=profile)
            self.assertEqual(
                cmd,
                [sys.executable, str(ORCHESTRATOR), "setup", "--profile", profile],
            )

    def test_setup_defaults_to_guest(self):
        cmd = self.tui.build_command("setup")
        self.assertEqual(cmd[-2:], ["--profile", "guest"])

    def test_verify_profiles(self):
        for profile in ("guest", "owner"):
            cmd = self.tui.build_command("verify", profile=profile)
            self.assertEqual(
                cmd,
                [sys.executable, str(ORCHESTRATOR), "verify", "--profile", profile],
            )

    def test_doctor_and_status(self):
        self.assertEqual(
            self.tui.build_command("doctor"),
            [sys.executable, str(ORCHESTRATOR), "doctor"],
        )
        self.assertEqual(
            self.tui.build_command("doctor", params={"fast": True}),
            [sys.executable, str(ORCHESTRATOR), "doctor", "--fast"],
        )
        self.assertEqual(
            self.tui.build_command("status"),
            [sys.executable, str(ORCHESTRATOR), "status"],
        )

    def test_deploy_minimal(self):
        cmd = self.tui.build_command("deploy", params={"dir": "/srv/app", "port": 8080})
        self.assertEqual(
            cmd,
            [sys.executable, str(ORCHESTRATOR), "deploy",
             "--dir", "/srv/app", "--port", "8080"],
        )
        self.assertNotIn("--name", cmd)
        self.assertNotIn("--container-port", cmd)

    def test_deploy_with_name_and_container_port(self):
        cmd = self.tui.build_command(
            "deploy",
            params={"dir": "/srv/app", "port": "8080", "name": "web", "container_port": 3000},
        )
        self.assertEqual(
            cmd,
            [sys.executable, str(ORCHESTRATOR), "deploy",
             "--dir", "/srv/app", "--port", "8080",
             "--name", "web", "--container-port", "3000"],
        )

    def test_deploy_port_below_1024_is_rejected(self):
        with self.assertRaises(ValueError):
            self.tui.build_command("deploy", params={"dir": "/srv/app", "port": 80})
        with self.assertRaises(ValueError):
            self.tui.build_command("deploy", params={"dir": "/srv/app", "port": "1023"})

    def test_deploy_empty_dir_is_rejected(self):
        for bad in ("", "   ", None):
            with self.assertRaises(ValueError):
                self.tui.build_command("deploy", params={"dir": bad, "port": 8080})
        with self.assertRaises(ValueError):
            self.tui.build_command("deploy", params={"port": 8080})

    def test_deploy_bad_port_type_is_rejected(self):
        with self.assertRaises(ValueError):
            self.tui.build_command("deploy", params={"dir": "/srv/app", "port": "abc"})

    def test_charge_limit_and_host_check_use_bash_scripts(self):
        for action, script in (
            ("charge-limit", "set-charge-limit.sh"),
            ("host-check", "host-check.sh"),
        ):
            cmd = self.tui.build_command(action)
            self.assertEqual(cmd[0], "bash")
            self.assertTrue(cmd[-1].endswith(".sh"))
            self.assertEqual(Path(cmd[-1]), SCRIPTS / script)
            self.assertTrue(Path(cmd[-1]).is_file())

    def test_charge_limit_is_profile_aware(self):
        guest = self.tui.build_command("charge-limit", profile="guest")
        self.assertEqual(guest, ["bash", str(SCRIPTS / "set-charge-limit.sh")])
        owner = self.tui.build_command("charge-limit", profile="owner")
        self.assertEqual(
            owner,
            ["bash", str(SCRIPTS / "set-charge-limit.sh"), "--user", "0"],
        )
        with self.assertRaises(ValueError):
            self.tui.build_command("charge-limit", profile="root")

    def test_unknown_action_is_rejected(self):
        with self.assertRaises(ValueError):
            self.tui.build_command("rm-rf")
        with self.assertRaises(ValueError):
            self.tui.build_command("setup", profile="root")

    # -- MENU_ITEMS -------------------------------------------------------

    def test_menu_items_sanity(self):
        items = self.tui.MENU_ITEMS
        self.assertIsInstance(items, list)
        self.assertEqual(len(items), 8)
        keys = [k for k, _label, _action in items]
        actions = [a for _k, _label, a in items]
        labels = [lbl for _k, lbl, _a in items]
        self.assertEqual(len(set(keys)), len(keys), "menu keys must be unique")
        self.assertEqual(len(set(actions)), len(actions), "menu actions must be unique")
        self.assertEqual(keys, [str(i) for i in range(1, 9)])
        self.assertEqual(
            actions,
            ["setup", "verify", "doctor", "deploy", "status",
             "charge-limit", "host-check", "quit"],
        )
        self.assertEqual(items[-1][2], "quit")
        self.assertEqual(labels[-1], "Quit")
        self.assertTrue(labels[0].startswith("Setup"))
        self.assertIn("Verify", labels)
        self.assertIn("Doctor", labels)
        self.assertIn("Deploy", labels[3])
        self.assertIn("Status", labels)
        self.assertIn("Charge limit", labels[5])
        self.assertIn("Host check", labels[6])

    # -- dashboard_lines --------------------------------------------------

    def test_dashboard_full(self):
        info = {
            "devices": 1,
            "device_states": "device",
            "current_user": "0",
            "battery_level": 80,
            "battery_policy": 2,
            "containers": "web | Up 2 hours",
        }
        lines = self.tui.dashboard_lines(info)
        self.assertEqual(len(lines), 4)
        joined = "\n".join(lines)
        self.assertIn("1", lines[0])
        self.assertIn("device", lines[0])
        self.assertIn("0", lines[1])
        self.assertIn("80%", joined)
        self.assertIn("policy 2", joined)
        self.assertIn("web | Up 2 hours", joined)

    def test_dashboard_empty_dict(self):
        lines = self.tui.dashboard_lines({})
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertIn("unknown", line)
        joined = "\n".join(lines)
        self.assertNotIn("None", joined)

    def test_dashboard_partial_dict(self):
        lines = self.tui.dashboard_lines({"devices": 2, "device_states": "device,offline"})
        self.assertIn("2", lines[0])
        self.assertIn("device,offline", lines[0])
        for line in lines[1:]:
            self.assertIn("unknown", line)

        lines = self.tui.dashboard_lines({"battery_level": "55"})
        self.assertIn("55%", lines[2])
        self.assertIn("unknown", lines[2])

        lines = self.tui.dashboard_lines({"containers": "none running"})
        self.assertIn("none running", lines[3])

    def test_dashboard_tolerates_non_dict_and_none(self):
        for bad in (None, [], "devices: 1", 7):
            lines = self.tui.dashboard_lines(bad)
            self.assertEqual(len(lines), 4)
            for line in lines:
                self.assertIn("unknown", line)

    def test_dashboard_redacts_serial_shaped_tokens(self):
        serial = "SN" + "0123456789ABCDEF"[:14]
        self.assertEqual(len(serial), 16)
        info = {
            "devices": 1,
            "device_states": serial,
            "current_user": serial,
            "battery_level": 50,
            "battery_policy": 2,
            "containers": "app %s | Up 1 minute" % serial,
        }
        joined = "\n".join(self.tui.dashboard_lines(info))
        self.assertNotIn(serial, joined)
        self.assertIn("[redacted]", joined)

    # -- quick_doctor -----------------------------------------------------

    def _fake_run(self, stdout, returncode=0):
        return mock.patch.object(
            self.tui.subprocess,
            "run",
            return_value=SimpleNamespace(stdout=stdout, stderr="", returncode=returncode),
        )

    def test_quick_doctor_parses_safe_fields(self):
        fake = "\n".join([
            "pixner doctor — 2026-01-01T00:00:00Z",
            "state: /tmp/state.json (absent)",
            "devices: count=1 states=device  (serials intentionally omitted)",
            "android: sdk=34 build_id=XYZ.123",
            "current user: 0",
            "battery: level: 80",
            "battery: status: 4",
            "battery: Charging state: 4",
            "battery: Charging policy: 2",
            "docker ps: web | Up 2 hours; api | Up 5 minutes",
        ]) + "\n"
        with self._fake_run(fake) as run:
            info = self.tui.quick_doctor()
        self.assertEqual(info["devices"], "1")
        self.assertEqual(info["device_states"], "device")
        self.assertEqual(info["current_user"], "0")
        self.assertEqual(info["battery_level"], "80")
        self.assertEqual(info["battery_policy"], "2")
        self.assertEqual(info["containers"], "web | Up 2 hours; api | Up 5 minutes")
        # Invocation: orchestrator doctor --fast (P2-5), 10s fast-path budget.
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[-2:], ["doctor", "--fast"])
        self.assertEqual(cmd[1], str(ORCHESTRATOR))
        self.assertEqual(run.call_args[1].get("timeout"), 10)
        self.assertEqual(self.tui.DOCTOR_TIMEOUT, 10)

    def test_quick_doctor_no_containers(self):
        fake = (
            "devices: count=1 states=device  (serials intentionally omitted)\n"
            "docker ps: (no running containers)\n"
        )
        with self._fake_run(fake):
            info = self.tui.quick_doctor()
        self.assertEqual(info["containers"], "none running")
        self.assertEqual(info["devices"], "1")
        self.assertEqual(info["current_user"], "unknown")
        self.assertEqual(info["battery_level"], "unknown")

    def test_quick_doctor_redacts_serial_shaped_tokens(self):
        serial = "SN" + "0123456789ABCDEF"[:14]
        fake = (
            "devices: count=1 states=device\n"
            "current user: %s\n"
            "docker ps: web %s | Up 1 minute\n"
        ) % (serial, serial)
        with self._fake_run(fake):
            info = self.tui.quick_doctor()
        self.assertEqual(info["current_user"], "unknown")
        self.assertNotIn(serial, info["containers"])
        self.assertIn("[redacted]", info["containers"])
        self.assertNotIn(serial, "\n".join(str(v) for v in info.values()))

    def test_quick_doctor_failures_return_unknown(self):
        cases = [
            subprocess.CalledProcessError(1, ["pixner.py", "doctor"]),
            subprocess.TimeoutExpired(["pixner.py", "doctor"], 20),
            OSError("adb exploded"),
            RuntimeError("unexpected"),
        ]
        for exc in cases:
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(self.tui.subprocess, "run", side_effect=exc):
                    info = self.tui.quick_doctor()
                self.assertEqual(info, self.tui.UNKNOWN_INFO)
                for value in info.values():
                    self.assertEqual(value, "unknown")

    def test_quick_doctor_uses_fast_path_and_unknown_for_absent_fields(self):
        """A fast-doctor bundle has no ssh/docker/current-user lines."""
        fake = "\n".join([
            "pixner doctor — 2026-01-01T00:00:00Z",
            "state: /tmp/state.json (absent)",
            "adb: /tmp/adb",
            "adb version: Android Debug Bridge version 1.0.41",
            "devices: count=1 states=device  (serials intentionally omitted)",
            "battery: level: 80",
            "battery: Charging policy: 2",
            "ssh: skipped (--fast)",
            "docker: skipped (--fast)",
            "verdict: partial (--fast) — phone attached, battery read; full doctor for ssh/docker",
        ]) + "\n"
        with mock.patch.object(
            self.tui.subprocess,
            "run",
            return_value=SimpleNamespace(stdout=fake, stderr="", returncode=0),
        ) as run:
            info = self.tui.quick_doctor()
        self.assertEqual(info["devices"], "1")
        self.assertEqual(info["battery_level"], "80")
        self.assertEqual(info["battery_policy"], "2")
        # Fields absent from fast output stay 'unknown', never None.
        self.assertEqual(info["current_user"], "unknown")
        self.assertEqual(info["containers"], "unknown")
        lines = self.tui.dashboard_lines(info)
        self.assertEqual(len(lines), 4)
        self.assertIn("Current user: unknown", lines[1])
        self.assertIn("Containers: unknown", lines[3])
        self.assertNotIn("None", "\n".join(lines))
        self.assertEqual(run.call_args[0][0][-2:], ["doctor", "--fast"])
        self.assertEqual(run.call_args[1].get("timeout"), 10)

    def test_quick_doctor_nonzero_exit_returns_unknown(self):
        with self._fake_run("devices: count=1 states=device\n", returncode=1):
            info = self.tui.quick_doctor()
        self.assertEqual(info, self.tui.UNKNOWN_INFO)

    def test_quick_doctor_partial_output_is_tolerant(self):
        with self._fake_run("pixner doctor — nothing useful here\n"):
            info = self.tui.quick_doctor()
        self.assertEqual(info, self.tui.UNKNOWN_INFO)
        with self._fake_run("devices: count=0 states=none  (serials intentionally omitted)\n"):
            info = self.tui.quick_doctor()
        self.assertEqual(info["devices"], "0")
        self.assertEqual(info["device_states"], "none")
        self.assertEqual(info["current_user"], "unknown")


if __name__ == "__main__":
    unittest.main()
