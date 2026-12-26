from __future__ import annotations

import os
import unittest
from unittest.mock import Mock, patch

from workspace_state import discord_tray as tray

REAL_SESSION_BUS = tray._SessionBus


class FakeBus:
    def __init__(self):
        self.items = [":1.20@/StatusNotifierItem", ":1.30@/StatusNotifierItem"]
        self.pids = {":1.20": 42, ":1.30": 99}
        self.uids = {owner: os.getuid() for owner in self.pids}
        self.properties = {"Id": "discord_status_icon_1", "Menu": "/com/canonical/dbusmenu"}
        self.menu = (1, (0, {}, [(2, {"label": "Open Discord", "enabled": True, "visible": True}, [])]))
        self.calls = []
        self.actions = []
        self.fail_event = False

    def call(self, destination, path, interface, method, signature, args):
        self.calls.append((destination, path, interface, method, args))
        if method == "GetNameOwner":
            return (args[0],)
        if method == "GetConnectionUnixProcessID":
            return (self.pids[args[0]],)
        if method == "GetConnectionUnixUser":
            return (self.uids[args[0]],)
        if destination == tray._WATCHER:
            return (self.items,)
        if method == "Get":
            assert destination == ":1.20", "unrelated app properties must not be inspected"
            return (self.properties[args[1]],)
        if method == "GetLayout":
            assert destination == ":1.20" and path == tray._MENU_PATH
            return self.menu
        raise AssertionError(f"Unexpected D-Bus request {method}")

    def activate(self, owner, item):
        self.actions.append((owner, item))
        if self.fail_event:
            raise tray._Unavailable("synthetic reply timeout")


class DiscordTrayTests(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus()
        self.connect = self.enterContext(patch.object(tray, "_SessionBus", return_value=self.bus))
        self.process = self.enterContext(patch.object(tray, "_discord_process", side_effect=lambda pid: pid == 42))

    def show(self):
        return tray.show_window()

    def test_exact_owner_enabled_visible_unique_open_item(self):
        self.assertTrue(self.show())
        self.assertEqual(self.bus.actions, [(":1.20", 2)])
        self.assertFalse(any(call[0] == ":1.30" for call in self.bus.calls))

    def test_menu_defaults_allow_enabled_visible_items(self):
        self.bus.menu = (1, (0, {}, [(2, {"label": "Open Discord"}, [])]))
        self.assertTrue(self.show())
        self.assertEqual(self.bus.actions, [(":1.20", 2)])

    def test_wrong_pid_or_user_cannot_authorize_activation(self):
        for condition in ("pid", "uid"):
            with self.subTest(condition=condition):
                self.bus.pids[":1.20"] = 99 if condition == "pid" else 42
                self.bus.uids[":1.20"] = os.getuid() + 1 if condition == "uid" else os.getuid()
                self.assertFalse(self.show())
        self.assertEqual(self.bus.actions, [])

    def test_a_pid_change_during_the_menu_read_stops_the_request(self):
        original = self.bus.call

        def changed(*args):
            result = original(*args)
            if args[3] == "GetLayout":
                self.bus.pids[":1.20"] = 99
            return result

        with patch.object(self.bus, "call", side_effect=changed):
            self.assertFalse(self.show())
        self.assertEqual(self.bus.actions, [])

    def test_wrong_icon_id_or_menu_does_not_authorize(self):
        for key, value in (("Id", "not-discord"), ("Menu", "/ForeignMenu")):
            with self.subTest(key=key), patch.dict(self.bus.properties, {key: value}):
                self.assertFalse(self.show())
        self.assertEqual(self.bus.actions, [])

    def test_duplicate_declarations_do_not_authorize(self):
        self.bus.items.append(":1.20@/StatusNotifierItem")
        self.assertFalse(self.show())
        self.assertEqual(self.bus.actions, [])

    def test_duplicate_disabled_hidden_or_submenu_open_items_fail_closed(self):
        base = {"label": "Open Discord", "enabled": True, "visible": True}
        for menu_items in (
            [(2, base, []), (3, base, [])],
            [(2, {**base, "enabled": False}, [])],
            [(2, {**base, "visible": False}, [])],
            [(2, {**base, "children-display": "submenu"}, [])],
            [(2, {**base, "label": "Open Discord settings"}, [])],
        ):
            with self.subTest(menu_items=menu_items):
                self.bus.menu = (1, (0, {}, menu_items))
                self.assertFalse(self.show())
        self.assertEqual(self.bus.actions, [])

    def test_a_changed_menu_stops_the_request(self):
        original = self.bus.call
        reads = 0

        def changed(*args):
            nonlocal reads
            result = original(*args)
            if args[3] == "GetLayout":
                reads += 1
                if reads == 1:
                    self.bus.menu = (2, self.bus.menu[1])
            return result

        with patch.object(self.bus, "call", side_effect=changed):
            self.assertFalse(self.show())
        self.assertEqual(self.bus.actions, [])

    def test_native_activation_sends_exact_dbusmenu_event_signature(self):
        connection = object.__new__(REAL_SESSION_BUS)
        connection.glib = Mock()
        connection.glib.get_monotonic_time.return_value = 1234000
        connection.glib.Variant.return_value = "integer variant"
        connection.call = Mock()
        connection.activate(":1.20", 2)
        connection.glib.Variant.assert_called_once_with("i", 0)
        connection.call.assert_called_once_with(":1.20", tray._MENU_PATH, tray._MENU, "Event", "(isvu)",
                                                (2, "clicked", "integer variant", 1234))

    def test_an_uncertain_request_counts_as_made(self):
        self.bus.fail_event = True
        self.assertTrue(self.show())
        self.assertEqual(self.bus.actions, [(":1.20", 2)])

    def test_optional_dbus_import_unavailable_is_no_action(self):
        self.connect.side_effect = ImportError("no Gio")
        self.assertFalse(self.show())
        self.assertEqual(self.bus.actions, [])
