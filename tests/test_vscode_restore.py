"""A pretend editor: companions that report state, an editor start that opens windows."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from workspace_state import steps, vscode
from workspace_state.util import CommandError

from fake_desktop import FakeDesktopMixin, MAIN, STUDY, placement

DATA = "/home/example/.config/Code"


def uri(name):
    return f"file:///home/example/{name}"


def saved(name="notes", kind="folder", *, workspace=STUDY, texts=(), dirty=0):
    item = {"kind": kind, "workspace_file": None, "folders": [], "editor_uris": list(texts),
            "_text_editor_uris": list(texts), "dirty_count": dirty, "profile": {"id": "default", "name": "Default"},
            "user_data_dir": DATA, "remote_name": None, "placement": placement(workspace)}
    if kind == "folder":
        item["folders"] = [{"uri": uri(name), "name": name}]
    if kind == "untitled":
        item["workspace_file"] = "untitled:/workspace"
    return item


class Editor(FakeDesktopMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.companions, self.native, self.started, self.requests = {}, {}, [], []
        self.recovered, self.busy, self.broken = [], set(), set()
        for target, name, value in (
                (vscode, "capture_shell", lambda **_: self.shell),
                (vscode, "_states", self.states),
                (vscode, "_request", self.request),
                (vscode, "launch_graphical_service", self.launch),
                (vscode, "_read_native_pairs", lambda epoch: {}),
                (vscode, "_remember_native_pair", lambda *args: None),
                (vscode, "_verify_native_image", lambda *args: None),
                (vscode, "_verify_profile", lambda item: None),
                (vscode, "_check_resource", self.check_resource),
                (vscode, "_marker_directory", lambda: Path(temporary)),
                (vscode, "SETTLE_SECONDS", .005),
                (vscode, "NATIVE_EDITOR_SETTLE", .005),
                (vscode, "_launching", set())):
            self.enterContext(patch.object(target, name, value))
        self.enterContext(patch.object(vscode._LiveWindows, "_identify", lambda live, state, deadline: self.identify(state)))

    def window(self, item, instance, window_id, workspace=MAIN, *, markers=(), texts=None):
        """An editor window that is open, with its companion."""
        texts = item["_text_editor_uris"] if texts is None else list(texts)
        self.native[instance] = self.show(window_id, "code", workspace)
        self.companions[instance] = {
            "instance": instance, "pid": 200 + window_id, "endpoint": Path(f"/tmp/{instance}.sock"),
            **{key: item[key] for key in ("folders", "workspace_file", "profile", "user_data_dir", "remote_name",
                                          "dirty_count")},
            "editor_uris": texts, "text_editor_uris": texts, "capabilities": ["workspace_switch"],
            "workspace_launch_markers": list(markers), "product": "code"}

    def states(self, deadline, *, busy=None, tolerant=False):
        return [dict(state) for instance, state in self.companions.items() if instance not in self.busy]

    def identify(self, state):
        if state["instance"] in self.broken:
            raise vscode.CompanionNotReady("no marker title")
        return self.native[state["instance"]]

    def request(self, endpoint, method, token=None, *, timeout=1.0, payload=None):
        state = self.companions[endpoint.stem]
        self.requests.append((endpoint.stem, method, token, payload))
        if method == "restore-editors":
            state["text_editor_uris"] = [*state["text_editor_uris"], *payload["editors"]]
        if method == "drop-launch-marker":
            state["workspace_launch_markers"] = []
        return dict(state)

    def check_resource(self, resource, *, folder, deadline=None):
        if resource.endswith("gone"):
            raise CommandError("its folder is missing")

    def launch(self, argv, purpose):
        """A new window for the project on the command line, or an empty one; a start brings back windows."""
        self.started.append((purpose, argv))
        options = dict(zip(argv, argv[1:]))
        if purpose == "vscode-native-recovery":
            for arguments in self.recovered:
                self.window(*arguments)
            self.recovered = []
        if folder := options.get("--folder-uri"):
            item = saved(Path(urlsplit(folder).path).name)
        elif purpose == "vscode-native-recovery" and self.companions:
            return
        else:
            item = saved(kind="empty")
        marker = Path(unquote(urlsplit(options.get("--file-uri", "")).path)).stem.removeprefix("vscode-")
        number = 100 + len(self.started)
        self.window(item, f"new{number}", number, markers=[marker] if marker else [])

    def restore_items(self, *items, desk=None):
        return self.restore(vscode.rows({"provider": "vscode", "version": 1, "windows": list(items)}), desk)

    def test_rows_name_the_window_as_the_user_knows_it(self):
        record = {"provider": "vscode", "version": 1, "windows": [saved(), saved("draft", workspace=MAIN)]}
        row, = vscode.rows(record, workspace=STUDY)
        self.assertEqual((row.identifier, row.label), ("vscode:1", "VS Code notes"))
        self.assertIn("com.microsoft.vscode", row.app_ids)
        self.assertEqual(row.placement["workspace_name"], STUDY)
        self.assertEqual(vscode.rows(None), [])

    def test_an_open_window_is_taken_and_moved_once(self):
        self.window(saved(), "one", 7, texts=[uri("notes/other.md")])
        self.assertEqual(self.restore_items(saved()), ([7], []))
        self.assertEqual(self.moves, [(7, STUDY)])
        self.assertEqual(self.started, [])

    def test_the_first_window_starts_the_editor_and_what_it_brings_back_is_not_opened_again(self):
        self.recovered = [(saved(kind="empty", dirty=1), "old", 8)]
        windows, notes = self.restore_items(saved(), saved(kind="empty", dirty=1))
        self.assertEqual((windows, notes), ([102, 8], []))
        purpose, argv = self.started[0]
        # Untitled text comes back only when the start names no project.
        self.assertEqual((purpose, len(self.started)), ("vscode-native-recovery", 2))
        self.assertNotIn("--new-window", argv)
        self.assertNotIn("--folder-uri", argv)
        self.assertIn("--folder-uri", self.started[1][1])

    def test_a_start_for_one_workspace_brings_back_the_untitled_text_of_another(self):
        study, main = saved(), saved(kind="empty", dirty=1, workspace=MAIN)
        self.recovered = [(main, "old", 8)]
        rows = [row for item in (study, main) for row in vscode.rows(
            {"provider": "vscode", "version": 1, "windows": [item]}, together=[study, main])]
        self.assertEqual(self.restore(rows), ([102, 8], []))
        self.assertNotIn("--folder-uri", self.started[0][1])

    def test_rows_of_all_workspaces_share_one_start(self):
        record = {"provider": "vscode", "version": 1, "windows": [saved(), saved("paper", workspace=MAIN)]}
        rows = [*vscode.rows(record, workspace=STUDY), *vscode.rows(record, workspace=MAIN)]
        count = steps.restore_rows("vscode", rows)
        self.assertEqual(count, 2)
        self.assertEqual(sorted(purpose for purpose, _ in self.started),
                         ["vscode-native-recovery", "vscode-project"])
        self.assertEqual(sorted(workspace for _, workspace in self.moves), [MAIN, STUDY])

    def test_a_missing_window_is_opened_once_and_its_saved_files_are_reopened(self):
        self.window(saved("paper"), "one", 7)
        item = saved(texts=[uri("notes/a.md")])
        real = self.launch

        def launch(argv, purpose):
            real(argv, purpose)
            self.companions["new101"].update(text_editor_uris=[])

        with patch.object(vscode, "launch_graphical_service", launch):
            self.assertEqual(self.restore_items(item), ([101], []))
        (purpose, argv), = self.started
        self.assertIn("--new-window", argv)
        restored, = [payload for _, method, _, payload in self.requests if method == "restore-editors"]
        self.assertEqual(restored["editors"], [uri("notes/a.md")])

    def test_an_empty_window_is_told_apart_by_its_launch_marker(self):
        self.window(saved("paper"), "one", 7)
        item = saved(kind="empty", texts=[uri("a.md")])
        self.assertEqual(self.restore_items(item), ([101], []))
        (_, argv), = self.started
        self.assertIn("--file-uri", argv)
        self.assertEqual([method for _, method, _, _ in self.requests if method != "state"],
                         ["restore-editors", "drop-launch-marker"])
        self.assertEqual(list(vscode._marker_directory().iterdir()), [])

    def test_unsaved_content_that_the_editor_did_not_bring_back_is_not_replaced(self):
        self.window(saved("paper"), "one", 7)
        windows, notes = self.restore_items(saved(kind="empty", dirty=2), saved(kind="untitled"), saved("paper"))
        self.assertEqual(windows, [7])
        self.assertEqual([note.split(":")[0] for note in notes],
                         ["VS Code empty window did not open", "VS Code untitled workspace did not open"])
        self.assertEqual(self.started, [])

    def test_one_missing_folder_busy_companion_or_window_never_stops_another(self):
        self.window(saved("paper"), "one", 7)
        self.window(saved("other"), "busy", 8)
        self.window(saved("third"), "broken", 9)
        self.busy, self.broken = {"busy"}, {"broken"}
        windows, notes = self.restore_items(saved("gone"), saved("paper"))
        self.assertEqual(windows, [7])
        self.assertEqual(notes, ["VS Code gone did not open: its folder is missing"])
        self.assertEqual(self.started, [])

    def test_a_folder_shown_on_an_untouched_workspace_is_left_there(self):
        self.window(saved(), "one", 7, MAIN)
        windows, notes = self.restore_items(saved(), desk=steps.Desktop(others={MAIN}))
        self.assertEqual((windows, notes), ([], [f"VS Code notes is already open on {MAIN}"]))
        self.assertEqual((self.started, self.moves), ([], []))

    def test_a_window_that_never_appears_is_one_sentence_and_one_start(self):
        with patch.object(vscode, "launch_graphical_service") as launch:
            windows, notes = self.restore_items(saved())
        self.assertEqual((windows, notes), ([], ["VS Code did not open"]))
        launch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
