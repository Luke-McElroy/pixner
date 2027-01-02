"""pixner_app.application.diagnostics — status / doctor / verify use-cases.

Extracted from scripts/pixner.py (Phase B code motion). Infrastructure is
reached only through the ports bundle passed in (deps); imports connect +
domain (+ the shared application device queries) only.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from ..connect import SSH_PORT, PixelError, now_iso, stamp, write_private_file
from ..domain.android import SSHD_EXPECTED, TERMINAL_PKG, parse_battery
from ..domain.policy import (
    PHASES,
    doctor_verdict,
    fast_doctor_verdict,
    resolve_verify_profile,
    status_next_step,
)
from . import device as _device

SCRIPTS = Path(__file__).resolve().parents[2]
REPO_ROOT = SCRIPTS.parent


def cmd_verify(args, deps):
    log_path = deps.state.state_dir() / "runs" / (stamp() + "-verify.log")
    deps.log.open(log_path)
    try:
        env = os.environ.copy()
        env["SSH_PORT"] = str(SSH_PORT)
        try:
            env["ADB"] = deps.adb.find_adb()
        except PixelError:
            pass
        state = None
        try:
            state = deps.state.load_state()
        except PixelError:
            state = None
        env["SSH_KEY"] = deps.ssh.resolve_key_path(state)
        profile = resolve_verify_profile(getattr(args, "profile", None), state)
        gid = args.guest_id
        if gid is None:
            env_gid = (os.environ.get("GUEST_ID") or "").strip()
            if env_gid.isdigit():
                gid = int(env_gid)
        if gid is None and state is not None:
            gid = state.get("guest_id")
        env["PIXNER_PROFILE"] = profile
        if profile == "owner":
            env.pop("GUEST_ID", None)
            env["PIXNER_TARGET_USER"] = "0"
        else:
            if gid is not None:
                env["GUEST_ID"] = str(gid)
                env["PIXNER_TARGET_USER"] = str(gid)
            else:
                env.pop("PIXNER_TARGET_USER", None)
        deps.log("pixner verify profile=%s log=%s" % (profile, log_path))
        proc = deps.process.run_cmd(["bash", str(SCRIPTS / "verify.sh")], timeout=420, env=env, cwd=str(REPO_ROOT))
        out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).rstrip()
        deps.log("verify.sh output:\n" + out)
        print(out, flush=True)
        ok = proc.returncode == 0 and "verify: ALL CHECKS PASSED" in out
        deps.log("verify: " + ("ALL CHECKS PASSED" if ok else "FAILED"))
        return 0 if ok else 1
    finally:
        deps.log.close()


def cmd_status(args, deps):
    state_error = None
    try:
        state = deps.state.load_state()
    except PixelError as exc:
        state = None
        state_error = str(exc)
    print("state: %s" % deps.state.state_path())
    if state is None:
        print("state unreadable: %s" % state_error)
        print("")
        for line in status_next_step(None, state_error):
            print(line)
        return 0
    print("schema: %s  profile_mode: %s  target_user_id: %s  guest_id: %s  key_path: %s" % (
        state.get("schema"), state.get("profile_mode"), state.get("target_user_id"),
        state.get("guest_id"), state.get("key_path")))
    phases = state.get("phases") or {}
    if not phases:
        print("phases: (none recorded yet)")
    order = [n for n in PHASES if n in phases] + [n for n in phases if n not in PHASES]
    for name in order:
        rec = phases.get(name) or {}
        print("  %-22s %-8s attempts=%s  %s  %s" % (
            name, rec.get("status", "?"), rec.get("attempts", 0), rec.get("updated_at") or "-",
            (rec.get("detail") or "")[:140]))
    if state.get("last_error"):
        print("last_error: %s" % state["last_error"])
    if state.get("deploy"):
        dep = state["deploy"]
        print("deploy: name=%s port=%s dir=%s mode=%s container_port=%s updated_at=%s" % (
            dep.get("name"), dep.get("port"), dep.get("dir"), dep.get("mode"),
            dep.get("container_port"), dep.get("updated_at")))
    print("")
    for line in status_next_step(state):
        print(line)
    return 0


def cmd_doctor(args, deps):
    fast = bool(getattr(args, "fast", False))
    out_lines = []
    adb_found = False
    device_ok = False
    ssh_ok = False
    docker_rows = None
    charge_policy = None

    def add(text=""):
        out_lines.append(text)

    add("pixner doctor — %s" % now_iso())
    sp = deps.state.state_path()
    doctor_state = None
    if sp.exists():
        try:
            st = deps.state.load_state()
            doctor_state = st
            add("state: %s (schema=%s profile_mode=%s target_user_id=%s guest_id=%s key_path=%s)" % (
                sp, st.get("schema"), st.get("profile_mode"), st.get("target_user_id"),
                st.get("guest_id"), st.get("key_path")))
        except PixelError as exc:
            add("state: %s unreadable (%s)" % (sp, exc))
    else:
        add("state: %s (absent)" % sp)

    adb_path = None
    try:
        adb_path = deps.adb.find_adb()
        adb_found = True
        add("adb: %s" % adb_path)
        ver = deps.process.run_cmd([adb_path, "version"], timeout=15)
        first = ((ver.stdout or "") + (ver.stderr or "")).strip().splitlines()
        add("adb version: %s" % (first[0] if first else "unknown"))
    except PixelError as exc:
        add("adb: NOT FOUND (%s)" % exc)

    if adb_path:
        adb = deps.adb.Adb(adb_path)
        states, _rc, _err = adb.devices()
        add("devices: count=%d states=%s  (serials intentionally omitted)" % (len(states), ",".join(states) or "none"))
        device_ok = states == ["device"]
        if device_ok and fast:
            # --fast: short adb/battery/device checks only; no ssh/docker work.
            battery = adb.shell("dumpsys", "battery", timeout=15).stdout or ""
            charge_policy = parse_battery(battery).get("policy")
            for line in battery.splitlines():
                if re.search(r"AC powered|USB powered|Wireless powered|status:|level:|Charging state:|Charging policy:", line):
                    add("battery: " + line.strip())
            add("ssh: skipped (--fast)")
            add("docker: skipped (--fast)")
        elif device_ok:
            sdk = (adb.shell("getprop", "ro.build.version.sdk", timeout=15).stdout or "").strip()
            build_id = (adb.shell("getprop", "ro.build.id", timeout=15).stdout or "").strip()
            add("android: sdk=%s build_id=%s" % (sdk or "?", build_id or "?"))
            cur = _device.current_user(adb)
            add("current user: %s" % (cur if cur is not None else "unknown"))
            users = _device.fetch_users(adb)
            for uid in sorted(users):
                rec = users[uid]
                eph = rec.get("ephemeral")
                eph_text = "unknown" if eph is None else ("true" if eph is True else "false")
                add("user %s: name=%r guest=%s ephemeral=%s flags=%r" % (
                    uid, rec.get("name"), rec.get("is_guest"), eph_text, (rec.get("flags") or "")[:60]))
            targets = sorted(set([0] + [uid for uid, rec in users.items() if rec.get("is_guest")]))
            for uid in targets:
                info = _device.dumpsys_pkg_user(adb, uid)
                add("terminal[%s]: installed=%s enabled=%s version=%s package=%s" % (
                    uid, info["installed"], info["enabled"], info["version"] or "unknown", TERMINAL_PKG))
            battery = adb.shell("dumpsys", "battery", timeout=15).stdout or ""
            charge_policy = parse_battery(battery).get("policy")
            for line in battery.splitlines():
                if re.search(r"AC powered|USB powered|Wireless powered|status:|level:|Charging state:|Charging policy:", line):
                    add("battery: " + line.strip())
            forwards = adb.forward_list()
            add("forwards: " + (", ".join("%s->%s" % (l, r) for l, r in forwards) if forwards else "(none)"))
            key = deps.ssh.resolve_key_path(doctor_state)
            if not os.path.isfile(key):
                add("ssh: no key at %s (probe skipped)" % key)
            elif not any(l == "tcp:%d" % SSH_PORT for l, _r in forwards):
                add("ssh: no adb forward tcp:%d present — probe skipped (doctor is read-only)" % SSH_PORT)
            else:
                try:
                    ok, detail = deps.ssh.ssh_probe(key, timeout=10, allow_reset=False)
                except PixelError as exc:
                    ok, detail = False, str(exc)
                ssh_ok = bool(ok)
                add("ssh: %s — %s" % ("OK" if ok else "FAIL", detail))
                if ok:
                    cfg = deps.ssh.sshd_t(key)
                    if cfg is None:
                        add("sshd -T: failed")
                    else:
                        for keyname, _want in SSHD_EXPECTED:
                            match = re.search(r"^%s\s+(\S+)" % keyname, cfg, re.M | re.I)
                            add("sshd -T: %s %s" % (keyname, match.group(1) if match else "?"))
                    dp = deps.ssh.ssh_exec(key, "docker ps --format '{{.Names}} | {{.Status}}'", timeout=25)
                    rows = [l.strip() for l in (dp.stdout or "").splitlines() if l.strip()]
                    if dp.returncode == 0:
                        docker_rows = len(rows)
                        add("docker ps: " + ("; ".join(rows) if rows else "(no running containers)"))
                    else:
                        add("docker ps: unavailable (%s)" % ((dp.stderr or "").strip().splitlines() or ["error"])[-1][:120])
        else:
            add("device checks skipped: need exactly one device in state 'device'")

    if fast:
        add(fast_doctor_verdict(adb_found, device_ok))
    else:
        add(doctor_verdict(adb_found, device_ok, ssh_ok, docker_rows, charge_policy))
    text = "\n".join(out_lines) + "\n"
    sys.stdout.write(text)
    sys.stdout.flush()
    if args.out is not None:
        if args.out:
            path = Path(os.path.expanduser(args.out))
            write_private_file(path, text, private_parent=False)
        else:
            path = deps.state.state_dir() / ("doctor-%s.txt" % stamp())
            write_private_file(path, text, private_parent=True)
        print("doctor: written to %s" % path, file=sys.stderr)
    return 0
