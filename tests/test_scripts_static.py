"""Device-free static checks for the pixner repo.

Nothing here talks to a phone, adb or the network. Runs on a plain checkout:

    python3 -m unittest discover tests

Checks:
  * every scripts/*.sh parses with `bash -n`
  * every scripts/*.py compiles (in-process py_compile to a temp dir, no
    __pycache__ left in scripts/)
  * no repo text file contains a private-key PEM header
  * no repo text file contains a serial-shaped token: 16 uppercase
    alphanumerics between word boundaries. This is deliberately narrow so it
    does not fire on build ids (they contain dots), lowercase hashes or
    identifiers with underscores. CHANGELOG.md and tests/ (synthetic fixtures)
    are allowlisted.
  * relative Markdown links from README.md to root *.md files and docs/*.md
    resolve to files that exist.
"""

from __future__ import annotations

import os
import py_compile
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
README = ROOT / "README.md"

SKIP_DIRS = {".git", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", "node_modules", ".venv"}
SKIP_SUFFIXES = {
    ".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".pdf", ".zip", ".gz", ".tgz", ".bz2", ".xz", ".woff", ".woff2",
    ".so", ".dylib", ".bin", ".mp4", ".mov",
}

# 16 uppercase-alphanumeric chars with word boundaries on both sides.
SERIAL_RE = re.compile(r"\b[A-Z0-9]{16}\b")

# Files exempt from the serial-shaped heuristic: this changelog and synthetic
# test fixtures. Everything else (scripts, docs, workflows, README) is scanned.
SERIAL_ALLOWLIST_FILES = {"CHANGELOG.md"}
SERIAL_ALLOWLIST_PREFIXES = ("tests/",)


def _key_header_canaries():
    # Built by concatenation so this test file itself never contains the
    # literal header strings it scans for.
    return (
        "BEGIN" + " " + "OPENSSH " + "PRIVATE KEY",
        "BEGIN" + " " + "RSA " + "PRIVATE KEY",
    )


def iter_repo_text():
    """Yield (relative_posix_path, text) for text-ish files under ROOT."""
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in data:  # binary; never a PEM header or a serial in text
                continue
            rel = path.relative_to(ROOT).as_posix()
            yield rel, data.decode("utf-8", errors="ignore")


def serial_allowlisted(rel_path: str) -> bool:
    if rel_path in SERIAL_ALLOWLIST_FILES:
        return True
    return any(rel_path.startswith(prefix) for prefix in SERIAL_ALLOWLIST_PREFIXES)


def format_serial_offender(rel_path: str, lineno: int) -> str:
    """Failure report for a serial-shaped hit: location only, never the token."""
    return f"{rel_path}:{lineno}: serial-shaped token (value redacted)"


class TestShellSyntax(unittest.TestCase):
    def test_shell_scripts_parse_with_bash_n(self):
        scripts = sorted(SCRIPTS.glob("*.sh"))
        if not scripts:
            self.skipTest("no scripts/*.sh found (skipping bash -n)")
        if shutil.which("bash") is None:
            self.skipTest("bash not available on PATH")
        for script in scripts:
            with self.subTest(script=script.name):
                proc = subprocess.run(
                    ["bash", "-n", str(script)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"bash -n failed for {script.name}:\n{proc.stderr.strip()}",
                )


class TestPythonSyntax(unittest.TestCase):
    def test_python_scripts_compile(self):
        scripts = sorted(SCRIPTS.glob("*.py"))
        if not scripts:
            self.skipTest("no scripts/*.py found (skipping py_compile)")
        with tempfile.TemporaryDirectory() as tmp:
            for script in scripts:
                with self.subTest(script=script.name):
                    cfile = Path(tmp) / (script.name + "c")
                    try:
                        py_compile.compile(str(script), cfile=str(cfile), doraise=True)
                    except py_compile.PyCompileError as exc:
                        self.fail(f"py_compile failed for {script.name}:\n{exc}")


class TestNoSecrets(unittest.TestCase):
    def test_no_private_key_headers(self):
        canaries = _key_header_canaries()
        offenders = []
        for rel, text in iter_repo_text():
            for canary in canaries:
                if canary in text:
                    offenders.append(f"{rel}: contains a private-key PEM header")
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_no_serial_shaped_tokens(self):
        offenders = []
        for rel, text in iter_repo_text():
            if serial_allowlisted(rel):
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                for _match in SERIAL_RE.finditer(line):
                    offenders.append(format_serial_offender(rel, lineno))
        self.assertEqual(
            offenders,
            [],
            "serial-shaped 16-char uppercase token(s) found (allowlist: "
            "CHANGELOG.md, tests/):\n" + "\n".join(offenders),
        )

    def test_scan_helpers_detect_canaries(self):
        # Guard against the scan silently becoming a no-op.
        synthetic = "line1\n" + _key_header_canaries()[0] + "\n"
        self.assertTrue(any(c in synthetic for c in _key_header_canaries()))
        self.assertIsNotNone(SERIAL_RE.search("serial " + "A1B2C3D4E5F6G7H8" + " end"))
        # Failure reports name the location only; the matched token never appears.
        report = format_serial_offender("scripts/example.sh", 42)
        self.assertIn("scripts/example.sh:42", report)
        self.assertNotIn("A1B2C3D4E5F6G7H8", report)
        # Build-id style tokens with dots and lowercase hex must not match.
        self.assertIsNone(SERIAL_RE.search("CP3A.261005.002.A2"))
        self.assertIsNone(SERIAL_RE.search("deadbeefcafebabe0123456789abcdef"))


class TestReadmeLinks(unittest.TestCase):
    LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
    SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

    def _md_targets(self):
        text = README.read_text(encoding="utf-8")
        targets = []
        for raw in self.LINK_RE.findall(text):
            target = raw.strip()
            if target.startswith("<") and ">" in target:
                target = target[1 : target.index(">")]
            else:
                target = target.split()[0] if target.split() else ""
            target = target.split("#", 1)[0].strip()
            if not target:
                continue
            if self.SCHEME_RE.match(target) or target.startswith("//"):
                continue
            target = unquote(target)
            if target.startswith("./"):
                target = target[2:]
            if not target.endswith(".md"):
                continue
            # Soft scope: only docs/*.md and root *.md links.
            if "/" in target and not target.startswith("docs/"):
                continue
            targets.append(target)
        return targets

    def test_readme_links_are_found(self):
        targets = self._md_targets()
        self.assertIn("AGENTS.md", targets)
        self.assertIn("docs/runbook.md", targets)

    def test_readme_relative_md_links_exist(self):
        missing = []
        for target in self._md_targets():
            if not (ROOT / target).is_file():
                missing.append(target)
        self.assertEqual(missing, [], f"README links to missing files: {missing}")


if __name__ == "__main__":
    unittest.main()
