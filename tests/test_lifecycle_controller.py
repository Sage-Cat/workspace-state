from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from itertools import count
import copy
import contextlib
import io
import json
import os
import threading

from workspace_state import (cli, lifecycle, lifecycle_session, lifecycle_store, login_status, storage, vscode,
                             workspace_switch)
from workspace_state.lifecycle_store import Application, Workspace, Configuration, StateError, Store, initial_state
from workspace_state.provider_results import (ProviderCount, ProviderEffectNotStarted, ProviderItemResult,
                                             ProviderRestoreError)
from workspace_state.util import CommandError, atomic_json
from test_lifecycle_session import FRAME, MONITOR, good_evidence, shell, recipe, native
from test_social_apps import records, placement


class LifecycleControllerTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.alpha = Workspace("alpha", "Alpha")
        self.beta = Workspace("beta", "Beta")
        self.config = Configuration({"alpha": self.alpha, "beta": self.beta},
                                    {"focus": {"alpha": "active", "beta": "parked"}}, {}, True)
        self.store = Store(Path(self.tmp.name) / "lifecycle")
        self.controller = lifecycle.Controller(self.config, self.store)
        self.desktop = Mock(return_value=shell())
        self.session = Mock()
        self.session.capture_workspaces.side_effect = lambda names: ({name: recipe() for name in names}, {})
        patches = [patch.object(lifecycle.desktop, "capture_shell", self.desktop),
                   patch.object(lifecycle, "_ending", return_value=None),
                   patch.object(lifecycle.state_store, "load_config", return_value=self.config),
                   patch.object(self.controller, "_session", return_value=self.session),
                   patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for ws in [self.alpha, self.beta]:
            state = initial_state(ws)
            state.update(observed="active", observation={"boot_id": "fixture-boot", "epoch": "current"})
            self.store.publish(ws, state, recipe())
        self.session.prepare_park.side_effect = lambda name, token, **kwargs: {
            "name": name, "token": token, "epoch": "current", "boot_id": "fixture-boot", "originals": {},
            "snapshot": recipe(), "close_safe_apps": []}

    def test_list_exposes_profile_membership_in_workspace_order(self):
        self.config.profiles["mixed"] = {"beta": "active", "alpha": "background"}
        listed = self.controller.list()
        self.assertEqual(listed["profiles"], ["focus", "mixed"])
        self.assertEqual(listed["profile_workspaces"], {"focus": ["alpha"], "mixed": ["alpha", "beta"]})
        self.assertEqual(listed["profile_progress"], 1)

    def test_profile_publishes_correlated_real_phases_before_final_receipt(self):
        snapshots = []
        write_profile = self.store.write_profile

        def record(value):
            write_profile(value)
            snapshots.append(self.store.read_profile())

        with patch.object(self.store, "write_profile", side_effect=record):
            outcome = self.controller.profile("focus", request_id="a" * 32)
        progress = [row["progress"] for row in snapshots[:-1]]
        self.assertEqual(progress[0]["phase"], "planning")
        self.assertTrue(all(row["request_id"] == "a" * 32 and row["total"] == 2 for row in progress))
        self.assertEqual([row["completed"] for row in progress], sorted(row["completed"] for row in progress))
        phases = {(row["workspace"], row["phase"]) for row in progress}
        self.assertIn(("beta", "checkpoint"), phases)
        self.assertIn(("beta", "closing-windows"), phases)
        self.assertIn(("beta", "stopping-processes"), phases)
        self.assertIn(("alpha", "verifying-retained"), phases)
        self.assertEqual(progress[-1]["completed"], 2)
        self.assertEqual(snapshots[-1].keys(), {"version", "id", "token", "targets", "outcomes"})
        self.assertEqual(snapshots[-1]["outcomes"], outcome)
        self.assertEqual(self.controller.list()["current_profile"], "focus")

    def test_invalid_profile_request_is_rejected_before_effects(self):
        with self.assertRaisesRegex(StateError, "request ID"):
            self.controller.profile("focus", request_id="wrong")
        self.session.prepare_park.assert_not_called()
        self.assertFalse((self.store.root / "profile.json").exists())

    def test_migration_fenced_workspace_cannot_confirm_profile(self):
        self.controller.profile("focus")
        state = self.store.read(self.alpha)
        state["migration_blocked"] = True
        self.store.write(self.alpha, state)
        self.assertIsNone(self.controller.list()["current_profile"])
        self.assertEqual(self.controller.list()["workspaces"][0]["observed"], "partial")

    def test_final_profile_verification_downgrades_changed_workspace(self):
        self.controller.profile("focus")
        original_set = self.controller.set

        def transition(key, desired, **kwargs):
            result = original_set(key, desired, **kwargs)
            if key == "alpha":
                changed = self.store.read(self.beta)
                self.store.write(self.beta, {**changed, "observed": "partial"})
            return result

        with patch.object(self.controller, "set", side_effect=transition):
            outcomes = self.controller.profile("focus", request_id="b" * 32)
        self.assertEqual(outcomes["beta"]["state"], "failed")
        self.assertIn("final profile verification", outcomes["beta"]["detail"])
        self.assertEqual(self.store.read_verified_profile()["id"], "focus")
        self.assertIsNone(self.controller.list()["current_profile"])

    def test_partial_request_retains_verified_identical_profile_identity(self):
        self.config.profiles["alias"] = dict(self.config.profiles["focus"])
        self.controller.profile("focus")
        with patch.object(self.controller, "set", side_effect=StateError("refused")):
            outcomes = self.controller.profile("alias")
        self.assertTrue(all(row["state"] == "failed" for row in outcomes.values()))
        result = self.controller.list()
        self.assertEqual(result["current_profile"], "focus")
        self.assertEqual(result["last_requested_profile"], "alias")
        self.assertEqual(result["last_verified_profile"], "focus")

    def test_historical_write_failure_does_not_change_verified_outcome(self):
        with patch.object(self.store, "write_verified_profile", side_effect=OSError("unavailable")):
            outcomes = self.controller.profile("focus", request_id="c" * 32)
        self.assertTrue(all(row["state"] == "verified" for row in outcomes.values()))
        self.assertEqual(self.controller.list()["last_verified_profile"], "focus")

    def test_list_confirms_exact_profile_including_background_states(self):
        self.config.profiles["quiet"] = {"alpha": "background", "beta": "parked"}
        self.assertIsNone(self.controller.list()["current_profile"])
        self.controller.profile("focus")
        self.assertEqual(self.controller.list()["current_profile"], "focus")
        # A separately initiated state change supersedes the last profile ledger.
        self.controller.set("alpha", "background")
        self.assertEqual(self.controller.list()["current_profile"], "quiet")
        self.controller.set("beta", "active")
        self.assertIsNone(self.controller.list()["current_profile"])

    def test_list_withholds_profile_during_busy_partial_or_interrupted_state(self):
        self.controller.profile("focus")
        self.assertEqual(self.controller.list()["current_profile"], "focus")
        with workspace_switch._switch_lock():
            listed = self.controller.list()
            self.assertTrue(listed["busy"])
            self.assertIsNone(listed["current_profile"])
        state = self.store.read(self.alpha)
        state["observed"] = "partial"
        self.store.write(self.alpha, state)
        self.assertIsNone(self.controller.list()["current_profile"])
        self.controller.reconcile("alpha")
        state = self.store.read(self.alpha)
        state.update(phase="prioritizing", transition={"token": "interrupted"})
        state = self.store.write(self.alpha, state)
        self.assertIsNone(self.controller.list()["current_profile"])
        state.update(phase="idle", transition=None)
        state["observation"]["boot_id"] = "old-boot"
        self.store.write(self.alpha, state)
        self.assertIsNone(self.controller.list()["current_profile"])

    def test_list_never_reports_a_profile_assembled_from_two_generations(self):
        old = {"alpha": "active", "beta": "background"}
        new = {"alpha": "background", "beta": "active"}
        phantom = {"alpha": "active", "beta": "active"}
        self.config.profiles.clear()
        self.config.profiles.update(old=old, new=new, phantom=phantom)
        for key, workspace in self.config.workspaces.items():
            state = self.store.read(workspace)
            state.update(desired=old[key], observed=old[key])
            self.store.write(workspace, state)
        self.assertEqual(self.controller.list()["current_profile"], "old")
        read = self.store.read
        switched = False

        def concurrent_read(workspace):
            nonlocal switched
            observed = read(workspace)
            if workspace == self.alpha and not switched:
                switched = True
                # A complete writer may acquire and release the transaction
                # between two status reads. Neither a start nor end busy check
                # alone would detect this settled but torn observation.
                with workspace_switch._switch_lock():
                    for key, item in self.config.workspaces.items():
                        state = read(item)
                        state.update(desired=new[key], observed=new[key])
                        self.store.write(item, state)
            return observed

        with patch.object(self.store, "read", side_effect=concurrent_read):
            listed = self.controller.list()
        self.assertTrue(switched)
        self.assertIsNone(listed["current_profile"])
        self.assertTrue(listed["busy"])
        self.assertEqual(self.controller.list()["current_profile"], "new")

    def test_list_withholds_identical_target_alias_during_receipt_only_change(self):
        self.config.profiles["alias"] = dict(self.config.profiles["focus"])
        self.controller.profile("focus")
        original = self.store.read_profile()
        revised = {**original, "id": "alias", "token": "a" * 32}
        original_revisions = {key: self.store.read(workspace)["revision"]
                              for key, workspace in self.config.workspaces.items()}
        self.assertEqual(self.controller.list()["current_profile"], "focus")

        def shell_after_alias_change():
            # No workspace revision changes: a named profile selecting the
            # same already settled states can only change the profile ledger.
            with workspace_switch._switch_lock():
                self.store.write_profile(revised)
            return shell()

        with patch.object(lifecycle.desktop, "capture_shell", side_effect=shell_after_alias_change):
            observed = self.controller.list()
        self.assertTrue(observed["busy"])
        self.assertIsNone(observed["current_profile"])
        self.assertEqual({key: self.store.read(workspace)["revision"]
                          for key, workspace in self.config.workspaces.items()}, original_revisions)
        self.assertEqual(self.controller.list()["current_profile"], "alias")

    def test_list_confirms_profile_when_live_windows_change(self):
        self.controller.profile("focus")
        self.desktop.return_value = shell(native(11))
        listed = self.controller.list()
        self.assertEqual(listed["current_profile"], "focus")
        self.assertIn("live windows differ", listed["workspaces"][0]["detail"])
        self.controller.config = Configuration(self.config.workspaces, self.config.profiles, {}, False)
        self.assertIsNone(self.controller.list()["current_profile"])

    def test_list_disambiguates_duplicate_profiles_only_with_verified_receipt(self):
        self.config.profiles["alias"] = dict(self.config.profiles["focus"])
        self.controller.set("beta", "parked")
        self.assertIsNone(self.controller.list()["current_profile"])
        self.controller.profile("focus")
        self.assertEqual(self.controller.list()["current_profile"], "focus")
        self.controller.profile("alias")
        self.assertEqual(self.controller.list()["current_profile"], "alias")
        receipt = self.store.read_profile()
        for invalid in (
                {"version": True}, {"token": "broken"}, {"id": []}, {"id": "missing"},
                {"targets": {"alpha": "active", "beta": "active"}}, {"outcomes": {}},
                {"outcomes": {**receipt["outcomes"], "beta": {"state": "failed", "desired": "parked"}}},
                {"outcomes": {**receipt["outcomes"], "beta": {"state": "verified", "desired": "active"}}}):
            with self.subTest(invalid=invalid):
                self.store.write_profile({**receipt, **invalid})
                self.assertIsNone(self.controller.list()["current_profile"])
        path = self.store.root / "profile.json"
        path.write_text("{", encoding="utf-8")
        self.assertIsNone(self.controller.list()["current_profile"])
        self.store.write_profile(receipt)
        path.chmod(0o644)
        self.assertIsNone(self.controller.list()["current_profile"])
        # A unique exact match is independent of the historical ledger.
        del self.config.profiles["alias"]
        self.assertEqual(self.controller.list()["current_profile"], "focus")

    def test_park_and_activate_permanent_slot_and_neighbor(self):
        before = self.store.read(self.beta)
        def close(entry, *, before_effect, record, **kwargs):
            observed = self.store.read(self.alpha)
            self.assertEqual(observed["desired"], "parked")
            self.assertEqual(observed["phase"], "parking")
            self.assertIsNotNone(observed["checkpoint"])
            before_effect()
            record("one", {"action": "close", "state": "verified"})
        self.session.close_workspace.side_effect = close
        parked = self.controller.set("alpha", "parked")
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(parked["phase"], "idle")
        self.controller.set("alpha", "parked")  # No second close.
        self.session.close_workspace.assert_called_once()
        token = parked["transition"]["token"]
        def restore(name, snapshot, actual, *, before_effect, record, **kwargs):
            self.assertEqual(actual, token)
            self.assertEqual(self.store.read(self.alpha)["phase"], "opening")
            before_effect()
            record("one", {"action": "restore", "state": "verified"})
        self.session.restore_workspace.side_effect = restore
        activated = self.controller.set("alpha", "active")
        self.assertEqual(activated["observed"], "active")
        self.assertEqual(self.store.read(self.beta), before)
        self.assertEqual(self.desktop()["workspaces"], shell()["workspaces"])

    def test_activation_pins_recipe_with_scoped_redirect_advisory(self):
        parked = self.controller.set("alpha", "parked")
        stale = "Recovery may be incomplete after forced parking: Close the archived Kitty dashboard (a/b)"
        self.store.write(self.alpha, {**parked, "recovery_attention": [stale, "kept"]})
        def restore(name, snapshot, actual, *, before_effect, record, **kwargs):
            before_effect()
            record("one", {"action": "restore", "state": "verified",
                           "evidence": {"chrome_redirects": [[0, "https://site.test/form", "https://site.test/"]],
                                        "chrome_window_id": 7}})
        self.session.restore_workspace.side_effect = restore
        activated = self.controller.set("alpha", "active")
        self.assertIn(parked["checkpoint"], activated["recovery_checkpoints"])
        self.assertEqual(activated["checkpoint"], parked["checkpoint"])
        self.assertEqual(activated["observed"], "active")
        self.assertNotIn(stale, activated["recovery_attention"])
        self.assertIn("kept", activated["recovery_attention"])
        updated = recipe()
        updated["desktop"]["monitors"] = [MONITOR]
        self.session.capture_workspaces.return_value = ({"Alpha": updated}, {})
        self.session.capture_workspaces.side_effect = None
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"]["state"], "verified")
        self.assertNotEqual(self.store.read(self.alpha)["checkpoint"], parked["checkpoint"])
        self.assertIn(parked["checkpoint"], self.store.read(self.alpha)["recovery_checkpoints"])

    def test_partial_parking_preserves_recipe_and_can_retry(self):
        def interrupted(entry, *, record, **kwargs):
            record("one", {"action": "close", "state": "requested"})
            raise StateError("interruption")
        self.session.close_workspace.side_effect = interrupted
        before = self.store.read(self.alpha)
        with self.assertRaises(StateError):
            self.controller.set("alpha", "parked")
        partial = self.store.read(self.alpha)
        self.assertEqual(partial["phase"], "parking")
        self.assertEqual(partial["desired"], "parked")
        self.assertEqual(partial["observed"], "partial")
        self.assertEqual(partial["checkpoint"], before["checkpoint"])
        self.assertEqual(partial["receipts"]["one"]["state"], "requested")
        self.session.close_workspace.side_effect = None
        restored = self.controller.set("alpha", "parked")
        self.assertEqual(restored["observed"], "parked")
        self.session.prepare_park.assert_called_once()

    def test_parking_with_a_leftover_bootstrap_window_closes_nothing(self):
        self.session.prepare_park.side_effect = StateError("Close the empty Chrome bootstrap window")
        before = self.store.read(self.alpha)
        with self.assertRaisesRegex(StateError, "bootstrap"):
            self.controller.set("alpha", "parked")
        self.session.capture_workspace.assert_not_called()
        self.session.close_workspace.assert_not_called()
        self.assertEqual(self.store.read(self.alpha)["checkpoint"], before["checkpoint"])
        # A safe-close refusal must not turn the same window into forced parking.
        self.session.prepare_park.side_effect = CommandError("unsaved editor")
        self.session.capture_workspace.side_effect = StateError("Close the empty Chrome bootstrap window")
        with self.assertRaisesRegex(StateError, "bootstrap"):
            self.controller.set("alpha", "parked")
        self.session.close_workspace.assert_not_called()
        self.assertEqual(self.store.read(self.alpha)["checkpoint"], before["checkpoint"])

    def test_profile_switch_keeps_its_boot_only_when_the_ending_session_stops_it(self):
        self.controller.profile("focus")
        self.assertNotIn("boot_id", self.store.read_profile())
        self.controller.set("beta", "active")
        with patch.object(lifecycle, "_ending", return_value="logging out"):
            outcomes = self.controller.profile("focus")
        self.assertEqual({row["state"] for row in outcomes.values()}, {"failed"})
        self.assertEqual(self.store.read_profile()["boot_id"], "fixture-boot")
        # A switch that fails on its own is not finished at the next login.
        with patch.object(self.controller, "set", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.controller.profile("focus")
        self.assertNotIn("boot_id", self.store.read_profile())

    def _interrupted_switch(self, boot_id: str) -> None:
        """Power-off stopped a switch to `focus` before it parked Beta; this is the next boot."""
        for workspace in (self.alpha, self.beta):
            state = self.store.read(workspace)
            state["observation"]["boot_id"] = "old-boot"
            self.store.write(workspace, state)
        self.store.write_profile({"version": 1, "id": "focus", "token": "a" * 32,
                                  "targets": self.config.profiles["focus"],
                                  "outcomes": {"alpha": {"state": "verified", "desired": "active"}},
                                  "boot_id": boot_id})
        self.session.restore_workspace.reset_mock()

    def test_login_finishes_a_profile_switch_that_the_end_of_the_session_stopped(self):
        self._interrupted_switch("old-boot")
        outcomes = self.controller.login()
        self.assertEqual(outcomes, {"alpha": {"state": "verified"},
                                    "beta": {"state": "skipped", "detail": "verified parked workspace"}})
        beta = self.store.read(self.beta)
        self.assertEqual((beta["desired"], beta["observed"], beta["phase"]), ("parked", "parked", "idle"))
        self.assertEqual([call.args[0] for call in self.session.restore_workspace.call_args_list], ["Alpha"])
        self.assertNotIn("boot_id", self.store.read_profile())
        # The request is finished once: a later change survives the next login.
        self.controller.set("beta", "active")
        self.controller.login()
        self.assertEqual(self.store.read(self.beta)["desired"], "active")

    def test_login_opens_a_parked_workspace_that_the_stopped_switch_wanted_open(self):
        self.config.profiles["wide"] = {"alpha": "active", "beta": "active"}
        self.controller.set("beta", "parked")
        self._interrupted_switch("old-boot")
        self.store.write_profile({**self.store.read_profile(), "id": "wide", "targets": self.config.profiles["wide"]})
        outcomes = self.controller.login()
        self.assertEqual(outcomes, {"alpha": {"state": "verified"}, "beta": {"state": "verified"}})
        beta = self.store.read(self.beta)
        self.assertEqual((beta["desired"], beta["observed"], beta["phase"]), ("active", "active", "idle"))
        self.assertEqual(sorted(call.args[0] for call in self.session.restore_workspace.call_args_list),
                         ["Alpha", "Beta"])

    def test_login_leaves_a_switch_of_this_boot_or_of_a_changed_profile_alone(self):
        for boot_id, targets in (("fixture-boot", None), ("old-boot", {"alpha": "parked", "beta": "active"})):
            with self.subTest(boot_id=boot_id):
                self._interrupted_switch(boot_id)
                if targets:
                    self.config.profiles["focus"] = targets
                self.controller.login()
                self.assertEqual(self.store.read(self.beta)["desired"], "active")
                self.assertEqual(self.store.read(self.alpha)["desired"], "active")

    def test_login_skips_parked_and_interrupted_and_keeps_other(self):
        self.controller.set("alpha", "parked")
        beta = self.store.read(self.beta)
        beta["observation"]["boot_id"] = "old-boot"
        self.store.write(self.beta, beta)
        self.session.restore_workspace.reset_mock()
        outcomes = self.controller.login()
        self.assertEqual(outcomes["alpha"]["state"], "skipped")
        self.assertEqual(outcomes["beta"]["state"], "verified")
        self.assertEqual(self.session.restore_workspace.call_args.args[0], "Beta")

    @staticmethod
    def _quiet_leases(leases):
        @contextlib.contextmanager
        def lease(app_ids, *, label):
            leases.append(label)
            yield
        return lease

    def test_login_holds_one_quiet_lease_across_every_workspace(self):
        beta = self.store.read(self.beta)
        beta["observation"]["boot_id"] = "old-boot"
        self.store.write(self.beta, beta)
        leases = []
        with patch.object(lifecycle.desktop, "quiet_restore", self._quiet_leases(leases)):
            outcomes = self.controller.login()
        self.assertEqual(outcomes["beta"]["state"], "verified")
        self.session.restore_workspace.assert_called()
        self.assertEqual(leases, ["login"])

    def test_opening_a_workspace_holds_its_own_quiet_lease(self):
        self.controller.set("alpha", "parked")
        leases = []
        with patch.object(lifecycle.desktop, "quiet_restore", self._quiet_leases(leases)):
            self.controller.set("alpha", "active")
        self.session.restore_workspace.assert_called()
        self.assertEqual(leases, ["alpha"])

    def test_profile_continues_independently_after_park_failure(self):
        self.session.prepare_park.side_effect = StateError("dirty document")
        before = self.store.read(self.beta)
        outcomes = self.controller.profile("focus")
        self.assertEqual(outcomes["beta"]["state"], "failed")
        self.assertEqual(outcomes["alpha"], {"state": "verified", "desired": "active"})
        self.assertEqual(outcomes["beta"]["desired"], "parked")
        self.assertEqual(self.store.read(self.beta), before)
        self.assertEqual(json.loads((self.store.root / "profile.json").read_text())["outcomes"], outcomes)

    def _singleton_recipe(self, workspace, wid, index):
        snapshot = recipe()
        snapshot["social_apps"] = records()
        saved = dict(placement(), workspace=index, workspace_name=workspace.name, _native_id=wid)
        snapshot["social_apps"]["discord"] = {"running": True, "mode": "windowed", "windows": [saved]}
        return snapshot

    def test_singleton_owner_retains_native_window_through_other_profile_operations(self):
        self.config.singleton_owners["discord"] = "alpha"
        state = self.store.read(self.alpha)
        self.store.publish(self.alpha, state, self._singleton_recipe(self.alpha, 41, 0))
        active = native(41, 0, app="discord")
        self.desktop.return_value = shell(active)
        before = self.store.read(self.alpha)
        outcomes = self.controller.profile("focus")
        self.assertTrue(all(row["state"] == "verified" for row in outcomes.values()))
        self.assertEqual(self.store.read(self.alpha), before)
        self.assertEqual(self.session.close_workspace.call_args.args[0]["name"], "Beta")
        self.assertEqual(self.controller.checkpoint(workspace_id="beta")["beta"]["state"], "skipped")
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertNotIn("social_apps", self.session.restore_workspace.call_args.args[1])
        self.assertEqual(self.desktop()["windows"], [active])
        self.assertEqual(self.controller.checkpoint(workspace_id="beta")["beta"]["state"], "verified")
        self.session.capture_workspaces.side_effect = lambda names: ({
            name: self._singleton_recipe(self.alpha, 41, 0) if name == self.alpha.name else recipe()
            for name in names}, {})
        self.assertEqual({key: value["state"] for key, value in self.controller.checkpoint().items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual(self.store.recipe(self.alpha, self.store.read(self.alpha))["social_apps"]["discord"]["windows"][0]["_native_id"], 41)

    def _saved(self, workspace, wid, index, created):
        snapshot = dict(self._singleton_recipe(workspace, wid, index), created_at=created)
        self.store.publish(workspace, self.store.read(workspace), snapshot)
        return snapshot

    def _discord(self, workspace):
        saved = self.store.recipe(workspace, self.store.read(workspace)).get("social_apps") or {}
        return saved.get("discord", {}).get("windows", [])

    def test_singleton_saved_elsewhere_is_not_reopened_while_its_window_is_open(self):
        self.config.singleton_owners["discord"] = "alpha"
        self.controller.set("beta", "parked")
        self._saved(self.beta, 42, 1, "2026-01-01T00:00:00+00:00")
        self.desktop.return_value = shell(native(41, 0, app="discord"))
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        restored = self.session.restore_workspace.call_args.args[1]
        self.assertEqual(restored["social_apps"]["discord"], {"running": False, "mode": "stopped", "windows": []})
        self.assertEqual(self._discord(self.beta)[0]["_native_id"], 42)
        self.assertEqual(self.desktop()["windows"], [native(41, 0, app="discord")])

    def test_singleton_without_a_window_belongs_to_its_newest_saved_workspace(self):
        self.config.singleton_owners["discord"] = "beta"
        self.assertEqual(self.controller._singleton_owner("discord", shell()), "beta")
        older = self._saved(self.alpha, 41, 0, "2026-01-01T00:00:00+00:00")
        self.assertEqual(self.controller._singleton_owner("discord", shell()), "alpha")
        newer = self._saved(self.beta, 42, 1, "2026-01-01T00:05:00+00:00")
        self.assertEqual(self.controller._singleton_owner("discord", shell()), "beta")
        self.assertEqual(self.controller._owned_recipe(self.alpha, older)["social_apps"]["discord"]["windows"], [])
        self.assertIs(self.controller._owned_recipe(self.beta, newer), newer)
        self.assertEqual(self.controller._singleton_owner("discord", shell(native(43, 0, app="discord"))), "alpha")

    def test_singleton_moved_to_another_workspace_is_saved_there_in_one_pass(self):
        self.config.singleton_owners["discord"] = "alpha"
        self._saved(self.alpha, 41, 0, "2026-01-01T00:00:00+00:00")
        self.desktop.return_value = shell(native(41, 1, app="discord"))
        moved = dict(self._singleton_recipe(self.beta, 41, 1), created_at="2026-01-01T00:05:00+00:00")
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: moved if name == self.beta.name else recipe() for name in names}, {})
        self.assertEqual({key: value["state"] for key, value in self.controller.checkpoint().items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual(self._discord(self.alpha), [])
        self.assertEqual(self._discord(self.beta)[0]["_native_id"], 41)

    def test_singleton_stays_saved_where_it_was_until_its_new_workspace_saves_it(self):
        self.config.singleton_owners["discord"] = "alpha"
        self._saved(self.alpha, 41, 0, "2026-01-01T00:00:00+00:00")
        self.desktop.return_value = shell(native(41, 1, app="discord"))
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: recipe() for name in names if name != self.beta.name}, {self.beta.name: "capture refused"})
        outcomes = self.controller.checkpoint()
        self.assertEqual(outcomes["beta"], {"state": "failed", "detail": "capture refused"})
        self.assertEqual(outcomes["alpha"]["state"], "failed")
        self.assertIn("1 saved window(s) are missing", outcomes["alpha"]["detail"])
        self.assertEqual(self._discord(self.alpha)[0]["_native_id"], 41)

    def test_singleton_parks_with_the_workspace_that_holds_its_window(self):
        self.config.singleton_owners["discord"] = "alpha"
        held = self._singleton_recipe(self.beta, 41, 1)
        self.desktop.return_value = shell(native(41, 1, app="discord"))
        self.session.prepare_park.side_effect = lambda name, token, **kwargs: {
            "name": name, "token": token, "epoch": "current", "boot_id": "fixture-boot",
            "originals": {"41": {"pid": 4100, "workspace": 1}}, "snapshot": held, "close_safe_apps": []}

        def close(_entry, *, before_effect, **kwargs):
            before_effect()
            self.desktop.return_value = shell()

        self.session.close_workspace.side_effect = close
        self.assertEqual(self.controller.set("beta", "parked")["observed"], "parked")
        self.assertEqual(self.session.close_workspace.call_args.args[0]["name"], "Beta")
        self.assertEqual(self._discord(self.beta)[0]["_native_id"], 41)
        self.assertEqual(self.controller._singleton_owner("discord", shell()), "beta")

    def test_singleton_on_every_workspace_fences_owner_and_scope_before_parking(self):
        self.config.singleton_owners["discord"] = "alpha"
        everywhere = dict(native(41, 1, app="discord"), sticky=True)
        self.desktop.return_value = shell(everywhere)
        alpha, beta = self.store.read(self.alpha), self.store.read(self.beta)
        self.assertEqual(self.controller.checkpoint()["alpha"]["state"], "failed")
        self.assertEqual(self.controller.checkpoint()["beta"]["state"], "failed")
        with self.assertRaisesRegex(StateError, "move the shared window to Alpha"):
            self.controller.set("beta", "parked")
        with self.assertRaisesRegex(StateError, "move the shared window to Alpha"):
            self.controller.set("alpha", "active")
        self.assertEqual(self.store.read(self.alpha), alpha)
        self.assertEqual(self.store.read(self.beta), beta)
        self.session.capture_workspaces.assert_not_called()
        self.session.prepare_park.assert_not_called()
        self.assertEqual(self.desktop()["windows"], [everywhere])

    def test_singleton_window_moved_into_a_parking_workspace_is_left_open(self):
        self.config.singleton_owners["discord"] = "alpha"
        self.desktop.return_value = shell(native(41, 0, app="discord"))
        applied = Mock()

        def close(_entry, *, before_effect, **kwargs):
            self.desktop.return_value = shell(native(41, 1, app="discord"))
            before_effect()
            applied()

        self.session.close_workspace.side_effect = close
        before = self.store.read(self.beta)
        with self.assertRaisesRegex(StateError, "new windows appeared during parking"):
            self.controller.set("beta", "parked")
        self.assertEqual(self.store.read(self.beta)["checkpoint"], before["checkpoint"])
        self.assertEqual(self.desktop()["windows"], [native(41, 1, app="discord")])

    def test_singleton_that_leaves_a_parking_workspace_follows_its_window(self):
        self.config.singleton_owners["discord"] = "alpha"
        saved = self._singleton_recipe(self.alpha, 41, 0)
        self.store.publish(self.alpha, self.store.read(self.alpha), saved)
        self.desktop.return_value = shell(native(41, 0, app="discord"))
        self.session.prepare_park.side_effect = lambda name, token, **kwargs: {
            "name": name, "token": token, "epoch": "current", "boot_id": "fixture-boot",
            "originals": {"41": {"pid": 4100, "workspace": 0}}, "snapshot": saved, "close_safe_apps": []}

        def close(_entry, *, before_effect, **kwargs):
            before_effect()
            self.desktop.return_value = shell(native(41, 1, app="discord"))

        self.session.close_workspace.side_effect = close
        self.assertEqual(self.controller.set("alpha", "parked")["observed"], "parked")
        self.assertEqual(self.desktop()["windows"], [native(41, 1, app="discord")])
        self.assertEqual(self.controller._singleton_owner("discord", self.desktop()), "beta")

    def test_priority_change_leaves_a_singleton_that_moved_where_it_is(self):
        self.config.singleton_owners["discord"] = "alpha"
        self.desktop.return_value = shell(native(41, 0, app="discord"))
        before = self.store.read(self.alpha)

        def change_priority(*_args, **_kwargs):
            self.desktop.return_value = shell(native(41, 1, app="discord"))
            return {"managed_units": 0}

        with patch.object(lifecycle.runtime, "priorities", side_effect=change_priority):
            state = self.controller.set("alpha", "background")
        self.assertEqual((state["desired"], state["observed"], state["phase"]), ("background", "background", "idle"))
        self.assertEqual(state["checkpoint"], before["checkpoint"])
        self.session.restore_workspace.assert_not_called()
        self.session.close_workspace.assert_not_called()

    def test_profile_never_claims_verified_for_partial_return(self):
        with patch.object(self.controller, "set", return_value={"desired": "parked", "observed": "partial", "phase": "opening"}):
            outcomes = self.controller.profile("focus")
        self.assertEqual(outcomes["alpha"]["state"], "failed")
        self.assertEqual(outcomes["beta"]["state"], "failed")
        self.assertEqual(outcomes["beta"]["desired"], "parked")

    def test_background_and_active_only_change_priority(self):
        one = self.controller.set("alpha", "background")
        two = self.controller.set("alpha", "active")
        self.assertEqual(one["observed"], "background")
        self.assertEqual(two["observed"], "active")
        self.session.restore_workspace.assert_not_called()
        self.session.close_workspace.assert_not_called()

    def test_repeated_active_does_not_replay_but_explicit_reconcile_does(self):
        self.controller.set("alpha", "active")
        self.session.restore_workspace.assert_not_called()
        self.controller.reconcile("alpha")
        self.session.restore_workspace.assert_called_once()

    def test_partial_idle_profile_does_not_implicitly_replay_closed_windows(self):
        state = self.store.read(self.alpha)
        state.update(observed="partial", attention=["missing managed process"])
        self.store.write(self.alpha, state)
        with self.assertRaisesRegex(StateError, "explicitly reconcile"):
            self.controller.set("alpha", "active")
        self.session.restore_workspace.assert_not_called()
        self.controller.reconcile("alpha")
        self.session.restore_workspace.assert_called_once()

    def _publish_window_checkpoint(self, workspace, *windows):
        state = self.store.read(workspace)
        state.update(checkpoint_observation=state["observation"],
                     checkpoint_windows={str(wid): {"pid": wid * 100, "workspace": index}
                                         for wid, index, _ in windows})
        return self.store.publish(workspace, state, recipe(*windows))

    def test_profile_retains_common_live_workspace_despite_additional_windows(self):
        for desired in ("active", "background"):
            with self.subTest(desired=desired):
                app = Application("worker", self.alpha.id, ("/usr/bin/sleep", "10"), stateless=True)
                self.config = Configuration(self.config.workspaces,
                                            {"focus": {"alpha": desired, "beta": "parked"}},
                                            {app.id: app}, True)
                self.controller.config = self.config
                state = self._publish_window_checkpoint(self.alpha, (11, 0, "file:///example/11"))
                state.update(desired=desired, observed=desired,
                             runtime={app.id: {"workspace": self.alpha.id, "application": app.id}})
                before = self.store.write(self.alpha, state)
                self.desktop.return_value = shell(native(11), native(12))
                self.session.reset_mock()
                current = {"state": "running", "measured": {"populated": True}}
                with patch.object(lifecycle.state_store, "load_config", return_value=self.config), \
                        patch.object(lifecycle.runtime, "verify_headless", return_value=current) as verify, \
                        patch.object(lifecycle.runtime, "observe", return_value=current) as observe, \
                        patch.object(lifecycle.runtime, "priorities") as priorities:
                    outcome = self.controller.profile("focus")["alpha"]
                    self.assertEqual(outcome["state"], "verified")
                    self.assertTrue(verify.called or observe.called)
                    priorities.assert_not_called()
                    row = self.controller.list()["workspaces"][0]
                self.assertEqual(row["desired"], desired)
                self.assertEqual(row["observed"], desired)
                self.assertEqual(row["windows"], 2)
                self.assertIn("checkpoint", row["detail"])
                self.assertEqual(self.store.read(self.alpha)["checkpoint"], before["checkpoint"])
                self.assertEqual(self.desktop.return_value["windows"], [native(11), native(12)])
                self.session.capture_workspaces.assert_not_called()
                self.session.restore_workspace.assert_not_called()
                self.assertNotIn("Alpha", [call.args[0] for call in self.session.prepare_park.call_args_list])

    def test_missing_window_checkpoint_keeps_common_workspace_live_and_old_recipe(self):
        # Saved in an earlier session and not open now: not a window closed here.
        published = self._publish_window_checkpoint(self.alpha, (11, 0, "file:///example/11"))
        before = self.store.write(self.alpha, {**published, "checkpoint_observation": {"boot_id": "old-boot", "epoch": "old-epoch"}})
        result = self.controller.checkpoint(workspace_id="alpha")["alpha"]
        self.assertEqual(result["state"], "failed")
        state = self.store.read(self.alpha)
        self.assertEqual(state["checkpoint"], before["checkpoint"])
        self.assertEqual(state["observed"], "active")
        self.assertIn("1 saved window(s) are missing", result["detail"])
        self.assertIn("checkpoint --accept-closed --workspace alpha", result["detail"])
        self.assertTrue(state["checkpoint_attention"])
        self.assertEqual(workspace_switch._native_ids(self.store.recipe(self.alpha, state)), [11])
        self.session.capture_workspaces.reset_mock()
        self.assertEqual(self.controller.profile("focus")["alpha"]["state"], "verified")
        row = self.controller.list()["workspaces"][0]
        self.assertEqual(row["observed"], "active")
        self.assertTrue(row["detail"])
        self.assertEqual(self.store.read(self.alpha)["checkpoint"], before["checkpoint"])
        self.session.capture_workspaces.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def _move_windows(self, alpha, beta):
        """The user moved windows: each workspace now captures the ones it holds."""
        self.desktop.return_value = shell(*(native(wid, 0) for wid, _, _ in alpha),
                                          *(native(wid, 1) for wid, _, _ in beta))
        self.session.capture_workspaces.side_effect = lambda names, **_kwargs: (
            {name: recipe(*(alpha if name == self.alpha.name else beta)) for name in names}, {})

    def _saved_ids(self, workspace):
        return workspace_switch._native_ids(self.store.recipe(workspace, self.store.read(workspace)))

    def test_window_moved_to_another_workspace_is_saved_there_in_one_pass(self):
        first, second = (11, 0, "file:///example/11"), (12, 0, "file:///example/12")
        self._publish_window_checkpoint(self.alpha, first, second)
        self._publish_window_checkpoint(self.beta)
        self._move_windows([first], [(12, 1, "file:///example/12")])
        self.assertEqual({key: value["state"] for key, value in self.controller.checkpoint().items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual(self._saved_ids(self.alpha), [11])
        self.assertEqual(self._saved_ids(self.beta), [12])

    def test_window_moved_after_a_restore_is_saved_there_in_one_pass(self):
        # A restore witnesses the new windows, whose IDs differ from the recipe's.
        state = self.store.read(self.alpha)
        state.update(checkpoint_observation=state["observation"],
                     checkpoint_windows={"11": {"pid": 1100, "workspace": 0}, "12": {"pid": 1200, "workspace": 0}})
        self.store.publish(self.alpha, state, recipe((5, 0, "file:///example/11"), (6, 0, "file:///example/12")))
        self._publish_window_checkpoint(self.beta)
        self._move_windows([(11, 0, "file:///example/11")], [(12, 1, "file:///example/12")])
        self.assertEqual({key: value["state"] for key, value in self.controller.checkpoint().items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual(self._saved_ids(self.alpha), [11])
        self.assertEqual(self._saved_ids(self.beta), [12])

    def test_window_moved_from_a_partly_restored_workspace_is_not_missing(self):
        # The restore witnessed two windows; the user reopened the third by hand.
        state = self.store.read(self.alpha)
        state.update(checkpoint_observation=state["observation"],
                     checkpoint_windows={"11": {"pid": 1100, "workspace": 0}, "12": {"pid": 1200, "workspace": 0}})
        self.store.publish(self.alpha, state, recipe(
            (5, 0, "file:///example/11"), (6, 0, "file:///example/12"), (7, 0, "file:///example/13")))
        self._publish_window_checkpoint(self.beta)
        self._move_windows([(11, 0, "file:///example/11"), (13, 0, "file:///example/13")], [(12, 1, "file:///example/12")])
        self.assertEqual({key: value["state"] for key, value in self.controller.checkpoint().items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual((self._saved_ids(self.alpha), self._saved_ids(self.beta)), ([11, 13], [12]))

    def test_window_moved_where_it_is_not_saved_yet_stays_saved_where_it_was(self):
        first, second = (11, 0, "file:///example/11"), (12, 0, "file:///example/12")
        self._publish_window_checkpoint(self.alpha, first, second)
        self._publish_window_checkpoint(self.beta)
        self._move_windows([first], [(12, 1, "file:///example/12")])
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: recipe(first) for name in names if name != self.beta.name}, {self.beta.name: "capture refused"})
        outcomes = self.controller.checkpoint()
        self.assertEqual(outcomes["beta"], {"state": "failed", "detail": "capture refused"})
        self.assertIn("1 saved window(s) are missing", outcomes["alpha"]["detail"])
        self.assertEqual(self._saved_ids(self.alpha), [11, 12])

    def test_window_closed_in_this_session_leaves_the_checkpoint_without_acceptance(self):
        first, second = (11, 0, "file:///example/11"), (12, 0, "file:///example/12")
        self._publish_window_checkpoint(self.alpha, first, second)
        self._move_windows([first], [])
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"], {"state": "verified"})
        self.assertEqual(self._saved_ids(self.alpha), [11])

    def test_final_save_takes_a_window_as_closed_only_if_it_was_gone_before_the_save(self):
        first, second = (11, 0, "file:///example/11"), (12, 0, "file:///example/12")
        # Applications quit around the final save: a window that closed while
        # the save waited, or whose process quit, was not closed by the user.
        for ending, running, saved in ((frozenset({11}), True, [11]), (frozenset({11, 12}), True, [11, 12]),
                                       (frozenset({11}), False, [11, 12]), (None, True, [11, 12])):
            with self.subTest(ending=ending, running=running):
                self._publish_window_checkpoint(self.alpha, first, second)
                self._move_windows([first], [])
                with patch.object(lifecycle, "_running", side_effect=lambda pid: running and pid == 1200), \
                        patch.object(lifecycle, "_ending", return_value=None):
                    outcome = self.controller.checkpoint(final=True, ending=ending, workspace_id="alpha")["alpha"]
                self.assertEqual(outcome["state"], "verified" if saved == [11] else "failed")
                self.assertEqual(self._saved_ids(self.alpha), saved)

    def test_new_window_no_provider_captures_is_reported_instead_of_blocking(self):
        first = (11, 0, "file:///example/11")
        self._publish_window_checkpoint(self.alpha, first)
        self.desktop.return_value = shell(native(11, 0), native(13, 0, app="other-browser-profile"))
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: {**recipe(first), "_unsaved_windows": [13]} for name in names if name == self.alpha.name}, {})
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"], {"state": "verified"})
        state = self.store.read(self.alpha)
        self.assertEqual(self._saved_ids(self.alpha), [11])
        self.assertTrue(any("Not saved" in item and "other-browser-profile" in item for item in state["attention"]))
        self.assertNotIn("_unsaved_windows", self.store.recipe(self.alpha, state))

    def test_uncaptured_window_that_closed_after_its_capture_is_not_named(self):
        first = (11, 0, "file:///example/11")
        self._publish_window_checkpoint(self.alpha, first)
        self.desktop.return_value = shell(native(11, 0))
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: {**recipe(first), "_unsaved_windows": [13]} for name in names if name == self.alpha.name}, {})
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"], {"state": "verified"})
        self.assertFalse(any("Not saved" in item for item in self.store.read(self.alpha)["attention"]))

    def test_window_of_an_app_with_an_uncaptured_window_open_may_be_replaced_not_closed(self):
        first, second = (11, 0, "file:///example/11"), (12, 0, "file:///example/12")
        for app, outcome, saved in (("nemo", "failed", [11, 12]), ("other-browser-profile", "verified", [11])):
            with self.subTest(app=app):
                self._publish_window_checkpoint(self.alpha, first, second)
                # Window 12 is gone; a new window 14 that no provider captured is open.
                self.desktop.return_value = shell(native(11, 0), native(14, 0, app=app))
                self.session.capture_workspaces.side_effect = lambda names: (
                    {name: {**recipe(first), "_unsaved_windows": [14]} for name in names if name == self.alpha.name}, {})
                self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"]["state"], outcome)
                self.assertEqual(self._saved_ids(self.alpha), saved)

    def test_saved_window_no_provider_captures_keeps_the_last_good_recipe(self):
        first, second = (11, 0, "file:///example/11"), (12, 0, "file:///example/12")
        before = self._publish_window_checkpoint(self.alpha, first, second)
        self.desktop.return_value = shell(native(11, 0), native(12, 0))
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: {**recipe(first), "_unsaved_windows": [12]} for name in names if name == self.alpha.name}, {})
        outcome = self.controller.checkpoint(workspace_id="alpha")["alpha"]
        self.assertEqual(outcome["state"], "failed")
        self.assertIn("could not be captured", outcome["detail"])
        self.assertEqual(self.store.read(self.alpha)["checkpoint"], before["checkpoint"])
        self.assertEqual(self._saved_ids(self.alpha), [11, 12])

    def test_window_closed_after_it_moved_is_closed_everywhere_it_was_saved(self):
        first, second = (11, 0, "file:///example/11"), (12, 0, "file:///example/12")
        self._publish_window_checkpoint(self.alpha, first, second)
        self._publish_window_checkpoint(self.beta, (12, 1, "file:///example/12"))
        self._move_windows([first], [])
        self.assertEqual({key: value["state"] for key, value in self.controller.checkpoint().items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual(self._saved_ids(self.alpha), [11])
        self.assertEqual(self._saved_ids(self.beta), [])

    def test_windows_that_swapped_workspaces_stay_saved_until_one_side_is_accepted(self):
        self._publish_window_checkpoint(self.alpha, (11, 0, "file:///example/11"))
        self._publish_window_checkpoint(self.beta, (12, 1, "file:///example/12"))
        self._move_windows([(12, 0, "file:///example/12")], [(11, 1, "file:///example/11")])
        outcomes = self.controller.checkpoint()
        self.assertTrue(all("1 saved window(s) are missing" in row["detail"] for row in outcomes.values()))
        self.assertEqual((self._saved_ids(self.alpha), self._saved_ids(self.beta)), ([11], [12]))
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha", accept_closed=True)["alpha"]["state"], "verified")
        self.assertEqual(self.controller.checkpoint()["beta"]["state"], "verified")
        self.assertEqual((self._saved_ids(self.alpha), self._saved_ids(self.beta)), ([12], [11]))

    def test_window_that_another_workspace_only_restored_is_not_saved_there_yet(self):
        first = (11, 0, "file:///example/11")
        self._publish_window_checkpoint(self.alpha, first, (12, 0, "file:///example/12"))
        # Beta's witness names the window it restored, not a record of its own recipe.
        state = self.store.read(self.beta)
        state.update(checkpoint_observation=state["observation"], checkpoint_windows={"12": {"pid": 1200, "workspace": 1}})
        self.store.publish(self.beta, state, recipe((7, 1, "file:///example/12")))
        self._move_windows([first], [(12, 1, "file:///example/12")])
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: recipe(first) for name in names if name != self.beta.name}, {self.beta.name: "capture refused"})
        self.assertIn("1 saved window(s) are missing", self.controller.checkpoint()["alpha"]["detail"])
        self.assertEqual(self._saved_ids(self.alpha), [11, 12])

    def test_window_saved_elsewhere_in_an_earlier_session_has_not_moved_there(self):
        first = (11, 0, "file:///example/11")
        self._publish_window_checkpoint(self.alpha, first, (12, 0, "file:///example/12"))
        # Native IDs and PIDs repeat across desktop sessions.
        state = self.store.read(self.beta)
        state.update(checkpoint_observation={"boot_id": "fixture-boot", "epoch": "earlier"},
                     checkpoint_windows={"12": {"pid": 1200, "workspace": 1}})
        self.store.publish(self.beta, state, recipe((12, 1, "file:///example/12")))
        self._move_windows([first], [(12, 1, "file:///example/12")])
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: recipe(first) for name in names if name != self.beta.name}, {self.beta.name: "capture refused"})
        self.assertIn("1 saved window(s) are missing", self.controller.checkpoint()["alpha"]["detail"])
        self.assertEqual(self._saved_ids(self.alpha), [11, 12])

    def test_restored_windows_stay_checkpointable_after_a_singleton_moved_away(self):
        self.config.singleton_owners["discord"] = "alpha"
        saved = dict(self._singleton_recipe(self.alpha, 41, 0), created_at="2026-01-01T00:00:00+00:00")
        saved["file_manager"] = recipe((11, 0, "file:///example/11"))["file_manager"]
        # The restore reopened only the file manager, under a new ID.
        state = self.store.read(self.alpha)
        state.update(checkpoint_observation=state["observation"], checkpoint_windows={"21": {"pid": 2100, "workspace": 0}})
        self.store.publish(self.alpha, state, saved)
        self._saved(self.beta, 42, 1, "2026-01-01T00:05:00+00:00")
        self.desktop.return_value = shell(native(21, 0), native(42, 1, app="discord"))
        # Edited content is checkpointed by native identity within one session.
        self.session.capture_workspaces.side_effect = lambda names: (
            {name: recipe((21, 0, "file:///example/edited")) for name in names}, {})
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"]["state"], "verified")
        self.assertEqual(self._saved_ids(self.alpha), [21])

    def test_parking_leaves_a_window_that_moved_to_a_workspace_which_saved_it(self):
        first = (11, 0, "file:///example/11")
        self._publish_window_checkpoint(self.alpha, first, (12, 0, "file:///example/12"))
        self._publish_window_checkpoint(self.beta, (12, 1, "file:///example/12"))
        self.desktop.return_value = shell(native(11, 0), native(12, 1))
        self.session.prepare_park.side_effect = lambda name, token, **kwargs: {
            "name": name, "token": token, "epoch": "current", "boot_id": "fixture-boot",
            "originals": {"11": {"pid": 1100, "workspace": 0}}, "snapshot": recipe(first), "close_safe_apps": []}

        def close(_entry, *, before_effect, **kwargs):
            before_effect()
            self.desktop.return_value = shell(native(12, 1))

        self.session.close_workspace.side_effect = close
        self.assertEqual(self.controller.set("alpha", "parked")["observed"], "parked")
        self.assertEqual(self._saved_ids(self.alpha), [11])
        self.assertEqual(self.store.read(self.alpha)["recovery_attention"], [])
        self.assertEqual(self.desktop()["windows"], [native(12, 1)])

    def test_disabled_migration_prepare_preserves_previous_recipe_until_explicit_acceptance(self):
        disabled = Configuration(self.config.workspaces, self.config.profiles, {}, False)
        self.controller.config = disabled
        before = self._publish_window_checkpoint(self.alpha, (11, 0, "file:///example/11"))
        old_path = self.store._checkpoint_path(self.alpha, before["checkpoint"])
        old_bytes = old_path.read_bytes()
        neighbor = self.store.read(self.beta)
        with patch.object(lifecycle_store, "load_config", return_value=disabled):
            self.assertEqual(self.controller.checkpoint(prepare=True, workspace_id="alpha")["alpha"]["state"], "failed")
            self.assertEqual(self.store.read(self.alpha)["checkpoint"], before["checkpoint"])
            accepted = self.controller.checkpoint(prepare=True, accept_closed=True, workspace_id="alpha")
            self.assertEqual(accepted["alpha"]["state"], "verified")
            state = self.store.read(self.alpha)
            self.assertNotEqual(state["checkpoint"], before["checkpoint"])
            self.assertEqual(state["recovery_checkpoints"], [before["checkpoint"]])
            self.assertEqual(workspace_switch._native_ids(self.store.recipe(self.alpha, state)), [])
            self.assertTrue(state["recovery_attention"])
            # A later ordinary preparation cannot discard pinned migration history.
            self.assertEqual(self.controller.checkpoint(prepare=True, workspace_id="alpha")["alpha"]["state"], "verified")
            self.assertEqual(self.store.read(self.alpha)["recovery_checkpoints"], [before["checkpoint"]])
        self.assertEqual(old_path.read_bytes(), old_bytes)
        self.assertEqual(self.store.read(self.beta), neighbor)
        self.session.restore_workspace.assert_not_called()
        self.session.close_workspace.assert_not_called()

    def test_profile_repairs_only_legacy_missing_window_checkpoint_partial(self):
        before = self._publish_window_checkpoint(self.alpha, (11, 0, "file:///example/11"))
        before.update(observed="partial", attention=[
            "previous windows are missing; last-good recipe retained (checkpoint --accept-closed requires explicit intent)"])
        self.store.write(self.alpha, before)
        self.assertEqual(self.controller.profile("focus")["alpha"]["state"], "verified")
        after = self.store.read(self.alpha)
        self.assertEqual(after["checkpoint"], before["checkpoint"])
        self.assertEqual(after["observed"], "active")
        self.assertTrue(self.controller.list()["workspaces"][0]["detail"])
        self.session.capture_workspaces.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_profile_does_not_repair_unrelated_idle_partial(self):
        before = self.store.read(self.alpha)
        before.update(observed="partial", attention=["missing managed process"])
        before = self.store.write(self.alpha, before)
        self.assertEqual(self.controller.profile("focus")["alpha"]["state"], "failed")
        self.assertEqual(self.store.read(self.alpha), before)
        self.session.restore_workspace.assert_not_called()

    def test_profile_common_workspace_refuses_unexpected_stopped_runtime(self):
        app = Application("worker", self.alpha.id, ("/usr/bin/sleep", "10"), stateless=True)
        config = Configuration(self.config.workspaces, self.config.profiles, {app.id: app}, True)
        self.controller.config = config
        state = self.store.read(self.alpha)
        state["runtime"] = {app.id: {"workspace": self.alpha.id, "application": app.id}}
        before = self.store.write(self.alpha, state)
        with patch.object(lifecycle.state_store, "load_config", return_value=config), \
                patch.object(lifecycle.runtime, "verify_headless", return_value={"state": "stopped"}), \
                patch.object(lifecycle.runtime, "priorities") as priorities:
            result = self.controller.profile("focus")["alpha"]
        self.assertEqual(result["state"], "failed")
        self.assertIn("worker", result["detail"])
        self.assertEqual(self.store.read(self.alpha), before)
        priorities.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_profile_departure_saves_the_empty_live_recipe_after_its_window_closed(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        previous = before["checkpoint"]
        self.assertEqual(self.controller.profile("focus")["beta"]["state"], "verified")
        parked = self.store.read(self.beta)
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(parked["phase"], "idle")
        self.assertNotEqual(parked["checkpoint"], previous)
        # The window was closed in this session: nothing is missing, so nothing is pinned.
        self.assertNotIn(previous, parked.get("recovery_checkpoints", []))
        self.assertEqual(workspace_switch._native_ids(self.store.recipe(self.beta, parked)), [])
        entry = self.session.close_workspace.call_args.args[0]
        self.assertEqual(entry["originals"], {})
        self.assertEqual(workspace_switch._native_ids(entry["snapshot"]), [])
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertEqual(workspace_switch._native_ids(self.session.restore_workspace.call_args.args[1]), [])
        self.controller.set("beta", "active")
        self.session.restore_workspace.assert_called_once()
        # The earlier generation stays in history for a manual recovery.
        historical = self.store.recipe(self.beta, {**self.store.read(self.beta), "checkpoint": previous})
        self.assertEqual(workspace_switch._native_ids(historical), [22])

    def test_direct_park_saves_the_live_inventory_after_a_window_closed(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        parked = self.controller.set("beta", "parked")
        self.assertEqual(parked["observed"], "parked")
        self.assertNotIn(before["checkpoint"], parked.get("recovery_checkpoints", []))
        self.assertNotEqual(parked["checkpoint"], before["checkpoint"])
        self.assertEqual(workspace_switch._native_ids(self.store.recipe(self.beta, parked)), [])
        entry = self.session.close_workspace.call_args.args[0]
        self.assertEqual(entry["originals"], {})
        self.assertEqual(workspace_switch._native_ids(entry["snapshot"]), [])
        self.controller.set("beta", "active")
        self.assertEqual(workspace_switch._native_ids(self.session.restore_workspace.call_args.args[1]), [])
        self.controller.set("beta", "active")
        self.session.restore_workspace.assert_called_once()
        historical = self.store.recipe(self.beta, {**self.store.read(self.beta), "checkpoint": before["checkpoint"]})
        self.assertEqual(workspace_switch._native_ids(historical), [22])

    def test_direct_park_preserves_missing_window_recipe_from_prior_session(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        current = before["observation"]
        digest = before["checkpoint"]
        for field in ("observation", "checkpoint_observation"):
            with self.subTest(field=field):
                before = self.store.read(self.beta)
                before.update(desired="active", observed="active", phase="idle", transition=None,
                              receipts={}, observation=current, checkpoint_observation=current)
                before[field] = {"boot_id": "old-boot", "epoch": "old-epoch"}
                before = self.store.write(self.beta, before)
                parked = self.controller.set("beta", "parked")
                self.assertEqual(parked["observed"], "parked")
                self.assertEqual(parked["checkpoint"], digest)
                self.assertTrue(parked["checkpoint_attention"])
        self.session.close_workspace.assert_not_called()

    def test_profile_departure_closes_only_verified_surviving_window(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"),
                                                 (23, 1, "file:///example/23"))
        self.desktop.return_value = shell(native(23, 1))
        live_recipe = recipe((23, 1, "file:///example/23"))
        self.session.prepare_park.side_effect = lambda name, token, **kwargs: {
            "name": name, "token": token, "epoch": "current", "boot_id": "fixture-boot",
            "originals": {"23": {"pid": 2300, "workspace": 1}}, "snapshot": live_recipe, "close_safe_apps": []}

        def close(entry, *, before_effect, record, **kwargs):
            state = self.store.read(self.beta)
            self.assertEqual(state["phase"], "parking")
            self.assertNotIn(before["checkpoint"], state.get("recovery_checkpoints", []))
            self.assertEqual(workspace_switch._native_ids(entry["snapshot"]), [23])
            self.assertEqual(set(entry["originals"]), {"23"})
            before_effect()
            self.desktop.return_value = shell()
            record("23", {"action": "close", "state": "verified"})

        self.session.close_workspace.side_effect = close
        self.assertEqual(self.controller.profile("focus")["beta"]["state"], "verified")
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertEqual(workspace_switch._native_ids(self.session.restore_workspace.call_args.args[1]), [23])

    def test_profile_departure_fences_state_errors_and_preserves_earlier_recipe(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        self.session.prepare_park.side_effect = StateError("dirty document")
        outcome = self.controller.profile("focus")["beta"]
        self.assertEqual(outcome["state"], "failed")
        self.assertIn("dirty document", outcome["detail"])
        self.assertEqual(self.store.read(self.beta), before)
        self.session.close_workspace.assert_not_called()
        with self.assertRaisesRegex(StateError, "dirty document"):
            self.controller.set("beta", "parked")
        self.assertEqual(self.store.read(self.beta), before)
        self.session.prepare_park.side_effect = lambda name, token, **kwargs: {
            "name": name, "token": token, "epoch": "current", "boot_id": "fixture-boot", "originals": {},
            "snapshot": recipe(), "close_safe_apps": []}
        before["observation"] = {"boot_id": "old-boot", "epoch": "old-epoch"}
        before = self.store.write(self.beta, before)
        self.assertEqual(self.controller.profile("focus")["beta"]["state"], "verified")
        parked = self.store.read(self.beta)
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(parked["checkpoint"], before["checkpoint"])
        self.assertTrue(parked["checkpoint_attention"])
        self.session.close_workspace.assert_not_called()

    def test_force_park_closes_uncapturable_window_and_retains_previous_recipe(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        self.desktop.return_value = shell(native(22, 1, app="unknown"))
        self.session.prepare_park.side_effect = workspace_switch.SwitchBlocked(["uncapturable window"])
        self.session.capture_workspace.side_effect = workspace_switch.SwitchBlocked(["uncapturable window"])

        def close(wid, **kwargs):
            current = self.store.read(self.beta)
            self.assertEqual(current["phase"], "parking")
            self.assertEqual(current["checkpoint"], before["checkpoint"])
            self.assertTrue(current["transition"]["forced"])
            self.assertEqual(wid, 22)
            self.desktop.return_value = shell()

        with patch.object(lifecycle.lifecycle_force_park.lifecycle_force, "prepare_scope",
                          side_effect=workspace_switch.SwitchBlocked(["synthetic scope"])), \
                patch.object(lifecycle.desktop, "close_window", side_effect=close) as requested:
            parked = self.controller.set("beta", "parked")
        requested.assert_called_once()
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(parked["checkpoint"], before["checkpoint"])
        self.assertTrue(parked["checkpoint_attention"])
        self.assertEqual(parked["transition"]["originals"], {})
        self.session.close_workspace.assert_not_called()

    def test_activation_refuses_interrupted_forced_parking_with_uncaptured_window(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        self.desktop.return_value = shell(native(22, 1, app="unknown"), native(23, 1, app="unknown"))
        self.session.prepare_park.side_effect = workspace_switch.SwitchBlocked(["uncapturable window"])
        self.session.capture_workspace.side_effect = workspace_switch.SwitchBlocked(["uncapturable window"])

        def finish_close(entry, **kwargs):
            self.assertEqual(self.store.read(self.beta)["phase"], "parking")
            self.desktop.return_value = shell()

        with patch.object(lifecycle.lifecycle_force_park, "close", side_effect=StateError("interrupted")):
            with self.assertRaisesRegex(StateError, "interrupted"):
                self.controller.set("beta", "parked")
        self.session.restore_workspace.assert_not_called()
        interrupted = self.store.read(self.beta)
        with patch.object(lifecycle.lifecycle_force_park, "close", side_effect=finish_close) as close:
            with self.assertRaisesRegex(lifecycle.CommandError, "complete original workspace"):
                self.controller.set("beta", "background")
            close.assert_not_called()
            self.assertEqual(self.store.read(self.beta), interrupted)
            self.controller.set("beta", "parked")
        close.assert_called_once()
        active = self.controller.set("beta", "background")
        self.session.restore_workspace.assert_called_once()
        self.assertEqual((active["phase"], active["observed"]), ("idle", "background"))
        self.assertEqual(active["checkpoint"], before["checkpoint"])
        self.assertEqual(active["checkpoint_attention"], interrupted["checkpoint_attention"])
        self.assertTrue(active["recovery_attention"])

    def test_activation_can_recover_exact_interrupted_forced_parking(self):
        before = self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        self.desktop.return_value = shell(native(22, 1))
        self.session.prepare_park.side_effect = workspace_switch.SwitchBlocked(["manual close needed"])
        self.session.capture_workspace.side_effect = workspace_switch.SwitchBlocked(["capture interrupted"])
        with patch.object(lifecycle.lifecycle_force_park, "close", side_effect=StateError("interrupted")) as close:
            with self.assertRaisesRegex(StateError, "interrupted"):
                self.controller.set("beta", "parked")
            interrupted = self.store.read(self.beta)
            active = self.controller.set("beta", "background")
            close.assert_called_once()
        self.assertEqual(active["checkpoint"], before["checkpoint"])
        self.assertEqual(active["observed"], "background")
        self.session.restore_workspace.assert_called_once()
        self.assertEqual(self.session.restore_workspace.call_args.kwargs["originals"], interrupted["transition"]["originals"])

    def test_forced_parking_recovery_refuses_stale_checkpoint_observation(self):
        self._publish_window_checkpoint(self.beta, (22, 1, "file:///example/22"))
        self.desktop.return_value = shell(native(22, 1))
        self.session.prepare_park.side_effect = workspace_switch.SwitchBlocked(["manual close needed"])
        self.session.capture_workspace.side_effect = workspace_switch.SwitchBlocked(["capture interrupted"])
        with patch.object(lifecycle.lifecycle_force_park, "close", side_effect=StateError("interrupted")):
            with self.assertRaisesRegex(StateError, "interrupted"):
                self.controller.set("beta", "parked")
        interrupted = self.store.read(self.beta)
        self.store.write(self.beta, {**interrupted, "checkpoint_observation": {"boot_id": "old", "epoch": "old"}})
        with self.assertRaisesRegex(StateError, "checkpoint belongs to another"):
            self.controller.set("beta", "active")
        self.session.restore_workspace.assert_not_called()

    def test_adopt_explicitly_clears_persistent_recovery_attention(self):
        state = self.store.read(self.beta)
        state.update(checkpoint_attention=["Recovery incomplete"], recovery_attention=["Recovery incomplete"])
        self.store.write(self.beta, state)
        self.session.capture_workspace.return_value = recipe()
        self.controller.adopt("beta")
        adopted = self.store.read(self.beta)
        self.assertEqual(adopted["checkpoint_attention"], [])
        self.assertEqual(adopted["recovery_attention"], [])
        self.assertEqual(self.controller.checkpoint(workspace_id="beta")["beta"]["state"], "verified")
        self.assertEqual(self.store.read(self.beta)["checkpoint_attention"], [])

    def test_unmanaged_window_is_named_but_neither_blocks_nor_counts(self):
        self.desktop.return_value = shell(native(11, app="fixture-office"))
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"]["state"], "verified")
        row = self.controller.list()["workspaces"][0]
        self.assertEqual((row["windows"], row["observed"]), (0, "active"))
        self.assertIn('Not saved (no recovery provider): window "fixture-office"', row["detail"])
        self.assertNotIn("differ", row["detail"])
        self.session.capture_workspace.return_value = recipe()
        with self.assertRaisesRegex(StateError, "changed after capture"):
            self.controller.adopt("alpha")  # Only checkpoints tolerate it.

    def test_ending_session_refuses_effects_as_an_abort(self):
        with patch.object(lifecycle, "_ending", return_value="logging out"), \
                self.assertRaisesRegex(lifecycle_session.RestoreAbort, "logging out"):
            self.controller._before_effect(self.alpha, self.store.read(self.alpha))

    def test_missing_unrelated_slot_does_not_block_target_checkpoint(self):
        state = shell()
        state["workspaces"] = [item for item in state["workspaces"] if item["name"] != "Beta"]
        self.desktop.return_value = state
        result = self.controller.checkpoint()
        self.assertEqual(result["alpha"]["state"], "verified")
        self.assertEqual(result["beta"]["state"], "failed")

    def test_checkpoint_failure_is_scoped_and_park_fence_survives(self):
        self.controller.set("alpha", "parked")
        before = self.store.read(self.alpha)
        self.session.capture_workspaces.side_effect = None
        self.session.capture_workspaces.return_value = ({}, {"Beta": "capture failed"})
        outcomes = self.controller.checkpoint()
        self.assertEqual(outcomes["alpha"]["state"], "skipped")
        self.assertEqual(outcomes["beta"]["state"], "failed")
        self.assertEqual(self.store.read(self.alpha), before)
        self.session.capture_workspaces.assert_called_once_with(["Beta"])

    def test_missing_snapshot_or_state_never_launches(self):
        path = self.store._state_path(self.alpha)
        path.write_text("{")
        with self.assertRaises(StateError):
            self.controller.set("alpha", "active")
        self.session.restore_workspace.assert_not_called()
        self.assertEqual(self.controller.list()["workspaces"][0]["observed"], "unknown")

    def test_migration_changed_source_publishes_nothing(self):
        coordinator = lifecycle.Controller(Configuration(self.config.workspaces, {}, {}, False),
                                           Store(Path(self.tmp.name) / "fresh"))
        manifest = {"workspaces": {}, "unassigned": [], "warnings": [], "source_digests": {"a": "one"}}
        with patch.object(lifecycle.state_store, "load_config", return_value=coordinator.config), \
                patch("workspace_state.lifecycle_migration.plan_migration", side_effect=[manifest, {**manifest, "source_digests": {"a": "two"}}]):
            with self.assertRaisesRegex(StateError, "sources changed"):
                coordinator.migrate(source=Path(self.tmp.name), apply=True)
        self.assertFalse(coordinator.store.root.exists())

    def test_repeat_migration_only_accepts_exact_initial_state(self):
        from workspace_state.util import atomic_json
        from test_lifecycle_migration import snapshot as legacy_snapshot
        source = Path(self.tmp.name) / "legacy"
        atomic_json(source / "snapshots/current.json", legacy_snapshot(["Alpha", "Beta"]))
        coordinator = lifecycle.Controller(Configuration(self.config.workspaces, {}, {}, False),
                                           Store(Path(self.tmp.name) / "migration"))
        with patch.object(lifecycle.state_store, "load_config", return_value=coordinator.config):
            coordinator.migrate(source=source, apply=True)
            initial = coordinator.store.read(self.alpha)
            neighbor = coordinator.store.read(self.beta)
            coordinator.migrate(source=source, apply=True)
            self.assertEqual(coordinator.store.read(self.alpha), initial)
            self.assertEqual(coordinator.store.read(self.beta), neighbor)
            modified = {**initial, "desired": "parked"}
            atomic_json(coordinator.store._state_path(self.alpha), modified)
            with self.assertRaisesRegex(StateError, "destination already has independent or invalid state"):
                coordinator.migrate(source=source, apply=True)
            self.assertEqual(coordinator.store.read(self.alpha), modified)
            self.assertEqual(coordinator.store.read(self.beta), neighbor)

    def test_global_lock_rejects_concurrent_transition(self):
        with workspace_switch._switch_lock():
            with self.assertRaises(storage.StateBusy):
                with lifecycle.operation_lock():
                    self.fail("second operation acquired the lock")

    def test_final_save_waits_for_a_stopping_transition_within_its_budget(self):
        held, release = threading.Event(), threading.Event()

        def transition():
            with workspace_switch._switch_lock():
                held.set()
                release.wait(5)

        thread = threading.Thread(target=transition)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        with self.assertRaises(storage.StateBusy):  # An ordinary save never waits.
            with lifecycle.operation_lock():
                self.fail("an ordinary save acquired the lock")
        with patch.object(lifecycle, "FINAL_LOCK_SECONDS", 0.2), self.assertRaises(storage.StateBusy):
            with lifecycle.operation_lock(final=True):
                self.fail("the final save outwaited its budget")
        timer = threading.Timer(0.3, release.set)  # The transition stops at its next effect.
        timer.start()
        self.addCleanup(timer.cancel)
        with lifecycle.operation_lock(final=True):
            self.assertTrue(release.is_set())


class LoginBootTests(TestCase):
    """The first login of a boot on fakes: real controller and session, Chrome not running."""

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root)}))
        self.workspaces = {key: Workspace(key, key.title()) for key in ("alpha", "beta")}
        config = Configuration(self.workspaces, {}, {}, True)
        self.store = Store(root / "lifecycle")
        self.controller = lifecycle.Controller(config, self.store)
        self.state, self.files, self.tabs, self.calls, self.connected = shell(), {}, {}, [], []
        self.chrome_failure = ProviderEffectNotStarted("companion did not connect")
        self.on_restore = lambda: None
        for index, (key, workspace) in enumerate(self.workspaces.items()):
            snapshot = recipe((11 + index, index, f"file:///example/{key}"))
            snapshot["browsers"] = {"google_chrome": {"available": True, "errors": [], "profiles": [
                {"profile": "Default", "app_id": "google-chrome", "windows": [
                    self.chrome_row(31 + index, index, f"https://example.test/{key}")]}]}}
            state = initial_state(workspace)
            state.update(observed="active", observation={"boot_id": "old-boot", "epoch": "old"})
            self.store.publish(workspace, state, snapshot)

        def sleep(_seconds):
            self.connected.append("Default")

        for target, name, options in (
                (lifecycle.desktop, "capture_shell", {"side_effect": lambda: copy.deepcopy(self.state)}),
                (cli, "_capture_all", {"side_effect": self.capture}),
                (cli, "_restore", {"side_effect": self.restore}),
                (cli, "configured_apps", {"return_value": []}),
                (cli, "request_browser", {"side_effect": self.companion}),
                (lifecycle.browser, "connected_profiles", {"side_effect": lambda: list(self.connected)}),
                (lifecycle.browser, "dispose_stale_bootstraps", {"side_effect": self.dispose}),
                (lifecycle, "time", {"new": Mock(monotonic=lambda: 0., sleep=Mock(side_effect=sleep))}),
                (lifecycle, "_ending", {"return_value": None}),
                (lifecycle.state_store, "load_config", {"return_value": config}),
                (lifecycle.operations, "boot_id", {"return_value": "fixture-boot"}),
                (lifecycle.lifecycle_hud, "_session_id", {"return_value": "a" * 16})):
            self.enterContext(patch.object(target, name, **options))

    def chrome_row(self, wid, index, url):
        return {"id": f"window-{wid}", "_native_id": wid, "_browser_window_id": wid + 50,
                "workspace": ["Alpha", "Beta"][index], "workspace_index": index,
                "monitor": {"index": 0, "connector": "HDMI-1"}, "geometry": FRAME, "state": "normal",
                "type": "normal", "incognito": False, "groups": [],
                "tabs": [{"url": url, "active": True, "pinned": False, "group": None}]}

    def window(self, wid, index, content, app="nemo"):
        self.state["windows"].append(native(wid, index, app=app))
        (self.files if app == "nemo" else self.tabs)[wid] = content

    def capture(self, **kwargs):
        wanted = [w for w in self.state["windows"] if w["id"] in kwargs["native_window_ids"]]
        result = recipe(*[(w["id"], w["workspace"], self.files[w["id"]]) for w in wanted if w["id"] in self.files])
        rows = [self.chrome_row(w["id"], w["workspace"], self.tabs[w["id"]]) for w in wanted if w["id"] in self.tabs]
        if rows:
            result["browsers"] = {"google_chrome": {"available": True, "errors": [], "profiles": [
                {"profile": "Default", "app_id": "google-chrome", "windows": rows}]}}
        return result

    def restore(self, scoped, args):
        self.calls.append((args.category, args.workspace))
        self.on_restore()
        index = ["Alpha", "Beta"].index(args.workspace)
        wid = workspace_switch._native_ids(scoped)[0] + 10
        if args.category == "file-manager":
            self.window(wid, index, scoped["file_manager"]["windows"][0]["locations"][0])
            return {"file-manager": good_evidence(wid)}
        if not self.connected:  # The visible bootstrap leaves its blank window behind.
            self.window(40, index, "about:blank#wsctl-bootstrap-" + "a" * 32, app="google-chrome")
            raise self.chrome_failure
        self.window(wid, index, f"https://example.test/{args.workspace.lower()}", app="google-chrome")
        verified = good_evidence(wid).results[0]
        return {"browsers": ProviderCount(1, [ProviderItemResult(
            "chrome", "Default", verified.identity, verified.content, verified.placement,
            native_window_id=wid)])}

    def companion(self, action, payload, **kwargs):
        if action == "restore_status":
            return {"exists": True, "window_id": payload["window"]["_native_id"] + 60}
        return {"cancelled": True}

    def dispose(self, _profile, _guard):
        self.state["windows"] = [w for w in self.state["windows"] if w["id"] != 40]
        return 1

    def document(self):
        return json.loads(login_status.status_path().read_text())

    def receipt_states(self, key):
        return sorted(row["state"] for row in self.store.read(self.workspaces[key])["receipts"].values())

    def test_second_pass_restores_only_missing_chrome_windows(self):
        # Chrome's own session replay: a native window that no companion reports yet.
        self.window(52, 1, "https://example.test/beta", app="google-chrome")
        outcomes = self.controller.login()
        self.assertEqual({key: row["state"] for key, row in outcomes.items()},
                         {"alpha": "verified", "beta": "verified"})
        # Workspaces restore together: Beta's replayed window may block Alpha's
        # Chrome before its first launch, so the bootstrap attempt is optional.
        self.assertEqual(sorted(set(self.calls)), [("browsers", "Alpha"), ("file-manager", "Alpha"),
                                                   ("file-manager", "Beta")])
        self.assertIn(self.calls.count(("browsers", "Alpha")), (1, 2))
        self.assertEqual(sorted(w["id"] for w in self.state["windows"]), [21, 22, 41, 52])
        document = self.document()
        self.assertEqual((document["operation_state"], document["overall_state"]), ("completed", "ready"))
        self.assertEqual([(row["state"], row["current"]) for row in document["stages"]], [("ready", 2)] * 2)

    def test_first_pass_failure_waits_for_the_second_pass_instead_of_showing_failed(self):
        # The companion connects only after the first pass, as at a real login.
        self.assertEqual({key: row["state"] for key, row in self.controller.login().items()},
                         {"alpha": "verified", "beta": "verified"})
        events = [[event["state"] for event in row["events"]] for row in self.document()["stages"]]
        self.assertTrue(all("failed" not in states for states in events), events)
        self.assertTrue(any("waiting" in states for states in events), events)

    def test_failure_of_the_second_pass_is_shown_as_failed(self):
        self.chrome_failure = ProviderRestoreError("tabs were not verified")
        outcomes = self.controller.login()
        failed = next(key for key, row in outcomes.items() if row["state"] == "failed")
        stage = next(row for row in self.document()["stages"] if row["id"] == failed)
        states = [event["state"] for event in stage["events"]]
        self.assertEqual((states[-1], stage["state"]), ("failed", "failed"))
        self.assertIn("waiting", states)  # The first pass only announced the retry.
        self.assertTrue(any(event["message"].startswith("Will retry: ") for event in stage["events"]))

    def test_absent_companion_keeps_other_windows_and_names_the_manual_step(self):
        lifecycle.time.sleep.side_effect = None
        lifecycle.time.monotonic = Mock(side_effect=[0., 1., lifecycle.COMPANION_WAIT_SECONDS])
        outcomes = self.controller.login()
        self.assertEqual([row["state"] for row in outcomes.values()], ["failed", "failed"])
        self.assertEqual(len(self.calls), 3)  # One Chrome call; the retry keeps the blocked profile closed.
        # Either concurrently restored workspace may make the single attempt.
        self.assertEqual(sorted([self.receipt_states("alpha"), self.receipt_states("beta")]),
                         [["not_started", "verified"], ["verified"]])
        self.assertIn(lifecycle.COMPANION_HINT, self.document()["overall_message"])

    def test_second_pass_never_repeats_a_failed_attempt(self):
        self.chrome_failure = ProviderRestoreError("tabs were not verified")
        outcomes = self.controller.login()
        # Either concurrently restored workspace may make the failing attempt.
        self.assertEqual(sorted(row["state"] for row in outcomes.values()), ["failed", "verified"])
        failed = next(key for key, row in outcomes.items() if row["state"] == "failed")
        self.assertEqual(self.connected, ["Default"])  # The second pass did run.
        self.assertEqual(self.calls.count(("browsers", failed.title())), 1)
        self.assertEqual(self.receipt_states(failed), ["failed", "verified"])

    def test_second_pass_retries_vscode_once_every_companion_answers(self):
        report = Mock()
        workspaces = [self.workspaces["alpha"], self.workspaces["beta"]]
        for ready, kept in ((True, False), (False, True)):
            with self.subTest(ready=ready):
                blocked = {("vscode",): "VS Code did not acknowledge"}
                seen = []
                self.controller._login = report, blocked, Mock()
                lifecycle.time.monotonic = Mock(side_effect=count(0., 50.).__next__)
                with patch.object(vscode, "companions_ready", return_value=ready) as probe, \
                        patch.object(self.controller, "_login_workspace",
                                     side_effect=lambda workspace, _: seen.append(("vscode",) in blocked)):
                    self.controller._retry_failed(workspaces, {"alpha": {"state": "failed"},
                                                               "beta": {"state": "verified"}})
                probe.assert_called()
                self.assertEqual(seen, [kept])  # Only the failed workspace runs again.

    def test_ending_session_stops_between_workspaces_without_failing_them(self):
        login_workspace = self.controller._login_workspace

        def end_after(workspace, outcomes):
            login_workspace(workspace, outcomes)
            lifecycle._ending.return_value = "logging out"

        self.connected.append("Default")
        with patch.object(self.controller, "_login_workspace", side_effect=end_after), \
                patch.object(self.controller, "_login_concurrently", side_effect=lambda workspaces, _: workspaces):
            self.assertEqual(list(self.controller.login()), ["alpha"])
        self.assertEqual(self.receipt_states("beta"), [])
        self.assertEqual([row["state"] for row in self.document()["stages"]], ["ready", "degraded"])

    def test_workspaces_with_slots_restore_together(self):
        started = {name: threading.Event() for name in ("Alpha", "Beta")}
        restore = self.restore

        def overlapping(scoped, args):
            if args.category == "file-manager":
                started[args.workspace].set()
            else:
                # Chrome waits in its own lane while the other workspace's Nemo
                # window opens; serial workspaces would never get there.
                self.assertTrue(started["Beta" if args.workspace == "Alpha" else "Alpha"].wait(5))
            return restore(scoped, args)

        cli._restore.side_effect = overlapping
        self.connected.append("Default")
        outcomes = self.controller.login()
        self.assertEqual({key: row["state"] for key, row in outcomes.items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual(sorted(self.calls), [("browsers", "Alpha"), ("browsers", "Beta"),
                                              ("file-manager", "Alpha"), ("file-manager", "Beta")])

    def test_active_workspace_restores_alone_before_the_others(self):
        self.state["active_workspace"] = 1  # Every new window first appears on Beta.
        self.connected.append("Default")
        outcomes = self.controller.login()
        self.assertEqual({key: row["state"] for key, row in outcomes.items()},
                         {"alpha": "verified", "beta": "verified"})
        self.assertEqual([workspace for _, workspace in self.calls], ["Beta", "Beta", "Alpha", "Alpha"])

    def test_failed_parked_verification_is_shown_with_its_reason(self):
        beta = self.workspaces["beta"]
        state = self.store.read(beta)
        state.update(desired="parked", observed="parked")
        self.store.write(beta, state)
        self.connected.append("Default")
        with patch.object(self.controller, "_finish_park", side_effect=StateError("unexpected windows")):
            self.assertEqual(self.controller.login()["beta"]["state"], "failed")
        document = self.document()
        self.assertEqual(document["overall_state"], "failed")
        self.assertEqual([(row["id"], row["state"], row["message"]) for row in document["stages"]][-1],
                         ("beta", "failed", "unexpected windows"))

    def test_abort_during_the_second_pass_keeps_the_first_pass_failures(self):
        apply = self.controller.set

        def set_until_connected(identifier, desired):
            if self.connected:
                raise lifecycle_session.RestoreAbort("stopped")
            return apply(identifier, desired)

        with patch.object(self.controller, "set", side_effect=set_until_connected):
            outcomes = self.controller.login()
        self.assertEqual({key: row["state"] for key, row in outcomes.items()},
                         {"alpha": "failed", "beta": "failed"})

    def test_abort_stops_before_the_next_request_without_failing_workspaces(self):
        def abort():
            context = self.document()["operation_context"]
            atomic_json(login_status.runtime_root() / "startup-abort.json", {
                "schema_version": 1, "mode": "startup", "session_id": context["login_generation"],
                "operation_id": context["operation_id"], "operation_context": context})

        self.on_restore = abort
        # Two windows of one provider lane: the second one is the next request.
        for index, (key, workspace) in enumerate(self.workspaces.items()):
            state = self.store.read(workspace)
            self.store.publish(workspace, state, recipe((11 + index, index, f"file:///example/{key}"),
                                                        (13 + index, index, f"file:///example/{key}-second")))
        self.assertEqual(self.controller.login(), {})
        # Both workspaces restore together; each stops before its next request.
        self.assertIn(len(self.calls), (1, 2))
        self.assertEqual({category for category, _ in self.calls}, {"file-manager"})
        for key in ("alpha", "beta"):
            self.assertEqual(self.receipt_states(key), ["verified"] if (
                "file-manager", key.title()) in self.calls else [])
        document = self.document()
        self.assertEqual((document["operation_state"], [row["state"] for row in document["stages"]]),
                         ("cancelled", ["degraded"] * 2))


class LegacyFenceTests(TestCase):
    def test_login_refused_before_the_lock_is_reported(self):
        config = Configuration({"alpha": Workspace("alpha", "Alpha")}, {}, {}, True)
        with patch.object(lifecycle_store, "load_config", return_value=config), \
                patch.object(cli, "_wait_for_shell"), \
                patch.object(lifecycle, "_require_owner", side_effect=StateError("owner unresolved")), \
                patch.object(lifecycle.lifecycle_hud, "LoginReport") as report, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["lifecycle", "login"]), 2)
        report.return_value.fail.assert_called_once_with("owner unresolved")

    def test_automatic_checkpoint_cli_requests_passive_browser_capture(self):
        workspace = Workspace("alpha", "Alpha")
        config = Configuration({"alpha": workspace}, {}, {}, True)
        with (patch.object(lifecycle_store, "load_config", return_value=config),
              patch.object(lifecycle.Controller, "checkpoint", return_value={"alpha": {"state": "verified"}}) as capture,
              patch.object(lifecycle, "operation_lock", side_effect=lambda **kwargs: contextlib.nullcontext()),
              patch.object(lifecycle, "_require_owner"), contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(cli.main(["lifecycle", "checkpoint", "--auto"]), 0)
        capture.assert_called_once_with(initialize=False, prepare=False, final=False, accept_closed=False,
                                        workspace_id=None, passive_browser=True)

    def test_final_save_cli_notes_the_open_windows_before_it_waits(self):
        workspace = Workspace("alpha", "Alpha")
        enabled = Configuration({"alpha": workspace}, {}, {}, True)
        order = []

        def lock(**kwargs):
            order.append("lock")
            return contextlib.nullcontext()

        def capture(**kwargs):
            order.append("capture")
            return shell(native(11, 0), native(12, 0)) if available else {"available": False, "windows": []}

        for available, ending in ((True, frozenset({11, 12})), (False, None)):
            order.clear()
            with self.subTest(available=available), \
                    patch.object(lifecycle_store, "load_config", return_value=enabled), \
                    patch.object(lifecycle.desktop, "capture_shell", side_effect=capture), \
                    patch.object(lifecycle.Controller, "checkpoint", return_value={"alpha": {"state": "verified"}}) as save, \
                    patch.object(lifecycle, "operation_lock", side_effect=lock), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["lifecycle", "checkpoint", "--auto", "--final"]), 0)
            self.assertEqual(order, ["capture", "lock"])
            self.assertEqual(save.call_args.kwargs["ending"], ending)

    def test_migration_prepare_cli_is_explicit_disabled_only_and_uses_operation_lock(self):
        workspace = Workspace("alpha", "Alpha")
        disabled = Configuration({"alpha": workspace}, {}, {}, False)
        enabled = Configuration({"alpha": workspace}, {}, {}, True)
        with (patch.object(lifecycle_store, "load_config", return_value=disabled) as config,
              patch.object(lifecycle.Controller, "checkpoint", return_value={"alpha": {"state": "verified"}}) as capture,
              patch.object(lifecycle, "operation_lock", side_effect=lambda **kwargs: contextlib.nullcontext()) as lock,
              patch.object(lifecycle, "_require_owner", side_effect=StateError("lifecycle mode is disabled")) as owner,
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(cli.main(["lifecycle", "checkpoint", "--prepare", "--workspace", "alpha", "--accept-closed"]), 0)
            capture.assert_called_once_with(initialize=False, prepare=True, final=False, accept_closed=True, workspace_id="alpha")
            lock.assert_called_once_with(final=False)
            owner.assert_not_called()
            capture.reset_mock()
            lock.reset_mock()
            for flag in ("--auto", "--final", "--initialize"):
                self.assertEqual(cli.main(["lifecycle", "checkpoint", "--prepare", flag]), 2)
            self.assertEqual(cli.main(["lifecycle", "checkpoint"]), 2)
            config.return_value = enabled
            self.assertEqual(cli.main(["lifecycle", "checkpoint", "--prepare"]), 2)
            capture.assert_not_called()
            lock.assert_not_called()

    def test_absent_config_reports_disabled_for_ui(self):
        with TemporaryDirectory() as directory, \
                patch.object(lifecycle_store, "config_path", return_value=Path(directory) / "absent.toml"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["lifecycle", "list", "--json"]), 0)
        self.assertFalse(json.loads(output.getvalue())["enabled"])
        self.assertIs(json.loads(output.getvalue())["compact_workspaces"], False)
        self.assertIsNone(json.loads(output.getvalue())["current_profile"])

    def test_missing_configuration_with_retained_intent_fences_legacy_and_ui(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lifecycle").mkdir()
            with patch.object(lifecycle_store, "data_home", return_value=root), \
                    patch.object(lifecycle_store, "config_path", return_value=root / "absent.toml"), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["restore"]), 2)
                self.assertEqual(cli.main(["lifecycle", "list", "--json"]), 2)

    def test_legacy_restore_and_switch_refused_when_enabled(self):
        with patch.object(lifecycle_store, "configured", return_value=True), \
                patch.object(cli, "cmd_restore") as restore, patch.object(workspace_switch, "cmd_workspace") as switch, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["restore"]), 2)
            self.assertEqual(cli.main(["workspace", "off", "Alpha"]), 2)
            self.assertEqual(cli.main(["save", "--auto"]), 2)
        restore.assert_not_called()
        switch.assert_not_called()

    def test_lifecycle_terminal_layout_never_resumes_agent(self):
        import argparse
        sessions = [{"name": "one", "windows": [{"panes": [{"command": "codex", "conversation": {"provider": "codex"},
                                                             "codex": {"session_id": "x"}}, {"agent_deck": {"profile": "p"}}]}]}]
        original = copy.deepcopy(sessions)
        args = argparse.Namespace(lifecycle=True, verify_codex=True)
        with patch.object(cli, "_filtered_terminal_items", return_value=sessions), \
                patch("workspace_state.agent_deck.enabled", return_value=False), \
                patch.object(cli, "_restore_terminal_layout") as layout:
            cli._restore_terminals({}, args)
        launch = layout.call_args.args[2]
        self.assertNotIn("conversation", launch[0]["windows"][0]["panes"][0])
        self.assertNotIn("codex", launch[0]["windows"][0]["panes"][0])
        self.assertIn("agent_deck", launch[0]["windows"][0]["panes"][1])
        self.assertFalse(layout.call_args.args[1].verify_codex)
        self.assertEqual(sessions, original)
