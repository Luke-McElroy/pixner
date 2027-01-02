"""pixner_app.domain.ui_xml — UI hierarchy XML parsing and node selection.

Extracted verbatim from scripts/pixner.py (Terminal settings UI helpers) and
scripts/ui-tap.py (node parsing/selection) in Phase A. Pure XML/text handling:
no subprocesses and no device access. Imports stdlib + pixner_app.connect
(SSH_PORT, UiStepError, UiTapError) only.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from ..connect import SSH_PORT, UiStepError, UiTapError


_UI_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


_PORT_ENTRY_RID_RE = re.compile(
    r"(saved|allowed)[_-]?port|port[_-]?(entry|item|row|list|saved|\d+)|port[_-]?control[_-]?(entry|item|row)",
    re.I,
)


_PORT_EXCLUDE_RID_RE = re.compile(r"(port[_-]?edit|add[_-]?port|port[_-]?input|port[_-]?control)", re.I)


_MEMORY_VALUE_RE = re.compile(r"^4(?:\.0+)?\s*GB$", re.I)


_KEEP_AWAKE_RE = re.compile(r"^1\s*day$", re.I)


def _ui_text(node):
    return ((node.get("text") or "") + " " + (node.get("content-desc") or "")).strip()


def _rid(elem):
    return (elem.attrib.get("resource-id") or "").strip()


def _rid_matches(elem, suffix):
    rid = _rid(elem)
    return rid == suffix or rid.endswith(":id/" + suffix) or rid.endswith("/" + suffix)


def _is_dialog_elem(elem):
    rid = _rid(elem)
    cls = (elem.attrib.get("class") or "").lower()
    if rid in ("android:id/parentPanel", "android:id/alertTitle") or rid.endswith(":id/alertTitle"):
        return True
    return "dialog" in cls


def _ui_tree_maps(root):
    """Return (dialog_ids, parents) keyed by id(elem), for one parsed dump."""
    parents = {}
    dialog_ids = set()
    stack = [(root, None, False)]
    while stack:
        elem, parent, under_dialog = stack.pop()
        if parent is not None:
            parents[id(elem)] = parent
        is_dialog = under_dialog or _is_dialog_elem(elem)
        if is_dialog and elem is not root:
            dialog_ids.add(id(elem))
        for child in list(elem):
            stack.append((child, elem, is_dialog))
    return dialog_ids, parents


def _node_text(elem):
    return ((elem.attrib.get("text") or "") + " " + (elem.attrib.get("content-desc") or "")).strip()


def _dialog_present(root):
    for elem in root.iter():
        if elem is root:
            continue
        if _is_dialog_elem(elem):
            return True
    return False


def _row_summary(root, dialog_ids, row_id, label):
    for elem in root.iter():
        if id(elem) in dialog_ids or not _rid_matches(elem, row_id):
            continue
        for child in elem.iter():
            if child is elem:
                continue
            if _rid_matches(child, "text1") or _rid(child).endswith(":id/text1"):
                text = (child.attrib.get("text") or "").strip()
                if text:
                    return text
        for child in elem.iter():
            if child is elem:
                continue
            text = (child.attrib.get("text") or "").strip()
            if text and text != label:
                return text
    return None


def _toggle_failed(container):
    """True if a saved-port entry exposes a toggle/checked state that is not ON."""
    for node in container.iter():
        rid = _rid(node)
        cls = (node.attrib.get("class") or "").lower()
        checkable = (node.attrib.get("checkable") or "").lower() == "true"
        looks_toggle = (
            checkable
            or "switch" in cls
            or "toggle" in cls
            or "checkbox" in cls
            or re.search(r"(toggle|switch)", rid, re.I) is not None
        )
        if not looks_toggle:
            continue
        checked = node.attrib.get("checked")
        if checked is not None and checked.strip().lower() != "true":
            return True
    return False


def _port_saved_with_parents(root, dialog_ids, parents, port):
    token = re.compile(r"(?<!\d)%d(?!\d)" % int(port))
    for elem in root.iter():
        if id(elem) in dialog_ids:
            continue
        if not token.search(_node_text(elem)):
            continue
        if _PORT_EXCLUDE_RID_RE.search(_rid(elem)):
            continue
        if "edittext" in (elem.attrib.get("class") or "").lower():
            continue
        container = None
        node = elem
        while node is not None:
            rid = _rid(node)
            if _PORT_ENTRY_RID_RE.search(rid):
                container = node
                break
            if _PORT_EXCLUDE_RID_RE.search(rid):
                break
            node = parents.get(id(node))
        if container is not None and not _toggle_failed(container):
            return True
    return False


def settings_state_from_xml(xml_text, port=SSH_PORT):
    """Parse SAVED Terminal settings from a uiautomator dump.

    Values are proven by row resource-ID + summary child text, with dialog
    windows excluded; an open dialog makes the state unproven.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise UiStepError("could not parse the UI dump XML: %s" % exc)
    dialog_ids, parents = _ui_tree_maps(root)
    return {
        "dialog_present": _dialog_present(root),
        "memory": _row_summary(root, dialog_ids, "row_memory", "Memory size"),
        "keep_awake": _row_summary(root, dialog_ids, "row_keep_awake", "Keep awake"),
        "port_saved": _port_saved_with_parents(root, dialog_ids, parents, port),
    }


def settings_state_ok(state):
    if not state:
        return False, "settings UI not readable"
    if state.get("dialog_present"):
        return False, "a dialog is open; saved settings are not proven"
    memory = state.get("memory")
    awake = state.get("keep_awake")
    port_saved = bool(state.get("port_saved"))
    memory_ok = bool(memory and _MEMORY_VALUE_RE.match(memory.strip()))
    awake_ok = bool(awake and _KEEP_AWAKE_RE.match(awake.strip()))
    if memory_ok and awake_ok and port_saved:
        return True, "UI shows Memory size 4.0 GB, Keep awake 1 day, saved Port control 8022"
    return False, "settings not confirmed via UI (memory_4gb=%s keep_awake_1day=%s saved_port_8022=%s dialog=%s)" % (
        memory_ok, awake_ok, port_saved, bool(state.get("dialog_present")))


def _dialog_confirm_button(root, dialog_ids):
    preferred = ("OK", "Save", "Done", "Add")
    best = None
    for elem in root.iter():
        if id(elem) not in dialog_ids:
            continue
        text = (elem.attrib.get("text") or "").strip()
        rid = _rid(elem)
        if text in preferred or rid.endswith(":id/button1"):
            bounds = elem.attrib.get("bounds") or ""
            match = _UI_BOUNDS_RE.search(bounds)
            if match:
                best = tuple(int(v) for v in match.groups())
    return best


BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def _parse_bounds(text):
    match = BOUNDS_RE.search(text or "")
    if not match:
        return None
    return tuple(int(v) for v in match.groups())


def node_center(bounds):
    """Centre point of an (x1, y1, x2, y2) bounds tuple."""
    x1, y1, x2, y2 = bounds
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def iter_nodes(xml_text):
    """Yield every <node> with usable bounds as a dict."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise UiTapError("could not parse the UI dump XML: %s" % exc)
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag != "node":
            continue
        attrs = elem.attrib
        bounds = _parse_bounds(attrs.get("bounds", ""))
        if bounds is None:
            continue
        yield {
            "text": attrs.get("text", "") or "",
            "content-desc": attrs.get("content-desc", "") or "",
            "resource-id": attrs.get("resource-id", "") or "",
            "bounds": bounds,
        }


def _matches(node, text, contains, resource_id, content_desc):
    if text is not None and node["text"] != text:
        return False
    if contains is not None:
        if contains not in node["text"] and contains not in node["content-desc"]:
            return False
    if resource_id is not None:
        rid = node["resource-id"]
        if rid != resource_id:
            if ":" in resource_id:
                return False
            if not (rid.endswith(":" + resource_id) or rid.endswith("/" + resource_id)):
                return False
    if content_desc is not None and node["content-desc"] != content_desc:
        return False
    return True


def find_nodes(xml_text, text=None, contains=None, resource_id=None, content_desc=None):
    """Return matching nodes as dicts {text, content-desc, resource-id, bounds}."""
    return [
        node
        for node in iter_nodes(xml_text)
        if _matches(node, text, contains, resource_id, content_desc)
    ]
