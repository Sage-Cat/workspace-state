"""Saved Chrome windows left unpaired by a login are carried by its periodic checkpoints."""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import unittest

from workspace_state import browser_carry, browser_reconciliation as reconciliation, checkpoint, cli, storage
from workspace_state.snapshot_view import _browser_state
import test_independent_save as base
from test_browser_reopen import catalog
from login_stage import write_status

LOGIN = base.LOGIN
EARLIER = {"boot_id": "b", "login_generation": "e" * 16, "login_key": "f" * 16}
GONE = "https://w6.example.test/old"


class ChromeCarryTests(base.Base):
    real_capture = base.AutoSaveTests.real_capture
    _real_capture = staticmethod(cli._capture_all)
    run_auto = base.AutoSaveTests.run_auto
    raw = base.AutoSaveTests.raw

    def setUp(self):
        super().setUp()
        saved, self.native = catalog()  # six saved windows; window-6 has no live counterpart
        previous = base.recipe("old")
        previous["browsers"] = saved["browsers"]
        self.previous = self.seed(previous)
        self.patch(cli, "_checkpoint_login", return_value=dict(LOGIN))
        self.patch(checkpoint, "verify_capture_context")
        self.patch(cli, "_graphical_session_ending", return_value=None)
        self.capture = self.patch(cli, "_capture_all")
        self.start_login("degraded")

    def start_login(self, state):
        """This login's restore: the receipt startup wrote for the recipe on disk, then its stage."""
        projected = cli._restorable(storage.load())
        _catalog, receipt = reconciliation.reconcile_navigation(projected, deepcopy(self.native))
        directory = cli._seen_directory(dict(LOGIN))
        directory.mkdir(parents=True, exist_ok=True)
        receipt["operation_context"] = {"boot_id": LOGIN["boot_id"], "login_generation": LOGIN["login_generation"]}
        (directory / "browser-reconciliation.json").write_text(json.dumps(receipt))
        # Five paired windows were verified in place; window-6 stayed unpaired.
        write_status(LOGIN, {"browsers": {"state": state, "current": 5, "total": 6}})
        self.receipt = receipt

    def live(self, *, first=11, extra=()):
        """What Chrome shows now: the five paired windows under new labels, plus `extra` windows."""
        windows = [deepcopy(w) for w in self.native["Default"]["windows"]]
        for window in windows:
            window.pop("runtime_window_id", None), window.pop("runtime_identity", None)
        windows.extend(deepcopy(w) for w in extra)
        for index, window in enumerate(windows):
            window["id"] = f"window-{first + index}"
        profile = {"profile": "Default", "profile_directory": "Default", "app_id": "google-chrome",
                   "windows": windows}
        return {"available": True, "errors": [], "profiles": [profile]}

    def checkpoint(self, chrome):
        with self.real_capture({"return_value": deepcopy(chrome)}) as capture:
            self.assertEqual(self.run_auto(), 0)
        return capture

    def windows(self):
        return _browser_state(storage.load())["profiles"][0]["windows"]

    def carried(self):
        return [w for w in self.windows() if browser_carry.CARRIED_KEY in w]

    def gone_window(self):
        return deepcopy(next(w for w in _browser_state(self.previous)["profiles"][0]["windows"]
                             if w["tabs"][0]["url"] == GONE))

    def test_receipt_names_the_recipe_it_was_computed_from(self):
        self.assertEqual(self.receipt["unpaired_windows"], {"Default": ["window-6"]})
        self.assertEqual(self.receipt["source_browser_digest"],
                         reconciliation.recipe_digest(_browser_state(self.previous)))

    def test_degraded_login_publishes_live_chrome_and_carries_the_unpaired_window(self):
        capture = self.checkpoint(self.live())
        capture.assert_called_once()
        windows = self.windows()
        self.assertEqual(len(windows), 6)
        carried, = self.carried()
        self.assertEqual(carried["tabs"][0]["url"], GONE)
        self.assertEqual(carried[browser_carry.CARRIED_KEY], {"schema_version": 1, **LOGIN})
        self.assertEqual(carried["id"], "window-6")
        self.assertEqual(sorted(w["id"] for w in windows if browser_carry.CARRIED_KEY not in w),
                         [f"window-{n}" for n in range(11, 16)])
        record = storage.load()["category_provenance"]["browsers"]
        self.assertEqual((record["source"], record["state"]), ("auto-save", "captured"))

    def test_a_profile_chrome_did_not_show_is_carried_not_missed(self):
        recipe = storage.load()
        chrome = _browser_state(recipe)
        work = deepcopy(chrome["profiles"][0])
        work.update(profile="Work", profile_directory="Profile 1")
        window = self.gone_window()
        window["id"] = "window-1"
        window["tabs"][0]["url"] = "https://work.example.test/"
        work["windows"] = [window]
        chrome["profiles"].append(work)
        cli._set_browser_state(recipe, chrome)
        self.previous = self.seed(recipe)
        self.start_login("degraded")
        write_status(LOGIN, {"browsers": {"state": "degraded", "current": 5, "total": 7}})
        self.assertEqual(self.receipt["unpaired_windows"], {"Default": ["window-6"], "Work": ["window-1"]})
        capture = self.checkpoint(self.live())
        capture.assert_called_once()
        profiles = {p["profile"]: p["windows"] for p in _browser_state(storage.load())["profiles"]}
        self.assertEqual([w["tabs"][0]["url"] for w in profiles["Work"]], ["https://work.example.test/"])
        self.assertIn(browser_carry.CARRIED_KEY, profiles["Work"][0])
        self.assertEqual(len(profiles["Default"]), 6)
        self.assertEqual(storage.load()["category_provenance"]["browsers"]["state"], "captured")

    def test_later_checkpoints_carry_by_tag_even_when_labels_change(self):
        self.checkpoint(self.live(first=11))
        # Chrome now labels a live window "window-6": the carried one must make way, not vanish.
        self.checkpoint(self.live(first=2))
        carried, = self.carried()
        self.assertEqual(carried["tabs"][0]["url"], GONE)
        self.assertEqual(carried["id"], "carried-window-6")
        self.assertEqual(len({w["id"] for w in self.windows()}), 6)
        self.checkpoint(self.live(first=2))
        self.assertIn("checkpoint unchanged", self.out.getvalue())

    def test_a_carried_window_equal_to_a_live_one_is_not_duplicated(self):
        self.checkpoint(self.live())
        self.assertEqual(len(self.carried()), 1)
        reopened = self.gone_window()
        reopened.pop("id")
        self.checkpoint(self.live(extra=[reopened]))
        self.assertEqual(self.carried(), [])
        self.assertEqual([w["tabs"][0]["url"] for w in self.windows()].count(GONE), 1)
        # Closed again afterwards, it is the user's close: the receipt no longer describes the recipe.
        self.checkpoint(self.live())
        self.assertEqual(self.carried(), [])
        self.assertEqual(len(self.windows()), 5)

    def test_equal_live_window_stops_the_first_carry_too(self):
        reopened = self.gone_window()
        reopened.pop("id")
        self.checkpoint(self.live(extra=[reopened]))
        self.assertEqual(self.carried(), [])
        self.assertEqual(len(self.windows()), 6)

    def test_next_login_drops_earlier_carried_windows_before_reconciling(self):
        self.checkpoint(self.live())
        carried, = self.carried()
        self.assertEqual(self.windows()[-1], carried)
        # Next login: another key. The saved recipe still holds the tagged window.
        later = {**LOGIN, "login_generation": "c" * 16, "login_key": "9" * 16}
        self.patch(cli, "_checkpoint_login", return_value=later)
        restorable = cli._restorable(storage.load())
        urls = [w["tabs"][0]["url"] for w in _browser_state(restorable)["profiles"][0]["windows"]]
        self.assertNotIn(GONE, urls)
        self.assertEqual(len(urls), 5)
        native = {"Default": deepcopy(self.native["Default"])}
        _catalog, receipt = reconciliation.reconcile_navigation(restorable, native)
        self.assertEqual(receipt["unpaired_windows"], {})
        # The tag of this login survives its own restores.
        self.patch(cli, "_checkpoint_login", return_value=dict(LOGIN))
        self.assertEqual(len(_browser_state(cli._restorable(storage.load()))["profiles"][0]["windows"]), 6)

    def test_a_login_that_carries_nothing_new_does_not_keep_earlier_windows(self):
        self.checkpoint(self.live())
        later = {**LOGIN, "login_generation": "c" * 16, "login_key": "9" * 16}
        self.patch(cli, "_checkpoint_login", return_value=later)
        write_status(later, {"browsers": {"state": "ready"}})
        self.checkpoint(self.live())
        self.assertEqual(self.carried(), [])
        self.assertEqual(len(self.windows()), 5)

    def test_a_restore_still_in_progress_keeps_the_recipe_frozen(self):
        for state in ("running", "waiting", "pending"):
            with self.subTest(state):
                write_status(LOGIN, {"browsers": {"state": state}})
                capture = self.checkpoint(self.live())
                capture.assert_not_called()
                self.assertEqual(storage.load()["browsers"], self.previous["browsers"])

    def test_without_unpaired_windows_a_failed_stage_stays_frozen(self):
        directory = cli._seen_directory(dict(LOGIN))
        receipt = {**self.receipt, "unpaired_windows": {}}
        (directory / "browser-reconciliation.json").write_text(json.dumps(receipt))
        write_status(LOGIN, {"browsers": {"state": "failed"}})
        capture = self.checkpoint(self.live())
        capture.assert_not_called()

    def test_a_restore_that_did_not_place_its_windows_keeps_the_recipe_frozen(self):
        # Chrome's companion did not answer, or paired windows were never verified in place:
        # the live windows are not where they belong, so a capture must not record them.
        for stage in ({"state": "failed", "current": 0, "total": 6},
                      {"state": "degraded", "current": 3, "total": 6},
                      {"state": "degraded"}):
            with self.subTest(stage):
                write_status(LOGIN, {"browsers": stage})
                capture = self.checkpoint(self.live())
                capture.assert_not_called()
                self.assertEqual(storage.load()["browsers"], self.previous["browsers"])

    def test_a_changed_recipe_carries_nothing_from_the_receipt(self):
        # Another publication replaced the recipe the receipt was computed from.
        changed = deepcopy(self.previous)
        _browser_state(changed)["profiles"][0]["windows"][0]["tabs"][0]["url"] = "https://other.example.test/"
        storage.save(changed)
        self.checkpoint(self.live())
        self.assertEqual(self.carried(), [])
        self.assertEqual(len(self.windows()), 5)

    def test_manual_save_accepts_live_windows_without_carrying(self):
        cli._accept_browsers(dict(LOGIN))
        self.checkpoint(self.live())
        self.assertEqual(self.carried(), [])
        self.assertEqual(len(self.windows()), 5)

    def test_failed_capture_keeps_the_carried_windows(self):
        self.checkpoint(self.live())
        before = self.windows()
        with self.real_capture({"side_effect": RuntimeError("Chrome window titles are ambiguous")}):
            self.assertEqual(self.run_auto(), 0)
        self.assertEqual(self.windows(), before)

    def test_carried_windows_stay_out_of_workspace_switch_archives(self):
        # Off archives from a live capture, so a carried window is never archived; while its
        # workspace is switched off the ordinary restore entry points hide it like any recipe window.
        from workspace_state import workspace_switch
        self.checkpoint(self.live())
        carried, = self.carried()
        self.assertNotIn("_native_id", carried)
        snapshot = storage.load()
        workspace = carried["workspace"]
        hidden = workspace_switch._project(
            snapshot, lambda item, placement: (placement or {}).get("workspace_name") != workspace,
            include_detached=True)
        urls = [w["tabs"][0]["url"] for w in _browser_state(hidden)["profiles"][0]["windows"]]
        self.assertNotIn(GONE, urls)
        self.assertEqual(len(urls), 5)


if __name__ == "__main__":
    unittest.main()
