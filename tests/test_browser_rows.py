"""Saved Chrome windows are taken or reopened once; synthetic data only."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fake_desktop import FakeDesktopMixin, GAMES, MAIN, STUDY, placement
from workspace_state import browser, steps


def window(label, *, workspace=STUDY, **fields):
    saved = placement(workspace)
    return {"id": label, "type": "normal", "incognito": False, "groups": [], "state": "maximized",
            "workspace": workspace, "workspace_index": saved["workspace"], "monitor": saved["monitor_identity"],
            "geometry": saved["geometry"],
            "tabs": [{"url": f"https://example.test/{label}/first", "title": "First", "active": False},
                     {"url": f"https://example.test/{label}", "title": label, "active": True}], **fields}


def chrome(*windows):
    return {"profiles": [{"profile": "Default", "profile_directory": "Default", "app_id": "google-chrome",
                          "windows": list(windows)}]}


class Companion:
    """The extension of one profile: what it has open and what it was asked for."""

    def __init__(self, case):
        self.case = case
        self.connected = True
        self.open = []
        self.requests = []
        self.protocol = browser.BROWSER_PROTOCOL_VERSION
        self.shows = lambda token, saved: True
        self.answers = True

    def already(self, window_id, saved, *, gnome_id, workspace=STUDY):
        self.open.append({"id": window_id, "type": saved["type"], "incognito": False,
                          "tabs": [tab["url"] for tab in saved["tabs"]], "active_title": saved["id"]})
        popup = saved["type"] == "popup"
        app_id = f"chrome-{browser.COMPANION_ID}-default" if popup else "google-chrome"
        self.case.show(gnome_id, app_id, workspace, title=saved["id"] + ("" if popup else " - Google Chrome"))

    def request(self, action, payload=None, *, profile=None, **_kwargs):
        self.requests.append((action, deepcopy(payload)))
        if action == "ping":
            return {"protocol_version": self.protocol, "capabilities": sorted(browser.BROWSER_REQUIRED_CAPABILITIES)}
        if action == "list_windows":
            return deepcopy(self.open)
        if action == "restore_window":
            number = 500 + len(self.sent("restore_window"))
            if self.shows(payload["token"], payload["window"]):
                self.case.show(number, "google-chrome", MAIN,
                               title=f"wsctl-bootstrap-{payload['token']} - Google Chrome")
            if not self.answers:
                raise browser.BrowserHostStalled("Chrome native host closed without a response")
            return {"window_id": number}
        return {"finished": True}

    def sent(self, action):
        return [payload for name, payload in self.requests if name == action]


class BrowserRowTests(FakeDesktopMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.companion = Companion(self)
        self.launches = []
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for item in (
                patch.object(browser, "request_browser", side_effect=self.companion.request),
                patch.object(browser, "connected_profiles",
                             side_effect=lambda: ["Default"] if self.companion.connected else []),
                patch.object(browser, "launch_graphical_service", side_effect=self.launch),
                patch.object(browser.shutil, "which", return_value="/usr/bin/google-chrome"),
                patch.object(browser, "runtime_dir", return_value=Path(directory.name)),
                patch.object(browser, "_login_scope", return_value=None),
                patch.object(browser, "BROWSER_SETTLE_SECONDS", 0)):
            item.start()
            self.addCleanup(item.stop)

    def launch(self, command, _name):
        self.launches.append(command)
        self.companion.connected = True

    def test_missing_windows_are_reopened_once_and_moved(self):
        rows = browser.rows(chrome(window("Mail"), window("Docs", workspace=GAMES)))
        windows, notes = self.restore(rows)
        self.assertEqual(notes, [])
        self.assertEqual(len(set(windows)), 2)
        self.assertEqual([row.label for row in rows], ['Chrome window "Mail"', 'Chrome window "Docs"'])
        self.assertEqual(sorted(workspace for _, workspace in self.moves), [GAMES, STUDY])
        restored = self.companion.sent("restore_window")
        self.assertEqual(len(restored), 2)
        self.assertEqual([(item["token"], item["active_index"]) for item in self.companion.sent("finish_window")],
                         [(item["token"], 1) for item in restored])
        self.assertEqual(self.launches, [])

    def test_an_open_window_is_taken_by_its_tabs_and_title(self):
        saved = window("Mail")
        self.companion.already(3, saved, gnome_id=30)
        windows, notes = self.restore(browser.rows(chrome(saved)))
        self.assertEqual((windows, notes), ([30], []))
        self.assertEqual(self.companion.sent("restore_window"), [])

    def test_open_windows_with_the_same_title_keep_their_workspaces(self):
        study, games = window("Inbox"), window("Inbox", workspace=GAMES)
        for number, saved in ((1, study), (2, games)):
            saved["tabs"][0]["url"] = f"https://example.test/{number}"
            self.companion.already(number, saved, gnome_id=10 * number, workspace=MAIN)
        self.assertEqual(self.restore(reversed(browser.rows(chrome(study, games)))), ([20, 10], []))
        self.assertEqual(self.moves, [(20, GAMES), (10, STUDY)])

    def test_the_windows_of_all_workspaces_are_told_apart_together(self):
        study, games = window("Mail"), window("Mail", workspace=GAMES)
        for name, saved in (("study", study), ("games", games)):
            saved["tabs"].append({"url": f"https://example.test/{name}", "title": name, "active": False})
        self.companion.already(2, games, gnome_id=20, workspace=MAIN)
        together = browser.browser_windows(chrome(study, games))
        windows, notes = self.restore([*browser.rows(chrome(study), together=together),
                                       *browser.rows(chrome(games), together=together)])
        self.assertEqual((windows[1], notes), (20, []))
        self.assertEqual([item["window"] for item in self.companion.sent("restore_window")], [study])

    def test_a_companion_that_is_busy_for_a_moment_is_asked_again(self):
        saved = window("Mail")
        self.companion.already(3, saved, gnome_id=30)
        request, busy = self.companion.request, [False, True]

        def ask(action, *args, **kwargs):
            if action == "list_windows" and busy and busy.pop(0):
                raise browser.BrowserHostStalled("no answer")
            return request(action, *args, **kwargs)
        with patch.object(browser, "request_browser", side_effect=ask):
            self.assertEqual(self.restore(browser.rows(chrome(saved))), ([30], []))
        self.assertEqual(busy, [])

    def test_an_open_popup_is_taken_by_its_own_identity_and_bare_title(self):
        saved = window("Player", type="popup")
        self.companion.already(3, saved, gnome_id=30)
        rows = browser.rows(chrome(saved))
        self.assertIn(f"chrome-{browser.COMPANION_ID}-default", rows[0].app_ids)
        self.assertEqual(self.restore(rows), ([30], []))

    def test_a_window_shown_only_on_another_workspace_is_reopened(self):
        saved = window("Mail")
        self.companion.already(3, saved, gnome_id=30, workspace=GAMES)
        windows, notes = self.restore(browser.rows(chrome(saved)), steps.Desktop(others=[GAMES]))
        self.assertEqual(notes, [])
        self.assertNotIn(30, windows)
        self.assertEqual(len(self.companion.sent("restore_window")), 1)

    def test_a_window_that_never_shows_gets_one_sentence_and_the_rest_go_on(self):
        self.companion.shows = lambda _token, saved: saved["id"] != "Mail"
        windows, notes = self.restore(browser.rows(chrome(window("Mail"), window("Docs"))))
        self.assertEqual(notes, ['Chrome window "Mail" did not open'])
        self.assertEqual(len(windows), 1)
        self.assertEqual(len(self.companion.sent("restore_window")), 2)
        self.assertEqual(len(self.companion.sent("finish_window")), 2)

    def test_a_window_that_chrome_refuses_gets_one_sentence_and_the_rest_go_on(self):
        request = self.companion.request

        def refuse(action, payload=None, **options):
            if action == "restore_window" and payload["window"]["id"] == "Mail":
                raise browser.BrowserUnavailable("Tabs cannot be edited right now")
            return request(action, payload, **options)
        with patch.object(browser, "request_browser", side_effect=refuse):
            windows, notes = self.restore(browser.rows(chrome(window("Mail"), window("Docs"))))
        self.assertEqual(notes, ['Chrome window "Mail" did not open: Tabs cannot be edited right now'])
        self.assertEqual(len(windows), 1)

    def test_a_lost_answer_still_finds_the_window_by_its_marker(self):
        self.companion.answers = False
        windows, notes = self.restore(browser.rows(chrome(window("Mail"))))
        self.assertEqual((len(windows), notes), (1, []))

    def test_private_and_app_windows_are_not_reopened(self):
        rows = browser.rows(chrome(window("Private", incognito=True), window("App", type="app")))
        _, notes = self.restore(rows)
        self.assertEqual(notes, ['Chrome window "Private" cannot be reopened', 'Chrome window "App" cannot be reopened'])
        self.assertEqual(self.companion.sent("restore_window"), [])

    def test_only_the_asked_workspace_is_announced(self):
        rows = browser.rows(chrome(window("Mail"), window("Docs", workspace=GAMES)), workspace=GAMES.lower())
        self.assertEqual([(row.identifier, row.label) for row in rows], [("chrome:2", 'Chrome window "Docs"')])
        self.assertEqual(rows[0].app_ids, browser.CHROME_APP_IDS)

    def test_a_closed_chrome_starts_once_and_its_first_window_is_used(self):
        self.companion.connected = False
        windows, notes = self.restore(browser.rows(chrome(window("Mail"), window("Docs"))))
        self.assertEqual((len(windows), notes), (2, []))
        command, = self.launches
        self.assertEqual(command[-2], "--new-window")
        tokens = [item["token"] for item in self.companion.sent("restore_window")]
        self.assertEqual(sum(command[-1] == browser.bootstrap_url(token) for token in tokens), 1)

    def test_the_start_window_goes_when_chrome_brought_every_window_back(self):
        saved = window("Mail")
        self.companion.already(3, saved, gnome_id=30)
        self.companion.connected = False
        windows, notes = self.restore(browser.rows(chrome(saved)))
        self.assertEqual((windows, notes), ([30], []))
        finished, = self.companion.sent("finish_window")
        self.assertIn(finished["token"], self.launches[0][-1])

    def test_the_start_window_goes_after_a_popup_that_cannot_take_it(self):
        mail, player = window("Mail"), window("Player", type="popup")
        for back in ([mail], []):
            with self.subTest(back=len(back)):
                self.setUp()
                self.companion.connected = False
                for saved in back:
                    self.companion.already(3, saved, gnome_id=30)
                self.assertEqual(self.restore(browser.rows(chrome(*back, player)))[1], [])
                popup, = self.companion.sent("restore_window")
                tokens = [item["token"] for item in self.companion.sent("finish_window")]
                self.assertEqual(len(tokens), 2)
                self.assertIn(popup["token"], tokens)
                self.assertTrue(any(token in self.launches[0][-1] for token in tokens))
                # Chrome would quit with its last window, so the popup is there first.
                self.assertEqual("restore_window" in [name for name, _ in self.companion.requests][:-1], True)

    def test_chrome_can_start_with_its_own_last_session(self):
        self.companion.connected = False
        self.restore(browser.rows(chrome(window("Mail")), last_session={"Default"}))
        self.assertEqual(self.launches[0][-1], "--restore-last-session")

    def test_a_chrome_that_never_connects_is_started_once_with_one_sentence_per_window(self):
        self.companion.connected = False
        with patch.object(browser, "connected_profiles", return_value=[]):
            windows, notes = self.restore(browser.rows(chrome(window("Mail"), window("Docs"))))
        self.assertEqual(windows, [])
        self.assertEqual(notes, ['Chrome window "Mail" did not open: Chrome did not connect',
                                 'Chrome window "Docs" did not open: Chrome did not connect'])
        self.assertEqual(len(self.launches), 1)

    def test_a_companion_that_waits_for_its_reload_is_named(self):
        with patch.object(browser, "request_browser", return_value={"activation_pending": True}):
            _, notes = self.restore(browser.rows(chrome(window("Mail"))))
        self.assertEqual(notes, ['Chrome window "Mail" did not open: the Chrome companion needs a reload'])

    def test_an_old_companion_is_named_and_asked_for_nothing(self):
        self.companion.protocol -= 1
        _, notes = self.restore(browser.rows(chrome(window("Mail"))))
        self.assertEqual(notes, ['Chrome window "Mail" did not open: the Chrome companion needs a reload'])
        self.assertEqual(self.companion.sent("restore_window"), [])


if __name__ == "__main__":
    unittest.main()
