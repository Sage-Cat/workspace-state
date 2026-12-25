"""Proven Chrome-window to native-window pairs are remembered for one login; synthetic data only."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from workspace_state import browser
from workspace_state.browser import BrowserUnavailable
from workspace_state.provider_results import EvidenceState
from test_browser_title_capture import chrome_window, native, profile

SCOPE = {"boot_id": "boot-a", "login_generation": "login-a", "login_key": "key-a"}


class NativePairTests(unittest.TestCase):
    def setUp(self):
        self.real_scope = browser._login_scope
        self.directory = Path(tempfile.mkdtemp(prefix="wsctl-pairs-"))
        self.scope = dict(SCOPE)
        for item in (patch.object(browser, "runtime_dir", return_value=self.directory),
                     patch.object(browser, "_login_scope", side_effect=lambda: dict(self.scope))):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory, ignore_errors=True))

    def stored(self):
        try:
            return json.loads((self.directory / browser.NATIVE_PAIR_FILE).read_text())["pairs"]
        except OSError:
            return []

    def remember(self, *pairs):
        browser._remember_native_pairs([("Default", window, native_id) for window, native_id in pairs])

    def capture(self, windows, shells):
        profiles = [profile(*windows)]
        listing = [{"id": window["runtime_window_id"], "active_title": browser._active_title(window)}
                   for window in windows]
        with patch.object(browser, "capture_shell", side_effect=[{"windows": deepcopy(s)} for s in shells]), \
                patch.object(browser, "request_browser", return_value=listing), \
                patch.object(browser, "_identify_native_window", side_effect=AssertionError("no markers")):
            browser._attach_title_placements(profiles, ["Life", "Work", "Study"])
        return profiles[0]["windows"]

    @staticmethod
    def twins(first=0, second=2):
        windows = [chrome_window(11, "Inbox", "https://mail.example.test/a"),
                   chrome_window(12, "Inbox", "https://mail.example.test/b")]
        shell = [native(1, "Inbox - Google Chrome", first), native(2, "Inbox - Google Chrome", second)]
        return windows, shell

    def test_colliding_titles_stay_ambiguous_without_memory(self):
        windows, shell = self.twins()
        one, two = self.capture(windows, [shell, shell])
        self.assertTrue(one["placement_ambiguous"] and two["placement_ambiguous"])
        self.assertNotIn("workspace_index", one)
        self.assertEqual(self.stored(), [])

    def test_remembered_pairs_give_each_colliding_window_its_placement(self):
        self.remember((11, 2), (12, 1))
        windows, shell = self.twins()
        one, two = self.capture(windows, [shell, shell])
        self.assertEqual((one["workspace_index"], two["workspace_index"]), (2, 0))
        self.assertNotIn("placement_ambiguous", one)

    def test_one_remembered_window_leaves_the_other_its_native_window(self):
        self.remember((12, 1))
        windows, shell = self.twins()
        one, two = self.capture(windows, [shell, shell])
        self.assertEqual((one["workspace_index"], two["workspace_index"]), (2, 0))

    def test_exact_identification_by_a_restore_placement_is_remembered(self):
        shell = {"active_workspace": 0, "capabilities": ["staged_placement_handoff"]}
        with patch.object(browser, "_identify_native_window", return_value=(2, {"window_id": 12})), \
                patch.object(browser, "capture_shell", return_value=shell), \
                patch.object(browser, "request_browser", return_value={"released": True}), \
                patch.object(browser, "move_window_result", return_value={"status": "verified"}):
            browser._place_browser_window(profile="Default", chrome_window_id=12, app_id="google-chrome",
                                          placement={"workspace": 1})
        self.assertEqual(self.stored(), [{"profile": "Default", "window": 12, "native": 2}])
        windows, shell = self.twins()
        one, two = self.capture(windows, [shell, shell])
        self.assertEqual((one["workspace_index"], two["workspace_index"]), (0, 2))

    def test_exact_identification_by_a_marker_capture_is_remembered(self):
        windows, shell = self.twins()
        ids = iter([(1, {"window_id": 11}), (2, {"window_id": 12})])
        with patch.object(browser, "_identify_native_window", side_effect=lambda **_k: next(ids)), \
                patch.object(browser, "request_browser", return_value={"released": True}), \
                patch.object(browser, "_apply_browser_placements"):
            browser._attach_desktop_placements([profile(*windows)], {"windows": deepcopy(shell)}, ["Life"])
        self.assertEqual({(p["window"], p["native"]) for p in self.stored()}, {(11, 1), (12, 2)})

    def test_a_pair_proven_by_unique_titles_serves_a_later_collision(self):
        first = [chrome_window(11, "Inbox", "https://mail.example.test/a"),
                 chrome_window(12, "Plan - Docs", "https://docs.example.test/plan")]
        shell = [native(1, "Inbox - Google Chrome", 0), native(2, "Plan - Docs - Google Chrome", 2)]
        self.capture(first, [shell, shell])
        self.assertEqual({(p["window"], p["native"]) for p in self.stored()}, {(11, 1), (12, 2)})
        windows, later = self.twins(first=0, second=1)  # The second window moved since.
        one, two = self.capture(windows, [later, later])
        self.assertEqual((one["workspace_index"], two["workspace_index"]), (0, 1))

    def lifecycle_capture(self, windows, natives, epoch="epoch-a"):
        profiles = [profile(*deepcopy(windows))]
        shell = {"available": True, "enable_epoch": epoch, "windows": [{**item, "pid": 1234} for item in natives]}
        listing = [{"id": window["runtime_window_id"], "active_title": browser._active_title(window)}
                   for window in windows]
        with patch.object(browser, "capture_shell", side_effect=[deepcopy(shell), deepcopy(shell)]), \
                patch.object(browser, "request_browser", return_value=listing), \
                patch.object(browser, "_identify_native_window", side_effect=AssertionError("no markers")):
            browser._attach_title_placements(profiles, ["Life", "Work", "Study"], include_native_ids=True,
                                             shell=deepcopy(shell))
        return profiles[0]["windows"]

    def test_a_lifecycle_save_uses_only_pairs_its_shell_session_proved(self):
        first = [chrome_window(11, "Inbox", "https://mail.example.test/a"),
                 chrome_window(12, "Plan - Docs", "https://docs.example.test/plan")]
        natives = [native(1, "Inbox - Google Chrome", 0), native(2, "Plan - Docs - Google Chrome", 2)]
        self.lifecycle_capture(first, natives)
        self.assertEqual({(item["window"], item["native"], item.get("epoch")) for item in self.stored()},
                         {(11, 1, "epoch-a"), (12, 2, "epoch-a")})
        # Both windows now show the same page in different workspaces.
        windows, later = self.twins(first=0, second=1)
        one, two = self.lifecycle_capture(windows, later)
        self.assertEqual((one["_native_id"], two["_native_id"]), (1, 2))
        self.assertNotIn("placement_ambiguous", one)
        # Native IDs of another Shell session prove nothing.
        one, two = self.lifecycle_capture(windows, later, epoch="epoch-b")
        self.assertTrue(one["placement_ambiguous"] and two["placement_ambiguous"])
        self.assertNotIn("_native_id", one)
        self.assertNotIn("_native_id", two)

    def test_equal_placement_and_signals_do_not_prove_identity(self):
        windows, shell = self.twins(first=1, second=1)  # Decided only because they sit together.
        self.capture(windows, [shell, shell])
        self.assertEqual(self.stored(), [])
        sized = [chrome_window(11, "Inbox", "https://mail.example.test/a"),
                 chrome_window(12, "Inbox", "https://mail.example.test/b")]
        for window, width in zip(sized, (1000, 800)):
            window.update(bounds={"left": 0, "top": 0, "width": width, "height": 700}, state="normal")
        natives = [dict(native(1, "Inbox - Google Chrome", 0), state="normal",
                        geometry={"x": 0, "y": 0, "width": 800, "height": 700}),
                   dict(native(2, "Inbox - Google Chrome", 2), state="normal")]
        one, two = self.capture(sized, [natives, natives])
        self.assertEqual((one["workspace_index"], two["workspace_index"]), (2, 0))  # Size decided it.
        self.assertEqual(self.stored(), [])

    def test_memory_of_another_login_or_a_stranger_native_window_is_ignored(self):
        self.remember((11, 2), (12, 1))
        self.scope["login_generation"] = "login-b"
        windows, shell = self.twins()
        self.assertTrue(all(w.get("placement_ambiguous") for w in self.capture(windows, [shell, shell])))
        self.scope = dict(SCOPE)
        (self.directory / browser.NATIVE_PAIR_FILE).write_text("not json")
        windows, shell = self.twins()
        self.assertTrue(all(w.get("placement_ambiguous") for w in self.capture(windows, [shell, shell])))
        self.remember((11, 99))
        windows, shell = self.twins()
        self.assertTrue(all(w.get("placement_ambiguous") for w in self.capture(windows, [shell, shell])))

    def test_a_repeated_session_id_with_a_new_login_key_starts_empty(self):
        self.remember((11, 2), (12, 1))
        self.scope["login_key"] = "key-b"
        windows, shell = self.twins()
        self.assertTrue(all(w.get("placement_ambiguous") for w in self.capture(windows, [shell, shell])))

    def test_the_login_scope_needs_a_published_login_key(self):
        from workspace_state import cli, startup
        real = self.real_scope
        with patch.object(cli, "_login_generation_file", return_value="login-a"), \
                patch.object(cli, "_boot_id", return_value="boot-a"):
            with patch.object(startup, "login_key_file", return_value=None):
                self.assertIsNone(real())
            with patch.object(startup, "login_key_file", return_value="key-a"):
                self.assertEqual(real(), SCOPE)
            with patch.object(cli, "_boot_id", return_value="current-boot"), \
                    patch.object(startup, "login_key_file", return_value="key-a"):
                self.assertIsNone(real())

    def test_a_marker_that_will_not_release_is_retried_and_not_remembered(self):
        attempts = []

        def release(profile, identification):
            attempts.append(identification["token"])
            raise BrowserUnavailable("release timed out")
        with patch.object(browser, "_release_window_identification", side_effect=release):
            item, _calls = self.restore(lambda **kwargs: (2, {"window_id": 7, "token": "t"}))
        self.assertEqual(attempts, ["t", "t"])
        self.assertEqual(self.stored(), [])
        self.assertIn("placement unknown", item.message)

    def test_the_memory_is_bounded_and_replaces_stale_pairs(self):
        for index in range(browser.NATIVE_PAIR_LIMIT + 5):
            self.remember((index, 1000 + index))
        self.assertEqual(len(self.stored()), browser.NATIVE_PAIR_LIMIT)
        self.assertEqual(self.stored()[-1], {"profile": "Default", "window": browser.NATIVE_PAIR_LIMIT + 4,
                                             "native": 1000 + browser.NATIVE_PAIR_LIMIT + 4})
        self.remember((7, 5000), (8, 5000))
        self.assertEqual([p["window"] for p in self.stored() if p["native"] == 5000], [8])

    saved_window = {"id": "window-1", "type": "normal", "incognito": False, "state": "normal", "groups": [],
                    "placement_ambiguous": True, "_reconcile_window_id": 7,
                    "tabs": [{"url": "https://example.test/a", "title": "T", "pinned": False,
                              "active": True, "group": None}]}

    def restore(self, identify):
        saved = {"profiles": [{"profile": "Default", "windows": [deepcopy(self.saved_window)]}]}
        calls = []

        def request(action, payload=None, **_kwargs):
            calls.append(action)
            if action == "restore_window":
                return {"window_id": 7, "urls_restored": True, "reused": True, "created": False}
            return {"released": True}
        with patch.object(browser, "request_browser", side_effect=request), \
                patch.object(browser, "_identify_native_window", side_effect=identify), \
                patch.object(browser, "_place_browser_window", side_effect=AssertionError("moved")), \
                patch.object(browser, "move_window_result", side_effect=AssertionError("moved")):
            item, = browser.restore_browser(saved, place=True, restore_catalog=saved)
        return item, calls

    def test_login_identifies_an_unplaced_window_only_to_remember_it(self):
        item, calls = self.restore(lambda **kwargs: (2, {"window_id": 7, "token": "t"}))
        self.assertEqual(self.stored(), [{"profile": "Default", "window": 7, "native": 2}])
        self.assertEqual(calls, ["restore_window", "release_window_identification"])
        self.assertEqual(item.evidence.placement.state, EvidenceState.SKIPPED)
        self.assertIn("placement unknown", item.message)

    def test_a_failed_login_identification_changes_nothing(self):
        baseline, _ = self.restore(lambda **kwargs: (2, {"window_id": 7, "token": "t"}))
        for error in (BrowserUnavailable("no map"), OSError("gone"), RuntimeError("odd")):
            with self.subTest(error=error):
                self.directory.joinpath(browser.NATIVE_PAIR_FILE).unlink(missing_ok=True)

                def fail(**_kwargs):
                    raise error
                item, _calls = self.restore(fail)
                self.assertEqual((item.message, item.success, item.evidence.to_dict()),
                                 (baseline.message, baseline.success, baseline.evidence.to_dict()))
                self.assertEqual(self.stored(), [])


if __name__ == "__main__":
    unittest.main()
