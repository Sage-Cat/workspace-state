"""A Chrome capture finds the GNOME window of every Chrome window once; synthetic data only."""
import unittest
from copy import deepcopy
from unittest.mock import patch

from workspace_state import browser

NAMES = ["Life", "Work", "Study"]


def chrome_window(number, title, url="https://example.test/", **fields):
    return {"id": f"window-{number}", "runtime_window_id": number, "type": "normal", "incognito": False,
            "state": "normal", "focused": False, "groups": [], **fields,
            "tabs": [{"url": "https://example.test/other", "title": "Other", "active": False},
                     {"url": url, "title": title, "active": True}]}


def native(native_id, title, workspace=0, *, suffix=browser.CHROME_TITLE_SUFFIX, **fields):
    return {"id": native_id, "title": title + suffix, "app_id": "google-chrome", "workspace": workspace,
            "monitor": 0, "monitor_identity": {"connector": "DP-1"},
            "monitor_geometry": {"x": 0, "y": 0, "width": 1920, "height": 1080},
            "geometry": {"x": 0, "y": 0, "width": 1000, "height": 700}, "state": "maximized", **fields}


class CaptureTests(unittest.TestCase):
    def capture(self, answers, natives):
        """Capture with one answer per Chrome profile: its windows, or an error."""
        actions = []

        def request(path, action, payload=None, *, timeout=60):
            actions.append(action)
            if isinstance(answers[path], Exception):
                raise answers[path]
            return {"profile": path, "profile_directory": path, "app_id": "google-chrome",
                    "windows": deepcopy(answers[path])}

        with patch.object(browser, "_host_paths", return_value=list(answers)), \
                patch.object(browser, "_request_path", side_effect=request):
            result = browser.capture_browser({"windows": deepcopy(natives)}, NAMES)
        self.assertEqual(actions, ["capture"] * len(answers))
        return result

    def found(self, windows, natives):
        """The GNOME number of every Chrome window that the capture reports."""
        result = self.capture({"Default": windows}, natives)
        return {window["id"]: window["_native_id"] for window in result["profiles"][0]["windows"]}

    def test_a_window_takes_the_place_of_the_gnome_window_with_its_title(self):
        intent = {"connector": "HDMI-2", "serial": "saved-display"}
        result = self.capture(
            {"Default": [chrome_window(11, "Inbox"), chrome_window(12, "Plan - Docs")]},
            [native(1, "Plan - Docs", 2), native(2, "Inbox", 1, monitor_intent=intent)])
        first, second = result["profiles"][0]["windows"]
        self.assertEqual((first["workspace"], first["workspace_index"], first["state"]), ("Work", 1, "maximized"))
        self.assertEqual((second["workspace"], second["monitor"]["connector"]), ("Study", "DP-1"))
        self.assertEqual(browser.browser_window_placement(first)["monitor_intent"], intent)
        self.assertNotIn("monitor_intent", browser.browser_window_placement(second))
        self.assertNotIn("runtime_window_id", first)
        self.assertEqual((result["available"], result["errors"]), (True, []))

    def test_titles_with_a_note_or_without_a_suffix_still_tell_the_window(self):
        self.assertEqual(self.found(
            [chrome_window(11, "Song"), chrome_window(12, "App", type="popup"), chrome_window(13, "Song - Live")],
            [native(1, "App", suffix=""), native(2, "Song - Live"), native(3, "Song - Audio playing")]),
            {"window-11": 3, "window-12": 1, "window-13": 2})

    def test_windows_with_one_title_go_in_the_order_in_which_they_opened(self):
        windows = [chrome_window(number, "New Tab") for number in (14, 9, 21)]
        self.assertEqual(self.found(windows, [native(8, "New Tab"), native(3, "New Tab"), native(5, "New Tab")]),
                         {"window-9": 3, "window-14": 5, "window-21": 8})

    def test_a_title_that_just_changed_leaves_the_order(self):
        windows = [chrome_window(11, "Mail"), chrome_window(12, ""), chrome_window(13, "(1) Chat"),
                   chrome_window(14, "Late", type="popup")]
        shown = [native(1, "Mail"), native(2, "Untitled"), native(3, "Chat"), native(4, "Early", suffix="")]
        self.assertEqual(self.found(windows, shown),
                         {"window-11": 1, "window-12": 2, "window-13": 3, "window-14": 4})

    def test_an_unknown_window_is_left_out_without_a_guess(self):
        result = self.capture({"Default": [chrome_window(11, "Mail"), chrome_window(12, "(1) Chat")]},
                              [native(1, "Mail"), native(2, "Chat"), native(3, "Private")])
        self.assertEqual([window["_native_id"] for window in result["profiles"][0]["windows"]], [1])
        self.assertEqual(result["errors"], ["1 window(s) could not be found on the desktop"])

    def test_a_marker_tab_is_left_out_and_so_is_a_window_without_another_tab(self):
        title = "wsctl-bootstrap-" + "a" * 32
        left = chrome_window(12, title, browser.bootstrap_url("a" * 32))
        empty = chrome_window(13, title.replace("a", "b"), browser.bootstrap_url("b" * 32))
        del empty["tabs"][0]
        result = self.capture({"Default": [chrome_window(11, "Mail"), left, empty]},
                              [native(1, "Mail"), native(2, title), native(3, title.replace("a", "b"))])
        self.assertEqual([(window["id"], len(window["tabs"])) for window in result["profiles"][0]["windows"]],
                         [("window-11", 2), ("window-12", 1)])
        self.assertEqual(result["errors"], [])

    def test_a_silent_profile_hides_no_other(self):
        result = self.capture({"Work": browser.BrowserHostStalled("no answer"),
                               "Default": [chrome_window(11, "Mail")]},
                              [native(1, "Mail", 1), native(2, "Reports", 2)])
        self.assertEqual([(profile["profile"], len(profile["windows"])) for profile in result["profiles"]],
                         [("Default", 1)])
        self.assertEqual(result["errors"], ["no answer"])


if __name__ == "__main__":
    unittest.main()
