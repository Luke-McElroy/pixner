"""pixner_app.infrastructure.process — host subprocess runner.

Extracted verbatim from scripts/pixner.py (Phase B code motion). Stdlib only.
"""
from __future__ import annotations

import subprocess


def run_cmd(argv, timeout=30, input=None, env=None, cwd=None):
    try:
        return subprocess.run(
            argv, input=input, capture_output=True, text=True, timeout=timeout,
            env=env, cwd=cwd, errors="replace",
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "timed out after %ss" % timeout)
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))
