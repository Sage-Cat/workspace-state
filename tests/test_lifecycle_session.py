from __future__ import annotations

import contextlib
import copy
import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from workspace_state import cli, desktop, lifecycle_session as session, social_apps, workspace_switch as switch
from workspace_state.provider_results import (
    EvidenceState, PhaseEvidence, ProviderCount, ProviderEffectNotStarted, ProviderItemResult, ProviderRestoreError,
)
from workspace_state.lifecycle_store import StateError
from workspace_state.util import CommandError

NAMES = ["Alpha", "Beta"]
MONITOR = {"index": 0, "connector": "HDMI-1", "identity": {"connector": "HDMI-1"},
           "x": 0, "y": 0, "width": 1000, "height": 700, "primary": True}
FRAME = {"x": 20, "y": 40, "width": 400, "height": 300}


def native(wid, space=0, *, pid=None, app="nemo"):
    return {"id": wid, "pid": pid or wid * 100, "workspace": space,
            "sticky": False, "close_blocker": None, "monitor": 0, "state": "normal",
            "title": app, "app_id": app, "wm_class": app, "geometry": FRAME,
            "monitor_identity": MONITOR["identity"]}


def shell(*windows, epoch="current"):
    return {"available": True, "enable_epoch": epoch, "capabilities": ["close_window"],
            "dynamic_workspaces": False, "screen_unavailable": False, "monitors": [MONITOR],
            "workspaces": [{"index": index, "name": name, "named": True, "blocking_windows": 0, "blockers": []}
                           for index, name in enumerate(NAMES)], "windows": list(windows), "other_windows": []}


def recipe(*windows, names=NAMES):
    result = []
    for wid, index, uri in windows:
        result.append({"_native_id": wid, "locations": [uri], "active_tab": 0,
                       "placement": {"workspace": index, "workspace_name": names[index],
                                     "monitor": 0, "monitor_identity": MONITOR["identity"],
                                     "state": "normal", "geometry": FRAME, "geometry_relative": FRAME}})
    return {"version": 7, "name": "current", "created_at": "fictional",
            "desktop": {"workspace_names": names, "shell_companion": True},
            "sessions": [], "terminals": [],
            "file_manager": {"provider": "nemo", "desktop_id": "nemo.desktop", "windows": result}}


def good_evidence(wid):
    verified = PhaseEvidence(EvidenceState.VERIFIED)
    return ProviderCount(1, [ProviderItemResult("nemo", "example", verified, verified, verified,
                                              native_window_id=wid)])


def force_scope(group):
    return {"group": group, "boot_id": "fixture-boot", "members": {
        "1200": {"started": 1, "executable": [1, 2], "uid": os.getuid(), "group": group,
                 "target": "/usr/bin/example"}}}


class LifecycleSessionTests(unittest.TestCase):
    def setUp(self):
        self.state = shell()
        self.content = {}
        self.receipts = {}
        self.enterContext(patch.object(desktop, "capture_shell", side_effect=lambda: copy.deepcopy(self.state)))
        self.capture = self.enterContext(patch.object(cli, "_capture_all", side_effect=self.capture_live))
        self.close = self.enterContext(patch.object(desktop, "close_window", side_effect=self.close_live))
        self.enterContext(patch.object(switch, "_verify_close_recipes"))
        self.enterContext(patch("workspace_state.file_manager.verify_switch_close"))
        self.enterContext(patch.object(session.lifecycle_force, "prepare_scope", side_effect=CommandError("synthetic scope")))
        self.enterContext(patch.object(session.lifecycle_force, "force_close", side_effect=CommandError("synthetic scope")))
        self.apps = self.enterContext(patch.object(cli, "configured_apps", return_value=[]))
        self.before = Mock()

    def capture_live(self, **kwargs):
        wanted = kwargs["native_window_ids"]
        return recipe(*[(w["id"], w["workspace"], self.content[w["id"]])
                        for w in self.state["windows"] if w["id"] in wanted and w["id"] in self.content],
                      names=[slot["name"] for slot in self.state["workspaces"]])

    def close_live(self, wid, **kwargs):
        self.state["windows"] = [w for w in self.state["windows"] if w["id"] != wid]

    def record(self, key, receipt):
        self.receipts[key] = receipt

    def window(self, wid, index=0, *, uri=None, app="nemo", pid=None):
        self.state["windows"].append(native(wid, index, app=app, pid=pid))
        if app == "nemo":
            self.content[wid] = uri or f"file:///example/{wid}"

    def park(self):
        entry = session.prepare_park("Alpha", "token")
        session.close_workspace(entry, before_effect=self.before, record=self.record)
        return entry

    def restore(self, snapshot, **kwargs):
        return session.restore_workspace("Alpha", snapshot, "token", before_effect=self.before,
                                         record=self.record, **kwargs)

    def test_unknown_blocks_park_without_closing_anything(self):
        self.window(11)
        self.window(12, app="unknown-app")
        with self.assertRaisesRegex(CommandError, "recovery provider"):
            self.park()
        self.close.assert_not_called()

    def test_live_scope_close_cannot_replay_group_with_prior_escalation(self):
        self.window(11, pid=1200)
        self.window(12, pid=1200)
        entry = session.prepare_park("Alpha", "token")
        self.close_live(12)
        scope = force_scope(f"/user.slice/user@{os.getuid()}.service/app.slice/app-nemo-aaa.scope")
        receipts = {}
        for item, wid, method in (("window-1", 11, "scope-close"), ("window-2", 12, "scope-sigkill")):
            receipts[item] = {"action": "close", "state": "requested",
                              "epoch": entry["epoch"], "boot_id": entry["boot_id"],
                              "method": method, "force_scope": scope,
                              "witness": {"id": wid, "pid": 1200, "workspace": 0}}
        self.close.side_effect = CommandError("GNOME refused")
        with patch.object(session.time, "monotonic", side_effect=[0, switch.CLOSE_WAIT_SECONDS + 1]), \
                patch.object(session.lifecycle_force, "force_close") as escalation:
            # The regular provider reports the refusal; the forced recovery
            # path must still see and preserve both group proofs.
            with self.assertRaisesRegex(CommandError, "GNOME refused"):
                session.close_workspace(entry, before_effect=self.before, record=self.record, receipts=receipts)
            escalation.assert_not_called()
        self.assertEqual(self.receipts["window-1"]["method"], "scope-close")
        self.assertEqual(receipts["window-2"]["method"], "scope-sigkill")

    def test_regular_close_timeout_checks_prior_group_escalation(self):
        self.window(11, pid=1200)
        self.window(12, pid=1200)
        entry = session.prepare_park("Alpha", "token")
        self.close_live(12)
        scope = force_scope(f"/user.slice/user@{os.getuid()}.service/app.slice/app-nemo-aaa.scope")
        receipts = {}
        for item, wid, method in (("window-1", 11, "scope-close"), ("window-2", 12, "scope-sigkill")):
            receipts[item] = {"action": "close", "state": "requested",
                              "epoch": entry["epoch"], "boot_id": entry["boot_id"],
                              "method": method, "force_scope": scope,
                              "witness": {"id": wid, "pid": 1200, "workspace": 0}}
        self.close.side_effect = lambda *args, **kwargs: None
        with patch.object(session.time, "monotonic", side_effect=[0, switch.CLOSE_WAIT_SECONDS + 1]), \
                patch.object(session.lifecycle_force, "force_close") as escalation:
            with self.assertRaisesRegex(CommandError, "cannot be reauthorized"):
                session.close_workspace(entry, before_effect=self.before, record=self.record, receipts=receipts)
            escalation.assert_not_called()

    def test_known_window_without_recipe_is_refused(self):
        self.state["windows"].append(native(11))
        with self.assertRaisesRegex(CommandError, "archive it"):
            session.capture_workspace("Alpha")
        self.close.assert_not_called()

    def test_independent_capture_uses_one_provider_pass(self):
        self.window(11)
        self.window(22, 1)
        recipes, errors = session.capture_workspaces(NAMES)
        self.assertEqual(errors, {})
        self.assertEqual(self.capture.call_count, 1)
        self.assertEqual(switch._native_ids(recipes["Alpha"]), [11])
        self.assertEqual(switch._native_ids(recipes["Beta"]), [22])
        self.content.pop(11)
        recipes, errors = session.capture_workspaces(NAMES)
        # The caller decides whether a recipe may be saved without the window.
        self.assertEqual(errors, {})
        self.assertEqual(switch._native_ids(recipes["Alpha"]), [])
        self.assertEqual(recipes["Alpha"]["_unsaved_windows"], [11])
        self.assertNotIn("_unsaved_windows", recipes["Beta"])

    def test_combined_provider_error_retries_each_affected_workspace_independently(self):
        self.window(11)
        self.window(22, 1)

        def capture(**kwargs):
            result = self.capture_live(**kwargs)
            if 11 in kwargs["native_window_ids"]:
                result["capture_errors"] = {"file_manager": ["unverified window geometry"]}
            return result

        self.capture.side_effect = capture
        recipes, errors = session.capture_workspaces(NAMES)
        self.assertEqual(set(recipes), {"Beta"})
        self.assertEqual(switch._native_ids(recipes["Beta"]), [22])
        self.assertIn("unverified window geometry", errors["Alpha"])
        self.assertEqual([call.kwargs["native_window_ids"] for call in self.capture.call_args_list],
                         [frozenset({11, 22}), frozenset({11}), frozenset({22})])

    def test_passive_checkpoint_keeps_browser_capture_read_only_during_scoped_retry(self):
        self.window(11, app="google-chrome")
        self.window(22, 1, app="google-chrome")

        def capture(**kwargs):
            self.assertTrue(kwargs["browsers_by_title"])
            self.assertTrue(kwargs["include_native_ids"])
            result = recipe()
            if 11 in kwargs["native_window_ids"]:
                result["capture_errors"] = {"browsers": ["unverified browser inventory"]}
            rows = [{"id": "window-2", "_native_id": 22, "_browser_window_id": 72,
                     "workspace": "Beta", "workspace_index": 1,
                     "monitor": {"index": 0, "connector": "HDMI-1"}, "geometry": FRAME, "state": "normal",
                     "type": "normal", "incognito": False, "groups": [],
                     "tabs": [{"url": "https://example.test/notes", "active": True, "pinned": False, "group": None}]}]
            result["browsers"] = {"google_chrome": {"available": True, "errors": [], "profiles": [
                {"profile": "Default", "app_id": "google-chrome", "windows": rows}]}}
            return result

        self.capture.side_effect = capture
        recipes, errors = session.capture_workspaces(NAMES, passive_browser=True)
        self.assertEqual(set(recipes), {"Beta"})
        self.assertIn("Alpha", errors)
        self.assertEqual([call.kwargs["native_window_ids"] for call in self.capture.call_args_list],
                         [frozenset({11, 22}), frozenset({11}), frozenset({22})])

    def test_independent_retry_rechecks_native_witnesses(self):
        self.window(11)
        self.window(22, 1)

        def capture(**kwargs):
            result = self.capture_live(**kwargs)
            if kwargs["native_window_ids"] == frozenset({11, 22}):
                result["capture_errors"] = {"file_manager": ["capture failed"]}
            if kwargs["native_window_ids"] == frozenset({22}):
                self.state["windows"][1]["pid"] = 999
            return result

        self.capture.side_effect = capture
        recipes, errors = session.capture_workspaces(NAMES)
        self.assertEqual(set(recipes), {"Alpha"})
        self.assertIn("windows or topology changed", errors["Beta"])

    def test_independent_retry_rechecks_previously_accepted_workspaces(self):
        self.window(11)
        self.window(22, 1)

        def capture(**kwargs):
            result = self.capture_live(**kwargs)
            ids = kwargs["native_window_ids"]
            if ids == frozenset({11, 22}):
                result["capture_errors"] = {"file_manager": ["capture failed"]}
            elif ids == frozenset({22}):
                self.state["windows"][0]["pid"] = 999
            return result

        self.capture.side_effect = capture
        recipes, errors = session.capture_workspaces(NAMES)
        self.assertEqual(set(recipes), {"Beta"})
        self.assertIn("windows or topology changed", errors["Alpha"])

    def test_checkpoint_publishes_healthy_scope_when_combined_provider_capture_fails(self):
        from workspace_state import lifecycle, lifecycle_store

        self.window(11)
        self.window(22, 1)
        alpha = lifecycle_store.Workspace("alpha", "Alpha")
        beta = lifecycle_store.Workspace("beta", "Beta")
        config = lifecycle_store.Configuration({"alpha": alpha, "beta": beta}, {}, {}, enabled=True)
        directory = self.enterContext(TemporaryDirectory())
        store = lifecycle_store.Store(Path(directory) / "lifecycle")
        controller = lifecycle.Controller(config, store)
        self.enterContext(patch.object(lifecycle, "_ending", return_value=None))
        self.enterContext(patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot"))
        self.enterContext(patch.object(lifecycle_store, "load_config", return_value=config))
        self.assertTrue(all(row["state"] == "verified" for row in controller.checkpoint(initialize=True).values()))
        old_alpha, old_beta = store.read(alpha), store.read(beta)
        self.content[22] = "file:///example/reviewed"

        def capture(**kwargs):
            result = self.capture_live(**kwargs)
            if 11 in kwargs["native_window_ids"]:
                result["capture_errors"] = {"file_manager": ["invalid provider frame"]}
            return result

        self.capture.side_effect = capture
        outcomes = controller.checkpoint()
        self.assertEqual(outcomes["alpha"]["state"], "failed")
        self.assertEqual(outcomes["beta"]["state"], "verified")
        current_alpha, current_beta = store.read(alpha), store.read(beta)
        self.assertEqual(current_alpha["checkpoint"], old_alpha["checkpoint"])
        self.assertEqual(current_alpha["observed"], "active")
        self.assertIn("invalid provider frame", current_alpha["checkpoint_attention"][0])
        self.assertNotEqual(current_beta["checkpoint"], old_beta["checkpoint"])
        self.assertEqual(store.recipe(beta, current_beta)["file_manager"]["windows"][0]["locations"],
                         ["file:///example/reviewed"])
        self.close.assert_not_called()

    def test_explicit_accept_closed_checkpoint_settles_a_partial_opening(self):
        from workspace_state import lifecycle, lifecycle_store

        self.window(11)
        alpha = lifecycle_store.Workspace("alpha", "Alpha")
        config = lifecycle_store.Configuration({"alpha": alpha}, {}, {}, enabled=True)
        store = lifecycle_store.Store(Path(self.enterContext(TemporaryDirectory())) / "lifecycle")
        controller = lifecycle.Controller(config, store)
        self.enterContext(patch.object(lifecycle, "_ending", return_value=None))
        self.enterContext(patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot"))
        self.enterContext(patch.object(lifecycle_store, "load_config", return_value=config))
        controller.checkpoint(initialize=True)
        self.content[11] = "file:///example/reviewed"

        def opening(state):
            current = store.read(alpha)
            store.write(alpha, dict(current, phase="opening", observed="partial", transition={"token": "fixture"},
                                    receipts={"window-1": {"action": "restore", "state": state,
                                                           "boot_id": "fixture-boot", "epoch": "current"}}))

        for state, kwargs in (("failed", {}), ("failed", {"accept_closed": True}),
                              ("requested", {"accept_closed": True, "workspace_id": "alpha"})):
            with self.subTest(state=state, **kwargs):
                opening(state)
                self.assertEqual(controller.checkpoint(**kwargs)["alpha"]["state"], "skipped")
                self.assertEqual(store.read(alpha)["phase"], "opening")
        opening("failed")
        self.assertEqual(controller.checkpoint(accept_closed=True, workspace_id="alpha")["alpha"]["state"], "verified")
        current = store.read(alpha)
        self.assertEqual((current["phase"], current["observed"], current["transition"], current["receipts"]),
                         ("idle", "active", None, {}))
        self.assertEqual(store.recipe(alpha, current)["file_manager"]["windows"][0]["locations"],
                         ["file:///example/reviewed"])
        self.close.assert_not_called()

    def test_accept_closed_settles_an_opening_that_followed_an_earlier_boot_parking(self):
        from workspace_state import lifecycle, lifecycle_store

        self.window(11)
        alpha = lifecycle_store.Workspace("alpha", "Alpha")
        config = lifecycle_store.Configuration({"alpha": alpha}, {}, {}, enabled=True)
        store = lifecycle_store.Store(Path(self.enterContext(TemporaryDirectory())) / "lifecycle")
        controller = lifecycle.Controller(config, store)
        self.enterContext(patch.object(lifecycle, "_ending", return_value=None))
        self.enterContext(patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot"))
        self.enterContext(patch.object(lifecycle_store, "load_config", return_value=config))
        controller.checkpoint(initialize=True)
        self.content[11] = "file:///example/reviewed"
        restore = {"action": "restore", "state": "failed", "boot_id": "fixture-boot", "epoch": "current"}
        closed = {"action": "close", "state": "verified", "boot_id": "earlier-boot"}

        def opening(receipts):
            current = store.read(alpha)
            store.write(alpha, dict(current, phase="opening", observed="partial", receipts=receipts, transition={
                "token": "fixture", "forced": True, "boot_id": "earlier-boot", "epoch": "earlier",
                "name": "Alpha", "originals": {}, "close_safe_apps": []}))

        # Unfinished or unattributable earlier effects, and an opening that has
        # not run in this boot, stay unsettled.
        for name, receipts in (
                ("earlier restore", {"window-1": restore, "window-0": dict(restore, state="verified", boot_id="earlier-boot")}),
                ("unverified earlier close", {"window-1": restore, "forced-window-7": dict(closed, state="requested")}),
                ("unknown boot", {"window-1": restore, "forced-window-7": dict(closed, boot_id=None)}),
                ("not run in this boot", {"forced-window-7": closed})):
            with self.subTest(name):
                opening(receipts)
                self.assertEqual(controller.checkpoint(accept_closed=True, workspace_id="alpha")["alpha"]["state"], "skipped")
                self.assertEqual(store.read(alpha)["phase"], "opening")
        opening({"window-1": restore, "forced-window-7": closed, "forced-unit": dict(closed, action="stop")})
        self.assertEqual(controller.checkpoint(accept_closed=True, workspace_id="alpha")["alpha"]["state"], "verified")
        current = store.read(alpha)
        self.assertEqual((current["phase"], current["observed"], current["transition"], current["receipts"]),
                         ("idle", "active", None, {}))
        self.assertEqual(store.recipe(alpha, current)["file_manager"]["windows"][0]["locations"],
                         ["file:///example/reviewed"])
        self.close.assert_not_called()

    def test_window_verified_this_epoch_stays_its_item_after_edits(self):
        # The missing first item is launched while the edited second one is still unclaimed.
        snapshot = recipe((12, 0, "file:///example/12"), (11, 0, "file:///example/11"))
        self.window(21, uri="file:///example/edited")
        verified = {"action": "restore", "state": "verified", "epoch": "current",
                    "witness": {"id": 21, "pid": 2100, "workspace": 0}}

        def effect(one, args):
            self.window(22, uri="file:///example/12")
            return {"file-manager": good_evidence(22)}

        with patch.object(cli, "_restore", side_effect=effect) as restore:
            with self.assertRaisesRegex(CommandError, "not accounted"):
                self.restore(snapshot)
            restore.assert_not_called()
            self.restore(snapshot, receipts={"window-2": verified})
            restore.assert_called_once()
        self.assertEqual(self.receipts["window-1"]["state"], "verified")
        self.assertEqual(self.receipts["window-2"]["witness"]["id"], 21)

    def test_close_preserves_slots_and_unrelated_window_of_same_process(self):
        self.window(11)
        self.window(22, 1, pid=1100)
        previous_slots = copy.deepcopy(self.state["workspaces"])

        def close(wid, **kwargs):
            self.assertEqual(self.receipts["window-1"]["state"], "requested")
            self.assertEqual(kwargs["pid"], 1100)
            self.close_live(wid)

        self.close.side_effect = close
        entry = self.park()
        self.assertEqual(self.state["workspaces"], previous_slots)
        self.assertEqual([w["id"] for w in self.state["windows"]], [22])
        self.assertEqual(switch._native_ids(entry["snapshot"]), [11])
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_close_partial_retry_never_repeats_closed_item(self):
        self.window(11)
        self.window(12)
        entry = session.prepare_park("Alpha", "token")

        def close(wid, **kwargs):
            if wid == 12:
                raise RuntimeError("close interrupted")
            self.close_live(wid)

        self.close.side_effect = close
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.assertEqual(self.receipts["window-1"]["state"], "verified")
        self.close.side_effect = self.close_live
        self.close.reset_mock()
        session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_called_once()
        self.assertEqual(self.close.call_args.args, (12,))

    def test_close_retry_accepts_named_slot_after_preceding_slot_removed(self):
        self.window(11, 1)
        entry = session.prepare_park("Beta", "token")
        self.assertEqual(entry["originals"]["11"]["workspace"], 1)
        self.state["workspaces"].pop(0)
        self.state["workspaces"][0]["index"] = 0
        self.state["windows"][0].update(workspace=0, pid=9999)
        with self.assertRaisesRegex(CommandError, "changed or newly"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()
        self.state["windows"][0]["pid"] = 1100
        session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_called_once_with(11, workspace=0, name="Beta", pid=1100, epoch="current")
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_close_retry_refuses_original_at_old_index_in_another_workspace(self):
        self.window(11, 1)
        entry = session.prepare_park("Beta", "token")
        self.state["workspaces"][0]["name"] = "Beta"
        self.state["workspaces"][1]["name"] = "Alpha"
        with self.assertRaisesRegex(CommandError, "moved elsewhere"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()

    def test_close_rechecks_current_slot_during_attempt(self):
        self.window(11, 1)
        entry = session.prepare_park("Beta", "token")

        def shift_slot(_item, **_kwargs):
            self.state["workspaces"].pop(0)
            self.state["workspaces"][0]["index"] = 0
            self.state["windows"][0]["workspace"] = 0

        with patch("workspace_state.file_manager.verify_switch_close", side_effect=shift_slot):
            with self.assertRaisesRegex(CommandError, "index changed during close"):
                session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()
        # A new attempt observes the new index and re-verifies the native window.
        session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_called_once_with(11, workspace=0, name="Beta", pid=1100, epoch="current")

    def test_new_window_or_new_epoch_never_authorizes_close(self):
        self.window(11)
        entry = session.prepare_park("Alpha", "token")
        self.window(12)
        with self.assertRaisesRegex(CommandError, "changed or newly"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.state["windows"].pop()
        self.state["enable_epoch"] = "new"
        with self.assertRaisesRegex(CommandError, "epoch"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()

    def test_content_change_after_park_checkpoint_refuses_close(self):
        self.window(11)
        entry = session.prepare_park("Alpha", "token")
        self.content[11] = "file:///example/changed"
        with self.assertRaisesRegex(CommandError, "changed"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()

    def test_restore_missing_monitor_does_not_launch(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        self.state["monitors"] = [{"index": 0, "identity": {"connector": "Other"}, "primary": True}]
        with patch.object(cli, "_restore") as restore:
            with self.assertRaisesRegex(CommandError, "display is not connected"):
                self.restore(snapshot)
            restore.assert_not_called()

    def test_imported_recipe_gets_stable_synthetic_occurrence_and_verified_receipt(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        snapshot["file_manager"]["windows"][0].pop("_native_id")

        def restore(one, args):
            self.assertTrue(args.lifecycle)
            self.assertEqual(args.switch_token, "token")
            self.assertEqual(switch._native_ids(one), [-1])
            self.assertEqual(self.receipts["window-1"]["state"], "requested")
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        with patch.object(cli, "_restore", side_effect=restore) as effect:
            self.restore(snapshot)
            self.assertEqual(self.receipts["window-1"]["state"], "verified")
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            effect.assert_called_once()

    def test_scoped_discord_tray_eligibility_uses_the_full_window_inventory(self):
        snapshot = recipe()
        records = {app.id: {"running": False, "mode": "stopped", "windows": []} for app in social_apps.APPS}
        snapshot["social_apps"] = records
        selected = {"_native_id": 11, "workspace": 0, "workspace_name": "Alpha", "monitor": 0,
                    "monitor_identity": MONITOR["identity"], "state": "normal",
                    "geometry": FRAME, "geometry_relative": FRAME}
        records["discord"] = {"running": True, "mode": "windowed", "windows": [selected]}
        with patch.object(cli, "_restore", return_value={"social-apps": good_evidence(21)}) as restore:
            for count in (1, 2):
                with self.subTest(count=count):
                    if count == 2:
                        records["discord"]["windows"].append({**selected, "_native_id": 12})
                    session._restore_item(snapshot, "Alpha", selected, ("desktop app", "discord"),
                                          token="token", shell=self.state, excluded=set(), before_effect=self.before)
                    scoped, args = restore.call_args.args
                    self.assertEqual(len(scoped["social_apps"]["discord"]["windows"]), 1)
                    self.assertEqual(args.allow_discord_tray, count == 1)
            slack = {**selected, "_native_id": 13}
            records["slack"] = {"running": True, "mode": "windowed", "windows": [slack]}
            session._restore_item(snapshot, "Alpha", slack, ("desktop app", "slack"),
                                  token="token", shell=self.state, excluded=set(), before_effect=self.before)
            self.assertTrue(restore.call_args.args[1].allow_discord_tray)

    def test_failed_provider_attempt_is_retained_and_not_relaunched_blindly(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        with patch.object(cli, "_restore", side_effect=RuntimeError("failed provider")) as restore:
            with self.assertRaisesRegex(RuntimeError, "failed provider"):
                self.restore(snapshot)
            self.assertEqual(self.receipts["window-1"]["state"], "failed")
            with self.assertRaisesRegex(CommandError, "unresolved"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            restore.assert_called_once()

    def chrome_resume_fixture(self):
        saved = {"id": "window-3", "_native_id": 11, "workspace": "Alpha", "workspace_index": 0,
                 "monitor": {"index": 0, "connector": "HDMI-1"}, "geometry": FRAME, "state": "normal",
                 "type": "normal", "incognito": False, "groups": [],
                 "tabs": [{"url": "https://example.test/notes", "active": True, "pinned": False, "group": None}]}
        snapshot = recipe()
        profile = {"profile": "Default", "app_id": "google-chrome", "windows": [saved]}
        snapshot["browsers"] = {"google_chrome": {"available": True, "profiles": [profile], "errors": []}}
        self.window(21, 1, app="google-chrome", pid=4321)
        self.window(22, 1, app="google-chrome", pid=4321)
        inherited = {"action": "restore", "state": "failed", "epoch": "current", "boot_id": "fixture-boot",
                     "evidence": [{"provider": "chrome", "identity": {"state": "failed"}}]}
        self.receipts = {"window-1": copy.deepcopy(inherited)}
        self.enterContext(patch.object(session.operations, "boot_id", return_value="fixture-boot"))

        def observe(name, before_effect):
            live = recipe()
            if self.state["windows"][0]["workspace"] == 0:
                item = {**saved, "_native_id": 21, "_browser_window_id": 71}
                live["browsers"] = {"google_chrome": {"available": True, "errors": [],
                                    "profiles": [{**profile, "windows": [item]}]}}
            return copy.deepcopy(self.state), live, list(switch._window_recipes(live))

        self.enterContext(patch.object(session, "_observe", side_effect=observe))
        return snapshot, inherited

    def test_chrome_companion_timeout_before_restore_is_retryable(self):
        snapshot, _ = self.chrome_resume_fixture()
        self.receipts.clear()
        message = "Chrome companion did not connect for profile(s): Default"
        with (patch.object(cli, "ensure_browser_profiles",
                           side_effect=session.browser.BrowserUnavailable(message)) as ensure,
              patch.object(cli, "restore_browser") as restore,
              patch.object(cli, "stale_recipe_message", return_value="advisory")):
            for _ in range(2):
                with self.assertRaises(ProviderEffectNotStarted) as failure:
                    self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
                self.assertEqual(str(failure.exception), message)
                self.assertEqual(self.receipts["window-1"]["state"], "not_started")
            self.assertEqual(ensure.call_count, 2)
            restore.assert_not_called()

    def test_chrome_failure_after_window_request_remains_unresolved(self):
        snapshot, _ = self.chrome_resume_fixture()
        self.receipts.clear()
        message = "Chrome companion did not connect for profile(s): Default"
        with (patch.object(cli, "ensure_browser_profiles"),
              patch.object(cli, "connected_profiles", return_value=["Default"]),
              patch.object(cli, "browser_companion_info", return_value={
                  "protocol_version": cli.BROWSER_PROTOCOL_VERSION,
                  "capabilities": list(cli.BROWSER_REQUIRED_CAPABILITIES)}),
              patch.object(cli, "restore_browser",
                           side_effect=session.browser.BrowserUnavailable(message)) as restore,
              patch.object(session.browser, "workspace_resume_status",
                           side_effect=session.browser.BrowserUnavailable("missing claim"))):
            with self.assertRaises(ProviderRestoreError) as failure:
                self.restore(snapshot)
            self.assertNotIsInstance(failure.exception, ProviderEffectNotStarted)
            self.assertEqual(self.receipts["window-1"]["state"], "failed")
            with self.assertRaisesRegex(session.browser.BrowserUnavailable, "missing claim"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            restore.assert_called_once()

    def test_cold_chrome_bootstrap_is_disposed_before_strict_lifecycle_observation(self):
        snapshot, _ = self.chrome_resume_fixture()
        self.receipts.clear()
        self.state["windows"] = []
        profile = snapshot["browsers"]["google_chrome"]["profiles"][0]
        saved = profile["windows"][0]
        blank = session.browser.BrowserBootstrap("Default", "Default", "a" * 32, "about:blank#wsctl-bootstrap-" + "a" * 32,
                                                70, 50, 20, 4321, 0, "current")
        verified = PhaseEvidence(EvidenceState.VERIFIED)
        phases = []

        def observe(name, before_effect):
            phases.append([window["id"] for window in self.state["windows"]])
            live = recipe()
            rows = [{**saved, "_native_id": window["id"], "_browser_window_id": 71}
                    for window in self.state["windows"] if window["id"] == 21]
            for window in self.state["windows"]:
                if window["id"] == 20:
                    rows.append({**saved, "id": "blank", "_native_id": 20, "_browser_window_id": 70,
                                 "tabs": [{"url": blank.url, "active": True, "pinned": False, "group": None}]})
            if rows:
                live["browsers"] = {"google_chrome": {"available": True, "errors": [],
                                    "profiles": [{**profile, "windows": rows}]}}
            return copy.deepcopy(self.state), live, list(switch._window_recipes(live))

        def bootstrap(chrome, *, authority_guard):
            self.assertIs(authority_guard, self.before)
            self.assertEqual(self.receipts["window-1"]["state"], "requested")
            self.window(20, 0, app="google-chrome", pid=4321)
            return blank

        def restore(chrome, **options):
            self.assertIs(options["authority_guard"], self.before)
            self.assertEqual([window["id"] for window in self.state["windows"]], [20])
            self.window(21, 0, app="google-chrome", pid=4321)
            return [session.browser.BrowserRestoreResult("restored", True, ProviderItemResult(
                "chrome", "Default/window-3", verified, verified, verified))]

        def dispose(bootstrap, window, token, *, authority_guard):
            self.assertIs(authority_guard, self.before)
            self.assertEqual(bootstrap, blank)
            self.assertEqual(token, "token:Default:window-3")
            self.assertEqual([window["id"] for window in self.state["windows"]], [20, 21])
            self.close_live(20)

        with (patch.object(session, "_observe", side_effect=observe),
              patch.object(cli, "ensure_browser_profiles", side_effect=session.browser.BrowserProfileConnectionTimeout("timed out")),
              patch.object(cli, "bootstrap_browser_profile", side_effect=bootstrap),
              patch.object(cli, "connected_profiles", return_value=["Default"]),
              patch.object(cli, "browser_companion_info", return_value={"protocol_version": cli.BROWSER_PROTOCOL_VERSION,
                  "capabilities": list(cli.BROWSER_REQUIRED_CAPABILITIES | {"dispose_bootstrap_window"})}),
              patch.object(cli, "restore_browser", side_effect=restore),
              patch.object(cli, "dispose_browser_bootstrap", side_effect=dispose),
              patch.object(cli, "stale_recipe_message", return_value=None),
              patch.object(cli, "request_browser", return_value={"exists": True, "window_id": 71}),
              patch.object(session.browser, "dispose_stale_bootstraps", return_value=0) as stale,
              patch.object(session, "_clear_browser_marker")):
            self.restore(snapshot)
        stale.assert_called_once_with("Default", self.before)
        # The unchanged desktop before the first item reuses the initial capture.
        self.assertEqual(phases, [[], [21], [21]])
        self.assertEqual(self.receipts["window-1"]["state"], "verified")
        self.assertEqual(self.receipts["window-1"]["witness"]["id"], 21)

    def test_failed_chrome_placement_resumes_only_the_verified_claim_without_launching(self):
        snapshot, inherited = self.chrome_resume_fixture()
        neighbor = copy.deepcopy(self.state["windows"][1])
        verified = PhaseEvidence(EvidenceState.VERIFIED)

        def resume(**options):
            self.assertEqual(options["expected_window_id"], 71)
            self.assertEqual(options["profile"], "Default")
            self.assertEqual(options["restore_token"], "token:Default:window-3")
            self.assertEqual(options["placement"]["workspace"], 0)
            self.assertEqual(self.receipts["window-1"], inherited)
            self.state["windows"][0]["workspace"] = 0
            return ProviderItemResult("chrome", "Default/window-3", verified, verified, verified, reused=True)

        with (patch.object(session.browser, "workspace_resume_status", return_value={"exists": True, "window_id": 71}) as status,
              patch.object(session.browser, "resume_workspace_placement", side_effect=resume) as effect,
              patch.object(session, "_clear_browser_marker") as clear,
              patch.object(cli, "_restore") as launch):
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            launch.assert_not_called()
            effect.assert_called_once()
            self.assertEqual(status.call_args.kwargs["expected_window_id"], 71)
            self.assertEqual(self.state["windows"][1], neighbor)
            self.assertEqual(self.receipts["window-1"]["state"], "verified")
            self.assertEqual(self.receipts["window-1"]["witness"]["id"], 21)
            clear.assert_called_once()
            self.assertEqual(clear.call_args.kwargs["browser_id"], 71)

    def test_redirected_workspace_resumes_only_exact_native_claim(self):
        snapshot, inherited = self.chrome_resume_fixture()
        source = snapshot["browsers"]["google_chrome"]["profiles"][0]
        saved = source["windows"][0]
        original = saved["tabs"][0]["url"]
        redirects = [(0, original, "https://example.test/")]
        status = {"exists": True, "window_id": 71, "created": True, "urls_restored": True, "group_warnings": [], "url_redirects": [
            {"index": 0, "saved": original, "found": "https://example.test/"}]}
        verified = PhaseEvidence(EvidenceState.VERIFIED)

        def observe(name, before_effect):
            live = recipe()
            if self.state["windows"][0]["workspace"] == 0:
                item = copy.deepcopy(saved)
                item.update(_native_id=21, _browser_window_id=71)
                item["tabs"][0]["url"] = "https://example.test/"
                live["browsers"] = {"google_chrome": {"available": True, "errors": [],
                                    "profiles": [{**source, "windows": [item]}]}}
            return copy.deepcopy(self.state), live, list(switch._window_recipes(live))

        def resume(**options):
            self.assertEqual(options["expected_window_id"], 71)
            self.state["windows"][0]["workspace"] = 0
            return ProviderItemResult("chrome", "Default/window-3", verified, verified, verified, reused=True,
                                      chrome_redirects=tuple(redirects), chrome_window_id=71)

        with (patch.object(session, "_observe", side_effect=observe),
              patch.object(session.browser, "workspace_resume_status", return_value=status),
              patch.object(cli, "request_browser", return_value=status) as status_read,
              patch.object(session.browser, "resume_workspace_placement", side_effect=resume),
              patch.object(session, "_clear_browser_marker"),
              patch.object(cli, "_restore") as launch):
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            launch.assert_not_called()
            self.assertEqual(self.receipts["window-1"]["evidence"]["chrome_redirects"], [list(redirects[0])])
            self.assertEqual(saved["tabs"][0]["url"], original)
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            launch.assert_not_called()
            status_read.return_value = {**status, "url_redirects": [], "urls_restored": False}
            with self.assertRaisesRegex(CommandError, "redirect evidence changed"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            launch.assert_not_called()

    def test_failed_chrome_claim_refusal_preserves_the_existing_journal_and_window(self):
        snapshot, inherited = self.chrome_resume_fixture()
        before = copy.deepcopy(self.state)
        with (patch.object(session.browser, "workspace_resume_status", side_effect=session.browser.BrowserUnavailable("missing claim")),
              patch.object(session.browser, "resume_workspace_placement") as effect,
              patch.object(cli, "_restore") as launch):
            with self.assertRaisesRegex(session.browser.BrowserUnavailable, "missing claim"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            effect.assert_not_called()
            launch.assert_not_called()
            self.assertEqual(self.receipts, {"window-1": inherited})
            self.assertEqual(self.state, before)

    def test_failed_chrome_claim_does_not_move_into_an_unclaimed_identical_window(self):
        snapshot, inherited = self.chrome_resume_fixture()
        self.window(23, 0, app="google-chrome", pid=4321)
        live = copy.deepcopy(snapshot)
        live["browsers"]["google_chrome"]["profiles"][0]["windows"][0].update(
            _native_id=23, _browser_window_id=72)
        before = copy.deepcopy(self.state)
        with (patch.object(session, "_observe", return_value=(self.state, live, list(switch._window_recipes(live)))),
              patch.object(cli, "request_browser", return_value={"exists": True, "window_id": 71}),
              patch.object(session.browser, "workspace_resume_status", return_value={"window_id": 71}),
              patch.object(session.browser, "resume_workspace_placement") as effect,
              patch.object(cli, "_restore") as launch):
            with self.assertRaisesRegex(CommandError, "conflicts with its existing restore claim"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            effect.assert_not_called()
            launch.assert_not_called()
            self.assertEqual(self.receipts, {"window-1": inherited})
            self.assertEqual(self.state, before)

    def test_failed_chrome_receipt_can_adopt_verified_local_window_with_removed_marker(self):
        snapshot, inherited = self.chrome_resume_fixture()
        self.state["windows"][0]["workspace"] = 0
        before = copy.deepcopy(self.state)
        with (patch.object(cli, "request_browser", return_value={"exists": False}) as status,
              patch.object(session.browser, "resume_workspace_placement") as effect,
              patch.object(session.browser, "workspace_resume_status") as strict,
              patch.object(session, "_clear_browser_marker") as clear,
              patch.object(cli, "_restore") as launch):
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            effect.assert_not_called()
            strict.assert_not_called()
            launch.assert_not_called()
            status.assert_called_once()
            clear.assert_called_once()
            self.assertEqual(self.receipts["window-1"]["witness"]["id"], 21)
            self.assertEqual(self.state, before)

    def test_failed_chrome_claim_from_unverified_epoch_cannot_resume(self):
        snapshot, inherited = self.chrome_resume_fixture()
        inherited["epoch"] = "other"
        self.receipts = {"window-1": inherited}
        with (patch.object(session.browser, "workspace_resume_status") as status,
              patch.object(session.browser, "resume_workspace_placement") as effect,
              patch.object(cli, "_restore") as launch):
            with self.assertRaisesRegex(CommandError, "unverified compositor session"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            status.assert_not_called()
            effect.assert_not_called()
            launch.assert_not_called()

    def test_unfinished_editor_uses_resume_only_and_retains_the_previous_receipt_on_failure(self):
        from test_vscode import project, record

        saved = {**project(), "_native_id": 11,
                 "placement": recipe((11, 0, "file:///example"))["file_manager"]["windows"][0]["placement"]}
        snapshot = recipe()
        snapshot["vscode"] = record(saved)
        self.window(21, 1, app="code")
        inherited = {"action": "restore", "state": "failed", "epoch": "current", "boot_id": "fixture-boot",
                     "evidence": [{"provider": "vscode", "placement": {"state": "waiting", "request_id": "native-handoff:previous"}}]}
        self.receipts = {"window-1": copy.deepcopy(inherited)}
        self.enterContext(patch.object(session.operations, "boot_id", return_value="fixture-boot"))

        def observe(name, before_effect):
            current = self.state["windows"][0]
            live = recipe()
            if current["workspace"] == 0:
                live["vscode"] = record({**saved, "_native_id": 21, "_vscode_instance": "exact"})
            return copy.deepcopy(self.state), live, list(switch._window_recipes(live))

        def resume(_one, args):
            self.assertTrue(args.vscode_resume_only)
            self.assertEqual(args.vscode_resume_epoch, "current")
            self.assertEqual(args.vscode_previous_handoff, "native-handoff:next")
            self.assertEqual(args.switch_token, "token")
            self.assertEqual(self.receipts["window-1"]["evidence"], inherited["evidence"])
            self.state["windows"][0]["workspace"] = 0
            return {"vscode": good_evidence(21)}

        with patch.object(session, "_observe", side_effect=observe), \
                patch.object(cli, "_restore", side_effect=ProviderEffectNotStarted("still waiting")) as restore:
            with self.assertRaisesRegex(CommandError, "still waiting"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            self.assertTrue(restore.call_args.args[1].vscode_resume_only)
            self.assertEqual(self.receipts, {"window-1": inherited})
            # Even if the local frame/content now looks identical, the
            # provider must resolve its existing ownership and handoff first.
            self.state["windows"][0]["workspace"] = 0
            with self.assertRaisesRegex(CommandError, "still waiting"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            self.assertEqual(self.receipts, {"window-1": inherited})
            self.state["windows"][0]["workspace"] = 1
            pending = ProviderItemResult("vscode", "1", placement=PhaseEvidence(
                EvidenceState.WAITING, "repair pending", True, "native-handoff:next"))
            restore.side_effect = ProviderRestoreError("new request pending", [pending])
            with self.assertRaisesRegex(CommandError, "new request pending"):
                self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            self.assertEqual(restore.call_args.args[1].vscode_previous_handoff, "native-handoff:previous")
            self.assertEqual(self.receipts["window-1"]["evidence"], inherited["evidence"])
            self.assertEqual(self.receipts["window-1"]["resume_evidence"], [pending.to_dict()])
            restore.side_effect = resume
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            self.assertEqual(restore.call_count, 4)
            self.assertEqual(self.receipts["window-1"]["state"], "verified")
            self.assertEqual(self.receipts["window-1"]["witness"]["id"], 21)

    def test_marker_bearing_editor_can_be_observed_only_while_resuming_its_own_receipt(self):
        from test_vscode import project, record
        from test_vscode_native_restore import live_window
        from workspace_state import vscode

        placement = recipe((11, 0, "file:///example"))["file_manager"]["windows"][0]["placement"]
        saved = {**project(kind="workspace", workspace_file="file:///example/project.code-workspace"),
                 "_native_id": 11, "placement": placement,
                 "editor_uris": ["file:///example/text.md"], "_text_editor_uris": ["file:///example/text.md"]}
        snapshot = recipe()
        snapshot["vscode"] = record(saved)
        self.window(21, app="code")
        self.state["windows"][0].update(geometry_relative=FRAME)
        marker, _ = vscode._marker_for("token", 11)
        current = live_window(saved, "exact-instance", 21, texts=[], markers=[marker])
        current["shell"] = self.state["windows"][0]
        self.receipts = {"window-1": {"action": "restore", "state": "requested", "epoch": "current",
                                       "boot_id": "fixture-boot"}}
        self.enterContext(patch.object(session.operations, "boot_id", return_value="fixture-boot"))

        def capture(**kwargs):
            live = recipe()
            live["vscode"] = vscode.capture_vscode(self.state, include_native_ids=True,
                                                    native_window_ids=kwargs["native_window_ids"])
            return live

        self.capture.side_effect = capture
        def resume(_snapshot, args):
            self.assertTrue(args.vscode_resume_only)
            current["workspace_launch_markers"] = []
            current["editor_uris"] = current["text_editor_uris"] = saved["editor_uris"]
            return {"vscode": good_evidence(21)}

        with TemporaryDirectory() as directory, \
                patch.object(vscode, "_marker_directory", return_value=Path(directory)), \
                patch.object(vscode._LiveWindows, "get", return_value=[current]), \
                patch.object(vscode, "_verify_native_image"), \
                patch.object(cli, "_restore", side_effect=resume) as restore:
            with self.assertRaisesRegex(CommandError, "restoration is still in progress"):
                session.capture_workspace("Alpha")
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            restore.assert_called_once()
            self.assertEqual(self.receipts["window-1"]["state"], "verified")
            self.assertEqual(self.receipts["window-1"]["witness"]["id"], 21)

    def test_unresolved_editor_cannot_adopt_local_match_after_unverified_epoch_change(self):
        from test_vscode import project, record
        placement = recipe((11, 0, "file:///example"))["file_manager"]["windows"][0]["placement"]
        saved = {**project(), "_native_id": 11, "placement": placement}
        snapshot = recipe()
        snapshot["vscode"] = record(saved)
        self.window(21, app="code")
        live = recipe()
        live["vscode"] = record({**saved, "_native_id": 21, "_vscode_instance": "local"})
        self.enterContext(patch.object(session.operations, "boot_id", return_value="fixture-boot"))
        with patch.object(session, "_observe", return_value=(self.state, live, list(switch._window_recipes(live)))), \
                patch.object(cli, "_restore") as restore:
            for boot, epoch in (("fixture-boot", "previous-epoch"), (None, "previous-epoch"), ("", "current")):
                with self.subTest(boot=boot, epoch=epoch):
                    self.receipts = {"window-1": {"action": "restore", "state": "failed", "epoch": epoch, "boot_id": boot}}
                    before = copy.deepcopy(self.receipts)
                    with self.assertRaisesRegex(CommandError, "unverified compositor session"):
                        self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
                    self.assertEqual(self.receipts, before)
            restore.assert_not_called()

    def test_real_editor_preflight_refusal_keeps_controller_retryable(self):
        from test_vscode import project, record
        from workspace_state import lifecycle, lifecycle_store, vscode
        placement = recipe((11, 0, "file:///example"))["file_manager"]["windows"][0]["placement"]
        snapshot = recipe()
        snapshot["vscode"] = record({**project(), "_native_id": 11, "placement": placement})
        alpha = lifecycle_store.Workspace("alpha", "Alpha")
        config = lifecycle_store.Configuration({"alpha": alpha}, {}, {}, enabled=True)
        with TemporaryDirectory() as directory:
            store = lifecycle_store.Store(Path(directory) / "lifecycle")
            controller = lifecycle.Controller(config, store)
            state = lifecycle_store.initial_state(alpha, desired="parked")
            state.update(observed="parked", observation={"boot_id": "fixture-boot", "epoch": "current"})
            parked = store.publish(alpha, state, snapshot)
            with patch.object(lifecycle, "_ending", return_value=None), \
                    patch.object(lifecycle_store, "load_config", return_value=config), \
                    patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot"), \
                    patch.object(vscode, "_marker_directory", return_value=Path(directory)), \
                    patch.object(vscode, "_target", return_value=placement), \
                    patch.object(vscode, "_wait_for_live_windows", return_value=[]), \
                    patch.object(vscode, "_verify_profile", side_effect=CommandError("missing saved profile")) as profile, \
                    patch.object(vscode, "launch_graphical_service") as launch:
                for _ in range(2):
                    with self.assertRaisesRegex(ProviderEffectNotStarted, "missing saved profile"):
                        controller.set("alpha", "active")
                    failed = store.read(alpha)
                    self.assertEqual(failed["checkpoint"], parked["checkpoint"])
                    self.assertEqual(failed["receipts"]["window-1"]["state"], "not_started")
                self.assertEqual(profile.call_count, 2)
                launch.assert_not_called()
                self.assertEqual(controller.set("alpha", "parked")["observed"], "parked")
                self.assertEqual(store.read(alpha)["checkpoint"], parked["checkpoint"])

    @contextlib.contextmanager
    def other_effect(self):
        """Another workspace's provider effect in flight while this workspace is active."""
        entered, done = threading.Event(), threading.Event()

        def run():
            with session._effect():
                entered.set()
                done.wait(5)

        self.state["active_workspace"] = 0
        thread = threading.Thread(target=run)
        thread.start()
        entered.wait(5)
        try:
            yield
        finally:
            done.set()
            thread.join(5)

    def test_window_passing_through_is_awaited_before_any_receipt(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        self.window(31, uri="file:///example/elsewhere")  # Another workspace's new window, not yet moved.
        pauses = []

        def moved(seconds):
            pauses.append(seconds)
            if len(pauses) == 3:
                self.state["windows"] = [window for window in self.state["windows"] if window["id"] != 31]

        def effect(one, args):
            self.assertEqual(self.receipts["window-1"]["state"], "requested")
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        with self.other_effect(), patch.object(cli, "_restore", side_effect=effect) as restore, \
                patch.object(session.time, "sleep", side_effect=moved):
            self.restore(snapshot)
        restore.assert_called_once()
        self.assertEqual(len(pauses), 3)
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_unaccounted_window_is_refused_after_one_look_without_transit(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        self.window(31, uri="file:///example/elsewhere")  # Nothing else is launching: the user's window.
        with patch.object(cli, "_restore") as restore, patch.object(session.time, "sleep") as sleep:
            with self.assertRaisesRegex(CommandError, "not accounted for"):
                self.restore(snapshot)
        restore.assert_not_called()
        sleep.assert_called_once()
        self.assertEqual(self.receipts, {})

    def test_another_applications_window_neither_blocks_a_launch_nor_goes_unreported(self):
        apps = social_apps.APPS
        self.apps.return_value = list(apps)
        self.enterContext(patch.object(social_apps, "configured_apps", return_value=apps))
        self.enterContext(patch.object(social_apps, "running_apps", return_value=set()))
        snapshot = recipe((11, 0, "file:///example/11"))
        self.window(31, app="slack")
        self.state["windows"][0].update(geometry_relative=FRAME)
        self.state["other_windows"] = []

        def capture(**kwargs):
            captured = self.capture_live(**kwargs)
            captured["social_apps"] = social_apps.capture_social_apps(
                self.state, include_native_ids=True, native_window_ids=kwargs["native_window_ids"])
            return captured

        def effect(one, args):
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        self.capture.side_effect = capture
        notices = []
        with patch.object(cli, "_restore", side_effect=effect) as restore:
            self.restore(snapshot, notice=notices.append)
        restore.assert_called_once()
        self.assertEqual(self.receipts["window-1"]["state"], "verified")
        self.assertEqual(notices, ['Not part of the saved workspace; left open: window "slack"'])
        self.assertEqual([window["id"] for window in self.state["windows"]], [31, 21])

    def test_final_verification_waits_only_for_an_extra_window_to_leave(self):
        snapshot = recipe((11, 0, "file:///example/11"))

        def effect(one, args):
            self.window(21, uri="file:///example/11")
            self.window(31, uri="file:///example/elsewhere")
            return {"file-manager": good_evidence(21)}

        def moved(_seconds):
            self.state["windows"] = [window for window in self.state["windows"] if window["id"] != 31]

        with patch.object(cli, "_restore", side_effect=effect):
            with self.assertRaisesRegex(CommandError, "unmatched or missing"):
                self.restore(snapshot)  # Nothing else is launching: the extra window stays.
        self.state["windows"] = []
        self.receipts.clear()
        with self.other_effect(), patch.object(cli, "_restore", side_effect=effect), \
                patch.object(session.time, "sleep", side_effect=moved) as sleep:
            self.restore(snapshot)
        sleep.assert_called_once()
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_observation_failure_after_a_verified_effect_blocks_no_provider(self):
        snapshot = recipe((11, 0, "file:///example/11"), (12, 0, "file:///example/12"))
        failing = []

        def capture(**kwargs):
            if failing:
                failing.clear()
                raise switch.SwitchBlocked(["synthetic capture refusal"])
            return self.capture_live(**kwargs)

        def effect(one, args):
            wid = switch._native_ids(one)[0] + 10
            self.window(wid, uri=f"file:///example/{wid - 10}")
            if wid == 21:
                failing.append(True)
            return {"file-manager": good_evidence(wid)}

        self.capture.side_effect = capture
        with patch.object(cli, "_restore", side_effect=effect) as restore:
            with self.assertRaisesRegex(CommandError, "synthetic capture refusal"):
                self.restore(snapshot)
        self.assertEqual(restore.call_count, 2)
        self.assertEqual({key: value["state"] for key, value in self.receipts.items()},
                         {"window-1": "failed", "window-2": "verified"})

    def test_concurrent_workspaces_restore_one_window_per_provider_lane(self):
        lock, entered, second = threading.Lock(), threading.Event(), threading.Event()
        active, peak, errors = [0], [0], []

        def effect(one, args):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                first = not entered.is_set()
                entered.set()
            if first:
                second.wait(.5)  # Without a shared lane the other effect starts now.
            else:
                second.set()
            wid = 21 if args.workspace == "Alpha" else 22
            with lock:
                self.window(wid, NAMES.index(args.workspace), uri=f"file:///example/{wid - 10}")
                active[0] -= 1
            return {"file-manager": good_evidence(wid)}

        def run(name, wid, index):
            try:
                session.restore_workspace(name, recipe((wid, index, f"file:///example/{wid}")), "token",
                                          before_effect=self.before, record=self.record)
            except Exception as error:  # noqa: BLE001 - reported by the assertion below.
                errors.append(error)

        jobs = [threading.Thread(target=run, args=job) for job in (("Alpha", 11, 0), ("Beta", 12, 1))]
        with patch.object(cli, "_restore", side_effect=effect) as restore:
            for job in jobs:
                job.start()
            for job in jobs:
                job.join(10)
        self.assertEqual((errors, restore.call_count, peak[0]), ([], 2, 1))

    def lanes_fixture(self, *, files=(11, 12)):
        """Two Files windows share one lane; Slack and Discord have their own."""
        apps = social_apps.APPS
        self.apps.return_value = list(apps)
        for name, options in (("configured_apps", {"return_value": apps}), ("running_apps", {"return_value": set()}),
                              ("desktop_id", {"return_value": "example.desktop"})):
            self.enterContext(patch.object(social_apps, name, **options))
        self.state["other_windows"] = []
        snapshot = recipe(*[(wid, 0, f"file:///example/{wid}") for wid in files])
        snapshot["social_apps"] = {app.id: {"running": False, "mode": "stopped", "windows": []} for app in apps}
        for wid, app in ((13, "slack"), (14, "discord")):
            snapshot["social_apps"][app] = {"running": True, "mode": "windowed", "windows": [
                {"_native_id": wid, "workspace": 0, "workspace_name": "Alpha", "monitor": 0,
                 "monitor_identity": MONITOR["identity"], "state": "normal",
                 "geometry": FRAME, "geometry_relative": FRAME}]}
        self.captured = []

        def capture(**kwargs):
            self.captured.append({window["app_id"] for window in self.state["windows"]
                                  if window["id"] in kwargs["native_window_ids"]})
            result = self.capture_live(**kwargs)
            result["social_apps"] = social_apps.capture_social_apps(
                self.state, include_native_ids=True, native_window_ids=kwargs["native_window_ids"])
            return result

        self.capture.side_effect = capture
        return snapshot

    def lane_effect(self, one, args):
        """Open the one requested window as its provider would."""
        wid = switch._native_ids(one)[0] + 10
        if args.category == "file-manager":
            self.window(wid, uri=f"file:///example/{wid - 10}")
            return {"file-manager": good_evidence(wid)}
        app = "slack" if wid == 23 else "discord"
        self.window(wid, app=app)
        self.state["windows"][-1].update(geometry_relative=FRAME)
        verified = PhaseEvidence(EvidenceState.VERIFIED)
        return {"social-apps": ProviderCount(1, [ProviderItemResult(
            "desktop app", app, verified, verified, verified, native_window_id=wid)])}

    def test_provider_groups_of_one_workspace_overlap_and_one_lane_stays_serial(self):
        snapshot = self.lanes_fixture()
        lock, together = threading.Lock(), threading.Barrier(3)
        running, started, overlaps = [], [], []

        def effect(one, args):
            wid = switch._native_ids(one)[0]
            lane = args.category if args.category == "file-manager" else wid
            with lock:
                overlaps.append(lane in running)
                running.append(lane)
                started.append(wid)
            try:
                if wid != 12:
                    together.wait(5)  # One window of every lane is open at once.
                with lock:
                    return self.lane_effect(one, args)
            finally:
                with lock:
                    running.remove(lane)

        with patch.object(cli, "_restore", side_effect=effect):
            self.restore(snapshot)
        self.assertEqual((overlaps, sorted(started[:3]), started[3]), ([False] * 4, [11, 13, 14], 12))
        self.assertEqual({row["state"] for row in self.receipts.values()}, {"verified"})
        self.assertEqual(len(self.receipts), 4)
        # Only the first and last captures see every lane's windows.
        self.assertTrue(all(len(apps) <= 1 for apps in self.captured[:-1]), self.captured)
        self.assertEqual(self.captured[-1], {"nemo", "slack", "discord"})

    def test_failed_group_does_not_stop_the_other_groups(self):
        snapshot = self.lanes_fixture()

        def effect(one, args):
            if switch._native_ids(one) == [14]:
                raise RuntimeError("synthetic Discord failure")
            return self.lane_effect(one, args)

        with patch.object(cli, "_restore", side_effect=effect):
            with self.assertRaisesRegex(RuntimeError, "synthetic Discord failure"):
                self.restore(snapshot)
        self.assertEqual(sorted(row["state"] for row in self.receipts.values()),
                         ["failed", "verified", "verified", "verified"])

    def test_abort_stops_every_group_before_its_next_item(self):
        snapshot = self.lanes_fixture()
        stopped = threading.Event()

        def effect(one, args):
            stopped.set()
            return self.lane_effect(one, args)

        def abort_check():
            if stopped.is_set():
                raise session.RestoreAbort("stopped")

        with patch.object(cli, "_restore", side_effect=effect) as restore:
            with self.assertRaises(session.RestoreAbort):
                self.restore(snapshot, abort_check=abort_check)
        self.assertNotIn([12], [switch._native_ids(call.args[0]) for call in restore.call_args_list])

    def test_group_waits_for_a_sibling_groups_blocking_splash(self):
        snapshot = self.lanes_fixture(files=(11,))
        splash = threading.Event()

        def effect(one, args):
            wid = switch._native_ids(one)[0]
            if wid == 14:
                self.state["workspaces"][0]["blocking_windows"] = 1
                splash.set()
                time.sleep(3 * session.SETTLE_PAUSE)
                self.state["workspaces"][0]["blocking_windows"] = 0
            else:
                self.assertTrue(splash.wait(5))
            return self.lane_effect(one, args)

        with patch.object(cli, "_restore", side_effect=effect):
            self.restore(snapshot)
        self.assertEqual([row["state"] for row in self.receipts.values()], ["verified"] * 3)

    def test_chrome_capture_waits_for_another_workspace_chrome_restoration(self):
        self.window(41, app="google-chrome")
        events, inside, release = [], threading.Event(), threading.Event()

        def restoring():
            with session._chrome:
                with session._chrome:  # The restoring thread observes its own workspace.
                    events.append("own observation")
                inside.set()
                release.wait(5)
                events.append("restored")

        with patch.object(session, "_observe_shell", side_effect=lambda *args: events.append("observation")):
            writer = threading.Thread(target=restoring)
            writer.start()
            inside.wait(5)
            reader = threading.Thread(target=session._observe, args=("Alpha", self.before))
            reader.start()
            reader.join(.2)
            self.assertTrue(reader.is_alive())
            release.set()
            for thread in (writer, reader):
                thread.join(5)
            self.assertEqual(events, ["own observation", "restored", "observation"])
            self.state["windows"].clear()  # Without a Chrome window it never waits.
            with session._chrome:
                waiting = threading.Thread(target=session._observe, args=("Alpha", self.before))
                waiting.start()
                waiting.join(5)
                self.assertFalse(waiting.is_alive())

    def test_unresolved_restore_requires_positive_evidence_of_a_different_boot(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        receipt = {"action": "restore", "state": "requested", "epoch": "older"}
        self.enterContext(patch.object(session.operations, "boot_id", return_value="this-boot"))

        def effect(one, args):
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        with patch.object(cli, "_restore", side_effect=effect) as restore:
            for boot in (None, "", " ", " previous-boot", 123, "this-boot"):
                with self.subTest(boot=boot):
                    prior = {"window-1": {**receipt, "boot_id": boot}}
                    with self.assertRaisesRegex(CommandError, "unresolved"):
                        self.restore(snapshot, receipts=prior)
            with self.assertRaisesRegex(CommandError, "unresolved"):
                self.restore(snapshot, receipts={"window-1": receipt})
            for current in ("", " ", " this-boot", 123):
                with patch.object(session.operations, "boot_id", return_value=current):
                    with self.assertRaisesRegex(CommandError, "unresolved"):
                        self.restore(snapshot, receipts={"window-1": {**receipt, "boot_id": "previous-boot"}})
            restore.assert_not_called()
            self.assertEqual(self.receipts, {})
            self.restore(snapshot, receipts={"window-1": {**receipt, "boot_id": "previous-boot"}})
            restore.assert_called_once()

    def test_old_epoch_original_requires_verified_close_in_same_boot(self):
        self.enterContext(patch.object(session.operations, "boot_id", return_value="this-boot"))
        self.window(11)
        entry = session.prepare_park("Alpha", "token")
        self.state["enable_epoch"] = "new"
        self.state["windows"][0]["workspace"] = 1
        proof = {"action": "close", "state": "verified", "epoch": entry["epoch"], "boot_id": "this-boot"}
        kwargs = {"originals": entry["originals"], "epoch": entry["epoch"], "original_boot_id": entry["boot_id"]}

        def effect(one, args):
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        with patch.object(cli, "_restore", side_effect=effect) as restore:
            for receipt in ({}, {**proof, "state": "requested"}, {**proof, "epoch": "another"},
                            {**proof, "boot_id": "another"}):
                with self.assertRaisesRegex(CommandError, "no verified close"):
                    self.restore(entry["snapshot"], receipts={"window-1": receipt}, **kwargs)
            for malformed in ("", " ", 123):
                with self.assertRaisesRegex(CommandError, "no verified close"):
                    self.restore(entry["snapshot"], receipts={"window-1": {**proof, "boot_id": malformed}},
                                 **{**kwargs, "original_boot_id": malformed})
            restore.assert_not_called()
            self.assertEqual(self.receipts, {})
            self.assertEqual([w["id"] for w in self.state["windows"]], [11])

            # A known close remains sufficient after the compositor changes.
            self.state["windows"].clear()
            self.restore(entry["snapshot"], receipts={"window-1": proof}, **kwargs)
            restore.assert_called_once()

    def test_original_from_positive_previous_boot_can_be_recreated(self):
        self.enterContext(patch.object(session.operations, "boot_id", return_value="previous-boot"))
        self.window(11)
        entry = session.prepare_park("Alpha", "token")
        self.state["enable_epoch"] = "new"
        self.state["windows"].clear()

        def effect(one, args):
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        with patch.object(session.operations, "boot_id", return_value="this-boot"), \
                patch.object(cli, "_restore", side_effect=effect) as restore:
            self.restore(entry["snapshot"], originals=entry["originals"], epoch=entry["epoch"],
                         original_boot_id=entry["boot_id"])
            restore.assert_called_once()

    def test_guard_refusal_after_requested_preserves_close_proof_and_allows_retry(self):
        self.enterContext(patch.object(session.operations, "boot_id", return_value="this-boot"))
        self.window(11)
        entry = self.park()
        self.state["enable_epoch"] = "new"
        proof = {key: self.receipts["window-1"][key] for key in ("action", "state", "epoch", "boot_id")}
        kwargs = {"originals": entry["originals"], "epoch": entry["epoch"], "original_boot_id": entry["boot_id"]}

        def guard():
            if self.receipts["window-1"]["state"] == "requested":
                raise CommandError("absence guard refused")

        def effect(one, args):
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        self.before.side_effect = guard
        with patch.object(cli, "_restore", side_effect=effect) as restore:
            with self.assertRaisesRegex(CommandError, "absence guard refused"):
                self.restore(entry["snapshot"], receipts=copy.deepcopy(self.receipts), **kwargs)
            restore.assert_not_called()
            refused = copy.deepcopy(self.receipts["window-1"])
            self.assertEqual(refused["state"], "not_started")
            self.assertEqual(refused["original_close"], proof)
            self.before.side_effect = None
            self.restore(entry["snapshot"], receipts=copy.deepcopy(self.receipts), **kwargs)
            restore.assert_called_once()
            self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_existing_ambiguous_or_unmatched_windows_are_preserved(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        self.window(12, uri="file:///example/11")
        self.window(13, uri="file:///example/11")
        with patch.object(cli, "_restore") as restore:
            with self.assertRaisesRegex(CommandError, "ambiguous"):
                self.restore(snapshot)
            self.content[12] = self.content[13] = "file:///example/unrelated"
            with self.assertRaisesRegex(CommandError, "not accounted"):
                self.restore(snapshot)
            restore.assert_not_called()

    def test_receipt_survives_slot_insertion_without_relaunching(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        receipt = {"window-1": {"action": "restore", "state": "verified", "epoch": "current",
                                "witness": {"id": 21, "pid": 2100, "workspace": 0}}}
        before = {"index": 0, "name": "Before", "named": True, "blocking_windows": 0}
        self.state["workspaces"].insert(0, before)
        for index, slot in enumerate(self.state["workspaces"]):
            slot["index"] = index
        self.window(21, 1, uri="file:///example/11")
        with patch.object(cli, "_restore") as restore:
            self.restore(snapshot, receipts=receipt)
            self.assertEqual(self.receipts["window-1"]["witness"], {"id": 21, "pid": 2100, "workspace": 1})
            self.state["windows"][0]["pid"] = 9999
            with self.assertRaisesRegex(CommandError, "changed identity"):
                self.restore(snapshot, receipts=receipt)
            self.state["windows"][0].update(pid=2100, workspace=0)
            with self.assertRaisesRegex(CommandError, "moved elsewhere"):
                self.restore(snapshot, receipts=receipt)
            restore.assert_not_called()

    def test_receipt_window_moved_elsewhere_is_not_recreated(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        self.window(21, 1, uri="file:///example/11")
        receipt = {"window-1": {"action": "restore", "state": "verified", "epoch": "current",
                                "witness": {"id": 21, "pid": 2100, "workspace": 0}}}
        with patch.object(cli, "_restore") as restore:
            with self.assertRaisesRegex(CommandError, "moved elsewhere"):
                self.restore(snapshot, receipts=receipt)
            restore.assert_not_called()

    def test_generic_app_requires_explicit_stateless_approval(self):
        app = social_apps.App("calculator", "Calculator", ("calc",), ("calc",), ("calc",))
        self.apps.return_value = [app]
        self.window(12, app="calc")

        def capture_app(**kwargs):
            captured = recipe()
            records = {row.id: {"running": False, "mode": "stopped", "windows": []}
                       for row in social_apps.APPS}
            records[app.id] = {"running": True, "mode": "windowed", "windows": [
                {"_native_id": 12, "workspace": 0, "workspace_name": "Alpha",
                 "monitor": 0, "monitor_identity": MONITOR["identity"], "state": "normal",
                 "geometry": FRAME, "geometry_relative": FRAME}]}
            captured["social_apps"] = records
            return captured

        self.capture.side_effect = capture_app
        with self.assertRaisesRegex(CommandError, "explicit stateless"):
            session.prepare_park("Alpha", "token")
        self.close.assert_not_called()
        entry = session.prepare_park("Alpha", "token", close_safe_apps=["calculator"])
        with self.assertRaisesRegex(CommandError, "explicit stateless"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()
        self.window(22, 1, app="calc")
        with self.assertRaisesRegex(CommandError, "outside"):
            session.close_workspace(entry, before_effect=self.before, record=self.record,
                                    close_safe_apps=["calculator"])
        self.close.assert_not_called()
        self.state["windows"].pop()
        session.close_workspace(entry, before_effect=self.before, record=self.record,
                                close_safe_apps=["calculator"])
        self.close.assert_called_once()

    def test_configured_x11_app_can_checkpoint_and_close_only_with_approval(self):
        app = social_apps.App("calculator", "Calculator", ("calc",), ("calc",), ("calc",))
        apps = (*social_apps.APPS, *social_apps.DEFAULT_APPS, app)
        self.apps.return_value = apps
        self.enterContext(patch.object(social_apps, "configured_apps", return_value=apps))
        self.enterContext(patch.object(social_apps, "running_apps", return_value={"calculator"}))
        self.state["capabilities"].append("close_x11_window")
        self.window(12, app="calc")
        self.state["windows"][0].update(client_type="x11", close_blocker="unsupported_client",
                                       geometry_relative=FRAME)

        def capture_app(**kwargs):
            captured = recipe()
            captured["social_apps"] = social_apps.capture_social_apps(
                self.state, include_native_ids=True, native_window_ids=kwargs["native_window_ids"])
            return captured

        self.capture.side_effect = capture_app
        captured = session.capture_workspace("Alpha")
        self.assertEqual(switch._native_ids(captured), [12])
        with self.assertRaisesRegex(CommandError, "explicit stateless"):
            session.prepare_park("Alpha", "token")
        entry = session.prepare_park("Alpha", "token", close_safe_apps=[app.id])
        self.window(24, 1, app="unrelated", pid=1200)
        self.state["windows"][1].update(client_type="x11", close_blocker="unsupported_client")
        with self.assertRaisesRegex(CommandError, "shares its X11 client"):
            session.close_workspace(entry, before_effect=self.before, record=self.record,
                                    close_safe_apps=[app.id])
        self.state["windows"].pop()
        self.close.assert_not_called()
        session.close_workspace(entry, before_effect=self.before, record=self.record,
                                close_safe_apps=[app.id])
        self.close.assert_called_once_with(12, workspace=0, name="Alpha", pid=1200,
                                           epoch="current", allow_x11=True)
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_configured_x11_app_rejects_shared_client_and_transient(self):
        app = social_apps.App("calculator", "Calculator", ("calc",), ("calc",), ("calc",))
        self.apps.return_value = [app]
        self.state["capabilities"].append("close_x11_window")
        self.window(12, app="calc")
        self.state["windows"][0].update(client_type="x11", close_blocker="unsupported_client")
        self.window(24, 1, app="unrecognized", pid=1200)
        self.state["windows"][1].update(client_type="x11", close_blocker="unsupported_client")
        with self.assertRaisesRegex(CommandError, "shares its X11 client"):
            session.capture_workspace("Alpha")
        self.state["windows"].pop()
        self.state["windows"][0]["close_blocker"] = "transient"
        with self.assertRaisesRegex(CommandError, "dialog"):
            session.capture_workspace("Alpha")
        self.capture.assert_not_called()
        self.close.assert_not_called()

    def test_generic_x11_support_does_not_change_legacy_or_builtin_classification(self):
        app = social_apps.App("calculator", "Calculator", ("calc",), ("calc",), ("calc",))
        self.apps.return_value = [*social_apps.APPS, app]
        self.state["capabilities"].append("close_x11_window")
        self.window(12, app="calc")
        self.window(13, app="discord")
        for window in self.state["windows"]:
            window.update(client_type="x11", close_blocker="unsupported_client")
        slot = self.state["workspaces"][0]
        known, unknown, problems = switch._classify(cli, self.state, slot)
        self.assertEqual((set(known), set(unknown), problems), (set(), {12, 13}, []))
        known, unknown, problems = switch._classify(cli, self.state, slot, lifecycle=True)
        self.assertEqual((set(known), set(unknown), problems), ({12}, {13}, []))

    def test_viber_close_request_without_window_exit_keeps_the_archive(self):
        app = social_apps.APP_BY_ID["viber"]
        self.apps.return_value = [app]
        self.window(12, app="viber")
        captured = recipe()
        records = {row.id: {"running": False, "mode": "stopped", "windows": []} for row in social_apps.APPS}
        records[app.id] = {"running": True, "mode": "windowed", "windows": [
            {"_native_id": 12, "workspace": 0, "workspace_name": "Alpha",
             "monitor": 0, "monitor_identity": MONITOR["identity"], "state": "normal",
             "geometry": FRAME, "geometry_relative": FRAME}]}
        captured["social_apps"] = records
        self.capture.side_effect = lambda **kwargs: copy.deepcopy(captured)
        entry = session.prepare_park("Alpha", "token", close_safe_apps=["viber"])
        self.close.side_effect = lambda *args, **kwargs: None
        with patch.object(session.time, "monotonic", side_effect=[0, switch.CLOSE_WAIT_SECONDS + 1]), \
                patch.object(session.lifecycle_force, "force_close") as escalation:
            with self.assertRaisesRegex(CommandError, "no exclusive pre-close scope"):
                session.close_workspace(entry, before_effect=self.before, record=self.record,
                                        close_safe_apps=["viber"])
            escalation.assert_not_called()
        self.assertEqual(self.receipts["window-1"]["state"], "failed")
        self.assertEqual(switch._native_ids(entry["snapshot"]), [12])
        self.assertEqual([window["id"] for window in self.state["windows"]], [12])
        self.close.assert_called_once()

    def test_existing_discord_updater_cannot_be_adopted_as_saved_main_window(self):
        self.apps.return_value = list(social_apps.APPS)
        self.enterContext(patch.object(social_apps, "configured_apps", return_value=social_apps.APPS))
        self.enterContext(patch.object(social_apps, "running_apps", return_value={"discord"}))
        self.window(12, app="discord")
        self.state["windows"][0].update(title="Discord", geometry_relative=FRAME)

        def capture(**kwargs):
            captured = recipe()
            captured["social_apps"] = social_apps.capture_social_apps(
                self.state, include_native_ids=True, native_window_ids=kwargs["native_window_ids"])
            return captured

        self.capture.side_effect = capture
        saved = session.capture_workspace("Alpha")
        self.state["windows"][0]["title"] = "Discord Updater"
        with patch.object(cli, "_restore") as restore:
            with self.assertRaisesRegex(CommandError, "Discord Updater"):
                self.restore(saved)
            restore.assert_not_called()
        self.assertEqual(self.receipts, {})
        self.close.assert_not_called()

    def parked_social_app(self, app="slack", *, park=True):
        apps = (*social_apps.APPS, *social_apps.DEFAULT_APPS)
        self.apps.return_value = list(apps)
        self.enterContext(patch.object(social_apps, "configured_apps", return_value=apps))
        self.enterContext(patch.object(social_apps, "running_apps", return_value=set()))
        self.enterContext(patch.object(social_apps, "trilium_notebook", return_value=None))
        self.window(12, app=app)
        self.state["windows"][0].update(geometry_relative=FRAME)

        def capture(**kwargs):
            captured = recipe()
            captured["social_apps"] = social_apps.capture_social_apps(
                self.state, include_native_ids=True, native_window_ids=kwargs["native_window_ids"])
            return captured

        self.capture.side_effect = capture
        saved = session.capture_workspace("Alpha")

        from workspace_state import lifecycle, lifecycle_store
        alpha = lifecycle_store.Workspace("alpha", "Alpha", close_safe_apps=(app,))
        config = lifecycle_store.Configuration({"alpha": alpha}, {}, {}, enabled=True)
        directory = self.enterContext(TemporaryDirectory())
        store = lifecycle_store.Store(Path(directory) / "lifecycle")
        controller = lifecycle.Controller(config, store)
        self.enterContext(patch.object(lifecycle, "_ending", return_value=None))
        self.enterContext(patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot"))
        self.enterContext(patch.object(lifecycle_store, "load_config", return_value=config))
        self.state["other_windows"] = []
        state = lifecycle_store.initial_state(alpha)
        state.update(observed="active", observation={"boot_id": "fixture-boot", "epoch": "current"})
        store.publish(alpha, state, saved)
        parked = controller.set("alpha", "parked") if park else store.read(alpha)
        return controller, store, alpha, parked

    def test_viber_escalation_follows_durable_archive_and_native_close_request(self):
        controller, store, alpha, _ = self.parked_social_app("viber", park=False)
        self.close.side_effect = lambda *args, **kwargs: None

        scope = force_scope(f"/user.slice/user@{os.getuid()}.service/app.slice/snap.viber.viber-aaa.scope")

        def force(witness, *, inventory, before_effect, record_scope, prepared_scope=None):
            record_scope(scope)
            state = store.read(alpha)
            self.assertEqual(state["phase"], "parking")
            self.assertEqual(state["receipts"]["window-1"]["method"], "scope-sigkill")
            self.assertEqual(state["receipts"]["window-1"]["force_scope"], scope)
            self.assertEqual(switch._native_ids(store.recipe(alpha, state)), [12])
            self.close.assert_called_once()
            self.assertEqual(inventory()["windows"][0]["id"], 12)
            before_effect()
            self.close_live(witness["id"])

        with patch.object(session, "time", Mock(monotonic=Mock(side_effect=[0, switch.CLOSE_WAIT_SECONDS + 1, 10]))), \
                patch.object(session.lifecycle_force, "prepare_scope", return_value=scope), \
                patch.object(session.lifecycle_force, "force_close", side_effect=force) as escalation, \
                patch.object(session.lifecycle_force, "require_empty"):
            state = controller.set("alpha", "parked")
        escalation.assert_called_once()
        self.assertEqual(state["observed"], "parked")
        self.assertEqual(state["receipts"]["window-1"]["method"], "scope-sigkill")
        self.assertEqual(state["receipts"]["window-1"]["state"], "verified")

    def test_viber_absent_after_interrupted_escalation_still_requires_empty_scope_on_retry(self):
        controller, store, alpha, _ = self.parked_social_app("viber", park=False)
        self.close.side_effect = lambda *args, **kwargs: None
        group = f"/user.slice/user@{os.getuid()}.service/app.slice/snap.viber.viber-aaa.scope"
        scope = force_scope(group)
        root = Path(self.enterContext(TemporaryDirectory()))
        directory = root / group.lstrip("/")
        directory.mkdir(parents=True)
        (directory / "cgroup.events").write_text("populated 1\n")

        def force(witness, *, inventory, before_effect, record_scope, prepared_scope=None):
            record_scope(scope)
            before_effect()
            self.close_live(witness["id"])
            raise CommandError("Viber scope did not become empty after escalation")

        with patch.object(session, "time", Mock(monotonic=Mock(side_effect=[0, switch.CLOSE_WAIT_SECONDS + 1]))), \
                patch.object(session.lifecycle_force, "prepare_scope", return_value=scope), \
                patch.object(session.lifecycle_force, "force_close", side_effect=force) as escalation, \
                patch.object(session.lifecycle_force, "_CGROUP_ROOT", root):
            with self.assertRaisesRegex(CommandError, "still populated"):
                controller.set("alpha", "parked")
            failed = store.read(alpha)
            receipt = failed["receipts"]["window-1"]
            self.assertEqual(receipt["state"], "failed")
            self.assertEqual(receipt["force_scope"], scope)
            with self.assertRaisesRegex(CommandError, "forced parking|still populated"):
                controller.set("alpha", "active")
            self.assertEqual(store.read(alpha)["phase"], "parking")
            with self.assertRaisesRegex(CommandError, "still populated"):
                controller.set("alpha", "parked")
            self.assertEqual(store.read(alpha)["receipts"]["window-1"], receipt)
            (directory / "cgroup.events").write_text("populated 0\n")
            parked = controller.set("alpha", "parked")
        escalation.assert_called_once()
        self.close.assert_called_once()
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(parked["checkpoint"], failed["checkpoint"])
        self.assertEqual(parked["receipts"]["window-1"]["state"], "verified")
        self.assertEqual(parked["receipts"]["window-1"]["force_scope"], scope)

    def test_other_social_app_timeout_escalates_an_exclusive_scope(self):
        controller, store, alpha, _ = self.parked_social_app("slack", park=False)
        self.close.side_effect = lambda *args, **kwargs: None
        scope = force_scope(f"/user.slice/user@{os.getuid()}.service/app.slice/app-slack-aaa.scope")

        def force(witness, *, inventory, before_effect, record_scope, prepared_scope=None):
            record_scope(scope)
            before_effect()
            self.close_live(witness["id"])

        with patch.object(session, "time", Mock(monotonic=Mock(side_effect=[0, switch.CLOSE_WAIT_SECONDS + 1, 10]))), \
                patch.object(session.lifecycle_force, "prepare_scope", return_value=scope), \
                patch.object(session.lifecycle_force, "force_close", side_effect=force) as escalation, \
                patch.object(session.lifecycle_force, "require_empty"):
            parked = controller.set("alpha", "parked")
        escalation.assert_called_once()
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(parked["receipts"]["window-1"]["method"], "scope-sigkill")

    def test_normal_window_close_escalates_verified_residual_tray_scope(self):
        controller, store, alpha, _ = self.parked_social_app("slack", park=False)
        group = f"/user.slice/user@{os.getuid()}.service/app.slice/app-slack-aaa.scope"
        scope = force_scope(group)
        root = Path(self.enterContext(TemporaryDirectory()))
        directory = root / group.lstrip("/")
        directory.mkdir(parents=True)
        (directory / "cgroup.events").write_text("populated 1\n")

        def force(witness, *, inventory, before_effect, record_scope, prepared_scope):
            self.assertEqual(prepared_scope, scope)
            self.assertFalse(inventory()["windows"])
            self.assertEqual(store.read(alpha)["receipts"]["window-1"]["method"], "scope-close")
            record_scope(scope)
            before_effect()
            (directory / "cgroup.events").write_text("populated 0\n")

        with patch.object(session.lifecycle_force, "prepare_scope", return_value=scope), \
                patch.object(session.lifecycle_force, "force_close", side_effect=force) as escalation, \
                patch.object(session.lifecycle_force, "_CGROUP_ROOT", root):
            parked = controller.set("alpha", "parked")
        self.close.assert_called_once()
        escalation.assert_called_once()
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(parked["receipts"]["window-1"]["method"], "scope-sigkill")
        self.assertEqual(parked["receipts"]["window-1"]["state"], "verified")

    def restore_social_window(self, *args, app="slack"):
        self.window(23, app=app)
        self.state["windows"][-1].update(geometry_relative=FRAME)
        return {"social-apps": good_evidence(23)}

    def test_foreign_social_window_refusal_does_not_leave_an_uncertain_launch_receipt(self):
        controller, store, alpha, parked = self.parked_social_app()
        self.window(22, 1, app="slack")
        self.state["windows"][0].update(geometry_relative=FRAME)
        with patch.object(cli, "_restore", side_effect=self.restore_social_window) as restore, \
                patch.object(social_apps, "desktop_id", return_value="slack"):
            with self.assertRaisesRegex(CommandError, "no independent launch"):
                controller.set("alpha", "active")
            failed = store.read(alpha)
            self.assertEqual(failed["phase"], "opening")
            self.assertFalse(any(r["action"] == "restore" for r in failed["receipts"].values()))
            restore.assert_not_called()
            rolled_back = controller.set("alpha", "parked")
            self.assertEqual(rolled_back["observed"], "parked")
            self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
            self.state["windows"].clear()
            restored = controller.set("alpha", "active")
            restore.assert_called_once()
        self.assertEqual(restored["observed"], "active")
        self.assertEqual([w["id"] for w in self.state["windows"]], [23])

    def test_missing_social_launcher_remains_retryable_in_the_controller(self):
        controller, store, alpha, parked = self.parked_social_app()
        self.window(22, 1)
        with patch.object(cli, "_restore", side_effect=self.restore_social_window) as restore, \
                patch.object(social_apps, "desktop_id", side_effect=CommandError("no installed desktop launcher found")):
            with self.assertRaisesRegex(CommandError, "no installed desktop launcher"):
                controller.set("alpha", "active")
            failed = store.read(alpha)
            self.assertEqual(failed["phase"], "opening")
            self.assertEqual(failed["checkpoint"], parked["checkpoint"])
            self.assertFalse(any(r["action"] == "restore" for r in failed["receipts"].values()))
            self.assertEqual([w["id"] for w in self.state["windows"]], [22])
            restore.assert_not_called()
            with patch.object(social_apps, "desktop_id", return_value="slack"):
                restored = controller.set("alpha", "active")
            restore.assert_called_once()
        self.assertEqual(restored["observed"], "active")
        self.assertEqual([w["id"] for w in self.state["windows"]], [22, 23])

    def test_trilium_without_notebook_refuses_foreign_sibling_before_journaling(self):
        controller, store, alpha, parked = self.parked_social_app("trilium")
        self.window(22, 1, app="trilium")
        self.state["windows"][0].update(geometry_relative=FRAME)
        with patch.object(cli, "_restore") as restore:
            with self.assertRaisesRegex(CommandError, "without a saved notebook"):
                controller.set("alpha", "active")
            restore.assert_not_called()
            failed = store.read(alpha)
            self.assertEqual(failed["checkpoint"], parked["checkpoint"])
            self.assertFalse(any(r["action"] == "restore" for r in failed["receipts"].values()))
            self.assertEqual([w["id"] for w in self.state["windows"]], [22])

    def test_confirmed_provider_no_effect_receipt_allows_retry_and_rollback(self):
        controller, store, alpha, parked = self.parked_social_app()
        clock = 0.

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        with patch.object(social_apps, "desktop_id", return_value="slack"), \
                patch.object(social_apps, "_snap_name", return_value="slack"), \
                patch.object(social_apps, "_snap_refresh_active", return_value=True), \
                patch.object(social_apps, "capture_shell", side_effect=lambda **kwargs: copy.deepcopy(self.state)), \
                patch.object(social_apps, "time", Mock(monotonic=lambda: clock, sleep=sleep)), \
                patch.object(social_apps, "launch_graphical_service") as launch:
            with self.assertRaisesRegex(ProviderEffectNotStarted, "snap refresh did not finish"):
                controller.set("alpha", "active")
            failed = store.read(alpha)
            self.assertEqual(failed["checkpoint"], parked["checkpoint"])
            self.assertEqual(failed["receipts"]["window-1"]["state"], "not_started")
            self.assertTrue(failed["receipts"]["window-1"]["evidence"])
            # A no-effect refusal cannot consume the saved checkpoint, and
            # activation can be retried without waiting for a new boot.
            with self.assertRaisesRegex(ProviderEffectNotStarted, "snap refresh did not finish"):
                controller.set("alpha", "active")
            launch.assert_not_called()
            rolled_back = controller.set("alpha", "parked")
            self.assertEqual(rolled_back["observed"], "parked")
            self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
            with patch.object(cli, "_restore", side_effect=self.restore_social_window) as restore:
                restored = controller.set("alpha", "active")
                restore.assert_called_once()
        self.assertEqual(restored["observed"], "active")

    def browser_rows(self, url):
        """Companion rows for every native Chrome window in the capture."""
        def capture(**kwargs):
            result = self.capture_live(**kwargs)
            rows = [{"id": f"window-{wid}", "_native_id": wid, "_browser_window_id": wid + 50,
                     "workspace": "Alpha", "workspace_index": 0, "monitor": {"index": 0, "connector": "HDMI-1"},
                     "geometry": FRAME, "state": "normal", "type": "normal", "incognito": False, "groups": [],
                     "tabs": [{"url": url, "active": True, "pinned": False, "group": None}]}
                    for wid in sorted(kwargs["native_window_ids"]) if wid not in self.content]
            if rows:
                result["browsers"] = {"google_chrome": {"available": True, "errors": [], "profiles": [
                    {"profile": "Default", "app_id": "google-chrome", "windows": rows}]}}
            return result
        self.capture.side_effect = capture

    def chrome_and_nemo(self):
        snapshot = recipe((11, 0, "file:///example/11"))
        rows = [{"id": f"window-{wid}", "_native_id": wid, "workspace": "Alpha", "workspace_index": 0,
                 "monitor": {"index": 0, "connector": "HDMI-1"}, "geometry": FRAME, "state": "normal",
                 "type": "normal", "incognito": False, "groups": [],
                 "tabs": [{"url": f"https://example.test/{wid}", "active": True, "pinned": False, "group": None}]}
                for wid in (31, 32)]
        snapshot["browsers"] = {"google_chrome": {"available": True, "errors": [], "profiles": [
            {"profile": "Default", "app_id": "google-chrome", "windows": rows}]}}
        calls = []

        def effect(one, args):
            calls.append(args.category)
            if args.category == "browsers":
                raise ProviderEffectNotStarted("companion did not connect")
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        self.enterContext(patch.object(cli, "_restore", side_effect=effect))
        connected = self.enterContext(patch.object(session.browser, "connected_profiles", return_value=[]))
        return snapshot, calls, connected

    def test_refused_chrome_profile_is_called_once_and_shared_block_is_kept(self):
        snapshot, calls, _ = self.chrome_and_nemo()
        blocked = {}
        with self.assertRaisesRegex(CommandError, "companion did not connect; Not started"):
            self.restore(snapshot, blocked=blocked)
        # The provider groups restore at the same time, in either order.
        self.assertEqual(sorted(calls), ["browsers", "file-manager"])
        self.assertEqual(list(blocked), [("chrome", "Default")])
        self.assertEqual({key: value["state"] for key, value in self.receipts.items()},
                         {"window-1": "not_started", "window-3": "verified"})  # No receipt for the second window.
        with self.assertRaisesRegex(CommandError, "Not started"):
            self.restore(snapshot, blocked=blocked, receipts=copy.deepcopy(self.receipts))
        self.assertEqual(sorted(calls), ["browsers", "file-manager"])

    def test_native_chrome_window_without_companion_stops_only_chrome_items(self):
        snapshot, calls, connected = self.chrome_and_nemo()
        self.window(30, app="google-chrome")
        blocked = {}
        with self.assertRaisesRegex(CommandError, "without a connected companion"):
            self.restore(snapshot, blocked=blocked)
        self.assertEqual(calls, ["file-manager"])
        self.assertEqual({key: value["state"] for key, value in self.receipts.items()}, {"window-3": "verified"})
        self.assertIn(("chrome", "Default"), blocked)
        with self.assertRaises(CommandError):
            session.prepare_park("Alpha", "token")
        self.assertEqual(set(session.capture_workspaces(["Alpha"])[1]), {"Alpha"})
        connected.return_value = ["Default"]
        with self.assertRaisesRegex(CommandError, "companion is unavailable"):  # Strict once connected.
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))

    def test_failure_isolation_blocks_only_the_provider_group_that_failed(self):
        snapshot = recipe((11, 0, "file:///example/11"), (12, 0, "file:///example/12"))
        for error, calls, second in ((ProviderEffectNotStarted("refused"), 2, "verified"),
                                     (RuntimeError("failed"), 1, None)):
            with self.subTest(error=error):
                self.state["windows"].clear()
                self.receipts.clear()

                def effect(one, args, failure=error):
                    if switch._native_ids(one) == [11]:
                        raise failure
                    self.window(22, uri="file:///example/12")
                    return {"file-manager": good_evidence(22)}

                with patch.object(cli, "_restore", side_effect=effect) as restore:
                    with self.assertRaisesRegex(RuntimeError, str(error)):
                        self.restore(snapshot)
                    self.assertEqual(restore.call_count, calls)
                self.assertEqual(self.receipts.get("window-2", {}).get("state"), second)

    def test_abort_precedes_the_requested_receipt_and_stops_at_once(self):
        snapshot = recipe((11, 0, "file:///example/11"), (12, 0, "file:///example/12"))
        abort = Mock(side_effect=session.RestoreAbort("stopped"))
        with patch.object(cli, "_restore") as restore:
            with self.assertRaises(session.RestoreAbort):
                self.restore(snapshot, abort_check=abort)
            restore.assert_not_called()
        abort.assert_called_once_with()
        self.assertEqual(self.receipts, {})

    def test_unchanged_inventory_is_reused_after_the_effect_guard(self):
        snapshot = recipe((11, 0, "file:///example/11"), (12, 0, "file:///example/12"))
        self.window(11)
        self.window(12)
        self.restore(snapshot)
        self.assertEqual(self.capture.call_count, 2)  # Initial and final.
        self.assertEqual(self.before.call_count, 4)
        self.capture.reset_mock()
        self.record = lambda key, value: self.state["windows"][0].update(title=key)
        self.restore(snapshot)
        self.assertEqual(self.capture.call_count, 3)

    def test_own_bootstrap_blank_is_not_foreign_but_is_never_checkpointed(self):
        blank = "about:blank#wsctl-bootstrap-" + "a" * 32
        self.browser_rows(blank)
        self.window(30, app="google-chrome")
        self.assertIn("bootstrap", session.capture_workspaces(["Alpha"])[1]["Alpha"])

        def effect(one, args):
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        with patch.object(session.browser, "connected_profiles", return_value=["Default"]), \
                patch.object(cli, "_restore", side_effect=effect) as restore:
            self.restore(recipe((11, 0, "file:///example/11")))
            restore.assert_called_once()
        with self.assertRaisesRegex(StateError, "bootstrap"):
            session.prepare_park("Alpha", "token")
        with self.assertRaisesRegex(CommandError, "bootstrap"):
            session.capture_workspace("Alpha")

    def test_recipe_bootstrap_window_is_never_disposed_after_its_restore(self):
        self.browser_rows("about:blank#wsctl-bootstrap-" + "a" * 32)
        self.window(30, app="google-chrome")
        snapshot = self.capture(native_window_ids={30})

        with patch.object(session.browser, "connected_profiles", return_value=["Default"]), \
                patch.object(session.browser, "dispose_stale_bootstraps") as dispose, \
                patch.object(session, "_clear_browser_marker") as clear:
            self.restore(snapshot)
        clear.assert_called_once()
        dispose.assert_not_called()
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_capture_failure_between_items_keeps_the_earlier_error(self):
        snapshot = recipe((11, 0, "file:///example/11"), (12, 0, "file:///example/12"))

        def effect(one, args):
            self.capture.side_effect = CommandError("inventory unavailable")
            self.window(21)
            raise RuntimeError("first failed")

        with patch.object(cli, "_restore", side_effect=effect) as restore:
            with self.assertRaisesRegex(CommandError, "first failed; inventory unavailable"):
                self.restore(snapshot)
        restore.assert_called_once()

    def test_unmanaged_window_is_skipped_by_checkpoint_and_restore_but_not_park(self):
        self.window(11)

        def capture(**kwargs):
            if not any(window["id"] == 12 for window in self.state["windows"]):
                self.window(12, app="unknown-app")  # Appears between the two samples.
            return self.capture_live(**kwargs)

        self.capture.side_effect = capture
        with self.assertRaisesRegex(CommandError, "recovery provider"):
            self.park()
        recipes, errors = session.capture_workspaces(["Alpha"])
        self.assertEqual((errors, switch._native_ids(recipes["Alpha"])), ({}, [11]))
        self.assertEqual(session.unmanaged_window_ids(self.state, "Alpha", ()), frozenset({12}))
        self.restore(recipes["Alpha"])
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_idle_ordinary_kitty_window_is_unmanaged(self):
        self.window(11)
        self.window(12, app="kitty")
        with patch.object(session.lifecycle_kitty, "ordinary_terminals",
                          side_effect=lambda shell, windows: frozenset(wid for wid in windows if wid == 12)):
            recipes, errors = session.capture_workspaces(["Alpha"])
            self.assertEqual((errors, switch._native_ids(recipes["Alpha"])), ({}, [11]))
            self.assertEqual(session.unmanaged_window_ids(self.state, "Alpha", ()), frozenset({12}))
            self.restore(recipes["Alpha"])
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_verified_first_item_survives_failure_and_retry_of_second(self):
        snapshot = recipe((11, 0, "file:///example/11"), (12, 0, "file:///example/12"))

        def effect(one, args):
            if switch._native_ids(one) == [12]:
                raise RuntimeError("second failed")
            self.window(21, uri="file:///example/11")
            return {"file-manager": good_evidence(21)}

        with patch.object(cli, "_restore", side_effect=effect) as restore:
            with self.assertRaisesRegex(RuntimeError, "second failed"):
                self.restore(snapshot)
            self.assertEqual(self.receipts["window-1"]["state"], "verified")
            self.assertEqual(self.receipts["window-2"]["state"], "failed")
            self.window(22, uri="file:///example/12")
            self.restore(snapshot, receipts=copy.deepcopy(self.receipts))
            self.assertEqual(restore.call_count, 2)
            self.assertEqual(self.receipts["window-2"]["state"], "verified")

    def test_foreign_tmux_name_or_unreadable_identity_is_refused(self):
        identity = {"server_pid": "111", "server_start_tick": "22", "session_id": "$1", "boot_id": "old"}
        foreign = {**identity, "session_id": "$2"}
        with patch("workspace_state.agent_deck.enabled", return_value=False), \
             patch("workspace_state.restore.tmux_runtime_identity", return_value=foreign) as observed, \
             patch("workspace_state.restore._tmux_exists", return_value=True):
            with self.assertRaisesRegex(CommandError, "without verified ownership"):
                session._tmux_identity({}, {"session": "example"}, [identity])
            observed.return_value = None
            with self.assertRaisesRegex(CommandError, "Cannot verify"):
                session._tmux_identity({}, {"session": "example"}, [identity])
            observed.return_value = identity
            self.assertEqual(session._tmux_identity({}, {"session": "example"}, [identity]), identity)

    def test_same_boot_new_epoch_cannot_claim_an_empty_workspace_closed(self):
        self.window(11)
        entry = session.prepare_park("Alpha", "token")
        self.state["windows"].clear()
        self.state["enable_epoch"] = "new"
        with self.assertRaisesRegex(CommandError, "epoch"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()
