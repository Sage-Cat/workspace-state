"""The requests that wsctl sends to the window mover, and how it reads the answers."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from workspace_state import desktop
from workspace_state.util import CommandError

SHELL = {"enable_epoch": "epoch", "workspaces": [{"index": 0, "name": "Main"}, {"index": 1, "name": ""}]}


class MoverRequestTests(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch.object(desktop, "run", return_value="{}"))

    def sent(self):
        return self.run.call_args.args[0]

    def test_a_window_is_asked_to_close_only_as_itself_on_its_workspace(self):
        self.run.return_value = json.dumps({"status": "requested"})
        self.assertIsNone(desktop.close_window({"id": 7, "pid": 70}, workspace="Study", epoch="epoch"))
        self.assertEqual(self.sent(), ["gnome-winctl", "close", "7", "--pid", "70", "--epoch", "epoch",
                                       "--workspace-name=Study", "--allow-x11", "--allow-transient", "--json"])
        for answer, reason in (({"message": "it moved"}, "it moved"), ({"reason": "wrong_workspace"}, "wrong_workspace")):
            self.run.return_value = json.dumps({"status": "refused", **answer})
            self.assertEqual(reason, desktop.close_window({"id": 7, "pid": 70}, workspace="Study", epoch="epoch"))

    def test_workspaces_change_in_one_call_and_an_empty_change_asks_nothing(self):
        self.assertEqual([], desktop.edit_workspaces(SHELL, order=["Main"]))
        self.run.assert_not_called()
        refused = [{"name": "Study", "reason": "workspace_blocked"}]
        self.run.return_value = json.dumps({"refused": refused})
        self.assertEqual(refused, desktop.edit_workspaces(SHELL, insert=["Games"], remove=["Study"], order=["Main", "Games"]))
        command = self.sent()
        self.assertEqual(command[:4], ["gnome-winctl", "workspaces-edit", "--epoch", "epoch"])
        self.assertEqual(json.loads(command[command.index("--request-json") + 1]),
                         {"insert": ["Games"], "remove": ["Study"], "order": ["Main", "Games"]})

    def test_a_failed_or_unreadable_answer_is_an_error(self):
        for answer, message in (("not json", "invalid JSON"), (json.dumps({"ok": False, "error": "no window"}), "no window")):
            self.run.return_value = answer
            with self.assertRaisesRegex(CommandError, message):
                desktop.place(7, {"workspace_name": "Study"})

    def test_a_silent_gnome_is_an_unavailable_shell(self):
        for answer in ({"side_effect": CommandError("timed out")}, {"side_effect": FileNotFoundError("gnome-winctl")},
                       {"side_effect": None, "return_value": "[]"}):
            self.run.configure_mock(**answer)
            self.assertFalse(desktop.capture_shell()["available"])

    def test_a_workspace_without_a_name_is_called_by_its_number(self):
        self.assertEqual(["Main", "1"], desktop.workspace_names(SHELL))


if __name__ == "__main__":
    unittest.main()
