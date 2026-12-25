"""AT-SPI bridge. Run with the system Python, outside the daemon's venv."""
import json
import os
import signal
import sys
from time import monotonic

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, Gio, GLib

R, S = Atspi.Role, Atspi.StateType
FIELDS = {R.TEXT, R.ENTRY, R.PASSWORD_TEXT}
MENU_ROLES = {
    getattr(R, name) for name in (
        "MENU POPUP_MENU MENU_ITEM CHECK_MENU_ITEM RADIO_MENU_ITEM"
    ).split() if hasattr(R, name)
}
INTERACTIVE = FIELDS | MENU_ROLES | {
    getattr(R, name) for name in (
        "BUTTON PUSH_BUTTON PUSH_BUTTON_MENU TOGGLE_BUTTON LINK "
        "PAGE_TAB CHECK_BOX RADIO_BUTTON COMBO_BOX "
        "LIST_ITEM TREE_ITEM SWITCH SPIN_BUTTON"
    ).split() if hasattr(R, name)
}


def children(node, deadline):
    for i in range(node.get_child_count()):
        if monotonic() >= deadline:
            return
        try:
            child = node.get_child_at_index(i)
            if child is not None:
                yield child
        except GLib.Error:
            continue


def target(pid, deadline):
    for app in children(Atspi.get_desktop(0), deadline):
        try:
            if pid is not None:
                if app.get_process_id() == pid:
                    return app
                continue
            for window in children(app, deadline):
                states = window.get_state_set()
                if states.contains(S.ACTIVE) or states.contains(S.FOCUSED):
                    return window
        except GLib.Error:
            continue


def walk(node, deadline, depth=0):
    if depth >= 64 or monotonic() >= deadline:
        return
    try:
        role = node.get_role()
        if role in INTERACTIVE:
            states = node.get_state_set()
            if states.contains(S.VISIBLE) and states.contains(S.SHOWING):
                yield node, role, states
        if role != R.PASSWORD_TEXT and monotonic() < deadline:
            for child in children(node, deadline):
                yield from walk(child, deadline, depth + 1)
    except GLib.Error:
        return


def describe(node, role, states, el_id):
    rect = node.get_extents(Atspi.CoordType.SCREEN)
    if rect.width <= 0 or rect.height <= 0:
        return
    name = value = ""
    if role != R.PASSWORD_TEXT:
        name = (node.get_name() or "")[:160]
        if role in FIELDS and node.is_text():
            value = Atspi.Text.get_text(node, 0, 120) or ""
    actions = []
    if node.is_action():
        actions = [node.get_action_name(i) or "" for i in range(min(12, node.get_n_actions()))]
    return dict(id=el_id, role=node.get_role_name(), name=name, value=value,
                bounds=[rect.x, rect.y, rect.width, rect.height],
                focused=states.contains(S.FOCUSED), actions=actions)


class Worker:
    def __init__(self):
        self.nodes = {}

    def snapshot(self, pid=None, max_elements=35):
        self.nodes.clear()
        deadline = monotonic() + 0.11
        candidates = []
        scan_cap = max(max_elements * 3, 100)
        try:
            if max_elements > 0 and (root := target(pid, deadline)) is not None:
                for node, role, states in walk(root, deadline):
                    try:
                        element = describe(node, role, states, "")
                    except GLib.Error:
                        continue
                    if element:
                        priority = (not element["focused"], role not in MENU_ROLES,
                                    not element["name"].strip())
                        candidates.append((priority, node, element))
                    if len(candidates) >= scan_cap or monotonic() >= deadline:
                        break
        except TimeoutError:
            # Preserve already described controls if a later bus call stalled.
            pass
        candidates.sort(key=lambda item: item[0])
        ordered = [(node, element) for _, node, element in candidates[:max_elements]]
        elements = []
        for idx, (node, element) in enumerate(ordered, 1):
            el_id = f"e{idx}"
            element["id"] = el_id
            elements.append(element)
            self.nodes[el_id] = node, element
        return dict(ok=True, elements=elements)

    def act(self, el_id, action, text=""):
        if el_id not in self.nodes:
            return dict(ok=False, error="Unknown or expired element")
        node, element = self.nodes[el_id]
        if action == "click" and element["actions"]:
            names = [name.lower() for name in element["actions"]]
            ok = node.do_action(names.index("click") if "click" in names else 0)
        elif action == "focus":
            ok = node.grab_focus()
        elif action == "fill" and node.is_editable_text():
            ok = node.set_text_contents(text)
        else:
            return dict(ok=False, error="Unsupported action")
        if not ok:
            return dict(ok=False, error="Action failed")
        return dict(ok=True, result=f"{action} {el_id}", bounds=element["bounds"])


def check_bus():
    # libatspi can abort the process when the launcher advertises a stale socket.
    address = os.environ.get("AT_SPI_BUS_ADDRESS")
    if not address:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        address, = bus.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus",
                                 "GetAddress", None, None, Gio.DBusCallFlags.NONE,
                                 150, None).unpack()
    Gio.dbus_address_get_stream_sync(address, None)[0].close(None)


def expire(*_):
    raise TimeoutError


def main():
    connected = False
    Atspi.set_timeout(20, 80)
    signal.signal(signal.SIGALRM, expire)
    worker = Worker()
    for line in sys.stdin:
        request_id = None
        try:
            request = json.loads(line)
            request_id = request.pop("id")
            cmd = request.pop("cmd")
            if not connected:
                check_bus()
                connected = True
            # Drain pending cache updates between requests.
            context = GLib.MainContext.default()
            for _ in range(32):
                if not context.iteration(False):
                    break
            if cmd == "snapshot":
                signal.setitimer(signal.ITIMER_REAL, 0.12)
                try:
                    result = worker.snapshot(**request)
                except TimeoutError:
                    result = dict(ok=True, elements=[e for _, e in worker.nodes.values()])
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
            elif cmd == "act":
                result = worker.act(**request)
            else:
                result = dict(ok=False, error="Unknown command")
        except GLib.Error:
            result = dict(ok=False, error="AT-SPI request failed" if connected else "AT-SPI bus unavailable")
        except Exception as exc:
            result = dict(ok=False, error=type(exc).__name__)
        print(json.dumps(dict(id=request_id, **result)), flush=True)


if __name__ == "__main__":
    main()
