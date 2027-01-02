"""pixner_app.presentation.cli — argparse CLI for the pixner orchestrator.

Moved verbatim from scripts/pixner.py (Phase C): same prog, help text,
subcommands, flags, defaults and exit-code mapping. Command handlers and the
download-wait default are injected by pixner_app.composition; this module
imports stdlib + pixner_app.connect only.
"""
from __future__ import annotations

import argparse
import os
import sys

from ..connect import PixelError, harden_state_tree, state_dir


def build_parser(commands, default_download_wait):
    parser = argparse.ArgumentParser(
        prog="pixner.py",
        description="Resumable orchestrator for turning a Pixel Android Linux Terminal into a Docker server.",
        epilog="Exit codes: 0 done, 2 manual action needed, 1 failure. Run from the repo root: python3 scripts/pixner.py <cmd>.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    setup = sub.add_parser("setup", help="resumable, postcondition-checked bring-up")
    setup.add_argument("--profile", choices=("guest", "owner"), default="guest",
                       help="guest (default): server in the Guest profile; owner: target user 0 only")
    setup.add_argument("--guest-id", type=int, default=None, help="explicit guest user id (validated against live user types)")
    setup.add_argument("--skip-ui", action="store_true", help="skip UI automation (settings/consent become owner steps)")
    setup.add_argument("--skip-docker", action="store_true", help="skip the docker phase")
    setup.add_argument("--dry-run", action="store_true", help="print the planned phases/commands; touches nothing")
    setup.add_argument("--non-interactive", action="store_true", help="never prompt; manual phases fail closed (exit 2)")
    setup.add_argument("--ui-timeout", type=float, default=120.0,
                       help="seconds to wait for first-launch consent UI to appear (default 120; does not cover the download)")
    setup.add_argument("--download-wait", type=float, default=default_download_wait,
                       help="seconds to keep polling for the droid@ prompt after the Install consent tap (default 600)")
    setup.set_defaults(func=commands.cmd_setup)

    verify = sub.add_parser("verify", help="delegate to scripts/verify.sh with profile/target env")
    verify.add_argument("--profile", choices=("guest", "owner"), default=None,
                        help="profile to verify (default: inferred from state profile_mode, else guest)")
    verify.add_argument("--guest-id", type=int, default=None)
    verify.set_defaults(func=commands.cmd_verify)

    doctor = sub.add_parser("doctor", help="read-only diagnostic bundle (no serials) to stdout and optionally a file")
    doctor.add_argument("--out", nargs="?", const="", default=None, metavar="FILE",
                        help="also write the bundle to FILE (default: <state dir>/doctor-<ts>.txt)")
    doctor.add_argument("--fast", action="store_true",
                        help="short adb/battery/device checks only; the ssh and docker sections are skipped")
    doctor.set_defaults(func=commands.cmd_doctor)

    deploy = sub.add_parser("deploy", help="sync a directory over SSH, build/start it, forward its port, health-check")
    deploy.add_argument("--dir", required=True, help="local directory with docker-compose.yml or Dockerfile")
    deploy.add_argument("--port", type=int, required=True, help="VM/host-forwarded port (>=1024), e.g. 8023")
    deploy.add_argument("--name", default=None, help="app name (default: directory basename)")
    deploy.add_argument("--container-port", type=int, default=None, help="required with a bare Dockerfile (maps <port>:<container-port>)")
    deploy.add_argument("--skip-port-control-ui", action="store_true", help="do not try the Port control UI flow; print owner steps instead")
    deploy.set_defaults(func=commands.cmd_deploy)

    rollback = sub.add_parser("rollback", help="restore the previous version of a deployed app (newest ~/apps/<name>.prev-*) and restart it")
    rollback.add_argument("--name", required=True, help="app name (as used with deploy --name / the default directory basename)")
    rollback.set_defaults(func=commands.cmd_rollback)

    remove = sub.add_parser("remove", help="stop and remove the running containers for a deployed app (keeps app dirs and .env)")
    remove.add_argument("--name", required=True, help="app name (as used with deploy --name / the default directory basename)")
    remove.set_defaults(func=commands.cmd_remove)

    status = sub.add_parser("status", help="print the state.json summary")
    status.set_defaults(func=commands.cmd_status)
    return parser


def main(argv=None, commands=None, default_download_wait=None):
    os.umask(0o077)
    parser = build_parser(commands, default_download_wait)
    args = parser.parse_args(argv)
    if not (args.cmd == "setup" and getattr(args, "dry_run", False)):
        harden_state_tree(state_dir())
    try:
        return int(args.func(args) or 0)
    except PixelError as exc:
        print("pixner: %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("pixner: interrupted", file=sys.stderr)
        return 130
