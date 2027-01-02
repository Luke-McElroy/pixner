"""pixner_app.application.terminal_ui — Terminal app UI automation flows.

High-level steps over UiPort + domain/ui_xml parsing (settings navigation,
consent taps, Port control). Extracted from scripts/pixner.py (Phase B code
motion). Imports connect + domain only; the ports bundle is passed in.
"""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET

from ..connect import SSH_PORT, UiStepError
from ..domain.policy import CONSENT_NEEDLES, FORBIDDEN_TAP_WORDS
from ..domain.ui_xml import (
    _KEEP_AWAKE_RE,
    _MEMORY_VALUE_RE,
    _dialog_confirm_button,
    _dialog_present,
    _ui_text,
    _ui_tree_maps,
    settings_state_from_xml,
)


def _pick_unique_index(nodes, needle):
    """Find a single usable match index within `nodes`, or raise UiStepError."""
    usable = [
        i for i, n in enumerate(nodes)
        if needle in _ui_text(n)
        and not any(word in _ui_text(n).lower() for word in FORBIDDEN_TAP_WORDS)
    ]
    if not usable:
        raise UiStepError("no safe node matching %r" % needle)
    if len(usable) == 1:
        return usable[0]
    exact = [i for i in usable if (nodes[i].get("text") or "").strip() == needle or (nodes[i].get("content-desc") or "").strip() == needle]
    if len(exact) == 1:
        return exact[0]
    raise UiStepError("%r is ambiguous (%d candidates)" % (needle, len(usable)))


def _tap_contains(ports, adb_path, user, needle, index=None, expect=None, retries=0):
    rc, stdout, stderr = ports.ui.ui_tap(adb_path, user, needle, index=index, expect_text=expect, retries=retries)
    if rc != 0:
        detail = (stderr or stdout or "").strip().splitlines()
        raise UiStepError("tap on %r failed (rc=%d)%s" % (needle, rc, (": " + detail[-1][:140]) if detail else ""))
    return stdout.strip()


def _read_settings_state(ports, adb_path, user):
    return settings_state_from_xml(ports.ui.ui_dump_xml(adb_path, user), SSH_PORT)


def _dismiss_dialogs(ports, adb_path, user, max_rounds=3):
    """Tap OK/Save/Done on open dialogs (topmost first). Returns True if clear."""
    for _round in range(max_rounds):
        try:
            xml_text = ports.ui.ui_dump_xml(adb_path, user)
            root = ET.fromstring(xml_text)
        except (UiStepError, ET.ParseError):
            return False
        if not _dialog_present(root):
            return True
        dialog_ids, _parents = _ui_tree_maps(root)
        bounds = _dialog_confirm_button(root, dialog_ids)
        if not bounds:
            return False
        x1, y1, x2, y2 = bounds
        proc = ports.process.run_cmd([adb_path, "shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2)], timeout=15)
        if proc.returncode != 0:
            return False
        time.sleep(1.0)
    try:
        return not _dialog_present(ET.fromstring(ports.ui.ui_dump_xml(adb_path, user)))
    except (UiStepError, ET.ParseError):
        return False


def _open_terminal_settings(ports, adb_path, user):
    nodes, _rc = ports.ui.ui_find(adb_path, user, resource_id="row_memory")
    if nodes:
        return
    nodes, _rc = ports.ui.ui_find(adb_path, user, contains="Settings")
    if not nodes:
        raise UiStepError("gear/Settings entry not found on screen")
    index = _pick_unique_index(nodes, "Settings")
    _tap_contains(ports, adb_path, user, "Settings", index=index)
    time.sleep(1.0)
    nodes, _rc = ports.ui.ui_find(adb_path, user, resource_id="row_memory")
    if not nodes:
        raise UiStepError("settings page did not open (no row_memory row)")


def _pick_memory_option(ports, adb_path, user):
    nodes, _rc = ports.ui.ui_find(adb_path, user, contains="GB")
    labels = []
    for node in nodes:
        match = re.search(r"(\d+(?:\.\d+)?)\s*GB", _ui_text(node))
        if match:
            labels.append((float(match.group(1)), match.group(0)))
    if not labels:
        raise UiStepError("no memory option with a '<n> GB' label on screen")
    exact = [label for value, label in labels if value == 4.0]
    if exact:
        chosen = exact[0]
    else:
        ge = sorted((value, label) for value, label in labels if value >= 4.0)
        if not ge:
            raise UiStepError("no memory option >= 4 GB offered")
        chosen = ge[0][1]
    option_nodes, _rc = ports.ui.ui_find(adb_path, user, contains=chosen)
    if not option_nodes:
        raise UiStepError("memory option %r disappeared" % chosen)
    index = _pick_unique_index(option_nodes, chosen)
    return chosen, index


def _set_memory(ports, adb_path, user):
    for _attempt in range(3):
        state = _read_settings_state(ports, adb_path, user)
        if not state["dialog_present"] and _MEMORY_VALUE_RE.match((state.get("memory") or "").strip()):
            return state["memory"]
        if state["dialog_present"]:
            _dismiss_dialogs(ports, adb_path, user)
        row, _rc = ports.ui.ui_find(adb_path, user, resource_id="row_memory")
        if not row:
            row, _rc = ports.ui.ui_find(adb_path, user, contains="Memory size")
        if not row:
            raise UiStepError("'Memory size' row not found")
        _tap_contains(ports, adb_path, user, "Memory size", index=_pick_unique_index(row, "Memory size"))
        time.sleep(1.0)
        label, opt_index = _pick_memory_option(ports, adb_path, user)
        _tap_contains(ports, adb_path, user, label, index=opt_index)
        time.sleep(1.0)
        _dismiss_dialogs(ports, adb_path, user)
        state = _read_settings_state(ports, adb_path, user)
        if not state["dialog_present"] and _MEMORY_VALUE_RE.match((state.get("memory") or "").strip()):
            return state["memory"]
    raise UiStepError("saved Memory size row does not show 4.0 GB after 3 attempts")


def _set_keep_awake(ports, adb_path, user):
    for _attempt in range(2):
        state = _read_settings_state(ports, adb_path, user)
        if not state["dialog_present"] and _KEEP_AWAKE_RE.match((state.get("keep_awake") or "").strip()):
            return state["keep_awake"]
        if state["dialog_present"]:
            _dismiss_dialogs(ports, adb_path, user)
        row, _rc = ports.ui.ui_find(adb_path, user, resource_id="row_keep_awake")
        if not row:
            row, _rc = ports.ui.ui_find(adb_path, user, contains="Keep awake")
        if not row:
            raise UiStepError("'Keep awake' row not found")
        _tap_contains(ports, adb_path, user, "Keep awake", index=_pick_unique_index(row, "Keep awake"))
        time.sleep(1.0)
        label = None
        for cand in ("1 day", "1day"):
            nodes, _rc = ports.ui.ui_find(adb_path, user, contains=cand)
            if nodes:
                label = cand
                break
        if label is None:
            raise UiStepError("no '1 day' option in the Keep awake dialog")
        nodes, _rc = ports.ui.ui_find(adb_path, user, contains=label)
        _tap_contains(ports, adb_path, user, label, index=_pick_unique_index(nodes, label))
        time.sleep(1.0)
        _dismiss_dialogs(ports, adb_path, user)
        state = _read_settings_state(ports, adb_path, user)
        if not state["dialog_present"] and _KEEP_AWAKE_RE.match((state.get("keep_awake") or "").strip()):
            return state["keep_awake"]
    raise UiStepError("saved Keep awake row does not show '1 day' after selection")


def _ensure_port(ports, adb_path, user, port):
    """Add `port` under Terminal settings > Security > Port control (best effort)."""
    port_s = str(port)
    for attempt in range(2):
        nodes, _rc = ports.ui.ui_find(adb_path, user, contains="Port control")
        if nodes:
            break
        sec, _rc = ports.ui.ui_find(adb_path, user, contains="Security")
        if not sec:
            raise UiStepError("'Port control'/'Security' entry not found")
        _tap_contains(ports, adb_path, user, "Security", index=_pick_unique_index(sec, "Security"))
        time.sleep(1.0)
    else:
        raise UiStepError("'Port control' entry not found")
    state = _read_settings_state(ports, adb_path, user)
    if state["dialog_present"]:
        _dismiss_dialogs(ports, adb_path, user)
        state = _read_settings_state(ports, adb_path, user)
    if not state["dialog_present"] and state.get("port_saved"):
        return True
    row, _rc = ports.ui.ui_find(adb_path, user, contains="Port control")
    if row:
        try:
            _tap_contains(ports, adb_path, user, "Port control", index=_pick_unique_index(row, "Port control"))
            time.sleep(1.0)
        except UiStepError:
            pass
    state = _read_settings_state(ports, adb_path, user)
    if state["dialog_present"]:
        _dismiss_dialogs(ports, adb_path, user)
        state = _read_settings_state(ports, adb_path, user)
    if not state["dialog_present"] and state.get("port_saved"):
        return True
    add = None
    for label in ("Add port", "Add a port", "Add"):
        nodes, _rc = ports.ui.ui_find(adb_path, user, contains=label)
        if nodes:
            try:
                add = (label, _pick_unique_index(nodes, label))
                break
            except UiStepError:
                continue
    if add is None:
        raise UiStepError("no usable 'Add port' control on the Port control page")
    _tap_contains(ports, adb_path, user, add[0], index=add[1])
    time.sleep(1.0)
    proc = ports.process.run_cmd([adb_path, "shell", "input", "text", port_s], timeout=15)
    if proc.returncode != 0:
        raise UiStepError("could not type the port number")
    time.sleep(0.6)
    confirm = None
    for label in ("Add", "Save", "OK", "Done"):
        nodes, _rc = ports.ui.ui_find(adb_path, user, contains=label)
        if not nodes:
            continue
        try:
            confirm = (label, _pick_unique_index(nodes, label))
            break
        except UiStepError:
            continue
    if confirm is None:
        raise UiStepError("could not find the port dialog confirm button")
    _tap_contains(ports, adb_path, user, confirm[0], index=confirm[1])
    time.sleep(1.0)
    _dismiss_dialogs(ports, adb_path, user)
    state = _read_settings_state(ports, adb_path, user)
    if state["dialog_present"] or not state.get("port_saved"):
        raise UiStepError("saved Port control entry for %s not proven (resource-id row, toggle ON, no dialog)" % port_s)
    return True


def _find_consent_tap(ports, adb_path, user):
    """Return (needle, index) for a unique safe consent button, 'ambiguous', or None."""
    ambiguous = False
    for needle in CONSENT_NEEDLES:
        nodes, rc = ports.ui.ui_find(adb_path, user, contains=needle)
        if rc == 1 or not nodes:
            continue
        usable = [
            i for i, n in enumerate(nodes)
            if needle in _ui_text(n)
            and not any(word in _ui_text(n).lower() for word in FORBIDDEN_TAP_WORDS)
        ]
        if not usable:
            continue
        if len(usable) == 1:
            return needle, usable[0], False
        exact = [i for i in usable if (nodes[i].get("text") or "").strip() == needle or (nodes[i].get("content-desc") or "").strip() == needle]
        if len(exact) == 1:
            return needle, exact[0], False
        ambiguous = True
    if ambiguous:
        return None, None, True
    return None, None, False
