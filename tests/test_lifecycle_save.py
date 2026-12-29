from __future__ import annotations

import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from fake_desktop import GAMES, MAIN, STUDY, placement
from lifecycle_fixture import LifecycleMixin
from workspace_state import (
    browser, lifecycle_kitty, lifecycle_save as save, social_apps, steps, storage, vscode,
)
from workspace_state.util import CommandError


CHROME_ROWS = browser.rows  # The pretend session has no Chrome.


def editor(window_id, folder, workspace=STUDY):
    return {"_native_id": window_id, "kind": "folder", "folders": [{"uri": f"file:///fixture/{folder}"}],
            "placement": placement(workspace)}


class SaveContentTests(LifecycleMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.editors = {}
        self.enterContext(patch.object(storage, "validate"))  # The editor records here are short.
        self.vscode = self.enterContext(patch.object(vscode, "capture_vscode", side_effect=self.capture_editors))

    def capture_editors(self, shell, native_window_ids):
        return {"provider": "vscode", "version": 1,
                "windows": [editor(key, name) for key, name in self.editors.items() if key in native_window_ids]}

    def folders(self, workspace=None):
        workspace = workspace or self.study
        snapshot = self.store.recipe(workspace, self.store.read(workspace)["checkpoint"])
        return {item["folders"][0]["uri"].rpartition("/")[2]: item["placement"]["workspace_name"]
                for item in snapshot.get("vscode", {}).get("windows", [])}

    def checkpoint(self, **options):
        result = self.controller.checkpoint(**options)
        self.assertIsNone(result["error"])
        return result["notes"]

    def two_editors(self):
        self.show(7, "code")
        self.show(8, "code")
        self.editors = {7: "notes", 8: "thesis"}
        self.open_session(study="active", games="active")

    def test_a_silent_app_keeps_its_windows_of_the_previous_save_at_their_new_place(self):
        self.two_editors()
        self.vscode.side_effect = CommandError("no answer")
        self.shell["windows"][0]["workspace"] = self.index(GAMES)
        self.shell["windows"][1]["monitor_identity"] = {"connector": "DP-1"}
        for _ in range(2):  # The second save takes the moved window from the workspace where it is now.
            self.assertEqual(["Study: VS Code: 1 window keeps the content of the previous save",
                              "Games: VS Code: 1 window keeps the content of the previous save"], self.checkpoint())
            self.assertEqual({"thesis": STUDY}, self.folders())
            self.assertEqual({"notes": GAMES}, self.folders(self.games))
        snapshot = self.store.recipe(self.study, self.store.read(self.study)["checkpoint"])
        self.assertEqual({"connector": "DP-1"}, snapshot["vscode"]["windows"][0]["placement"]["monitor_identity"])
        self.checkpoint()
        self.assertEqual({"thesis": STUDY}, self.folders())

    def test_a_window_that_moved_to_a_workspace_saved_alone_is_there_once(self):
        self.two_editors()
        self.shell["windows"][0]["workspace"] = self.index(GAMES)
        self.checkpoint(workspace_id="games")
        self.vscode.side_effect = CommandError("no answer")
        self.checkpoint(workspace_id="games")
        self.assertEqual({"notes": GAMES}, self.folders(self.games))
        self.checkpoint()
        self.assertEqual({"notes": GAMES}, self.folders(self.games))
        self.assertEqual({"thesis": STUDY}, self.folders())

    def test_an_app_that_never_ends_its_answer_is_not_waited_for(self):
        self.two_editors()
        never = threading.Event()
        self.addCleanup(never.set)
        self.vscode.side_effect = lambda *_, **__: never.wait(5)
        with patch.object(steps, "READ_SECONDS", .02):
            self.assertEqual(1, len(self.checkpoint()))
        self.assertEqual({"notes": STUDY, "thesis": STUDY}, self.folders())

    def test_only_the_window_that_an_app_leaves_out_comes_from_the_previous_save(self):
        self.two_editors()
        self.editors = {8: "thesis-2"}
        self.assertEqual(["Study: VS Code: 1 window keeps the content of the previous save"], self.checkpoint())
        self.assertEqual({"notes": STUDY, "thesis-2": STUDY}, self.folders())

    def test_a_window_without_content_and_without_a_previous_save_is_named(self):
        self.show(7, "code")
        self.show(8, "fixture-tool", wm_class="Fixture Tool")
        self.open_session(study="active")
        self.assertEqual({"Study: VS Code: 1 window was not saved", "Study: Fixture Tool: 1 window was not saved"},
                         set(self.store.last_save()["notes"]))

    def test_closed_windows_are_gone_from_the_next_save(self):
        self.two_editors()
        self.shell["windows"].pop()
        self.assertEqual([], self.checkpoint())
        self.assertEqual({"notes": STUDY}, self.folders())

    def test_the_final_save_keeps_an_app_that_has_already_quit(self):
        self.two_editors()
        self.show(9, "slack")
        self.checkpoint()
        self.shell["windows"] = self.shell["windows"][2:]
        self.assertEqual(["Study: VS Code: had already quit, 2 windows come from the previous save"],
                         self.checkpoint(final=True))
        self.assertEqual({"notes": STUDY, "thesis": STUDY}, self.folders())
        self.assertEqual({"slack": 1}, self.saved(self.study))
        self.checkpoint(final=True)
        self.assertEqual({"notes": STUDY, "thesis": STUDY}, self.folders())

    def test_the_final_save_does_not_bring_back_one_closed_window_of_a_running_app(self):
        self.two_editors()
        self.shell["windows"].pop()
        self.editors = {7: "notes"}
        self.assertEqual([], self.checkpoint(final=True))
        self.assertEqual({"notes": STUDY}, self.folders())

    def test_a_move_that_still_waits_is_saved_as_done(self):
        window = self.show(7, "slack", MAIN)
        window["target"] = {"workspace": STUDY, "monitor": {"connector": "DP-1", "serial": "display-2"},
                            "geometry": {"x": 10, "y": 20, "width": 300, "height": 200}, "state": "normal"}
        self.open_session(main="active", study="active")
        self.assertEqual({}, self.saved(self.main))
        snapshot = self.store.recipe(self.study, self.store.read(self.study)["checkpoint"])
        saved = snapshot["social_apps"]["slack"]["windows"][0]
        self.assertEqual((STUDY, "normal", {"connector": "DP-1", "serial": "display-2"}),
                         (saved["workspace_name"], saved["state"], saved["monitor_intent"]))
        self.assertEqual({"x": 1930, "y": 20, "width": 300, "height": 200}, saved["geometry"])

    def test_windows_left_out_on_purpose_need_no_line(self):
        self.config.workspaces["study"] = replace(self.study, external_app_ids=("fixture.viewer",))
        self.show(7, "fixture.viewer")["app_id"] = "Fixture.Viewer"
        self.show(8, "discord", title="Discord Updater")
        self.show(9, "slack", sticky=True)
        self.show(10, "kitty")
        self.show(11, "kitty")
        dashboard = {"_native_id": 11, "dashboard": {"group": "notes"}, "placement": placement()}
        with patch.object(lifecycle_kitty, "capture", return_value=({"version": 1, "windows": [dashboard]}, {})):
            self.open_session(study="active")
        self.assertEqual([], self.store.last_save()["notes"])
        with patch.object(lifecycle_kitty, "capture", return_value=({"version": 1, "windows": []}, {11: "busy"})):
            self.assertEqual(["Study: Kitty: 1 window keeps the content of the previous save"], self.checkpoint())

    def test_a_known_app_can_be_left_out_too(self):
        self.config.workspaces["study"] = replace(self.study, external_app_ids=("slack",))
        self.show(7, "slack")["app_id"] = "slack"
        self.show(8, "viber")
        self.open_session(study="active")
        self.assertEqual({"viber": 1}, self.saved(self.study))
        self.assertEqual([], self.store.last_save()["notes"])

    def test_a_minimized_window_is_saved_minimized(self):
        self.show(7, "slack", state="minimized")
        self.open_session(study="active")
        self.assertEqual({"slack": 1}, self.saved(self.study))

    def test_terminals_are_merged_with_their_sessions(self):
        sessions = {name: {"name": name, "windows": [{"name": "1", "index": 0, "layout": "", "panes": [
            {"index": 0, "cwd": "/fixture", "command": "bash"}]}]} for name in ("one", "two")}

        errors = []

        def capture(shell, names):
            return {"version": 8, "capture_errors": {"tmux": list(errors)}, "terminals": [{"session": name, "placement": {**placement(), "id": key}}
                                                for key, name in self.terminals.items()],
                    "sessions": [sessions[name] for name in self.terminals.values()]}

        self.show(7, "alacritty")
        self.show(8, "alacritty")
        self.terminals = {7: "one", 8: "two"}
        with patch.object(save, "capture_terminal_state", side_effect=capture):
            self.open_session(study="active")
            self.terminals = {8: "two"}
            self.assertEqual(["Study: Alacritty: 1 window keeps the content of the previous save"], self.checkpoint())
        snapshot = self.store.recipe(self.study, self.store.read(self.study)["checkpoint"])
        self.assertEqual({"one", "two"}, {item["session"] for item in snapshot["terminals"]})
        self.assertEqual({"one", "two"}, {item["name"] for item in snapshot["sessions"]})

        self.terminals = {7: "one", 8: "two"}
        errors.append("one pane has no name")
        for incomplete, kept in (("one", "1 window keeps"), (None, "2 windows keep")):
            sessions["one"]["incomplete"] = incomplete == "one"
            with self.subTest(incomplete=incomplete), \
                    patch.object(save, "capture_terminal_state", side_effect=capture):
                self.assertEqual([f"Study: Alacritty: {kept} the content of the previous save"], self.checkpoint())


class RowTests(LifecycleMixin, unittest.TestCase):
    def test_rows_follow_the_records_of_the_save(self):
        self.show(7, "slack")
        self.show(8, "viber")
        self.show(9, "viber")
        self.open_session(study="active")
        snapshot = self.store.recipe(self.study, self.store.read(self.study)["checkpoint"])
        saved = [record["_native_id"] for _, record in save.records(snapshot)]
        self.assertEqual([(7, "slack:1"), (8, "viber:1"), (9, "viber:2")],
                         [(saved[position], row.identifier) for position, _, row in save.rows(snapshot)])
        self.assertEqual([(key, position) for position, key in enumerate(saved)],
                         [*self.store.opened()["study"].windows.items()])

    def test_label_names_the_app(self):
        for app, expected in (("slack", "Slack"), ("code", "VS Code"), ("alacritty", "Alacritty"),
                              ("google-chrome", "Chrome"), ("fixture-tool", "Fixture")):
            self.assertEqual(expected, save.label({"app_ids": [app], "wm_class": "Fixture", "id": 1}))
        self.assertIsNone(save.app_of({"app_ids": ["discord"], "title": "Discord Updater", "id": 1}))
        self.assertTrue(social_apps.configured_apps())

    def test_the_list_holds_every_saved_window_once(self):
        editor_record = {"kind": "folder", "product": "code", "profile": {"id": "default", "name": "Default"},
                         "user_data_dir": "/fixture/code", "placement": placement(),
                         "folders": [{"uri": "file:///fixture/notes", "name": "notes"}], "_native_id": 4}
        chrome = {"id": 31, "type": "normal", "focused": True, "workspace_index": 1, "workspace": STUDY,
                  "monitor": {"index": 2, "connector": "HDMI-2", "product": "Left"}, "state": "maximized",
                  "tabs": [{"url": "https://example.com/", "title": "Example", "active": True}], "groups": []}
        app = {"running": True, "mode": "windowed"}
        stopped = {"running": False, "mode": "stopped", "windows": []}
        snapshot = {
            "desktop": {"workspace_names": [MAIN, STUDY, GAMES]}, "sessions": [{"name": "draft", "windows": []}],
            "terminals": [{"session": "draft", "placement": placement()}, {"session": "lost", "placement": None}],
            "browsers": {"google_chrome": {"profiles": [{"profile": "First", "windows": [chrome]},
                                                        {"profile": "Second", "windows": [chrome, chrome]}]}},
            "file_manager": {"provider": "nemo", "desktop_id": "nemo.desktop", "windows": [
                {"locations": ["file:///fixture/papers"], "active_tab": 0, "placement": placement()}]},
            "vscode": {"provider": "vscode", "version": 2, "windows": [editor_record]},
            "kitty_dashboards": {"provider": "kitty-dashboard", "version": 1, "windows": [
                {"dashboard": {"profile": "default", "group": "study"}, "placement": placement(), "_native_id": 5}]},
            "social_apps": {**{key: stopped for key in social_apps.APP_BY_ID},
                            "slack": {**app, "windows": [placement()]},
                            "viber": {**app, "windows": [placement(), placement(state="normal")]}}}
        self.enterContext(patch.object(save.browser, "rows", CHROME_ROWS))

        listed = save.listed(snapshot)

        self.assertEqual(len([*save.records(snapshot)]), len(listed))
        self.assertEqual(
            {"terminals/1": "Terminal draft", "terminals/2": "Alacritty", "browsers/1": 'Chrome window "Example"',
             "browsers/2": 'Chrome window "Example"', "browsers/3": 'Chrome window "Example"',
             "file_manager/1": "Files papers", "vscode/1": "VS Code notes", "kitty_dashboards/1": "Kitty study",
             "slack/1": "Slack", "viber/1": "Viber", "viber/2": "Viber"},
            {window["id"]: window["label"] for window in listed})
        windows = {window["id"]: window for window in listed}
        self.assertEqual(["First", "Second", "Second"],
                         [windows[f"browsers/{number}"]["content"]["profile"] for number in (1, 2, 3)])
        self.assertEqual({"profile": "First", "type": "normal", "tabs": chrome["tabs"], "groups": []},
                         windows["browsers/1"]["content"])
        self.assertEqual({"dashboard": {"profile": "default", "group": "study"}},
                         windows["kitty_dashboards/1"]["content"])
        self.assertEqual({"session": "draft"}, windows["terminals/1"]["content"])
        self.assertEqual(editor_record["folders"], windows["vscode/1"]["content"]["folders"])
        self.assertEqual({"monitor": {"connector": "HDMI-2", "serial": "display-1", "product": "Left"},
                          "geometry": {"x": 0, "y": 0, "width": 1920, "height": 1080}, "state": "normal"},
                         windows["viber/2"]["place"])
        self.assertEqual({}, windows["terminals/2"]["place"])


if __name__ == "__main__":
    unittest.main()
