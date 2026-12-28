"""Device-free unit tests for scripts/ui-tap.py (UI hierarchy lookup).

These tests run against a synthetic uiautomator dump; they never touch adb or
a real phone. The expected interface is:

    find_nodes(xml_text, text=None, contains=None, resource_id=None,
               content_desc=None) -> list[dict]
        Each dict has keys "text", "content-desc", "resource-id", "bounds",
        where "bounds" is (x1, y1, x2, y2) as ints.

    node_center(bounds) -> (x, y)

If scripts/ui-tap.py has not landed yet the parser tests are skipped; the
fixture sanity test still runs so a broken fixture is caught early.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI_TAP_PATH = ROOT / "scripts" / "ui-tap.py"
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "ui-dump-sample.xml"


def _load_ui_tap(path: Path):
    spec = importlib.util.spec_from_file_location("ui_tap", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["ui_tap"] = module
    scripts_dir = str(path.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    spec.loader.exec_module(module)
    return module


UI_TAP = _load_ui_tap(UI_TAP_PATH) if UI_TAP_PATH.is_file() else None
HAVE_UI_TAP = UI_TAP is not None
SKIP_REASON = f"{UI_TAP_PATH.relative_to(ROOT)} is not present (Lane B not landed yet)"

XML = FIXTURE_PATH.read_text(encoding="utf-8")


def _bounds(node: dict) -> tuple:
    return tuple(node["bounds"])


class TestFixture(unittest.TestCase):
    """Fixture sanity checks that do not depend on scripts/ui-tap.py."""

    def test_fixture_is_well_formed_xml(self):
        root = ET.fromstring(XML)
        self.assertEqual(root.tag, "hierarchy")
        nodes = list(root.iter("node"))
        self.assertGreater(len(nodes), 10)

    def test_fixture_expected_attributes_are_present(self):
        root = ET.fromstring(XML)
        nodes = list(root.iter("node"))
        # uiautomator attributes are hyphenated on the wire.
        self.assertTrue(all("bounds" in n.attrib for n in nodes))
        self.assertTrue(all(n.attrib.get("package") == "com.android.virtualization.terminal" for n in nodes))
        self.assertEqual(sum(1 for n in nodes if n.attrib.get("text") == "OK"), 2)
        self.assertTrue(any(n.attrib.get("text") == "" for n in nodes))

    def test_fixture_duplicate_ok_bounds_differ(self):
        root = ET.fromstring(XML)
        ok_bounds = {n.attrib["bounds"] for n in root.iter("node") if n.attrib.get("text") == "OK"}
        self.assertEqual(len(ok_bounds), 2)


@unittest.skipUnless(HAVE_UI_TAP, SKIP_REASON)
class TestFindNodes(unittest.TestCase):
    def assertNodeFields(self, node):
        for key in ("text", "content-desc", "resource-id", "bounds"):
            self.assertIn(key, node, f"missing key {key!r} in {node!r}")

    def test_exact_text_match_returns_bounds(self):
        nodes = UI_TAP.find_nodes(XML, text="Memory size")
        self.assertEqual(len(nodes), 1, nodes)
        node = nodes[0]
        self.assertNodeFields(node)
        self.assertEqual(node["text"], "Memory size")
        self.assertEqual(_bounds(node), (100, 200, 500, 260))
        self.assertTrue(all(isinstance(v, int) for v in node["bounds"]))
        self.assertEqual(node["resource-id"], "android:id/title")

    def test_exact_text_centre_math(self):
        (node,) = UI_TAP.find_nodes(XML, text="Memory size")
        self.assertEqual(tuple(UI_TAP.node_center(node["bounds"])), (300, 230))

    def test_exact_text_match_returns_all_known_values(self):
        cases = {
            "Memory size": (100, 200, 500, 260),
            "4.0 GB": (600, 200, 980, 260),
            "Keep awake": (100, 320, 500, 380),
            "1 day": (600, 320, 980, 380),
            "Port control": (100, 432, 500, 492),
            "Add port": (100, 520, 500, 580),
        }
        for text, expected_bounds in cases.items():
            with self.subTest(text=text):
                nodes = UI_TAP.find_nodes(XML, text=text)
                self.assertEqual(len(nodes), 1, nodes)
                self.assertEqual(_bounds(nodes[0]), expected_bounds)

    def test_exact_text_does_not_match_substrings(self):
        # "Memory" is only a prefix of "Memory size"; exact match must be exact.
        self.assertEqual(UI_TAP.find_nodes(XML, text="Memory"), [])
        self.assertEqual(UI_TAP.find_nodes(XML, text="Port"), [])
        # "port" must not match "Add port" (value) or "Port control".
        self.assertEqual(UI_TAP.find_nodes(XML, text="port"), [])

    def test_contains_match(self):
        # "Mem" is a substring of both "Memory size" (the settings row) and
        # "Memory size changed" (the fixture's confirmation dialog title),
        # so a contains query legitimately returns both nodes.
        nodes = UI_TAP.find_nodes(XML, contains="Mem")
        self.assertEqual(len(nodes), 2, nodes)
        self.assertEqual(nodes[0]["text"], "Memory size")
        self.assertEqual(_bounds(nodes[0]), (100, 200, 500, 260))

    def test_contains_match_multiple(self):
        nodes = UI_TAP.find_nodes(XML, contains="OK")
        self.assertEqual(len(nodes), 2, nodes)
        self.assertEqual({_bounds(n) for n in nodes}, {(700, 2100, 820, 2196), (860, 2100, 980, 2196)})

    def test_resource_id_match(self):
        # android:id/text1 is the shared dropdown-row id: both the "4.0 GB"
        # (Memory size) and "1 day" (Keep awake) rows use it, so an
        # exact resource-id query returns both, in document order.
        nodes = UI_TAP.find_nodes(XML, resource_id="android:id/text1")
        self.assertEqual(len(nodes), 2, nodes)
        self.assertEqual([n["text"] for n in nodes], ["4.0 GB", "1 day"])
        node = nodes[0]
        self.assertNodeFields(node)
        self.assertEqual(node["text"], "4.0 GB")
        self.assertEqual(_bounds(node), (600, 200, 980, 260))
        self.assertEqual(tuple(UI_TAP.node_center(node["bounds"])), (790, 230))

    def test_content_desc_match(self):
        nodes = UI_TAP.find_nodes(XML, content_desc="Settings")
        self.assertEqual(len(nodes), 1, nodes)
        node = nodes[0]
        self.assertNodeFields(node)
        self.assertEqual(node["text"], "")
        self.assertEqual(node["content-desc"], "Settings")
        self.assertEqual(_bounds(node), (48, 32, 144, 128))
        self.assertEqual(tuple(UI_TAP.node_center(node["bounds"])), (96, 80))

    def test_duplicate_text_returns_two_distinct_nodes(self):
        nodes = UI_TAP.find_nodes(XML, text="OK")
        self.assertEqual(len(nodes), 2, nodes)
        bounds = {_bounds(n) for n in nodes}
        self.assertEqual(bounds, {(700, 2100, 820, 2196), (860, 2100, 980, 2196)})
        centers = {tuple(UI_TAP.node_center(n["bounds"])) for n in nodes}
        self.assertEqual(centers, {(760, 2148), (920, 2148)})
        for node in nodes:
            self.assertEqual(node["text"], "OK")

    def test_empty_text_node_is_returned_with_empty_text(self):
        nodes = UI_TAP.find_nodes(XML, resource_id="com.android.virtualization.terminal:id/port_edit")
        self.assertEqual(len(nodes), 1, nodes)
        self.assertEqual(nodes[0]["text"], "")
        self.assertEqual(_bounds(nodes[0]), (600, 520, 980, 580))

    def test_no_match_returns_empty_list(self):
        self.assertEqual(UI_TAP.find_nodes(XML, text="No such label"), [])
        self.assertEqual(UI_TAP.find_nodes(XML, contains="zzzz-not-present"), [])
        self.assertEqual(UI_TAP.find_nodes(XML, resource_id="android:id/nope"), [])
        self.assertEqual(UI_TAP.find_nodes(XML, content_desc="No such desc"), [])

    def test_malformed_or_empty_xml_is_rejected_cleanly(self):
        # Contract: malformed input is rejected cleanly — either it raises
        # xml.etree.ElementTree.ParseError, raises ui-tap's own UiTapError
        # (which wraps the parse failure), or returns an empty list.
        # Anything else (e.g. traceback from None, or a non-list) is a bug.
        bad_inputs = [
            "<hierarchy><node text='OK' bounds='[0,0][1,1]'",  # truncated
            "",
            "   ",
            "not xml at all",
            "<hierarchy></hierarchy><hierarchy></hierarchy>",  # trailing junk
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad[:24]):
                try:
                    result = UI_TAP.find_nodes(bad, text="OK")
                except ET.ParseError:
                    continue
                except Exception as exc:  # ui-tap's UiTapError wraps ParseError
                    if type(exc).__name__ != "UiTapError":
                        raise
                    continue
                self.assertEqual(result, [], f"expected [] or ParseError, got {result!r}")

    def test_node_center_math_direct(self):
        self.assertEqual(tuple(UI_TAP.node_center((100, 200, 500, 260))), (300, 230))
        self.assertEqual(tuple(UI_TAP.node_center((700, 2100, 820, 2196))), (760, 2148))
        self.assertEqual(tuple(UI_TAP.node_center([0, 0, 100, 200])), (50, 100))


if __name__ == "__main__":
    unittest.main()
