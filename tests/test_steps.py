from __future__ import annotations

from contextlib import nullcontext
import threading
import unittest
from unittest.mock import patch

from workspace_state import desktop, steps
from workspace_state.provider_results import ProviderRestoreError
from workspace_state.util import CommandError

PLACE = {"workspace_name": "Study", "workspace": 1, "monitor_identity": {"connector": "DP-1", "product": "Left"},
         "geometry": {"x": 2020, "y": 120, "width": 800, "height": 640}, "state": "normal",
         "monitor_geometry": {"x": 1920, "y": 0, "width": 1280, "height": 1024}}


def shell(*windows, names=("Main", "Study", "Games")):
    return {"available": True, "workspaces": [{"index": index, "name": name} for index, name in enumerate(names)],
            "windows": [{"id": identifier, "workspace": workspace, "title": title}
                        for identifier, workspace, title in windows]}


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.now = shell()
        self.reads = 0

        def read():
            self.reads += 1
            return self.now
        for target, value in (("workspace_state.desktop.capture_shell", read),
                              ("workspace_state.steps.POLL_SECONDS", .01)):
            context = patch(target, value)
            context.start()
            self.addCleanup(context.stop)

    def test_a_window_is_taken_once_and_equal_windows_go_in_order(self):
        self.now = shell((9, 0, "Notes"), (4, 0, "Notes"))
        desk = steps.Desktop()
        notes = lambda window: window["title"] == "Notes"
        self.assertEqual([4, 9, None], [desk.take(notes) for _ in range(3)])

    def test_a_window_of_another_open_workspace_is_not_taken(self):
        self.now = shell((4, 2, "Notes"), (5, 0, "Notes"))
        desk = steps.Desktop(others={"Games"})
        self.assertEqual([5], [window["id"] for window in desk.windows()])

    def test_an_app_open_on_another_workspace_is_named(self):
        self.now = shell((4, 2, "Notes"))
        desk = steps.Desktop(others={"Games"})
        self.assertEqual("Games", desk.elsewhere(lambda window: window["title"] == "Notes"))
        self.assertIsNone(steps.Desktop().elsewhere(lambda window: True))

    def test_a_shared_step_runs_once_and_all_get_its_outcome(self):
        desk = steps.Desktop()
        starts = []

        def start():
            starts.append(1)
            raise steps.NotDone("Viber is not installed")
        for _ in range(2):
            with self.assertRaisesRegex(steps.NotDone, "Viber is not installed"):
                desk.once("viber", start)
        self.assertEqual([1], starts)

    def test_waiting_steps_share_one_reader(self):
        with patch("workspace_state.steps.POLL_SECONDS", 60):
            desk = steps.Desktop()
            threads = [threading.Thread(target=desk.shell) for _ in range(20)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(1, self.reads)

    def test_a_window_that_does_not_appear_gives_one_sentence(self):
        with patch.object(steps, "WINDOW_SECONDS", .02), self.assertRaisesRegex(steps.NotDone, "^Viber did not open$"):
            steps.Desktop().wait_window(lambda: None, "Viber")

    def test_a_stopped_procedure_begins_no_new_step(self):
        desk = steps.Desktop(stop=lambda: "the session is ending")
        with self.assertRaisesRegex(steps.Stopped, "the session is ending"):
            desk.wait(lambda: 1, 5)

    def test_a_silent_shell_is_critical(self):
        self.now = {"available": False}
        with self.assertRaisesRegex(steps.Critical, "GNOME Shell does not respond"):
            steps.Desktop().windows()


class MoveTests(unittest.TestCase):
    def test_a_saved_place_becomes_one_request(self):
        with patch.object(desktop, "_winctl", return_value={"status": "applied"}) as call:
            self.assertIsNone(steps.move(17, PLACE, "Notes", key="study/window-1"))
        call.assert_called_once()
        self.assertEqual({"workspace": "Study", "monitor": {"connector": "DP-1", "product": "Left"},
                          "geometry": {"x": 100, "y": 120, "width": 800, "height": 640}, "state": "normal",
                          "key": "study/window-1"}, desktop.move_target(PLACE, key="study/window-1"))

    def test_a_window_without_a_saved_place_only_gets_its_workspace(self):
        self.assertEqual({"workspace": "Study"}, desktop.move_target({"workspace_name": "Study"}))

    def test_a_deferred_move_is_done_and_a_missing_monitor_is_named(self):
        for status, note in (("deferred", None), ("displaced", "Notes waits for monitor Left")):
            with patch.object(desktop, "_winctl", return_value={"status": status}):
                self.assertEqual(note, steps.move(17, PLACE, "Notes"))
        with patch.object(desktop, "_winctl", return_value={"status": "failed"}), \
                self.assertRaisesRegex(steps.NotDone, "Notes could not be moved"):
            steps.move(17, PLACE, "Notes")

    def test_a_silent_mover_is_critical(self):
        with patch.object(desktop, "_winctl", side_effect=CommandError("timed out")), \
                self.assertRaisesRegex(steps.Critical, "the window mover does not respond"):
            steps.move(17, PLACE, "Notes")


class RowTests(unittest.TestCase):
    def rows(self, *numbers):
        def opens(number):
            def step(desk):
                if number is None:
                    raise steps.NotDone("Viber did not open")
                return number
            return step
        return [steps.Row(f"row-{index}", "Notes", ("notes",), PLACE, opens(number)) for index, number in enumerate(numbers)]

    def test_one_problem_does_not_stop_the_other_windows(self):
        with patch.object(desktop, "place", return_value={"status": "applied"}) as place, \
                patch.object(desktop, "announced", return_value=nullcontext()) as announced, \
                self.assertRaisesRegex(ProviderRestoreError, "^Viber did not open$") as raised:
            steps.restore_rows("notes", self.rows(3, None, 5))
        # Without this the window mover shows a new window on the workspace in front of the user.
        self.assertEqual([[{"key": f"row-{index}", "app_ids": ["notes"], "workspace": "Study"} for index in range(3)]],
                         [call.args[0] for call in announced.call_args_list])
        self.assertEqual({"row-0", "row-2"}, {call.kwargs["key"] for call in place.call_args_list})
        self.assertEqual([3, 5], sorted(call.args[0] for call in place.call_args_list))
        self.assertEqual(2, sum(result.success for result in raised.exception.results))

    def test_a_failed_start_becomes_one_sentence(self):
        def step(desk):
            raise CommandError("no such unit")
        row = steps.Row("row-1", "Viber", ("viber",), PLACE, step)
        with self.assertRaisesRegex(steps.NotDone, "^Viber did not open: no such unit$"):
            steps.restore(row, steps.Desktop())

    def test_a_dry_run_opens_nothing(self):
        with patch.object(desktop, "place") as place:
            self.assertEqual(2, steps.restore_rows("notes", self.rows(3, 5), dry_run=True))
        place.assert_not_called()

    def test_windows_can_stay_where_the_app_opened_them(self):
        with patch.object(desktop, "place") as place:
            self.assertEqual(1, steps.restore_rows("notes", self.rows(3), place=False))
        place.assert_not_called()


if __name__ == "__main__":
    unittest.main()
