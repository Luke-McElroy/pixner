"""Device-free architecture-rule tests for scripts/pixner_app + script shims.

Enforces the dependency direction of the clean-architecture refactor:

  domain          -> stdlib + connect only
  application     -> stdlib + connect + domain + same-layer application
  infrastructure  -> stdlib + connect only (composition-injected hooks)
  presentation    -> stdlib + connect only (handlers injected by composition)
  composition     -> anything (the single wiring point)
  scripts shims   -> stdlib + pixner_app.composition only
  pixner_common   -> stdlib + pixner_app.connect only (compat shim)

Imports are parsed with `ast` (never executed) and resolved via the filesystem
plus `sys.stdlib_module_names`, so a forbidden import fails the suite.
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PKG = SCRIPTS / "pixner_app"

_FALLBACK_STDLIB = {
    "argparse", "base64", "curses", "datetime", "fcntl", "itertools", "json",
    "os", "pathlib", "re", "shlex", "shutil", "subprocess", "sys", "tempfile",
    "time", "types", "typing", "urllib", "xml",
}
STDLIB = set(getattr(sys, "stdlib_module_names", ())) | _FALLBACK_STDLIB | {"__future__"}

SHIMS = ("pixner.py", "pixner-tui.py", "ui-tap.py", "send-line.py")
SHIM_RULES = {
    "pixner.py": {"stdlib", "composition"},
    "pixner-tui.py": {"stdlib", "composition"},
    "ui-tap.py": {"stdlib", "composition"},
    "send-line.py": {"stdlib", "composition"},
    "pixner_common.py": {"stdlib", "connect"},
}
LAYER_RULES = {
    "connect": {"stdlib"},
    "root": {"stdlib"},
    "domain": {"stdlib", "connect"},
    "application": {"stdlib", "connect", "domain", "application"},
    "infrastructure": {"stdlib", "connect"},
    "presentation": {"stdlib", "connect"},
}


def _module_name(path: Path) -> tuple[str, bool]:
    rel = path.relative_to(SCRIPTS).with_suffix("")
    parts = list(rel.parts)
    is_package = parts[-1] == "__init__"
    if is_package:
        parts = parts[:-1]
    return ".".join(parts), is_package


def _package_of(module: str, is_package: bool) -> str:
    if is_package:
        return module
    return module.rsplit(".", 1)[0] if "." in module else ""


def _module_exists(dotted: str) -> bool:
    base = SCRIPTS.joinpath(*dotted.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _import_targets(source: str, module: str, is_package: bool) -> list[str]:
    """Return the dotted module targets imported by `source` (imports only)."""
    tree = ast.parse(source)
    package = _package_of(module, is_package)
    targets: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base_parts = package.split(".") if package else []
                drop = node.level - 1
                if drop:
                    base_parts = base_parts[: len(base_parts) - drop]
                base = ".".join(base_parts)
                full = (base + "." + node.module) if node.module else base
            else:
                full = node.module or ""
            if node.module:
                targets.append(full)
                # `from package import submodule` may name a submodule.
                for alias in node.names:
                    candidate = (full + "." + alias.name) if full else alias.name
                    if _module_exists(candidate):
                        targets.append(candidate)
            else:
                for alias in node.names:
                    candidate = (base + "." + alias.name) if base else alias.name
                    targets.append(candidate)
    return targets


def _layer_of_target(target: str) -> str:
    if target in STDLIB or target.split(".", 1)[0] in STDLIB:
        return "stdlib"
    if target == "pixner_app":
        return "root"
    if target.startswith("pixner_app."):
        parts = target.split(".")
        second = parts[1] if len(parts) > 1 else ""
        if second == "connect":
            return "connect"
        if second == "composition":
            return "composition"
        if second in ("domain", "application", "infrastructure", "presentation"):
            return second
        return "root"
    return "external"


def _layer_of_module(module: str) -> str:
    parts = module.split(".")
    if len(parts) == 1:
        return "root"
    second = parts[1]
    if second in ("connect", "composition"):
        return second
    if second in ("domain", "application", "infrastructure", "presentation"):
        return second
    return "root"


def _violations(source: str, module: str, is_package: bool, allowed: set[str] | None) -> list[str]:
    if allowed is None:
        return []
    bad = []
    for target in _import_targets(source, module, is_package):
        layer = _layer_of_target(target)
        if layer not in allowed:
            bad.append("%s imports %s (%s)" % (module, target, layer))
    return bad


def _violations_for_path(path: Path) -> list[str]:
    module, is_package = _module_name(path)
    source = path.read_text(encoding="utf-8")
    layer = _layer_of_module(module)
    if layer == "composition":
        return []
    return _violations(source, module, is_package, LAYER_RULES[layer])


def _pkg_files() -> list[Path]:
    return sorted(PKG.rglob("*.py"))


class TestLayerImports(unittest.TestCase):
    def _assert_layer(self, layer: str):
        files = [p for p in _pkg_files() if _layer_of_module(_module_name(p)[0]) == layer]
        self.assertTrue(files, "no %s modules found" % layer)
        problems = []
        for path in files:
            problems.extend(_violations_for_path(path))
        self.assertEqual(problems, [], "\n".join(problems))

    def test_domain_depends_only_on_connect(self):
        self._assert_layer("domain")

    def test_application_depends_only_on_connect_domain_and_same_layer(self):
        self._assert_layer("application")

    def test_infrastructure_depends_only_on_connect(self):
        self._assert_layer("infrastructure")

    def test_presentation_depends_only_on_connect(self):
        self._assert_layer("presentation")

    def test_connect_and_package_root_import_stdlib_only(self):
        targets = [
            p for p in _pkg_files()
            if _layer_of_module(_module_name(p)[0]) in ("connect", "root")
        ]
        self.assertIn(PKG / "connect.py", targets)
        problems = []
        for path in targets:
            problems.extend(_violations_for_path(path))
        self.assertEqual(problems, [], "\n".join(problems))

    def test_composition_is_the_only_cross_layer_wiring_point(self):
        comp = PKG / "composition.py"
        self.assertTrue(comp.is_file())
        comp_layers = {
            _layer_of_target(t)
            for t in _import_targets(comp.read_text(encoding="utf-8"), "pixner_app.composition", False)
        }
        for needed in ("connect", "domain", "infrastructure", "application", "presentation"):
            self.assertIn(needed, comp_layers, "composition must wire %s" % needed)
        # Every other pixner_app module stays inside its own allowed layers.
        for path in _pkg_files():
            if path == comp:
                continue
            self.assertEqual(_violations_for_path(path), [], str(path))


class TestShimImports(unittest.TestCase):
    def test_script_shims_import_only_stdlib_and_composition(self):
        problems = []
        for name in SHIMS:
            path = SCRIPTS / name
            self.assertTrue(path.is_file(), "missing shim %s" % name)
            module = "shim_" + name.replace("-", "_").replace(".py", "")
            problems.extend(
                _violations(
                    path.read_text(encoding="utf-8"), module, False, SHIM_RULES[name]
                )
            )
        self.assertEqual(problems, [], "\n".join(problems))

    def test_pixner_common_shim_imports_only_connect(self):
        path = SCRIPTS / "pixner_common.py"
        problems = _violations(
            path.read_text(encoding="utf-8"), "pixner_common", False, SHIM_RULES["pixner_common.py"]
        )
        self.assertEqual(problems, [], "\n".join(problems))


class TestRuleChecker(unittest.TestCase):
    """Guards against the checker silently passing a violation."""

    def test_checker_rejects_forbidden_cross_layer_imports(self):
        cases = [
            ("domain", "from ..application import deploy", "pixner_app.domain.android", False,
             LAYER_RULES["domain"]),
            ("domain", "from ..infrastructure import ssh", "pixner_app.domain.policy", False,
             LAYER_RULES["domain"]),
            ("application", "from ..infrastructure import ssh", "pixner_app.application.setup", False,
             LAYER_RULES["application"]),
            ("application", "from ..presentation import cli", "pixner_app.application.setup", False,
             LAYER_RULES["application"]),
            ("infrastructure", "from ..domain import android", "pixner_app.infrastructure.ssh", False,
             LAYER_RULES["infrastructure"]),
            ("infrastructure", "from . import process", "pixner_app.infrastructure.adb", False,
             LAYER_RULES["infrastructure"]),
            ("infrastructure", "from ..application import setup", "pixner_app.infrastructure.ui", False,
             LAYER_RULES["infrastructure"]),
            ("presentation", "from ..domain import android", "pixner_app.presentation.cli", False,
             LAYER_RULES["presentation"]),
            ("presentation", "from ..application import setup", "pixner_app.presentation.tui", False,
             LAYER_RULES["presentation"]),
            ("presentation", "from ..infrastructure import ui", "pixner_app.presentation.helper_clis", False,
             LAYER_RULES["presentation"]),
        ]
        for label, source, module, is_pkg, allowed in cases:
            with self.subTest(label=label, source=source):
                bad = _violations(source, module, is_pkg, allowed)
                self.assertTrue(bad, "checker missed violation: %s" % source)

    def test_checker_rejects_shim_importing_concrete_layers(self):
        cases = [
            "import pixner_app.infrastructure.ssh",
            "from pixner_app.application import setup",
            "from pixner_app.domain import android",
            "from pixner_app import presentation",
            "import pixner_common",
        ]
        for source in cases:
            with self.subTest(source=source):
                bad = _violations(source, "shim_pixner", False, SHIM_RULES["pixner.py"])
                self.assertTrue(bad, "shim checker missed: %s" % source)

    def test_checker_accepts_allowed_inward_imports(self):
        cases = [
            ("domain", "from ..connect import PixelError", "pixner_app.domain.policy", False,
             LAYER_RULES["domain"]),
            ("application", "from ..domain.android import parse_users", "pixner_app.application.device", False,
             LAYER_RULES["application"]),
            ("application", "from . import device as _device", "pixner_app.application.setup", False,
             LAYER_RULES["application"]),
            ("infrastructure", "from ..connect import PixelError", "pixner_app.infrastructure.ssh", False,
             LAYER_RULES["infrastructure"]),
            ("presentation", "from ..connect import PixelError", "pixner_app.presentation.cli", False,
             LAYER_RULES["presentation"]),
            ("shim", "import pixner_app.composition as _composition", "shim_pixner", False,
             SHIM_RULES["pixner.py"]),
        ]
        for label, source, module, is_pkg, allowed in cases:
            with self.subTest(label=label, source=source):
                self.assertEqual(_violations(source, module, is_pkg, allowed), [])


if __name__ == "__main__":
    unittest.main()
