from argparse import Namespace
from copy import deepcopy
from itertools import count
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from workspace_state import browser, cli
from workspace_state.provider_results import (EvidenceState, PhaseEvidence, ProviderEffectNotStarted,
                                              ProviderItemResult, ProviderRestoreError)


TOKEN = "a" * 32
URL = f"about:blank#wsctl-bootstrap-{TOKEN}"
PROFILE = {"profile": "Default", "profile_directory": "Default", "app_id": "google-chrome"}
NATIVE = {"id": 11, "pid": 100, "workspace": 0, "app_id": "google-chrome"}
WINDOW = {"runtime_window_id": 31, "type": "normal", "incognito": False, "groups": [],
          "tabs": [{"url": URL, "active": True, "pinned": False, "group": None}],
          "runtime_identity": {"tabs": [[51, -1]], "groups": []}}
BOOTSTRAP = browser.BrowserBootstrap("Default", "Default", TOKEN, URL, 31, 51, 11, 100, 0, "epoch")
TARGET = {"id": "window-1", "workspace": "Work", "tabs": [{"url": "https://example.test"}]}
CHROME = {"profiles": [{**PROFILE, "windows": [TARGET]}]}


def shell(*windows, **fields):
    return {"available": True, "enable_epoch": "epoch", "windows": list(windows), "other_windows": [], **fields}


def capture(*windows):
    return {**PROFILE, "windows": list(windows)}


class BrowserBootstrapTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(browser.shutil, "which", return_value="/usr/bin/google-chrome"))
        self.enterContext(patch.object(browser.uuid, "uuid4", return_value=SimpleNamespace(hex=TOKEN)))
        self.enterContext(patch.object(browser.time, "monotonic", side_effect=count().__next__))
        self.enterContext(patch.object(browser.time, "sleep"))
        self.launch = self.enterContext(patch.object(browser, "launch_graphical_service"))
        self.process = self.enterContext(patch.object(browser, "_chrome_process_present", return_value=False))
        self.connected = self.enterContext(patch.object(browser, "connected_profiles", return_value=[]))
        self.shell = self.enterContext(patch.object(browser, "capture_shell", return_value=shell()))
        self.owned = self.enterContext(patch.object(browser, "workspace_launch_matches", side_effect=lambda pid, _: pid == 100))
        self.request = self.enterContext(patch.object(browser, "request_browser"))

    def test_cold_start_creates_exactly_one_owned_neutral_window(self):
        self.connected.side_effect = [[], ["Default"]]
        self.shell.side_effect = [shell(), shell(NATIVE)]
        self.request.return_value = capture(WINDOW)
        guard = Mock()
        self.assertEqual(browser.bootstrap_browser_profile(CHROME, authority_guard=guard), BOOTSTRAP)
        guard.assert_called_once_with()
        self.launch.assert_called_once_with(
            ["/usr/bin/google-chrome", "--profile-directory=Default", "--new-window",
             "--hide-crash-restore-bubble", URL], "chrome-Default", workspace_launch=TOKEN)

    def test_late_connection_needs_no_visible_window(self):
        self.connected.return_value = ["Default"]
        self.assertIsNone(browser.bootstrap_browser_profile(CHROME))
        self.launch.assert_not_called()

    def test_preconditions_refuse_existing_or_unobservable_desktop(self):
        for inventory in (shell(NATIVE), shell(other_windows=[NATIVE]), shell(available=False),
                          shell(other_windows=None), shell(NATIVE, NATIVE), shell(enable_epoch=None)):
            with self.subTest(inventory=inventory):
                self.shell.return_value = inventory
                with self.assertRaises(browser.BrowserUnavailable):
                    browser.bootstrap_browser_profile(CHROME)
        self.shell.return_value = shell()
        self.process.return_value = True
        with self.assertRaisesRegex(browser.BrowserUnavailable, "already running"):
            browser.bootstrap_browser_profile(CHROME)
        self.launch.assert_not_called()

    def test_visible_launch_without_companion_remains_unresolved(self):
        with self.assertRaisesRegex(ProviderRestoreError, "unresolved effect") as failure:
            browser.bootstrap_browser_profile(CHROME, timeout=3)
        self.assertNotIsInstance(failure.exception, ProviderEffectNotStarted)
        self.launch.assert_called_once()

    def test_visible_launch_with_unowned_native_window_remains_unresolved(self):
        self.connected.side_effect = [[], ["Default"], ["Default"], ["Default"]]
        self.shell.side_effect = [shell(), shell({**NATIVE, "pid": 101}), shell({**NATIVE, "pid": 101})]
        self.request.return_value = capture(WINDOW)
        with self.assertRaisesRegex(ProviderRestoreError, "ambiguous"):
            browser.bootstrap_browser_profile(CHROME, timeout=3)

    def test_disposal_waits_for_verified_target_and_exact_bootstrap_identity(self):
        target = {**WINDOW, "runtime_window_id": 32}
        self.shell.side_effect = [shell(NATIVE, {**NATIVE, "id": 12}), shell({**NATIVE, "id": 12})]
        self.request.side_effect = [capture(WINDOW, target), {"disposed": True}]
        guard = Mock()
        with patch.object(browser, "workspace_resume_status", return_value={"window_id": 32, "workspace_placed": True}) as status:
            browser.dispose_browser_bootstrap(BOOTSTRAP, TARGET, "restore-token", authority_guard=guard)
        guard.assert_called_once_with()
        self.assertEqual(status.call_count, 3)
        self.request.assert_called_with("dispose_bootstrap_window", {"window_id": 31, "tab_id": 51, "url": URL},
                                        profile="Default", timeout=2)

    def test_disposal_refuses_changed_or_moved_bootstrap(self):
        changed = deepcopy(WINDOW)
        changed["tabs"][0]["url"] = "https://example.test/new"
        for native, content in ((NATIVE, changed), ({**NATIVE, "pid": 101}, WINDOW),
                                ({**NATIVE, "workspace": 1}, WINDOW)):
            with self.subTest(native=native, content=content):
                self.shell.return_value = shell(native)
                self.request.return_value = capture(content)
                self.request.reset_mock()
                with patch.object(browser, "workspace_resume_status", return_value={"window_id": 32, "workspace_placed": True}):
                    with self.assertRaisesRegex(browser.BrowserUnavailable, "changed"):
                        browser.dispose_browser_bootstrap(BOOTSTRAP, TARGET, "restore-token")
                self.assertEqual([call.args[0] for call in self.request.call_args_list], ["capture"])

    def test_disposal_rechecks_target_before_and_after_closing(self):
        for check in (1, 2):
            with self.subTest(check=check):
                self.shell.side_effect = [shell(NATIVE), shell()]
                self.request.side_effect = [capture(WINDOW), {"disposed": True}]
                self.request.reset_mock()
                statuses = [{"window_id": 32, "workspace_placed": True} for _ in range(3)]
                statuses[check]["workspace_placed"] = False
                with patch.object(browser, "workspace_resume_status", side_effect=statuses):
                    with self.assertRaisesRegex(browser.BrowserUnavailable, "replacement"):
                        browser.dispose_browser_bootstrap(BOOTSTRAP, TARGET, "restore-token")
                calls = [call.args[0] for call in self.request.call_args_list]
                self.assertEqual(calls, ["capture"] if check == 1 else ["capture", "dispose_bootstrap_window"])

    def test_stale_bootstraps_close_only_beside_other_windows(self):
        saved = {**WINDOW, "runtime_window_id": 32, "tabs": [{**WINDOW["tabs"][0], "url": "https://example.test"}]}
        two_tabs = {**WINDOW, "runtime_window_id": 33, "tabs": WINDOW["tabs"] * 2}
        guard = Mock()
        for windows in ([WINDOW], [WINDOW, {**WINDOW, "runtime_window_id": 32}], [two_tabs, saved], [saved]):
            with self.subTest(windows=[window["runtime_window_id"] for window in windows]):
                self.request.return_value = capture(*windows)
                self.assertEqual(browser.dispose_stale_bootstraps("Default", guard), 0)
        guard.assert_not_called()
        self.request.side_effect = [capture(WINDOW, saved), {"disposed": True}]
        self.assertEqual(browser.dispose_stale_bootstraps("Default", guard), 1)
        guard.assert_called_once_with()
        self.request.assert_called_with("dispose_bootstrap_window", {"window_id": 31, "tab_id": 51, "url": URL},
                                        profile="Default", timeout=2)
        self.request.side_effect = [capture(WINDOW, saved), browser.BrowserUnavailable("changed; preserved")]
        self.assertEqual(browser.dispose_stale_bootstraps("Default", guard), 0)
        self.assertTrue(browser.is_bootstrap_url(URL))
        self.assertFalse(browser.is_bootstrap_url("about:blank"))

    def test_disposal_refuses_replacement_not_verified(self):
        for status in ({"window_id": 31, "workspace_placed": True}, {"window_id": 32, "workspace_placed": False}):
            with patch.object(browser, "workspace_resume_status", return_value=status):
                with self.assertRaisesRegex(browser.BrowserUnavailable, "replacement"):
                    browser.dispose_browser_bootstrap(BOOTSTRAP, TARGET, "restore-token")
        self.request.assert_not_called()


class BrowserBootstrapLifecycleTests(TestCase):
    def setUp(self):
        self.ensure = self.enterContext(patch.object(cli, "ensure_browser_profiles", side_effect=
            browser.BrowserProfileConnectionTimeout("background connection timed out")))
        self.bootstrap = self.enterContext(patch.object(cli, "bootstrap_browser_profile", return_value=BOOTSTRAP))
        self.connected = self.enterContext(patch.object(cli, "connected_profiles", return_value=["Default"]))
        self.info = self.enterContext(patch.object(cli, "browser_companion_info", return_value={
            "protocol_version": browser.BROWSER_PROTOCOL_VERSION,
            "capabilities": sorted(browser.BROWSER_REQUIRED_CAPABILITIES | {"dispose_bootstrap_window"}),
        }))
        self.verified = PhaseEvidence(EvidenceState.VERIFIED)
        self.restore = self.enterContext(patch.object(cli, "restore_browser", return_value=[browser.BrowserRestoreResult(
            "restored", True, ProviderItemResult("chrome", "Default/window-1", self.verified, self.verified, self.verified))]))
        self.dispose = self.enterContext(patch.object(cli, "dispose_browser_bootstrap"))

    def run_restore(self, **args):
        return cli._restore_browsers({"browsers": {"google_chrome": CHROME}}, Namespace(
            workspace="Work", dry_run=False, no_place=False, workspace_switch=True, lifecycle=True,
            switch_token="restore-token", **args))

    def test_fallback_runs_after_background_timeout_and_disposes_after_restore(self):
        order = []
        self.bootstrap.side_effect = lambda *a, **kw: order.append("bootstrap") or BOOTSTRAP
        result = self.restore.return_value
        self.restore.side_effect = lambda *a, **kw: order.append("restore") or result
        self.dispose.side_effect = lambda *a, **kw: order.append("dispose")
        self.assertEqual(self.run_restore(), 1)
        self.assertEqual(order, ["bootstrap", "restore", "dispose"])

    def test_refusal_before_visible_launch_can_be_retried(self):
        self.bootstrap.side_effect = browser.BrowserUnavailable("existing Chrome process")
        with self.assertRaises(ProviderEffectNotStarted):
            self.run_restore()
        self.restore.assert_not_called()

    def test_failed_visible_bootstrap_requested_no_saved_window(self):
        self.bootstrap.side_effect = ProviderRestoreError("Visible Chrome bootstrap has an unresolved effect")
        with self.assertRaisesRegex(ProviderEffectNotStarted, "empty bootstrap window may remain open"):
            self.run_restore()
        self.restore.assert_not_called()

    def test_failure_after_saved_window_request_is_not_not_started(self):
        for failure in ("connection", "capability", "restore", "dispose"):
            with self.subTest(failure=failure):
                original_bootstrap, original_info = self.bootstrap.side_effect, self.info.return_value
                self.bootstrap.side_effect = None
                self.connected.return_value = ["Default"]
                self.info.return_value = original_info
                self.dispose.side_effect = None
                self.restore.side_effect = None
                if failure == "connection":
                    self.connected.return_value = []
                elif failure == "capability":
                    self.info.return_value = {**original_info, "capabilities": list(browser.BROWSER_REQUIRED_CAPABILITIES)}
                elif failure == "restore":
                    self.restore.side_effect = browser.BrowserUnavailable("target failed")
                else:
                    self.dispose.side_effect = browser.BrowserUnavailable("blank changed")
                with self.assertRaises(ProviderRestoreError) as raised:
                    self.run_restore()
                self.assertNotIsInstance(raised.exception, ProviderEffectNotStarted)
                if failure == "dispose":
                    self.assertFalse(raised.exception.results[0].success)
                self.bootstrap.side_effect, self.info.return_value = original_bootstrap, original_info
