"""A marker tab makes Chrome activate its window, so a unique title comes first."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from workspace_state import browser


def summary(window_id, active_title):
    return {"id": window_id, "active_title": active_title}


def native(native_id, title):
    return {"id": native_id, "app_ids": ["google-chrome"], "title": title}


class TitleIdentificationTests(unittest.TestCase):
    def setUp(self):
        self.summaries = [[summary(42, " Field notes "), summary(43, "Calendar")]]
        self.natives = [native(9, "Field notes - Google Chrome"), native(10, "Calendar - Google Chrome")]
        self.calls = []
        for patcher in (
                patch.object(browser, "request_browser", side_effect=self.request),
                patch.object(browser, "capture_shell", side_effect=self.shell),
                patch.object(browser.uuid, "uuid4", return_value=SimpleNamespace(hex="owned-token")),
                patch.object(browser.time, "sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, action, payload=None, **_kwargs):
        self.calls.append(action)
        if action == "list_windows":
            return self.summaries.pop(0) if len(self.summaries) > 1 else self.summaries[0]
        if action == "identify_window":
            return {"window_id": 42, "token": payload["token"], "marker_tab_id": 99}
        return {"released": True}

    def shell(self):
        # The marker title appears only once a marker tab was requested.
        windows = ([native(9, "wsctl-identify:owned-token - Google Chrome")]
                   if "identify_window" in self.calls else self.natives)
        return {"capabilities": ["staged_placement_handoff"], "windows": windows}

    def identify(self, **kwargs):
        return browser._identify_native_window(
            profile="Default", chrome_window_id=42, app_id="google-chrome", preserve_focus=True, **kwargs)

    def assert_marker_fallback(self):
        native_id, identification = self.identify(timeout=0.05)
        self.assertEqual(native_id, 9)
        self.assertEqual(identification["marker_tab_id"], 99)
        self.assertEqual(self.calls.count("identify_window"), 1)

    def test_unique_title_maps_without_a_marker(self):
        self.assertEqual(self.identify(), (9, {
            "window_id": 42, "token": "owned-token", "marker_tab_id": None, "strategy": "active_title"}))
        self.assertEqual(self.calls, ["list_windows", "list_windows"])

    def test_exact_native_title_maps_without_a_suffix(self):
        self.natives = [native(9, "Field notes")]
        self.assertEqual(self.identify()[0], 9)
        self.assertNotIn("identify_window", self.calls)

    def test_empty_or_duplicate_profile_title_falls_back(self):
        for titles in (("", "Calendar"), ("Field notes", "FIELD NOTES ")):
            with self.subTest(titles=titles):
                self.calls.clear()
                self.summaries = [[summary(42, titles[0]), summary(43, titles[1])]]
                self.assert_marker_fallback()

    def test_two_matching_or_no_native_window_falls_back(self):
        for natives in ([native(9, "Field notes - Google Chrome"),
                         native(10, "Field notes - Archive - Google Chrome")],
                        [native(10, "Field notes archive - Google Chrome")]):
            with self.subTest(natives=natives):
                self.calls.clear()
                self.natives = natives
                self.assert_marker_fallback()

    def test_title_changed_before_confirmation_falls_back(self):
        for confirmation in ([summary(42, "Another page")],
                             [summary(42, "Field notes"), summary(44, "Field notes")]):
            with self.subTest(confirmation=confirmation):
                self.calls.clear()
                self.summaries = [[summary(42, "Field notes")], confirmation]
                self.assert_marker_fallback()

    def test_authority_abort_propagates_without_a_marker(self):
        for passed_checks in (1, 2, 3, 4):
            with self.subTest(passed_checks=passed_checks):
                self.calls.clear()
                guard = Mock(side_effect=[None] * passed_checks + [RuntimeError("revoked")])
                with self.assertRaisesRegex(RuntimeError, "revoked"):
                    self.identify(authority_guard=guard)
                self.assertNotIn("identify_window", self.calls)

    def test_release_of_a_title_match_makes_no_request(self):
        browser._release_window_identification("Default", self.identify()[1])
        self.assertEqual(self.calls, ["list_windows", "list_windows"])

    def test_placement_moves_a_title_matched_window_without_other_requests(self):
        with patch.object(browser, "move_window_result", return_value={"status": "verified"}) as move:
            self.assertTrue(browser._place_browser_window(
                profile="Default", chrome_window_id=42, app_id="google-chrome", placement={"workspace": 3}))
        move.assert_called_once_with(9, {"workspace": 3, "stage_before_handoff": True})
        self.assertEqual(self.calls, ["list_windows", "list_windows"])


if __name__ == "__main__":
    unittest.main()
