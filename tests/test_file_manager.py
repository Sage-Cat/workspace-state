from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

import synthetic_drives
from fake_desktop import FakeDesktopMixin, GAMES, STUDY, placement as layout
from workspace_state import file_manager, steps
from workspace_state.util import CommandError


def placement(**overrides):
    value = {
        "workspace_name": "Work",
        "workspace": 1,
        "monitor_intent": {"edid_hash": "display-a"},
        "state": "normal",
        "geometry": {"x": 10, "y": 20, "width": 800, "height": 600},
        "geometry_relative": {"x": 10, "y": 20, "width": 800, "height": 600},
    }
    value.update(overrides)
    return value


def record(*windows):
    return {"provider": "nemo", "desktop_id": "nemo.desktop", "windows": list(windows)}


def saved(uri="file:///home/example/Documents", *, active_tab=0, **extra):
    value = {"locations": [uri], "active_tab": active_tab, "placement": placement()}
    value.update(extra)
    return value


class FileManagerTests(unittest.TestCase):
    def test_uri_schema_rejects_credentials_controls_and_bad_active_tab(self):
        for uri in (
            "file://user:secret@example.test/path",
            "file:///tmp/a%00b",
            "file:///tmp/a?query=1",
            "file:///tmp/a#fragment",
            "https://example.test/path",
            "file://relative/path",
        ):
            with self.subTest(uri=uri):
                with self.assertRaises(ValueError):
                    file_manager.validate_file_manager(record(saved(uri)))
        for active_tab in (-1, 1, True, "0"):
            with self.subTest(active_tab=active_tab):
                with self.assertRaises(ValueError):
                    file_manager.validate_file_manager(record(saved(active_tab=active_tab)))

    def test_capture_with_no_nemo_does_not_call_bridge(self):
        shell = {"available": True, "windows": [], "workspaces": []}
        with patch.object(file_manager, "_bridge") as bridge:
            self.assertEqual(file_manager.capture_file_manager(shell, frozenset({10}))["windows"], [])
            bridge.assert_not_called()

    def test_capture_fails_for_ambiguous_or_incomplete_windows(self):
        shell = {
            "available": True,
            "windows": [
                {"id": 10, "app_id": "nemo", "pid": 42, "workspace": 0},
                {"id": 11, "app_id": "nemo", "pid": 42, "workspace": 0},
            ],
            "workspaces": [{"index": 0, "name": "Work"}],
        }
        incomplete = [{"id": 10, "locations": ["file:///tmp"], "active_tab": 0,
                       "complete": True, "shell": shell["windows"][0], "pid": 42}]
        with patch.object(file_manager._LiveWindows, "get", return_value=incomplete), \
             self.assertRaises(CommandError):
            file_manager.capture_file_manager(shell, frozenset({10, 11}))

        with patch.object(file_manager._LiveWindows, "get", side_effect=CommandError("ambiguous")), \
             self.assertRaisesRegex(CommandError, "ambiguous"):
            file_manager.capture_file_manager(shell, frozenset({10}))

    def test_a_leftover_marker_tab_is_not_saved_and_stops_no_save(self):
        shell = {"available": True, "workspaces": [{"index": 0, "name": "Work"}],
                 "windows": [{**layout(), "workspace": 0, "id": 10, "app_id": "nemo", "pid": 42}]}
        marker = (file_manager._marker_directory() / ("nemo-" + "a" * 32)).as_uri()
        shown = [{"id": 10, "locations": ["file:///tmp/notes", marker], "active_tab": 1, "complete": True,
                  "shell": shell["windows"][0], "pid": 42}]
        with patch.object(file_manager._LiveWindows, "get", return_value=shown):
            window, = file_manager.capture_file_manager(shell, frozenset({10}))["windows"]
        self.assertEqual((window["locations"], window["active_tab"]), (["file:///tmp/notes"], 0))

    def test_a_window_that_waits_for_its_place_is_saved_with_that_place(self):
        settled = {**layout(), "workspace": 0, "id": 10, "app_id": "nemo", "pid": 42}
        shell = {"available": True, "workspaces": [{"index": 0, "name": "Work"}], "windows": [settled]}
        meanwhile = {**settled, "geometry": {"x": 5, "y": 6, "width": 70, "height": 80},
                     "geometry_relative": {"x": 5, "y": 6, "width": 70, "height": 80}, "state": "maximized"}
        shown = [{"id": 10, "locations": ["file:///tmp/notes"], "active_tab": 0, "complete": True,
                  "shell": meanwhile, "pid": 42}]
        with patch.object(file_manager._LiveWindows, "get", return_value=shown):
            window, = file_manager.capture_file_manager(shell, frozenset({10}))["windows"]
        self.assertEqual({key: window["placement"][key] for key in ("geometry", "geometry_relative", "state")},
                         {key: settled[key] for key in ("geometry", "geometry_relative", "state")})


class FileManagerRestoreTests(FakeDesktopMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        synthetic_drives.install(self)
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.markers = Path(directory)
        self.items = []  # What the Nemo bridge reports.
        self.launches = []
        self.opens = True
        self.enterContext(patch.object(file_manager, "_marker_directory", return_value=self.markers))
        self.enterContext(patch.object(file_manager, "capture_shell", side_effect=lambda: self.shell))
        self.enterContext(patch.object(file_manager._LiveWindows, "get",
                                       side_effect=lambda: list(self.items)))
        self.check = self.enterContext(patch.object(file_manager, "_check_folder"))
        self.bridge = self.enterContext(patch.object(file_manager, "_bridge", return_value=True))
        self.launch = self.enterContext(patch.object(file_manager, "launch_graphical_service",
                                                     side_effect=self.start))

    def nemo(self, wid, *locations, workspace=STUDY):
        window = self.show(wid, "nemo", workspace)
        self.items.append({"id": wid + 100, "locations": list(locations), "active_tab": 0, "shell": window})

    def start(self, command, _purpose):
        self.launches.append(command)
        locations = command[command.index("--") + 1:]
        if self.opens and not any(uri.endswith("/never") for uri in locations):
            self.nemo(20 + len(self.launches), *locations)

    def rows(self, *windows):
        return file_manager.rows(record(*windows))

    def study(self, *names, **extra):
        return saved("file:///tmp/" + names[0], placement=layout(), **extra)

    def test_no_recipe_gives_no_rows(self):
        self.assertEqual(file_manager.rows(None), [])
        self.assertEqual(file_manager.rows(record()), [])

    def test_rows_announce_label_identity_and_place(self):
        first, second = self.rows(self.study("notes"), saved("file:///tmp/other"))
        self.assertEqual((first.identifier, first.label), ("nemo:1", "Files notes"))
        self.assertEqual(set(first.app_ids), file_manager.ALIASES)
        self.assertEqual(second.placement["workspace_name"], "Work")
        self.launch.assert_not_called()

    def test_a_missing_window_is_started_once_with_a_marker_tab_and_moved_once(self):
        value = self.study("notes")
        value["locations"].append("file:///tmp/more")
        value["active_tab"] = 1
        windows, notes = self.restore(self.rows(value))
        self.assertEqual((windows, notes), ([21], []))
        self.assertEqual(self.moves, [(21, STUDY)])
        command, = self.launches
        self.assertEqual(command[:4], ["/usr/bin/nemo", "--no-default-window", "--tabs", "--"])
        self.assertEqual(command[4:-1], value["locations"])
        token = command[-1].rsplit("/nemo-", 1)[1]
        self.assertEqual(self.bridge.call_args_list,
                         [call("DropLaunchMarker", 121, token, json.dumps(value["locations"])),
                          call("SelectTab", 121, 1)])
        self.assertEqual(list(self.markers.iterdir()), [])

    def test_open_windows_are_taken_in_order_and_nothing_starts(self):
        self.nemo(8, "file:///tmp/notes")
        self.nemo(7, "file:///tmp/notes")
        windows, notes = self.restore(self.rows(self.study("notes"), self.study("notes")))
        self.assertEqual((windows, notes), ([7, 8], []))
        self.launch.assert_not_called()
        self.check.assert_not_called()
        self.assertEqual(self.bridge.call_args_list, [call("SelectTab", 107, 0), call("SelectTab", 108, 0)])

    def test_a_window_left_with_its_marker_tab_is_taken_and_the_tab_closed(self):
        marker = self.markers / ("nemo-" + "a" * 32)
        marker.mkdir()
        self.nemo(7, "file:///tmp/notes", marker.as_uri())
        self.assertEqual(self.restore(self.rows(self.study("notes"))), ([7], []))
        self.launch.assert_not_called()
        self.assertEqual(self.bridge.call_args_list[0],
                         call("DropLaunchMarker", 107, "a" * 32, json.dumps(["file:///tmp/notes"])))
        self.assertFalse(marker.exists())

    def test_a_window_of_an_untouched_workspace_is_not_taken(self):
        self.nemo(7, "file:///tmp/notes", workspace=GAMES)
        windows, _ = self.restore(self.rows(self.study("notes")), desk=steps.Desktop(others={GAMES}))
        self.assertEqual(windows, [21])

    def test_one_window_that_never_appears_gives_one_sentence_and_the_others_open(self):
        windows, notes = self.restore(self.rows(self.study("never"), self.study("notes")))
        self.assertEqual(notes, ["Files never did not open"])
        self.assertEqual(len(windows), 1)
        self.assertEqual(len(self.launches), 2)

    def test_a_failing_tab_request_is_silent(self):
        self.bridge.side_effect = CommandError("bridge is gone")
        self.assertEqual(self.restore(self.rows(self.study("notes"))), ([21], []))

    def test_an_unavailable_folder_is_one_sentence_without_a_start(self):
        self.check.side_effect = CommandError("Saved Nemo folder is unavailable or no longer a directory")
        _, (note,) = self.restore(self.rows(self.study("notes")))
        self.assertIn("Files notes did not open: Saved Nemo folder is unavailable", note)
        self.launch.assert_not_called()

    def test_a_drive_is_awaited_once_before_the_start(self):
        value = saved("file:///home/example/Drives/drive-a/notes", placement=layout())
        with patch.object(file_manager, "_mounted", side_effect=[False, True]) as mounted:
            self.assertEqual(self.restore(self.rows(value))[1], [])
        self.assertEqual(mounted.call_count, 2)
        self.launch.assert_called_once()

    def test_a_drive_that_stays_unmounted_is_one_sentence_without_a_start(self):
        value = saved("file:///home/example/Drives/drive-a/notes", placement=layout())
        with patch.object(file_manager, "_mounted", return_value=False):
            _, notes = self.restore(self.rows(value))
        self.assertEqual(notes, ["Files notes did not open: its drive is not mounted"])
        self.launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
