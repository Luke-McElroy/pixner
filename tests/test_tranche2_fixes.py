"""Device-free regression tests for the Tranche 2 fixes.

Covers: RAM restart gate (P1-1), owner-mode verification + profile-aware
manual text (P1-2), profile-bound SSH/foreground gate (P1-3), saved-settings
verification (P1-4), shared Guest discovery helpers (P2-1), status next-step
(UX-3), dashboard glosses (UX-4), --text refresh (UX-6) and doctor verdict
(UX-10). Fake adb/ssh scripts are local temp executables; nothing touches a
real phone, adb or the network.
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
from pixner_app.infrastructure import adb as _infra_adb
from pixner_app.infrastructure import process as _infra_process
from pixner_app.infrastructure import ssh as _infra_ssh
from pixner_app.infrastructure import state as _infra_state
from pixner_app.infrastructure import ui as _infra_ui
from pixner_app.presentation import tui as _pres_tui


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


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _args(**kw):
    base = dict(non_interactive=True, skip_ui=False, skip_docker=False, ui_timeout=1.0, guest_id=None)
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


def _guest_ctx(pixner, cur=10, gid=10):
    state = pixner.new_state()
    state["profile_mode"] = "guest"
    state["guest_id"] = gid
    ctx = pixner.Ctx(_args(), state, "guest")
    ctx.adb = FakeAdb(cur=cur)
    return ctx


class TestRamGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t2_ram")

    def test_parse_free_m_total(self):
        self.assertEqual(self.pixner.parse_free_m_total("              total used\nMem:            959  100\n"), 959)
        self.assertEqual(self.pixner.parse_free_m_total("Mem: 3875 100 3775\n"), 3875)
        self.assertIsNone(self.pixner.parse_free_m_total("no memory line"))

    def _ram(self, total):
        out = "Mem: %d 100 900\n" % total
        with mock.patch.object(_infra_ssh, "ssh_exec",
                               return_value=SimpleNamespace(returncode=0, stdout=out, stderr="")):
            return self.pixner.vm_ram_ok("/tmp/key")

    def test_vm_ram_threshold(self):
        ok, detail = self._ram(959)
        self.assertFalse(ok)
        self.assertIn("959", detail)
        ok, detail = self._ram(3875)
        self.assertTrue(ok)
        self.assertIn("3875", detail)

    def test_run_vm_bootstrap_blocks_docker_path_when_ram_low(self):
        p = self.pixner
        ctx = _guest_ctx(p, cur=10, gid=10)
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/fakekey"), \
             mock.patch.object(p.os.path, "isfile", return_value=True), \
             mock.patch.object(_infra_ssh, "ssh_probe", return_value=(True, "ssh ok")), \
             mock.patch.object(_app_setup, "vm_ram_ok", return_value=(False, "VM RAM total 959 MB is below 3000 MB")), \
             mock.patch.object(_app_setup, "_bootstrap_remote") as bootstrap, \
             mock.patch.object(_app_setup, "_ensure_keyonly") as keyonly:
            outcome = p.run_vm_bootstrap(ctx)
        self.assertEqual(outcome[0], "manual")
        self.assertIn("959", outcome[1])
        steps = " ".join(outcome[2])
        self.assertIn("Memory size", steps)
        self.assertIn("restart", steps.lower())
        bootstrap.assert_not_called()
        keyonly.assert_not_called()

    def test_run_vm_bootstrap_proceeds_when_ram_ok(self):
        p = self.pixner
        ctx = _guest_ctx(p, cur=10, gid=10)
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/fakekey"), \
             mock.patch.object(p.os.path, "isfile", return_value=True), \
             mock.patch.object(_infra_ssh, "ssh_probe", return_value=(True, "ssh ok")), \
             mock.patch.object(_app_setup, "vm_ram_ok", return_value=(True, "VM RAM total 3875 MB")), \
             mock.patch.object(_app_setup, "_bootstrap_remote") as bootstrap, \
             mock.patch.object(_app_setup, "_ensure_keyonly"), \
             mock.patch.object(_app_setup, "check_vm_bootstrap", return_value=(True, "ssh ok")):
            outcome = p.run_vm_bootstrap(ctx)
        self.assertEqual(outcome[0], "done")
        bootstrap.assert_called_once()


class TestProfileBoundSsh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t2_ssh")

    def test_require_foreground_user(self):
        ok, detail = self.pixner.require_foreground_user(FakeAdb(cur=10), 10)
        self.assertTrue(ok, detail)
        ok, detail = self.pixner.require_foreground_user(FakeAdb(cur=0), 10)
        self.assertFalse(ok)
        self.assertIn("foreground user is 0", detail)
        self.assertIn("user 10", detail)

    def test_vm_bootstrap_mismatch_makes_no_forward_ssh_or_scp(self):
        p = self.pixner
        ctx = _guest_ctx(p, cur=0, gid=10)
        ctx.adb.forward_calls = []
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/fakekey"), \
             mock.patch.object(p.os.path, "isfile", return_value=True), \
             mock.patch.object(_infra_ssh, "ssh_probe", side_effect=AssertionError("ssh_probe called")), \
             mock.patch.object(_infra_ssh, "scp_to", side_effect=AssertionError("scp called")), \
             mock.patch.object(_app_setup, "_typed_bootstrap", side_effect=AssertionError("typed bootstrap called")):
            outcome = p.run_vm_bootstrap(ctx)
        self.assertEqual(outcome[0], "manual")
        self.assertEqual(ctx.adb.forward_calls, [])
        steps = " ".join(outcome[2])
        self.assertIn("Guest profile", steps)
        self.assertIn("OWNER profile", steps)

    def test_docker_mismatch_makes_no_forward_ssh_or_scp(self):
        p = self.pixner
        ctx = _guest_ctx(p, cur=0, gid=10)
        ctx.adb.forward_calls = []
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/fakekey"), \
             mock.patch.object(_infra_ssh, "ssh_probe", side_effect=AssertionError("ssh called")), \
             mock.patch.object(_infra_ssh, "scp_to", side_effect=AssertionError("scp called")), \
             mock.patch.object(_infra_ssh, "ssh_exec", side_effect=AssertionError("ssh_exec called")):
            outcome = p.run_docker(ctx)
        self.assertEqual(outcome[0], "manual")
        self.assertEqual(ctx.adb.forward_calls, [])

    def test_verify_mismatch_makes_no_verify_sh_or_ssh(self):
        p = self.pixner
        ctx = _guest_ctx(p, cur=0, gid=10)
        with mock.patch.object(_infra_ssh, "resolve_key_path", return_value="/tmp/fakekey"), \
             mock.patch.object(_infra_process, "run_cmd", side_effect=AssertionError("run_cmd called")):
            outcome = p.run_verify(ctx)
        self.assertEqual(outcome[0], "manual")
        self.assertIn("Guest profile", " ".join(outcome[2]))

    def test_deploy_target_derivation(self):
        p = self.pixner
        owner = {"profile_mode": "owner", "guest_id": 10}
        guest = {"profile_mode": "guest", "guest_id": 10}
        legacy = {"guest_id": 10}
        self.assertEqual(p.deploy_target_for(owner, None), ("owner", 0))
        self.assertEqual(p.deploy_target_for(guest, None), ("guest", 10))
        self.assertEqual(p.deploy_target_for(legacy, None), ("guest", 10))
        self.assertEqual(p.deploy_target_for({"profile_mode": "owner"}, None), ("owner", 0))

    def test_verify_profile_inference_and_owner_manual_text(self):
        p = self.pixner
        self.assertEqual(p.resolve_verify_profile(None, {"profile_mode": "owner"}), "owner")
        self.assertEqual(p.resolve_verify_profile(None, {"profile_mode": None}), "guest")
        self.assertEqual(p.resolve_verify_profile(None, {}), "guest")
        self.assertEqual(p.resolve_verify_profile("guest", {"profile_mode": "owner"}), "guest")
        self.assertEqual(p.resolve_verify_profile("owner", {}), "owner")
        owner_settings = " ".join(p.settings_manual_steps("owner"))
        owner_consent = " ".join(p.consent_manual_steps("owner"))
        self.assertNotIn("Guest", owner_settings)
        self.assertNotIn("switch to the Guest", owner_consent)
        typed = " ".join(p._typed_manual_lines("/nonexistent/key", profile="owner"))
        self.assertIn("setup --profile owner", typed)
        self.assertNotIn("Remove guest", typed)


# ---------------------------------------------------------------------------
# Fake adb/ssh executables for verify.sh / guest scripts
# ---------------------------------------------------------------------------
def _make_fake_env(tmp: Path, cur=0, guests=(), ssh_log_name="ssh.log", adb_log_name="adb.log"):
    tmp.mkdir(parents=True, exist_ok=True)
    adb_log = tmp / adb_log_name
    ssh_log = tmp / ssh_log_name
    listing_lines = ["UserInfo{0:Owner:13} flags=FLAG_SYSTEM type=full"]
    for gid in guests:
        listing_lines.append("UserInfo{%d:Guest:4096} flags=FLAG_GUEST type=full.GUEST" % int(gid))
    listing = "\n".join(listing_lines) + "\n  All guests ephemeral: false\n"
    pkg_users = []
    for uid in [0] + [int(g) for g in guests]:
        pkg_users.append("  User %d: installed=true enabled=1" % uid)
    pkg_block = (
        "Package [com.android.virtualization.terminal] (abc):\n"
        "  versionName=1.2.3\n" + "\n".join(pkg_users) + "\n"
    )

    adb_path = tmp / "adb"
    adb_script = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> {adblog}
case "$1" in
  version) echo "Android Debug Bridge version 1.0.41"; exit 0 ;;
  devices)
    printf 'List of devices attached\\nFAKEDEV device\\n'
    exit 0 ;;
  forward)
    if [[ "$2" == "--list" ]]; then echo "FAKEDEV tcp:8022 tcp:8022"; fi
    exit 0 ;;
  shell)
    shift
    case "$1" in
      am)
        if [[ "$2" == "get-current-user" ]]; then echo "{cur}"; fi
        exit 0 ;;
      cmd)
        cat <<'EOF_LISTING'
{listing}EOF_LISTING
        exit 0 ;;
      dumpsys)
        if [[ "$2" == "user" ]]; then
          cat <<'EOF_LISTING'
{listing}EOF_LISTING
        elif [[ "$2" == "package" ]]; then
          cat <<'EOF_PKG'
{pkg_block}EOF_PKG
        elif [[ "$2" == "battery" ]]; then
          printf 'AC powered: true\\nlevel: 80\\nstatus: 4\\nCharging state: 4\\nCharging policy: 2\\n'
        fi
        exit 0 ;;
      pm)
        if [[ "$2" == "list" && "$3" == "users" ]]; then
          cat <<'EOF_LISTING'
{listing}EOF_LISTING
        elif [[ "$2" == "list" && "$3" == "packages" ]]; then
          echo "package:com.android.virtualization.terminal"
        elif [[ "$2" == "enable" ]]; then
          echo "Package com.android.virtualization.terminal new state: enabled"
        elif [[ "$2" == "create-user" ]]; then
          echo "Success: created user id 20"
        fi
        exit 0 ;;
      settings)
        if [[ "$2" == "get" ]]; then
          if [[ "$*" == *charge_optimization_mode* ]]; then echo "1"; else echo "0"; fi
        fi
        exit 0 ;;
    esac
    exit 0 ;;
esac
exit 0
""".format(adblog=adb_log, cur=cur, listing=listing, pkg_block=pkg_block)
    _write_exec(adb_path, adb_script)

    ssh_path = tmp / "ssh"
    ssh_script = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> {sshlog}
cmd="${{@: -1}}"
if [[ "$cmd" == "true" ]]; then exit 0; fi
if [[ "$cmd" == "id -un" ]]; then echo droid; exit 0; fi
if [[ "$cmd" == "sudo -n sshd -T" || "$cmd" == "sudo sshd -T" ]]; then
  cat <<'EOF_SSHD'
passwordauthentication no
kbdinteractiveauthentication no
pubkeyauthentication yes
permitrootlogin no
authenticationmethods publickey
EOF_SSHD
  exit 0
fi
if [[ "$cmd" == "free -m" ]]; then
  printf '              total        used        free\\nMem:           3875         100        3775\\n'
  exit 0
fi
if [[ "$cmd" == *"systemctl is-enabled"* ]]; then
  printf 'PIXNER[ssh] enabled=enabled\\nPIXNER[docker] enabled=enabled\\n'
  exit 0
fi
if [[ "$cmd" == *"tmux -V"* ]]; then
  echo "uid=1000(droid) gid=1000(droid) groups=1000(droid)"
  echo "tmux 3.5a"
  echo "Docker version 29.0.0, build abc"
  if [[ "$cmd" == *"PIXNER_HELLO_SKIPPED"* ]]; then echo PIXNER_HELLO_SKIPPED; else echo "Hello from Docker"; fi
  exit 0
fi
exit 0
""".format(sshlog=ssh_log)
    _write_exec(ssh_path, ssh_script)
    return adb_path, adb_log, ssh_log


def _run_verify(tmp: Path, adb_path: Path, extra_env=None):
    key = tmp / "id_test"
    key.write_text("fake-key\n", encoding="utf-8")
    env = os.environ.copy()
    env.update({
        "ADB": str(adb_path),
        "PATH": str(tmp) + os.pathsep + env.get("PATH", ""),
        "SSH_KEY": str(key),
        "SSH_PORT": "8022",
        "PIXNER_OFFLINE": "1",
    })
    for name in ("GUEST_ID", "PIXNER_PROFILE", "PIXNER_TARGET_USER"):
        env.pop(name, None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(SCRIPTS / "verify.sh")],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
    )
    return proc


class TestVerifyShProfiles(unittest.TestCase):
    def test_owner_only_verify_passes_without_any_guest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            adb_path, adb_log, ssh_log = _make_fake_env(tmp, cur=0, guests=())
            proc = _run_verify(tmp, adb_path, {"PIXNER_PROFILE": "owner", "PIXNER_TARGET_USER": "0"})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("verify: ALL CHECKS PASSED", proc.stdout)
            self.assertNotIn("Guest profile present", proc.stdout)
            self.assertNotIn("guest user", proc.stdout)
            adb_calls = adb_log.read_text(encoding="utf-8")
            self.assertNotIn("--user 10", adb_calls)
            self.assertTrue(ssh_log.read_text(encoding="utf-8"))

    def test_owner_mode_dual_profile_checks_user_0_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            adb_path, adb_log, _ssh_log = _make_fake_env(tmp, cur=0, guests=(10,))
            proc = _run_verify(tmp, adb_path, {"PIXNER_PROFILE": "owner", "PIXNER_TARGET_USER": "0"})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("verify: ALL CHECKS PASSED", proc.stdout)
            self.assertNotIn("Guest profile present: user 10", proc.stdout)
            self.assertNotIn("charge limit set on guest user 10", proc.stdout)
            adb_calls = adb_log.read_text(encoding="utf-8")
            self.assertNotIn("--user 10", adb_calls)

    def test_guest_mode_verifies_target_guest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            adb_path, _adb_log, _ssh_log = _make_fake_env(tmp, cur=10, guests=(10,))
            proc = _run_verify(tmp, adb_path, {
                "PIXNER_PROFILE": "guest", "PIXNER_TARGET_USER": "10", "GUEST_ID": "10",
            })
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Guest profile present: user 10", proc.stdout)
            self.assertIn("verify: ALL CHECKS PASSED", proc.stdout)

    def test_foreground_mismatch_fails_and_makes_no_ssh_call(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            adb_path, adb_log, ssh_log = _make_fake_env(tmp, cur=10, guests=(10,))
            proc = _run_verify(tmp, adb_path, {"PIXNER_PROFILE": "owner", "PIXNER_TARGET_USER": "0"})
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("no adb forward/SSH attempted", proc.stdout)
            self.assertIn("verify: NOT ALL CHECKS PASSED", proc.stdout)
            self.assertFalse(ssh_log.exists() and ssh_log.read_text(encoding="utf-8").strip(),
                             "SSH must not be attempted on foreground mismatch")
            self.assertNotIn("forward tcp:8022", adb_log.read_text(encoding="utf-8"))


class TestSettingsVerification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t2_settings")

    def _xml(self, memory="4.0 GB", keep="1 day", port_section="", dialog="", extra=""):
        return (
            "<hierarchy rotation='0'>"
            "<node text='' resource-id='android:id/content' bounds='[0,0][1080,2400]'>"
            "<node text='' resource-id='com.android.virtualization.terminal:id/settings_list' bounds='[0,0][1080,2400]'>"
            "<node text='' resource-id='com.android.virtualization.terminal:id/row_memory' bounds='[0,100][1080,200]'>"
            "<node text='Memory size' resource-id='android:id/title' bounds='[0,100][500,200]'/>"
            "<node text='%s' resource-id='android:id/text1' bounds='[500,100][1080,200]'/>"
            "</node>"
            "<node text='' resource-id='com.android.virtualization.terminal:id/row_keep_awake' bounds='[0,200][1080,300]'>"
            "<node text='Keep awake' resource-id='android:id/title' bounds='[0,200][500,300]'/>"
            "<node text='%s' resource-id='android:id/text1' bounds='[500,200][1080,300]'/>"
            "</node>"
            "%s%s%s"
            "</node>"
            "</node>"
            "</hierarchy>"
        ) % (memory, keep, port_section, extra, dialog)

    def _saved_port(self, checked="true", rid="saved_port_8022"):
        return (
            "<node text='' resource-id='com.android.virtualization.terminal:id/row_port_entries' bounds='[0,300][1080,500]'>"
            "<node text='' resource-id='com.android.virtualization.terminal:id/%s' bounds='[0,300][1080,400]'>"
            "<node text='8022' resource-id='android:id/text1' bounds='[0,300][500,400]'/>"
            "<node text='' resource-id='com.android.virtualization.terminal:id/port_toggle' "
            "class='android.widget.Switch' checkable='true' checked='%s' bounds='[800,300][1080,400]'/>"
            "</node></node>"
        ) % (rid, checked)

    def _unsaved_edit(self):
        return (
            "<node text='8022' resource-id='com.android.virtualization.terminal:id/port_edit' "
            "class='android.widget.EditText' bounds='[0,300][500,400]'/>"
        )

    def _dialog(self, text="4.0 GB"):
        return (
            "<node text='' resource-id='android:id/parentPanel' bounds='[0,1800][1080,2300]'>"
            "<node text='Memory size changed' resource-id='android:id/alertTitle' bounds='[0,1800][1080,1900]'/>"
            "<node text='%s' resource-id='android:id/text1' bounds='[0,1900][1080,2000]'/>"
            "<node text='OK' resource-id='android:id/button1' bounds='[800,2100][1000,2200]'/>"
            "</node>"
        ) % text

    def test_saved_rows_are_accepted(self):
        xml = self._xml(port_section=self._saved_port("true"))
        state = self.pixner.settings_state_from_xml(xml)
        self.assertFalse(state["dialog_present"])
        self.assertEqual(state["memory"], "4.0 GB")
        self.assertEqual(state["keep_awake"], "1 day")
        self.assertTrue(state["port_saved"])
        ok, detail = self.pixner.settings_state_ok(state)
        self.assertTrue(ok, detail)

    def test_unsaved_edit_text_is_rejected(self):
        xml = self._xml(port_section=self._unsaved_edit())
        state = self.pixner.settings_state_from_xml(xml)
        self.assertFalse(state["port_saved"])
        ok, _ = self.pixner.settings_state_ok(state)
        self.assertFalse(ok)

    def test_open_dialog_rejects_settings(self):
        xml = self._xml(port_section=self._saved_port("true"), dialog=self._dialog("4.0 GB"))
        state = self.pixner.settings_state_from_xml(xml)
        self.assertTrue(state["dialog_present"])
        ok, detail = self.pixner.settings_state_ok(state)
        self.assertFalse(ok)
        self.assertIn("dialog", detail)

    def test_dialog_option_text_does_not_count_as_saved_memory(self):
        xml = (
            "<hierarchy rotation='0'><node text='' resource-id='android:id/content' bounds='[0,0][1080,2400]'>"
            + self._dialog("4.0 GB")
            + "</node></hierarchy>"
        )
        state = self.pixner.settings_state_from_xml(xml)
        self.assertTrue(state["dialog_present"])
        self.assertIsNone(state["memory"])

    def test_unchecked_toggle_is_rejected(self):
        xml = self._xml(port_section=self._saved_port("false"))
        state = self.pixner.settings_state_from_xml(xml)
        self.assertFalse(state["port_saved"])
        ok, _ = self.pixner.settings_state_ok(state)
        self.assertFalse(ok)

    def test_check_terminal_settings_is_read_only_and_uses_saved_state(self):
        p = self.pixner
        ctx = _guest_ctx(p, cur=10, gid=10)
        xml = self._xml(port_section=self._saved_port("true"))
        with mock.patch.object(_infra_ui, "ui_dump_xml", return_value=xml) as dump, \
             mock.patch.object(_infra_ui, "ui_tap", side_effect=AssertionError("no taps in check")), \
             mock.patch.object(_infra_process, "run_cmd", side_effect=AssertionError("no adb input in check")):
            ok, detail = p.check_terminal_settings(ctx)
        self.assertTrue(ok, detail)
        dump.assert_called_once()
        # An open dialog / unsaved edit returns False so a rerun triggers the flow.
        with mock.patch.object(_infra_ui, "ui_dump_xml",
                               return_value=self._xml(port_section=self._unsaved_edit())):
            ok, _detail = p.check_terminal_settings(ctx)
        self.assertFalse(ok)

    def test_run_terminal_settings_navigates_and_verifies_before_done(self):
        p = self.pixner
        ctx = _guest_ctx(p, cur=10, gid=10)
        good = self.pixner.settings_state_from_xml(self._xml(port_section=self._saved_port("true")))
        with mock.patch.object(_app_terminal_ui, "_open_terminal_settings") as opened, \
             mock.patch.object(_app_terminal_ui, "_dismiss_dialogs"), \
             mock.patch.object(_app_terminal_ui, "_set_memory", return_value="4.0 GB"), \
             mock.patch.object(_app_terminal_ui, "_set_keep_awake", return_value="1 day"), \
             mock.patch.object(_app_terminal_ui, "_ensure_port"), \
             mock.patch.object(_app_terminal_ui, "_read_settings_state", return_value=good):
            outcome = p.run_terminal_settings(ctx)
        self.assertEqual(outcome[0], "done")
        self.assertGreaterEqual(opened.call_count, 2, "must navigate to page and verify")
        self.assertIn("saved values verified", outcome[1])


# ---------------------------------------------------------------------------
# Shared Guest discovery helpers (P2-1)
# ---------------------------------------------------------------------------
class TestGuestCommon(unittest.TestCase):
    def _run(self, argv, adb_path, log, extra_env=None):
        env = os.environ.copy()
        env["ADB"] = str(adb_path)
        env.pop("GUEST_ID", None)
        env.update(extra_env or {})
        return subprocess.run(argv, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)

    def test_setup_guest_refuses_ambiguity_and_accepts_explicit_guest_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            adb_path, adb_log, _ = _make_fake_env(tmp, cur=0, guests=(10, 11))
            proc = self._run(["bash", str(SCRIPTS / "setup-guest.sh")], adb_path, adb_log)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("ambiguous", proc.stderr)
            self.assertIn("--guest-id", proc.stderr)
            self.assertNotIn("pm enable", adb_log.read_text(encoding="utf-8"))
            self.assertNotIn("create-user", adb_log.read_text(encoding="utf-8"))

            proc = self._run(
                ["bash", str(SCRIPTS / "setup-guest.sh"), "--guest-id", "10"],
                adb_path, adb_log,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout.strip().splitlines()[-1], "GUEST_ID=10")
            calls = adb_log.read_text(encoding="utf-8")
            self.assertIn("pm enable --user 10", calls)
            self.assertNotIn("create-user", calls)

    def test_setup_guest_rejects_invalid_explicit_guest_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            adb_path, adb_log, _ = _make_fake_env(tmp, cur=0, guests=(10, 11))
            proc = self._run(
                ["bash", str(SCRIPTS / "setup-guest.sh"), "--guest-id", "0"],
                adb_path, adb_log,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("not a valid GUEST-type user", proc.stderr)
            self.assertNotIn("pm enable", adb_log.read_text(encoding="utf-8"))

    def test_set_charge_limit_refuses_ambiguity_unless_explicit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            adb_path, adb_log, _ = _make_fake_env(tmp, cur=0, guests=(10, 11))
            proc = self._run(["bash", str(SCRIPTS / "set-charge-limit.sh")], adb_path, adb_log)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("ambiguous", proc.stderr)
            self.assertIn("--guest-id", proc.stderr)
            self.assertNotIn("settings put", adb_log.read_text(encoding="utf-8"))

            proc = self._run(
                ["bash", str(SCRIPTS / "set-charge-limit.sh"), "--guest-id", "10"],
                adb_path, adb_log,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            calls = adb_log.read_text(encoding="utf-8")
            self.assertIn("settings put --user 0 secure adaptive_charging_enabled 0", calls)
            self.assertIn("settings put --user 10 secure charge_optimization_mode 1", calls)
            self.assertNotIn("--user 11", calls)


# ---------------------------------------------------------------------------
# Status next-step (UX-3b)
# ---------------------------------------------------------------------------
class TestStatusNextStep(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t2_status")

    def _state(self, **statuses):
        state = self.pixner.new_state()
        state["profile_mode"] = "guest"
        state["guest_id"] = 10
        for name, status in statuses.items():
            detail = ""
            if isinstance(status, tuple):
                status, detail = status
            state["phases"][name] = {"status": status, "detail": detail}
        return state

    def test_variant1_no_state(self):
        lines = self.pixner.status_next_step({"phases": {}})
        self.assertEqual(
            lines[0],
            "next step: no pixner setup run is recorded on this computer, so there is nothing to resume.",
        )
        joined = "\n".join(lines)
        self.assertIn("python3 scripts/pixner.py verify", joined)
        self.assertIn("python3 scripts/pixner.py setup --profile guest", joined)

    def test_variant1_error_note_appended(self):
        lines = self.pixner.status_next_step(None, "state file is unreadable: boom")
        self.assertIn("nothing to resume", lines[0])
        self.assertTrue(any("state file is unreadable: boom" in line for line in lines))

    def test_variant2_failed_outranks_manual(self):
        state = self._state(preflight="failed", docker="manual")
        lines = self.pixner.status_next_step(state)
        self.assertIn("preflight failed", lines[0])
        self.assertIn("python3 scripts/pixner.py setup --profile guest --guest-id 10", lines[0])
        self.assertIn("doctor", lines[1])

    def test_variant3_manual_phases_in_phase_order(self):
        state = self._state(preflight="done", **{"terminal-settings": "manual", "docker": "manual"})
        lines = self.pixner.status_next_step(state)
        self.assertIn("stopped at terminal-settings, docker", lines[0])
        self.assertIn("OWNER ACTION", lines[1])
        self.assertIn("--profile guest --guest-id 10", lines[1])

    def test_variant5_all_done_or_harmless_skips(self):
        state = self._state(**{name: "done" for name in self.pixner.PHASES})
        lines = self.pixner.status_next_step(state)
        self.assertIn("server is set up and verified", lines[0])
        state = self._state(**{
            name: ("skipped", "blocked by unresolved phase(s): x")
            if name == "verify" else "done"
            for name in self.pixner.PHASES
        })
        self.assertIn("stopped partway", self.pixner.status_next_step(state)[0])

    def test_rerun_command_for(self):
        guest = {"profile_mode": "guest", "guest_id": 10}
        owner = {"profile_mode": "owner", "guest_id": 10}
        self.assertEqual(
            self.pixner.rerun_command_for(guest),
            "python3 scripts/pixner.py setup --profile guest --guest-id 10",
        )
        self.assertEqual(
            self.pixner.rerun_command_for(owner),
            "python3 scripts/pixner.py setup --profile owner",
        )
        self.assertEqual(
            self.pixner.rerun_command_for(guest, skip_ui=True, skip_docker=True),
            "python3 scripts/pixner.py setup --profile guest --guest-id 10 --skip-ui --skip-docker",
        )


class TestTuiGlossesAndRefresh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tui = _load(SCRIPTS / "pixner-tui.py", "pixner_tui_t2")

    def test_dashboard_glosses(self):
        lines = self.tui.dashboard_lines({
            "devices": 1, "device_states": "device", "current_user": "0",
            "battery_level": 80, "battery_policy": 2, "containers": "web | Up 2 hours",
        })
        self.assertEqual(len(lines), 4)
        self.assertIn("0 (owner profile)", lines[1])
        self.assertIn("Battery: 80% (policy 2 = 80% charge limit active)", lines[2])
        lines = self.tui.dashboard_lines({"current_user": "10", "battery_policy": "1"})
        self.assertIn("10 (Guest profile)", lines[1])
        self.assertIn("policy 1 = no charge limit", lines[2])
        lines = self.tui.dashboard_lines({"current_user": "unknown", "battery_policy": "5"})
        self.assertIn("Current user: unknown", lines[1])
        self.assertIn("policy 5", lines[2])
        lines = self.tui.dashboard_lines({"current_user": None, "battery_policy": None})
        self.assertNotIn("None", "\n".join(lines))
        self.assertIn("Current user: unknown", lines[1])

    def test_run_text_refreshes_status_after_child(self):
        info = {
            "devices": "1", "device_states": "device", "current_user": "0",
            "battery_level": "80", "battery_policy": "2", "containers": "none running",
        }
        outputs = []
        with mock.patch.object(_pres_tui, "quick_doctor", return_value=info) as doctor, \
             mock.patch.object(self.tui.subprocess, "call", return_value=0), \
             mock.patch("builtins.input", side_effect=["6", "q"]), \
             contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = self.tui.run_text("guest")
            outputs.append(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(doctor.call_count, 2)
        text = "\n".join(outputs)
        self.assertEqual(text.count("Status refreshed:"), 1)
        self.assertIn("0 (owner profile)", text)
        self.assertIn("policy 2 = 80% charge limit active", text)


class TestDoctorVerdict(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pixner = _load(SCRIPTS / "pixner.py", "pixner_t2_doctor")

    def test_verdict_matrix(self):
        v = self.pixner.doctor_verdict
        self.assertEqual(
            v(False, False, False, None, None),
            "verdict: unknown — doctor could not read the device (adb not found)",
        )
        self.assertEqual(
            v(True, False, False, None, None),
            "verdict: no phone attached — plug it in, unlock it, and accept the USB debugging prompt, then rerun doctor",
        )
        self.assertEqual(
            v(True, True, False, None, None),
            'verdict: ssh is down — the VM is not reachable from this computer; see the hint under "ssh:" above',
        )
        self.assertEqual(
            v(True, True, True, 2, 2),
            "verdict: healthy — ssh is up, Docker is running 2 container(s), 80% charge limit active",
        )
        self.assertEqual(
            v(True, True, True, 1, 1),
            "verdict: healthy — ssh is up, Docker is running 1 container(s)",
        )
        self.assertEqual(
            v(True, True, True, 0, 2),
            "verdict: degraded — ssh is up but Docker reports no running containers",
        )
        self.assertEqual(
            v(True, True, True, None, None),
            "verdict: degraded — ssh is up but Docker reports no running containers",
        )

    def test_cmd_doctor_returns_zero_and_appends_verdict(self):
        p = self.pixner
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with mock.patch.dict(os.environ, {"PIXNER_STATE_DIR": str(state)}):
                with mock.patch.object(_infra_adb, "find_adb", side_effect=p.PixelError("no adb")):
                    with contextlib.redirect_stdout(io.StringIO()) as buf, \
                         contextlib.redirect_stderr(io.StringIO()):
                        rc = p.cmd_doctor(SimpleNamespace(out=None))
        self.assertEqual(rc, 0)
        lines = [line for line in buf.getvalue().strip().splitlines() if line.strip()]
        self.assertEqual(
            lines[-1],
            "verdict: unknown — doctor could not read the device (adb not found)",
        )


if __name__ == "__main__":
    unittest.main()
