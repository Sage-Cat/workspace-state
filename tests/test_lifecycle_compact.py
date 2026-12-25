"""Compact GNOME topology through the actual lifecycle controller.

Only native compositor effects and application providers are simulated; the
configuration, parking journal, checkpoint store and slot orchestration are real.
"""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from unittest import TestCase
from unittest.mock import Mock, patch
import uuid

from workspace_state import lifecycle, workspace_switch
from workspace_state.lifecycle_store import Application, Configuration, StateError, Store, Workspace, initial_state
from workspace_state.util import CommandError
from test_lifecycle_session import native, recipe, shell


class CompactLifecycleTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.workspaces = {name.lower(): Workspace(name.lower(), name) for name in ("Alpha", "Beta", "Gamma")}
        self.config = Configuration(self.workspaces, {"focus": {"alpha": "active", "beta": "parked", "gamma": "active"}},
                                    {}, enabled=True, compact_workspaces=True)
        self.store = Store(Path(directory) / "lifecycle")
        self.controller = lifecycle.Controller(self.config, self.store)
        self.topology = shell(native(20, 1), native(30, 2))
        self.topology["other_windows"] = []
        self.topology["capabilities"].append(workspace_switch.EDIT_CAPABILITY)
        self.topology["workspaces"].append({"index": 2, "name": "Gamma", "named": True, "blocking_windows": 0})
        self.enterContext(patch.object(lifecycle.desktop, "capture_shell", side_effect=self.capture_shell))
        self.remove = self.enterContext(patch.object(lifecycle.desktop, "remove_workspace", side_effect=self.remove_slot))
        self.insert = self.enterContext(patch.object(lifecycle.desktop, "insert_workspace", side_effect=self.insert_slot))
        self.enterContext(patch.object(lifecycle, "_ending", return_value=None))
        self.enterContext(patch.object(lifecycle.state_store, "load_config", return_value=self.config))
        self.enterContext(patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot"))
        self.session = Mock()
        self.enterContext(patch.object(self.controller, "_session", return_value=self.session))
        self.session.capture_workspaces.side_effect = self.capture_workspaces
        self.session.prepare_park.side_effect = self.prepare_park
        self.session.close_workspace.side_effect = self.close_workspace
        self.session.restore_workspace.side_effect = self.restore_workspace
        for workspace in self.workspaces.values():
            state = initial_state(workspace)
            state.update(observed="active", observation={"boot_id": "fixture-boot", "epoch": "current"})
            self.store.publish(workspace, state, self.workspace_recipe(workspace.name))
        # The actual checkpoint records native witnesses under the original
        # indices, including Gamma at index 2 before Beta is removed.
        result = self.controller.checkpoint()
        self.assertTrue(all(outcome["state"] == "verified" for outcome in result.values()), result)
        self.session.reset_mock()

    def capture_shell(self):
        return deepcopy(self.topology)

    def test_unresolved_foreign_handoff_fences_only_its_actual_workspace(self):
        beta = self.store.read(self.workspaces["beta"])
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-20": {"action": "restore", "state": "failed", "boot_id": "fixture-boot",
                              "epoch": "current", "resume_evidence": [{"placement": {"request_id": "native-handoff:fixture"}}],
                              "evidence": [{"placement": {"request_id": "native-handoff:older"}}]}})
        self.store.write(self.workspaces["beta"], beta)
        foreign = native(40, 0)
        self.topology["windows"].append(foreign)
        before = self.store.read(self.workspaces["alpha"])
        handoff = {"token": "fixture", "handoff_owned": True, "status": "failed",
                   "window": {"id": 40, "pid": 4000}}
        with patch.object(lifecycle.desktop, "_winctl", return_value=handoff) as winctl:
            outcomes = self.controller.checkpoint()
            self.assertEqual(outcomes["alpha"]["state"], "skipped")
            self.assertEqual(outcomes["gamma"]["state"], "verified")
            self.assertEqual(self.store.read(self.workspaces["alpha"]), before)
            self.session.capture_workspaces.assert_called_once_with(["Gamma"])
            with self.assertRaisesRegex(StateError, "Unresolved restoration of Beta"):
                self.controller.set("alpha", "parked")
            self.session.close_workspace.assert_not_called()
            foreign["workspace"] = 1
            result = self.controller.checkpoint(workspace_id="alpha")
            self.assertEqual(result["alpha"]["state"], "verified")
            self.assertTrue(all(call.args[0] == ["expectation", "fixture"] for call in winctl.call_args_list))
            # A vanished selected window does not prove an uncertain launch
            # cannot still create a window on a different workspace.
            self.topology["windows"].remove(foreign)
            self.assertEqual(self.controller.checkpoint()["alpha"]["state"], "skipped")

    def test_unknown_opening_effect_fences_new_checkpoint_until_attributed(self):
        beta = self.store.read(self.workspaces["beta"])
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-20": {"action": "restore", "state": "requested",
                                           "boot_id": "fixture-boot", "epoch": "current"}})
        beta = self.store.write(self.workspaces["beta"], beta)
        outcomes = self.controller.checkpoint()
        self.assertEqual(outcomes["alpha"]["state"], "skipped")
        self.assertEqual(outcomes["gamma"]["state"], "skipped")
        self.session.capture_workspaces.assert_not_called()
        beta["receipts"]["window-20"]["boot_id"] = "previous-boot"
        self.store.write(self.workspaces["beta"], beta)
        outcomes = self.controller.checkpoint()
        self.assertEqual(outcomes["alpha"]["state"], "verified")
        self.assertEqual(outcomes["gamma"]["state"], "verified")

    def test_unknown_opening_effect_refuses_only_unaccounted_parking_windows(self):
        beta = self.store.read(self.workspaces["beta"])
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-20": {"action": "restore", "state": "requested",
                                           "boot_id": "fixture-boot", "epoch": "current"}})
        self.store.write(self.workspaces["beta"], beta)
        unexpected = native(40, 0)
        self.topology["windows"].append(unexpected)
        before = self.store.read(self.workspaces["alpha"])
        with self.assertRaisesRegex(StateError, "unaccounted native window prevents parking"):
            self.controller.set("alpha", "parked")
        self.session.prepare_park.assert_not_called()
        self.session.close_workspace.assert_not_called()
        self.assertEqual(self.store.read(self.workspaces["alpha"]), before)
        self.assertEqual(self.controller.checkpoint(workspace_id="alpha")["alpha"]["state"], "skipped")

        # A current-session checkpoint proves Gamma's existing native window.
        gamma = self.controller.set("gamma", "parked")
        self.assertEqual(gamma["observed"], "parked")
        self.assertEqual([window["id"] for window in self.windows("Alpha")], [40])
        self.topology["windows"].remove(unexpected)
        alpha = self.controller.set("alpha", "parked")
        self.assertEqual(alpha["observed"], "parked")
        self.assertEqual(self.names(), ["Beta"])

    def test_unknown_opening_effect_rechecks_parking_after_capture(self):
        beta = self.store.read(self.workspaces["beta"])
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-20": {"action": "restore", "state": "requested",
                                           "boot_id": "fixture-boot", "epoch": "current"}})
        self.store.write(self.workspaces["beta"], beta)
        before = self.store.read(self.workspaces["alpha"])

        def capture_with_late_window(name, token, **kwargs):
            entry = self.prepare_park(name, token, **kwargs)
            self.topology["windows"].append(native(41, 0))
            return entry

        self.session.prepare_park.side_effect = capture_with_late_window
        with self.assertRaisesRegex(StateError, "unaccounted native window prevents parking"):
            self.controller.set("alpha", "parked")
        self.assertEqual(self.store.read(self.workspaces["alpha"]), before)
        self.session.close_workspace.assert_not_called()

    def test_unknown_opening_window_arriving_during_close_cannot_expand_force_authority(self):
        beta = self.store.read(self.workspaces["beta"])
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-20": {"action": "restore", "state": "requested",
                                           "boot_id": "fixture-boot", "epoch": "current"}})
        self.store.write(self.workspaces["beta"], beta)
        for slot in self.topology["workspaces"]:
            slot["blockers"] = []

        def failed_close(entry, **kwargs):
            self.topology["windows"].append(native(40, self.names().index("Gamma")))
            raise CommandError("standard close refused")

        self.session.close_workspace.side_effect = failed_close
        with patch.object(lifecycle.lifecycle_force_park, "close") as forced:
            with self.assertRaisesRegex(StateError, "unaccounted native window prevents parking"):
                self.controller.set("gamma", "parked")
            forced.assert_not_called()
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30, 40])
        state = self.store.read(self.workspaces["gamma"])
        self.assertEqual(state["phase"], "parking")
        self.assertFalse(state["transition"].get("forced"))
        self.assertEqual(set(state["transition"]["originals"]), {"30"})

    def test_unknown_opening_window_arriving_during_missing_recipe_fallback_is_refused(self):
        beta = self.store.read(self.workspaces["beta"])
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-20": {"action": "restore", "state": "requested",
                                           "boot_id": "fixture-boot", "epoch": "current"}})
        self.store.write(self.workspaces["beta"], beta)
        gamma = self.store.read(self.workspaces["gamma"])
        gamma["observation"]["boot_id"] = "older"
        before = self.store.write(self.workspaces["gamma"], gamma)
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]
        for slot in self.topology["workspaces"]:
            slot["blockers"] = []
        prepare = lifecycle.lifecycle_force_park.prepare

        def reprepare(name, token):
            self.topology["windows"].append(native(40, self.names().index("Gamma")))
            return prepare(name, token)

        with patch.object(lifecycle.lifecycle_force_park, "prepare", side_effect=reprepare) as prepare_force, \
                patch.object(lifecycle.lifecycle_force_park, "close") as force_close:
            with self.assertRaisesRegex(StateError, "unaccounted native window prevents parking"):
                self.controller.set("gamma", "parked")
            prepare_force.assert_called_once()
            force_close.assert_not_called()
        self.assertEqual(self.store.read(self.workspaces["gamma"]), before)
        self.session.close_workspace.assert_not_called()

    def test_foreign_opening_window_in_capture_is_rejected_after_it_returns_home(self):
        beta = self.store.read(self.workspaces["beta"])
        foreign = native(40, 1)
        self.topology["windows"].append(foreign)
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-20": {"action": "restore", "state": "verified", "boot_id": "fixture-boot",
                              "epoch": "current", "witness": {"id": 40, "pid": 4000, "workspace": 1}}})
        self.store.write(self.workspaces["beta"], beta)
        before = self.store.read(self.workspaces["alpha"])["checkpoint"]

        def captured_elsewhere(names):
            foreign["workspace"] = 0
            recipes = self.capture_workspaces(names)
            foreign["workspace"] = 1
            return recipes

        self.session.capture_workspaces.side_effect = captured_elsewhere
        results = self.controller.checkpoint(accept_closed=True)
        self.assertEqual(results["alpha"]["state"], "failed")
        self.assertIn("windows changed after capture", results["alpha"]["detail"])
        self.assertEqual(results["gamma"]["state"], "verified")
        self.assertEqual(self.store.read(self.workspaces["alpha"])["checkpoint"], before)

    def names(self):
        return [slot["name"] for slot in self.topology["workspaces"]]

    def windows(self, name):
        index = self.names().index(name)
        return [window for window in self.topology["windows"] if window["workspace"] == index]

    def workspace_recipe(self, name):
        windows = self.windows(name)
        result = recipe(*[(window["id"], 0, f"file:///example/{window['id']}") for window in windows])
        result["desktop"]["workspace_names"] = self.names()
        for item, window in zip(result["file_manager"]["windows"], windows):
            item["placement"].update(workspace=window["workspace"], workspace_name=name)
        return result

    def capture_workspaces(self, names):
        return ({name: self.workspace_recipe(name) for name in names}, {})

    def prepare_park(self, name, token, **kwargs):
        return {"name": name, "token": token, "epoch": self.topology["enable_epoch"], "boot_id": "fixture-boot",
                "originals": {str(window["id"]): {"pid": window["pid"], "workspace": window["workspace"]}
                              for window in self.windows(name)},
                "snapshot": self.workspace_recipe(name), "close_safe_apps": []}

    def close_workspace(self, entry, *, before_effect, record, **kwargs):
        state = self.store.read(self.workspaces[entry["name"].lower()])
        self.assertEqual(state["phase"], "parking")
        self.assertEqual(state["desired"], "parked")
        before_effect()
        for window in self.windows(entry["name"]):
            self.topology["windows"].remove(window)
            record(f"window-{window['id']}", {"action": "close", "state": "verified"})

    def remove_slot(self, index, name, epoch):
        # Model WinCtl's refusal to remove a nonempty, stale, or last slot.
        self.assertEqual(epoch, self.topology["enable_epoch"])
        self.assertEqual(self.names()[index], name)
        self.assertFalse(self.windows(name))
        self.assertGreater(len(self.names()), 1)
        state = self.store.read(self.workspaces[name.lower()])
        self.assertEqual(state["desired"], "parked")
        self.assertEqual(state["phase"], "idle", "parking must be durable before removing the slot")
        self.store.recipe(self.workspaces[name.lower()], state)
        self.topology["workspaces"].pop(index)
        for slot in self.topology["workspaces"]:
            if slot["index"] > index:
                slot["index"] -= 1
        for window in self.topology["windows"]:
            if window["workspace"] > index:
                window["workspace"] -= 1
        return [{key: slot[key] for key in ("index", "name")} for slot in self.topology["workspaces"]]

    def insert_slot(self, index, name, epoch):
        self.assertEqual(epoch, self.topology["enable_epoch"])
        self.assertNotIn(name, self.names())
        intent = self.store.read(self.workspaces[name.lower()])
        self.assertEqual(intent["phase"], "opening")
        self.assertIn(intent["desired"], {"active", "background"})
        for slot in self.topology["workspaces"]:
            if slot["index"] >= index:
                slot["index"] += 1
        for window in self.topology["windows"]:
            if window["workspace"] >= index:
                window["workspace"] += 1
        self.topology["workspaces"].insert(index, {"index": index, "name": name, "named": True,
                                                  "blocking_windows": 0, "blockers": []})
        return [{key: slot[key] for key in ("index", "name")} for slot in self.topology["workspaces"]]

    def restore_workspace(self, name, snapshot, token, *, before_effect, record, **kwargs):
        self.assertEqual(self.store.read(self.workspaces[name.lower()])["phase"], "opening")
        before_effect()
        index = self.names().index(name)
        for item in snapshot["file_manager"]["windows"]:
            wid = item["_native_id"]
            window = next((window for window in self.windows(name) if window["id"] == wid), None)
            if window is None:
                window = native(wid, index)
                self.topology["windows"].append(window)
            record(f"window-{wid}", {"action": "restore", "state": "verified",
                                     "witness": {key: window[key] for key in ("id", "pid", "workspace")}})

    def test_durable_parking_removes_only_target_then_activation_restores_canonical_order(self):
        gamma_before = self.store.read(self.workspaces["gamma"])
        parked = self.controller.set("beta", "parked")
        self.assertEqual(parked["observed"], "parked")
        self.assertEqual(self.names(), ["Alpha", "Gamma"])
        self.assertEqual([(window["id"], window["workspace"]) for window in self.topology["windows"]], [(30, 1)])
        self.remove.assert_called_once_with(1, "Beta", "current")
        self.assertEqual(self.store.read(self.workspaces["gamma"]), gamma_before)
        self.assertEqual(self.controller.set("beta", "parked")["observed"], "parked")
        self.remove.assert_called_once()
        self.session.close_workspace.assert_called_once()
        self.assertEqual(self.controller.set("beta", "background")["observed"], "background")
        self.insert.assert_called_once_with(1, "Beta", "current")
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.assertEqual([(window["id"], window["workspace"]) for window in self.windows("Beta")], [(20, 1)])
        self.assertEqual([(window["id"], window["workspace"]) for window in self.windows("Gamma")], [(30, 2)])
        self.assertEqual(self.session.restore_workspace.call_args.args[2], parked["transition"]["token"])
        self.assertEqual(self.controller.set("beta", "background")["observed"], "background")
        self.session.restore_workspace.assert_called_once()

    def test_all_individual_state_pairs_preserve_neighbors_and_slot_order(self):
        states = ("active", "background", "parked")
        gamma = deepcopy(self.windows("Gamma"))
        for source in states:
            for target in states:
                with self.subTest(source=source, target=target):
                    self.assertEqual(self.controller.set("beta", source)["observed"], source)
                    self.session.reset_mock()
                    result = self.controller.set("beta", target)
                    self.assertEqual((result["desired"], result["observed"], result["phase"]),
                                     (target, target, "idle"))
                    self.assertEqual(self.names(), ["Alpha", "Gamma"] if target == "parked"
                                     else ["Alpha", "Beta", "Gamma"])
                    self.assertEqual([(w["id"], w["pid"]) for w in self.windows("Gamma")],
                                     [(w["id"], w["pid"]) for w in gamma])
                    self.assertEqual(self.session.close_workspace.call_count,
                                     int(source != "parked" and target == "parked"))
                    self.assertEqual(self.session.restore_workspace.call_count,
                                     int(source == "parked" and target != "parked"))

    def test_all_directed_pairs_of_six_compact_profiles(self):
        # Fictional workspaces exercise a shared base, shared service slots,
        # one- and two-workspace activities, and a minimal gaming-style profile.
        for index, name in enumerate(("Delta", "Epsilon", "Zeta", "Eta", "Theta", "Iota"), 3):
            workspace = Workspace(name.lower(), name)
            self.workspaces[workspace.id] = workspace
            self.topology["workspaces"].append({"index": index, "name": name, "named": True,
                                                "blocking_windows": 0})
            self.topology["windows"].append(native(10 * (index + 1), index))
            state = initial_state(workspace)
            state.update(observed="active", observation={"boot_id": "fixture-boot", "epoch": "current"})
            self.store.publish(workspace, state, self.workspace_recipe(name))
        self.config.profiles.clear()
        members = (("alpha", "beta", "eta", "theta"),
                   ("alpha", "gamma", "delta", "eta", "theta"),
                   ("alpha", "beta", "gamma", "delta", "eta", "theta"),
                   ("alpha", "epsilon", "eta", "theta"),
                   ("alpha", "zeta", "eta", "theta"),
                   ("alpha", "iota"))
        def identities(keys):
            return {key: [(window["id"], window["pid"]) for window in self.windows(self.workspaces[key].name)]
                    for key in keys}

        # Also exercise profile pairs changing the priority of shared service
        # slots while retaining their exact native windows. A background slot
        # belongs to the profile just as an active slot does.
        for mixed in (False, True):
            self.config.profiles.clear()
            for index, active in enumerate(members):
                background = {"eta"} if index % 2 else {"theta"}
                self.config.profiles[f"profile-{index}"] = {
                    key: ("background" if mixed and key in background else "active") if key in active else "parked"
                    for key in self.workspaces}

            for source, original in self.config.profiles.items():
                for target, desired in self.config.profiles.items():
                    with self.subTest(mixed=mixed, source=source, target=target):
                        self.assertTrue(all(item["state"] == "verified"
                                            for item in self.controller.profile(source).values()))
                        self.assertEqual(self.controller.list()["current_profile"], source)
                        common = [key for key in original if original[key] != "parked" and desired[key] != "parked"]
                        retained = identities(common)
                        self.session.reset_mock()
                        results = self.controller.profile(target, request_id=uuid.uuid4().hex)
                        self.assertTrue(all(item["state"] == "verified" for item in results.values()), results)
                        self.assertEqual(self.controller.list()["current_profile"], target)
                        self.assertNotIn("progress", self.store.read_profile())
                        self.assertEqual(self.names(), [w.name for w in self.workspaces.values()
                                                       if desired[w.id] != "parked"])
                        self.assertEqual(identities(common), retained)
                        self.assertEqual(self.session.close_workspace.call_count,
                                         sum(original[key] != "parked" and desired[key] == "parked" for key in original))
                        self.assertEqual(self.session.restore_workspace.call_count,
                                         sum(original[key] == "parked" and desired[key] != "parked" for key in original))
                        for key, workspace in self.workspaces.items():
                            state = self.store.read(workspace)
                            self.assertEqual((state["desired"], state["observed"], state["phase"]),
                                             (desired[key], desired[key], "idle"))

    def test_absent_parked_workspace_list_checkpoint_and_login_do_not_resurrect_it(self):
        parked = self.controller.set("beta", "parked")
        row = next(row for row in self.controller.list()["workspaces"] if row["id"] == "beta")
        self.assertEqual((row["desired"], row["observed"], row["windows"]), ("parked", "parked", 0))
        self.assertTrue(row["checkpoint"])
        self.assertEqual(self.controller.checkpoint()["beta"]["state"], "skipped")
        self.assertNotIn("Beta", self.session.capture_workspaces.call_args.args[0])
        self.topology["enable_epoch"] = "next-login"
        self.topology["windows"].clear()
        outcomes = self.controller.login()
        self.assertEqual(outcomes["beta"]["state"], "skipped")
        self.assertEqual(outcomes["alpha"]["state"], "verified")
        self.assertEqual(outcomes["gamma"]["state"], "verified")
        self.assertNotIn("Beta", self.names())
        self.assertNotIn("Beta", [call.args[0] for call in self.session.restore_workspace.call_args_list])
        self.assertEqual(self.store.read(self.workspaces["beta"])["checkpoint"], parked["checkpoint"])
        self.insert.assert_not_called()

    def test_checkpoint_retains_neighbor_native_witnesses_when_earlier_slot_is_removed(self):
        before = self.store.read(self.workspaces["gamma"])
        self.assertIn("30", before["checkpoint_windows"])
        self.controller.set("beta", "parked")
        result = self.controller.checkpoint(workspace_id="gamma")
        self.assertEqual(result["gamma"]["state"], "verified", result)
        after = self.store.read(self.workspaces["gamma"])
        current = self.store.recipe(self.workspaces["gamma"], after)["file_manager"]["windows"][0]
        self.assertEqual(current["_native_id"], 30)
        self.assertEqual(current["placement"]["workspace_name"], "Gamma")
        self.assertEqual(current["placement"]["workspace"], 1)
        self.assertEqual(after["observed"], "active")
        self.assertEqual(before["checkpoint_windows"]["30"]["pid"], after["checkpoint_windows"]["30"]["pid"])

    def test_failed_removal_keeps_durable_recipe_and_retries_without_closing_again(self):
        self.remove.side_effect = CommandError("synthetic compositor refusal")
        with self.assertRaisesRegex(CommandError, "synthetic compositor refusal"):
            self.controller.set("beta", "parked")
        failed = self.store.read(self.workspaces["beta"])
        self.assertEqual(failed["desired"], "parked")
        self.assertEqual(failed["phase"], "idle")
        self.assertEqual(failed["observed"], "partial")
        self.assertEqual(len(self.store.recipe(self.workspaces["beta"], failed)["file_manager"]["windows"]), 1)
        self.assertIn("Beta", self.names())
        self.assertEqual(self.windows("Beta"), [])
        self.remove.side_effect = self.remove_slot
        retried = self.controller.set("beta", "parked")
        self.assertEqual(retried["observed"], "parked")
        self.assertEqual(retried["checkpoint"], failed["checkpoint"])
        self.assertNotIn("Beta", self.names())
        self.session.prepare_park.assert_called_once()
        self.session.close_workspace.assert_called_once()

    def test_failed_insertion_does_not_restore_until_retry(self):
        parked = self.controller.set("beta", "parked")
        self.insert.side_effect = CommandError("synthetic insertion refusal")
        with self.assertRaisesRegex(CommandError, "synthetic insertion refusal"):
            self.controller.set("beta", "active")
        self.assertNotIn("Beta", self.names())
        self.session.restore_workspace.assert_not_called()
        failed = self.store.read(self.workspaces["beta"])
        self.assertEqual(failed["checkpoint"], parked["checkpoint"])
        self.assertEqual((failed["desired"], failed["phase"], failed["observed"]), ("active", "opening", "partial"))
        self.insert.side_effect = self.insert_slot
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.session.restore_workspace.assert_called_once()

    def test_failed_insertion_can_roll_back_absent_slot_then_activate(self):
        parked = self.controller.set("beta", "parked")
        self.insert.side_effect = CommandError("synthetic insertion refusal")
        with self.assertRaisesRegex(CommandError, "synthetic insertion refusal"):
            self.controller.set("beta", "active")
        rolled_back = self.controller.set("beta", "parked")
        self.assertEqual((rolled_back["desired"], rolled_back["observed"], rolled_back["phase"]),
                         ("parked", "parked", "idle"))
        self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
        self.assertEqual(rolled_back["transition"], {**parked["transition"], "originals": {}})
        self.assertNotIn("Beta", self.names())
        self.session.restore_workspace.assert_not_called()
        self.session.close_workspace.assert_called_once()
        self.remove.assert_called_once()
        self.insert.side_effect = self.insert_slot
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertEqual(self.session.restore_workspace.call_args.args[2], parked["transition"]["token"])
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])

    def test_opening_rollback_refuses_original_witnesses_after_same_boot_epoch_change(self):
        parked = self.controller.set("beta", "parked")
        self.insert.side_effect = CommandError("synthetic insertion refusal")
        with self.assertRaisesRegex(CommandError, "synthetic insertion refusal"):
            self.controller.set("beta", "active")
        before = self.store.read(self.workspaces["beta"])
        self.topology["enable_epoch"] = "new-epoch"
        with self.assertRaisesRegex(StateError, "different compositor epoch in this boot"):
            self.controller.set("beta", "parked")
        self.assertEqual(self.store.read(self.workspaces["beta"]), before)
        self.assertNotIn("Beta", self.names())
        self.session.restore_workspace.assert_not_called()
        original_boot = before["transition"]["boot_id"]
        before["transition"]["boot_id"] = ""
        before = self.store.write(self.workspaces["beta"], before)
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            with self.assertRaisesRegex(StateError, "no verified boot"):
                self.controller.set("beta", "parked")
        self.assertEqual(self.store.read(self.workspaces["beta"]), before)
        before["transition"]["boot_id"] = original_boot
        self.store.write(self.workspaces["beta"], before)
        # A definitive later boot cannot contain those original native IDs.
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            rolled_back = self.controller.set("beta", "parked")
        self.assertEqual(rolled_back["observed"], "parked")
        self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
        self.assertEqual(rolled_back["transition"], {**parked["transition"], "originals": {}})

    def test_empty_opening_with_no_provider_effect_can_roll_back_and_retry(self):
        parked = self.controller.set("beta", "parked")
        self.session.restore_workspace.side_effect = CommandError("provider preflight failed before effects")
        with self.assertRaisesRegex(CommandError, "preflight failed"):
            self.controller.set("beta", "active")
        self.assertIn("Beta", self.names())
        self.assertEqual(self.windows("Beta"), [])
        rolled_back = self.controller.set("beta", "parked")
        self.assertEqual(rolled_back["transition"], {**parked["transition"], "originals": {}})
        self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
        self.assertEqual(rolled_back["receipts"], parked["receipts"])
        self.assertNotIn("Beta", self.names())
        self.session.restore_workspace.side_effect = self.restore_workspace
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertEqual(self.session.restore_workspace.call_args.args[2], parked["transition"]["token"])

    def test_empty_opening_retires_verified_not_started_receipt_without_changing_token(self):
        parked = self.controller.set("beta", "parked")

        def interrupted(name, snapshot, token, *, before_effect, record, **kwargs):
            record("window-20", {"action": "restore", "state": "not_started",
                                 "epoch": "current", "boot_id": "fixture-boot"})
            raise CommandError("provider never started")

        self.session.restore_workspace.side_effect = interrupted
        with self.assertRaisesRegex(CommandError, "provider never started"):
            self.controller.set("beta", "active")
        rolled_back = self.controller.set("beta", "parked")
        self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
        self.assertEqual(rolled_back["transition"], {**parked["transition"], "originals": {}})
        self.assertNotIn("window-20", rolled_back["receipts"])
        self.assertNotIn("Beta", self.names())
        self.session.restore_workspace.side_effect = self.restore_workspace
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertEqual(self.session.restore_workspace.call_args.kwargs["original_boot_id"], "fixture-boot")

    def test_interrupted_runtime_stop_has_boot_witness_for_later_opening_rollback(self):
        beta = self.workspaces["beta"]
        app = Application("worker", beta.id, ("/usr/bin/sleep", "10"), stateless=True)
        self.config.applications[app.id] = app
        state = self.store.read(beta)
        runtime_receipt = {"workspace": beta.id, "application": app.id}
        state["runtime"][app.id] = runtime_receipt
        self.store.write(beta, state)
        running = {**runtime_receipt, "state": "running", "measured": {"populated": True}}
        stopped = {**runtime_receipt, "state": "stopped", "measured": {"populated": False}}
        with patch.object(lifecycle.runtime, "verify_headless", return_value=running), \
                patch.object(lifecycle.runtime, "observe", return_value=running) as observe, \
                patch.object(lifecycle.runtime, "stop", side_effect=StateError("interrupted stop")):
            with self.assertRaisesRegex(StateError, "interrupted stop"):
                self.controller.set("beta", "parked")
            partial = self.store.read(beta)
            self.assertEqual(partial["receipts"]["runtime:worker"], {"action": "stop", "state": "requested",
                                                                  "boot_id": "fixture-boot", "epoch": "current"})
            self.session.restore_workspace.side_effect = CommandError("opening interrupted")
            with self.assertRaisesRegex(CommandError, "opening interrupted"):
                self.controller.set("beta", "active")
            self.topology["enable_epoch"] = "new-epoch"
            observe.return_value = stopped
            with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
                parked = self.controller.set("beta", "parked")
            self.assertEqual(parked["observed"], "parked")
            self.assertEqual(parked["checkpoint"], partial["checkpoint"])
            self.assertNotIn("runtime:worker", parked["receipts"])
            self.assertNotIn("Beta", self.names())

    def test_verified_absent_opening_receipt_can_be_retired_with_fresh_token(self):
        parked = self.controller.set("beta", "parked")

        def restore_then_disappear(name, snapshot, token, *, before_effect, record, **kwargs):
            before_effect()
            w = native(40, self.names().index(name))
            self.topology["windows"].append(w)
            record("window-20", {"action": "restore", "state": "verified", "boot_id": "fixture-boot",
                                 "epoch": "current", "witness": {k: w[k] for k in ("id", "pid", "workspace")}})
            self.topology["windows"].remove(w)
            raise CommandError("opening interrupted after completed restore")

        self.session.restore_workspace.side_effect = restore_then_disappear
        with self.assertRaisesRegex(CommandError, "after completed restore"):
            self.controller.set("beta", "active")
        rolled_back = self.controller.set("beta", "parked")
        self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
        self.assertNotEqual(rolled_back["transition"]["token"], parked["transition"]["token"])
        self.assertEqual(rolled_back["transition"]["originals"], {})
        self.assertFalse(any(receipt["action"] == "restore" for receipt in rolled_back["receipts"].values()))
        self.assertNotIn("Beta", self.names())
        self.topology["enable_epoch"] = "new-epoch"
        self.assertEqual(self.controller.set("beta", "parked")["observed"], "parked")
        self.session.restore_workspace.side_effect = self.restore_workspace
        self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
        self.assertEqual(self.session.restore_workspace.call_args.args[2], rolled_back["transition"]["token"])
        self.assertEqual(self.session.restore_workspace.call_args.kwargs["originals"], {})

    def test_partial_opening_with_live_windows_preserves_recipe_until_recovery(self):
        parked = self.controller.set("beta", "parked")

        def interrupted(name, snapshot, token, *, before_effect, record, **kwargs):
            window = native(40, self.names().index(name))
            self.topology["windows"].append(window)
            record("window-20", {"action": "restore", "state": "verified", "epoch": "current",
                                 "boot_id": "fixture-boot", "witness": {k: window[k] for k in ("id", "pid", "workspace")}})
            raise CommandError("opening interrupted")

        self.session.restore_workspace.side_effect = interrupted
        with self.assertRaisesRegex(CommandError, "opening interrupted"):
            self.controller.set("beta", "active")
        before = self.store.read(self.workspaces["beta"])

        def still_failing(name, snapshot, token, **kwargs):
            raise CommandError("editor did not answer")

        self.session.restore_workspace.side_effect = still_failing
        self.session.close_workspace.reset_mock()
        with patch.object(lifecycle.lifecycle_force_park, "close") as force_close:
            with self.assertRaisesRegex(StateError, "interrupted opening still has windows and could not be "
                                        "finished.*reconcile beta.*--accept-closed.*Not restored: Files 20.*editor"):
                self.controller.set("beta", "parked")
            force_close.assert_not_called()
        self.session.close_workspace.assert_not_called()
        after = self.store.read(self.workspaces["beta"])
        self.assertEqual((after["phase"], after["receipts"]), ("opening", before["receipts"]))
        self.assertEqual(after["checkpoint"], parked["checkpoint"])
        self.assertEqual([window["id"] for window in self.windows("Beta")], [40])
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30])

    def partial_beta(self, state="failed", **receipt):
        beta = self.store.read(self.workspaces["beta"])
        beta.update(phase="opening", observed="partial", transition={"token": "opening"},
                    receipts={"window-1": {"action": "restore", "state": state, "boot_id": "fixture-boot",
                                            "epoch": "current", **receipt}})
        return self.store.write(self.workspaces["beta"], beta)

    def test_parking_finishes_a_partial_opening_then_saves_and_closes(self):
        self.partial_beta()

        def finish(name, snapshot, token, *, record, **kwargs):
            self.assertEqual((name, token), ("Beta", "opening"))
            window = next(window for window in self.topology["windows"] if window["id"] == 20)
            record("window-1", {"action": "restore", "state": "verified", "epoch": "current",
                                 "boot_id": "fixture-boot",
                                 "witness": {key: window[key] for key in ("id", "pid", "workspace")}})

        self.session.restore_workspace.side_effect = finish
        parked = self.controller.set("beta", "parked")
        self.assertEqual((parked["observed"], parked["phase"]), ("parked", "idle"))
        self.session.restore_workspace.assert_called_once()
        self.session.close_workspace.assert_called_once()
        self.assertNotIn("Beta", self.names())

    def test_parking_names_unrestored_items_and_never_retries_an_uncertain_launch(self):
        self.partial_beta()
        self.session.restore_workspace.side_effect = CommandError("launcher refused")
        with self.assertRaisesRegex(StateError, "Not restored: Files 20"):
            self.controller.set("beta", "parked")
        self.partial_beta("requested")
        self.session.restore_workspace.reset_mock()
        with self.assertRaisesRegex(StateError, "reconcile beta"):
            self.controller.set("beta", "parked")
        self.session.restore_workspace.assert_not_called()
        self.session.close_workspace.assert_not_called()

    def test_unresolved_launch_fences_only_windows_it_could_own(self):
        self.partial_beta("requested")
        alpha = self.workspaces["alpha"]
        self.topology["windows"].append(native(41, 0, app="slack"))
        self.controller._check_parking_opening(alpha, self.store.read(alpha), self.capture_shell())
        for app in ("nemo", "fixture-splash"):
            with self.subTest(app=app):
                self.topology["windows"][-1] = native(42, 0, app=app)
                with self.assertRaisesRegex(StateError, "Unresolved restoration of Beta.*"
                                            "reconcile beta.*unaccounted native window"):
                    self.controller._check_parking_opening(alpha, self.store.read(alpha), self.capture_shell())

    def test_refused_restoration_owns_no_window(self):
        for state in ("refused", "not_started"):
            self.partial_beta(state)
            self.assertEqual(self.controller._foreign_opening_fences(self.capture_shell()), ({}, {}, {}))

    def test_empty_opening_with_uncertain_restore_cannot_clear_claims(self):
        self.controller.set("beta", "parked")

        def interrupted(name, snapshot, token, *, before_effect, record, **kwargs):
            record("window-20", {"action": "restore", "state": "requested",
                                 "epoch": "current", "boot_id": "fixture-boot"})
            raise CommandError("uncertain provider effect")

        self.session.restore_workspace.side_effect = interrupted
        with self.assertRaisesRegex(CommandError, "uncertain provider effect"):
            self.controller.set("beta", "active")
        for receipt_state in ("requested", "failed"):
            with self.subTest(receipt_state=receipt_state):
                before = self.store.read(self.workspaces["beta"])
                before["receipts"]["window-20"]["state"] = receipt_state
                before = self.store.write(self.workspaces["beta"], before)
                with self.assertRaisesRegex(StateError, "unresolved effect receipts"):
                    self.controller.set("beta", "parked")
                self.assertEqual(self.store.read(self.workspaces["beta"]), before)
                self.assertIn("Beta", self.names())
                self.assertEqual(self.windows("Beta"), [])
                # Explicit activation must pass the exact durable receipt to
                # the session adapter, which blocks another uncertain launch.
                self.session.restore_workspace.side_effect = StateError("Previous restore attempt is unresolved")
                with self.assertRaisesRegex(StateError, "Previous restore attempt is unresolved"):
                    self.controller.set("beta", "active")
                self.assertEqual(self.session.restore_workspace.call_args.kwargs["receipts"], before["receipts"])

        before = self.store.read(self.workspaces["beta"])
        before["receipts"]["window-20"].pop("boot_id")
        before = self.store.write(self.workspaces["beta"], before)
        self.topology["enable_epoch"] = "new-epoch"
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            with self.assertRaisesRegex(StateError, "unresolved effect receipts"):
                self.controller.set("beta", "parked")
        self.assertEqual(self.store.read(self.workspaces["beta"]), before)

    def test_empty_opening_cannot_retire_effects_without_current_boot_identity(self):
        beta = self.workspaces["beta"]
        self.controller.set("beta", "parked")

        def interrupted(name, snapshot, token, *, before_effect, record, **kwargs):
            record("window-20", {"action": "restore", "state": "requested",
                                 "epoch": "current", "boot_id": "fixture-boot"})
            raise CommandError("uncertain provider effect")

        self.session.restore_workspace.side_effect = interrupted
        with self.assertRaisesRegex(CommandError, "uncertain provider effect"):
            self.controller.set("beta", "active")
        before = self.store.read(beta)
        self.remove.reset_mock()
        self.session.restore_workspace.reset_mock()
        for boot in ("", None, 123, " "):
            with self.subTest(boot=boot), patch.object(lifecycle.operations, "boot_id", return_value=boot):
                with self.assertRaisesRegex(StateError, "current boot identity is unavailable"):
                    self.controller.set("beta", "parked")
                with self.assertRaisesRegex(StateError, "current boot identity is unavailable"):
                    self.controller.set("beta", "active")
            self.assertEqual(self.store.read(beta), before)
            self.assertIn("Beta", self.names())
        self.remove.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_empty_opening_can_retire_definitively_old_boot_effects(self):
        self.topology["windows"].extend([native(21, 1), native(22, 1)])
        self.controller.checkpoint()
        parked = self.controller.set("beta", "parked")

        def interrupted(name, snapshot, token, *, before_effect, record, **kwargs):
            before_effect()
            for wid, receipt_state in ((20, "verified"), (21, "failed"), (22, "requested")):
                receipt = {"action": "restore", "state": receipt_state,
                           "boot_id": "fixture-boot", "epoch": "current"}
                if receipt_state == "verified":
                    receipt["witness"] = {"id": 40, "pid": 1040, "workspace": 1}
                record(f"window-{wid}", receipt)
            raise CommandError("opening interrupted")

        self.session.restore_workspace.side_effect = interrupted
        with self.assertRaisesRegex(CommandError, "opening interrupted"):
            self.controller.set("beta", "active")
        self.topology["enable_epoch"] = "new-epoch"
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            # A reused numeric ID in the later boot belongs to a different
            # native window. It must remain untouched in its own workspace.
            self.topology["windows"].append(native(40, 0))
            rolled_back = self.controller.set("beta", "parked")
            self.assertEqual(rolled_back["checkpoint"], parked["checkpoint"])
            self.assertNotEqual(rolled_back["transition"]["token"], parked["transition"]["token"])
            self.assertFalse(rolled_back["receipts"])
            self.assertNotIn("Beta", self.names())
            self.session.restore_workspace.side_effect = self.restore_workspace
            self.assertEqual(self.controller.set("beta", "active")["observed"], "active")
            self.assertEqual(self.session.restore_workspace.call_args.args[2], rolled_back["transition"]["token"])
            self.assertEqual([window["id"] for window in self.windows("Beta")], [20, 21, 22])
            self.assertEqual([window["id"] for window in self.windows("Alpha")], [40])

    def _interrupt_parking_before_reboot(self):
        beta = self.workspaces["beta"]
        state = self.store.read(beta)
        state.update(desired="parked", observed="partial", phase="parking",
                     transition={"name": "Beta", "token": "original-park-token",
                                 "boot_id": "fixture-boot", "epoch": "current", "forced": True,
                                 "originals": state["checkpoint_windows"], "close_safe_apps": []},
                     receipts={"window-20": {"action": "close", "state": "requested",
                                             "boot_id": "fixture-boot", "epoch": "current",
                                             "witness": {"id": 20, **state["checkpoint_windows"]["20"]}}},
                     recovery_checkpoints=[state["checkpoint"]],
                     recovery_attention=["Earlier incomplete capture"])
        interrupted = self.store.write(beta, state)
        self.topology["windows"].remove(self.windows("Beta")[0])
        self.topology["enable_epoch"] = "new-epoch"
        return interrupted

    def test_login_settles_old_boot_parking_without_repeating_closes(self):
        interrupted = self._interrupt_parking_before_reboot()
        # Numeric window IDs can be reused in a later boot. Only the empty
        # target workspace is settled, with no action toward this new window.
        self.topology["windows"].append(native(20, 0))
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            outcomes = self.controller.login()
        self.assertEqual(outcomes["beta"]["state"], "skipped")
        parked = self.store.read(self.workspaces["beta"])
        self.assertEqual((parked["observed"], parked["phase"]), ("parked", "idle"))
        self.assertEqual(parked["checkpoint"], interrupted["checkpoint"])
        self.assertEqual(parked["recovery_checkpoints"], interrupted["recovery_checkpoints"])
        self.assertEqual(parked["recovery_attention"], interrupted["recovery_attention"])
        self.assertEqual(parked["transition"]["token"], interrupted["transition"]["token"])
        self.assertFalse(parked["receipts"])
        self.assertNotIn("Beta", self.names())
        self.assertIn(20, [window["id"] for window in self.windows("Alpha")])
        self.session.close_workspace.assert_not_called()
        self.assertNotIn("Beta", [call.args[0] for call in self.session.restore_workspace.call_args_list])

    def test_direct_activation_settles_old_boot_parking_with_missing_compact_slot(self):
        interrupted = self._interrupt_parking_before_reboot()
        self.topology["workspaces"].pop(1)
        self.topology["workspaces"][1]["index"] = 1
        self.topology["windows"][0]["workspace"] = 1
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            active = self.controller.set("beta", "active")
        self.assertEqual((active["observed"], active["phase"]), ("active", "idle"))
        self.assertEqual(active["checkpoint"], interrupted["checkpoint"])
        self.assertEqual(active["recovery_checkpoints"], interrupted["recovery_checkpoints"])
        self.assertEqual(self.session.restore_workspace.call_args.args[2], interrupted["transition"]["token"])
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.session.close_workspace.assert_not_called()

    def test_old_boot_parking_refuses_unknown_inventory_or_live_target_window(self):
        interrupted = self._interrupt_parking_before_reboot()
        beta = self.workspaces["beta"]
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            self.topology["other_windows"] = [{}]
            with self.assertRaisesRegex(StateError, "native inventory is invalid"):
                self.controller.set("beta", "active")
            invalid = native(90, 1)
            invalid.pop("workspace")
            self.topology["other_windows"] = [invalid]
            with self.assertRaisesRegex(StateError, "every native window workspace"):
                self.controller.set("beta", "active")
            invalid["workspace"] = "1"
            with self.assertRaisesRegex(StateError, "every native window workspace"):
                self.controller.set("beta", "active")
            self.topology["other_windows"] = [native(90, 1)]
            with self.assertRaisesRegex(StateError, "still has native windows"):
                self.controller.set("beta", "active")
        self.assertEqual(self.store.read(beta), interrupted)
        self.session.close_workspace.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_old_boot_parking_refuses_current_boot_receipt(self):
        interrupted = self._interrupt_parking_before_reboot()
        beta = self.workspaces["beta"]
        interrupted["receipts"]["window-20"]["boot_id"] = "later-boot"
        interrupted = self.store.write(beta, interrupted)
        with patch.object(lifecycle.operations, "boot_id", return_value="later-boot"):
            with self.assertRaisesRegex(StateError, "without verified prior-session identity"):
                self.controller.set("beta", "active")
        self.assertEqual(self.store.read(beta), interrupted)
        self.session.close_workspace.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_empty_opening_cannot_roll_back_verified_window_moved_elsewhere(self):
        self.controller.set("beta", "parked")

        def restore_then_move(name, snapshot, token, *, before_effect, record, **kwargs):
            before_effect()
            w = native(40, self.names().index(name))
            self.topology["windows"].append(w)
            record("window-20", {"action": "restore", "state": "verified", "epoch": "current",
                                 "boot_id": "fixture-boot", "witness": {k: w[k] for k in ("id", "pid", "workspace")}})
            w["workspace"] = self.names().index("Gamma")
            raise CommandError("opening interrupted")

        self.session.restore_workspace.side_effect = restore_then_move
        with self.assertRaisesRegex(CommandError, "opening interrupted"):
            self.controller.set("beta", "active")
        before = self.store.read(self.workspaces["beta"])
        with self.assertRaisesRegex(StateError, "a restored window is still present"):
            self.controller.set("beta", "parked")
        self.assertEqual(self.store.read(self.workspaces["beta"]), before)
        self.assertEqual([w["id"] for w in self.windows("Gamma")], [30, 40])
        # A native window that is no longer listed as regular still prevents
        # rollback, as does an inventory with an unidentifiable window.
        witness = self.windows("Gamma")[-1]
        self.topology["windows"].remove(witness)
        self.topology["other_windows"] = [witness]
        with self.assertRaisesRegex(StateError, "a restored window is still present"):
            self.controller.set("beta", "parked")
        self.topology["other_windows"] = [{}]
        with self.assertRaisesRegex(StateError, "native inventory is invalid"):
            self.controller.set("beta", "parked")
        self.assertEqual(self.store.read(self.workspaces["beta"]), before)

    def test_last_slot_refused_before_closing_windows(self):
        self.controller.set("alpha", "parked")
        self.controller.set("beta", "parked")
        self.session.prepare_park.reset_mock()
        self.session.close_workspace.reset_mock()
        before = self.store.read(self.workspaces["gamma"])
        with self.assertRaises(CommandError):
            self.controller.set("gamma", "parked")
        self.assertEqual(self.names(), ["Gamma"])
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30])
        self.assertEqual(self.store.read(self.workspaces["gamma"]), before)
        self.session.prepare_park.assert_not_called()
        self.session.close_workspace.assert_not_called()

    def test_unavailable_compositor_does_not_prove_parked_slot_absence(self):
        self.controller.set("beta", "parked")
        self.topology.update(available=False, workspaces=[], windows=[])
        row = next(row for row in self.controller.list()["workspaces"] if row["id"] == "beta")
        self.assertNotEqual(row["observed"], "parked")
        self.insert.assert_not_called()

    def test_disjoint_profile_creates_targets_before_removing_the_only_visible_workspace(self):
        self.controller.set("alpha", "parked")
        self.controller.set("gamma", "parked")
        self.assertEqual(self.names(), ["Beta"])
        events = []

        def insert(index, name, epoch):
            events.append(("insert", name))
            return self.insert_slot(index, name, epoch)

        def remove(index, name, epoch):
            events.append(("remove", name))
            return self.remove_slot(index, name, epoch)

        self.insert.side_effect = insert
        self.remove.side_effect = remove
        outcomes = self.controller.profile("focus")
        self.assertTrue(all(outcome["state"] == "verified" for outcome in outcomes.values()), outcomes)
        self.assertEqual(events, [("insert", "Alpha"), ("insert", "Gamma"), ("remove", "Beta")])
        self.assertEqual(self.names(), ["Alpha", "Gamma"])
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30])

    def test_disjoint_profile_keeps_original_when_incoming_restores_fail_after_insertion(self):
        self.controller.set("alpha", "parked")
        self.controller.set("gamma", "parked")
        before = self.store.read(self.workspaces["beta"])
        self.session.reset_mock()
        self.remove.reset_mock()
        self.session.restore_workspace.side_effect = CommandError("incoming restore failed")
        outcomes = self.controller.profile("focus")
        self.assertEqual([outcomes[key]["state"] for key in ("alpha", "gamma", "beta")], ["failed"] * 3)
        self.assertIn("no incoming profile workspace is verified and visible", outcomes["beta"]["detail"])
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.assertEqual([w["id"] for w in self.windows("Beta")], [20])
        self.assertEqual(self.store.read(self.workspaces["beta"]), before)
        self.session.close_workspace.assert_not_called()
        self.remove.assert_not_called()
        # Retrying the profile while the two partial slots are physically
        # present still must leave the original verified workspace running.
        outcomes = self.controller.profile("focus")
        self.assertEqual([outcomes[key]["state"] for key in ("alpha", "gamma", "beta")], ["failed"] * 3)
        self.assertIn("no incoming profile workspace is verified and visible", outcomes["beta"]["detail"])
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.assertEqual([w["id"] for w in self.windows("Beta")], [20])
        self.assertEqual(self.store.read(self.workspaces["beta"]), before)
        self.session.close_workspace.assert_not_called()
        self.remove.assert_not_called()

        self.session.restore_workspace.side_effect = self.restore_workspace
        outcomes = self.controller.profile("focus")
        self.assertTrue(all(outcome["state"] == "verified" for outcome in outcomes.values()), outcomes)
        self.assertEqual(self.names(), ["Alpha", "Gamma"])
        self.assertEqual([w["id"] for w in self.windows("Gamma")], [30])

    def test_disjoint_profile_can_park_original_after_one_incoming_workspace_is_verified(self):
        self.controller.set("alpha", "parked")
        self.controller.set("gamma", "parked")

        def restore(name, *args, **kwargs):
            if name == "Gamma":
                raise CommandError("incoming restore failed")
            return self.restore_workspace(name, *args, **kwargs)

        self.session.restore_workspace.side_effect = restore
        outcomes = self.controller.profile("focus")
        self.assertEqual(outcomes["alpha"]["state"], "verified")
        self.assertEqual(outcomes["gamma"]["state"], "failed")
        self.assertEqual(outcomes["beta"]["state"], "verified")
        self.assertEqual(self.names(), ["Alpha", "Gamma"])

    def parked_focus_targets(self, *, failing=()):
        """Park both incoming workspaces, then record slot edits and restorations."""
        self.controller.set("alpha", "parked")
        self.controller.set("gamma", "parked")
        events, lock, together = [], threading.Lock(), threading.Barrier(2)

        def insert(index, name, epoch):
            events.append(("insert", name))
            return self.insert_slot(index, name, epoch)

        def remove(index, name, epoch):
            events.append(("remove", name))
            return self.remove_slot(index, name, epoch)

        def restore(name, *args, **kwargs):
            events.append(("start", name))
            together.wait(5)  # Serial workspaces would never both arrive here.
            events.append(("end", name))
            if name in failing:
                raise CommandError("incoming restore failed")
            with lock:
                return self.restore_workspace(name, *args, **kwargs)

        self.insert.side_effect = insert
        self.remove.side_effect = remove
        self.session.restore_workspace.side_effect = restore
        return events

    def test_profile_restores_together_after_serial_slot_changes(self):
        events = self.parked_focus_targets()
        published = []
        write = self.store.write_profile

        def publish(value):
            published.append(deepcopy(value))
            write(value)

        with patch.object(self.store, "write_profile", side_effect=publish):
            outcomes = self.controller.profile("focus", request_id=uuid.UUID(int=1).hex)
        self.assertEqual({key: row["state"] for key, row in outcomes.items()},
                         dict.fromkeys(("alpha", "beta", "gamma"), "verified"))
        self.assertEqual(events[:2], [("insert", "Alpha"), ("insert", "Gamma")])
        self.assertEqual([kind for kind, _ in events[2:]], ["start", "start", "end", "end", "remove"])
        progress = [value["progress"] for value in published if "progress" in value]
        self.assertTrue(all(value["progress"]["completed"] == len(value["outcomes"])
                            for value in published if "progress" in value))
        completed = [row["completed"] for row in progress]
        self.assertEqual((completed, completed[-1]), (sorted(completed), 3))
        self.assertEqual({row["workspace"] for row in progress if row["phase"] == "restoring-applications"},
                         {"alpha", "gamma"})
        self.assertNotIn("progress", published[-1])

    def test_failed_concurrent_restore_does_not_stop_the_other_workspace(self):
        self.parked_focus_targets(failing={"Gamma"})
        outcomes = self.controller.profile("focus")
        self.assertEqual({key: row["state"] for key, row in outcomes.items()},
                         {"alpha": "verified", "beta": "verified", "gamma": "failed"})
        self.assertIn("incoming restore failed", outcomes["gamma"]["detail"])

    def test_failed_slot_insertion_does_not_stop_the_other_workspace(self):
        self.controller.set("alpha", "parked")
        self.controller.set("gamma", "parked")

        def insert(index, name, epoch):
            if name == "Alpha":
                raise CommandError("synthetic insertion refusal")
            return self.insert_slot(index, name, epoch)

        self.insert.side_effect = insert
        outcomes = self.controller.profile("focus")
        self.assertEqual({key: row["state"] for key, row in outcomes.items()},
                         {"alpha": "failed", "beta": "verified", "gamma": "verified"})
        self.assertEqual(self.names(), ["Gamma"])

    def test_profile_restores_the_active_target_alone_first(self):
        self.controller.set("alpha", "parked")
        self.controller.set("gamma", "parked")
        # Once the slots exist, the user is looking at Gamma.
        self.insert.side_effect = lambda index, name, epoch: (
            self.insert_slot(index, name, epoch),
            name == "Gamma" and self.topology.update(active_workspace=self.names().index("Gamma")))[0]
        events = []

        def restore(name, *args, **kwargs):
            events.append(("start", name))
            self.restore_workspace(name, *args, **kwargs)
            events.append(("end", name))

        self.session.restore_workspace.side_effect = restore
        outcomes = self.controller.profile("focus")
        self.assertTrue(all(row["state"] == "verified" for row in outcomes.values()), outcomes)
        self.assertEqual(events, [("start", "Gamma"), ("end", "Gamma"), ("start", "Alpha"), ("end", "Alpha")])

    def test_failed_window_close_keeps_the_native_slot_and_does_not_remove_it(self):
        self.session.close_workspace.side_effect = CommandError("synthetic unsaved document")
        with self.assertRaises(CommandError):
            self.controller.set("beta", "parked")
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.assertEqual([window["id"] for window in self.windows("Beta")], [20])
        failed = self.store.read(self.workspaces["beta"])
        self.assertEqual(failed["phase"], "parking")
        self.assertEqual(failed["observed"], "partial")
        self.assertTrue(failed["checkpoint"])
        self.remove.assert_not_called()

    def test_login_restores_missing_active_slots_before_pruning_the_only_parked_slot(self):
        parked = self.controller.set("alpha", "parked")
        # A fresh compositor has retained only an old empty, parked GNOME slot.
        # The logical configuration still has two recoverable active workspaces.
        self.topology.update(enable_epoch="next-login", windows=[],
                             workspaces=[{"index": 0, "name": "Alpha", "named": True, "blocking_windows": 0}])
        self.insert.reset_mock()
        self.remove.reset_mock()
        self.session.reset_mock()
        results = self.controller.login()
        self.assertEqual(results["alpha"]["state"], "skipped", results)
        self.assertEqual(results["beta"]["state"], "verified", results)
        self.assertEqual(results["gamma"]["state"], "verified", results)
        self.assertEqual(self.names(), ["Beta", "Gamma"])
        self.remove.assert_called_once_with(0, "Alpha", "next-login")
        self.assertEqual([call.args[0] for call in self.session.restore_workspace.call_args_list], ["Beta", "Gamma"])
        self.session.close_workspace.assert_not_called()
        self.assertEqual(self.store.read(self.workspaces["alpha"])["checkpoint"], parked["checkpoint"])
        self.assertEqual([window["id"] for window in self.windows("Beta")], [20])
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30])

    def test_same_epoch_external_slot_deletion_refuses_reconcile_with_moved_native_window(self):
        gamma = self.workspaces["gamma"]
        before = self.store.read(gamma)
        self.assertIn("30", before["checkpoint_windows"])
        # An external compositor edit moved the surviving Gamma window to Alpha.
        # It is still live in this epoch, so an empty replacement Gamma would
        # falsely suggest that this saved application needs launching again.
        self.topology["workspaces"].pop(2)
        next(window for window in self.topology["windows"] if window["id"] == 30)["workspace"] = 0
        with self.assertRaisesRegex(StateError, "checkpoint window is still present elsewhere"):
            self.controller.reconcile("gamma")
        self.assertEqual(self.names(), ["Alpha", "Beta"])
        self.assertEqual([window["id"] for window in self.windows("Alpha")], [30])
        self.assertEqual(self.store.read(gamma), before)
        self.insert.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_explicit_reconcile_reinserts_missing_slot_when_every_checkpoint_witness_is_absent(self):
        before = self.store.read(self.workspaces["gamma"])
        self.topology["workspaces"].pop(2)
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]
        with self.assertRaisesRegex(StateError, "unexpectedly disappeared"):
            self.controller.set("gamma", "active")
        self.assertEqual(self.store.read(self.workspaces["gamma"]), before)
        self.assertEqual(self.controller.reconcile("gamma")["observed"], "active")
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30])
        self.insert.assert_called_once_with(2, "Gamma", "current")
        self.session.restore_workspace.assert_called_once()

    def test_missing_slot_reconcile_requires_current_complete_witnesses_and_inventory(self):
        gamma = self.workspaces["gamma"]
        before = self.store.read(gamma)
        self.topology["workspaces"].pop(2)
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]
        changed = self.store.write(gamma, {**before, "checkpoint_observation": {"boot_id": "fixture-boot", "epoch": "old"}})
        with self.assertRaisesRegex(StateError, "no current-session idle checkpoint"):
            self.controller.reconcile("gamma")
        changed = self.store.write(gamma, {**changed, "checkpoint_observation": before["checkpoint_observation"],
                                         "checkpoint_windows": {}})
        with self.assertRaisesRegex(StateError, "incomplete native checkpoint witnesses"):
            self.controller.reconcile("gamma")
        self.store.write(gamma, {**changed, "checkpoint_windows": before["checkpoint_windows"]})
        self.topology.pop("other_windows")
        with self.assertRaisesRegex(StateError, "full native inventory is unavailable"):
            self.controller.reconcile("gamma")
        self.topology["other_windows"] = [native(30, 0)]
        with self.assertRaisesRegex(StateError, "checkpoint window is still present elsewhere"):
            self.controller.reconcile("gamma")
        self.insert.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_missing_slot_reconcile_refuses_checkpoint_with_unresolved_inventory_drift(self):
        gamma = self.workspaces["gamma"]
        original = self.windows("Gamma")[0]
        self.topology["windows"].remove(original)
        replacement = native(45, 2)
        self.topology["windows"].append(replacement)
        capture = self.session.capture_workspaces.side_effect
        self.session.capture_workspaces.side_effect = lambda names: ({}, {"Gamma": "synthetic capture refusal"})
        self.assertEqual(self.controller.checkpoint(workspace_id="gamma")["gamma"]["state"], "failed")
        self.session.capture_workspaces.side_effect = capture
        before = self.store.read(gamma)
        self.assertTrue(before["checkpoint_attention"])
        self.topology["workspaces"].pop(2)
        replacement["workspace"] = 0
        with self.assertRaisesRegex(StateError, "unresolved checkpoint attention"):
            self.controller.reconcile("gamma")
        self.assertEqual(self.store.read(gamma), before)
        self.assertEqual([window["id"] for window in self.windows("Alpha")], [45])
        self.insert.assert_not_called()
        self.session.restore_workspace.assert_not_called()

    def test_missing_slot_reconcile_retries_an_interrupted_insertion(self):
        gamma = self.workspaces["gamma"]
        self.topology["workspaces"].pop(2)
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]
        self.insert.side_effect = CommandError("synthetic insertion refusal")
        with self.assertRaisesRegex(CommandError, "synthetic insertion refusal"):
            self.controller.reconcile("gamma")
        interrupted = self.store.read(gamma)
        self.assertEqual(interrupted["phase"], "opening")
        self.assertTrue(interrupted["transition"]["missing_slot_reconcile"])
        self.assertNotIn("Gamma", self.names())
        self.session.restore_workspace.assert_not_called()
        self.insert.side_effect = self.insert_slot
        self.assertEqual(self.controller.reconcile("gamma")["observed"], "active")
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.assertEqual(self.session.restore_workspace.call_args.args[2], interrupted["transition"]["token"])

    def test_missing_slot_reconcile_retains_guard_without_current_boot_identity(self):
        gamma = self.workspaces["gamma"]
        self.topology["workspaces"].pop(2)
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]
        self.insert.side_effect = CommandError("synthetic insertion refusal")
        with self.assertRaisesRegex(CommandError, "synthetic insertion refusal"):
            self.controller.reconcile("gamma")
        before = self.store.read(gamma)
        self.assertTrue(before["transition"]["missing_slot_reconcile"])
        self.insert.side_effect = self.insert_slot
        self.insert.reset_mock()
        for boot in ("", None, 123, " "):
            with self.subTest(boot=boot), patch.object(lifecycle.operations, "boot_id", return_value=boot):
                with self.assertRaisesRegex(StateError, "current boot identity is unavailable"):
                    self.controller.reconcile("gamma")
                with self.assertRaisesRegex(StateError, "current boot identity is unavailable"):
                    self.controller.set("gamma", "parked")
            self.assertEqual(self.store.read(gamma), before)
            self.assertNotIn("Gamma", self.names())
        self.insert.assert_not_called()
        self.session.restore_workspace.assert_not_called()
        self.assertEqual(self.controller.reconcile("gamma")["observed"], "active")
        self.assertEqual(self.session.restore_workspace.call_args.args[2], before["transition"]["token"])

    def test_missing_slot_reconcile_rollback_clears_guard_before_same_boot_relogin(self):
        gamma = self.workspaces["gamma"]
        self.topology["workspaces"].pop(2)
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]
        self.session.restore_workspace.side_effect = CommandError("before provider effect")
        with self.assertRaisesRegex(CommandError, "before provider effect"):
            self.controller.reconcile("gamma")
        interrupted = self.store.read(gamma)
        self.assertTrue(interrupted["transition"]["missing_slot_reconcile"])
        parked = self.controller.set("gamma", "parked")
        self.assertEqual(parked["checkpoint"], interrupted["checkpoint"])
        self.assertEqual(parked["transition"]["token"], interrupted["transition"]["token"])
        self.assertNotIn("missing_slot_reconcile", parked["transition"])
        self.topology["enable_epoch"] = "new-epoch"
        self.assertEqual(self.controller.set("gamma", "parked")["observed"], "parked")
        self.session.restore_workspace.side_effect = self.restore_workspace
        self.assertEqual(self.controller.set("gamma", "active")["observed"], "active")
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30])

    def test_missing_slot_reconcile_uses_verified_restore_witnesses_when_recipe_ids_are_historical(self):
        gamma = self.workspaces["gamma"]
        self.controller.set("gamma", "parked")

        native_ids = iter((40, 41))

        def restore_with_new_id(name, snapshot, token, *, before_effect, record, **kwargs):
            before_effect()
            window = native(next(native_ids), self.names().index(name))
            self.topology["windows"].append(window)
            record("window-30", {"action": "restore", "state": "verified",
                                 "boot_id": "fixture-boot", "epoch": "current",
                                 "witness": {key: window[key] for key in ("id", "pid", "workspace")}})

        self.session.restore_workspace.side_effect = restore_with_new_id
        restored = self.controller.set("gamma", "active")
        self.assertEqual(list(restored["checkpoint_windows"]), ["40"])
        self.assertEqual(self.store.recipe(gamma, restored)["file_manager"]["windows"][0]["_native_id"], 30)
        self.topology["workspaces"].pop(2)
        window = next(window for window in self.topology["windows"] if window["id"] == 40)
        window["workspace"] = 0
        with self.assertRaisesRegex(StateError, "checkpoint window is still present elsewhere"):
            self.controller.reconcile("gamma")
        self.topology["windows"].remove(window)
        self.assertEqual(self.controller.reconcile("gamma")["observed"], "active")
        self.assertEqual(self.names(), ["Alpha", "Beta", "Gamma"])
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [41])

    def test_missing_slot_reconcile_keeps_absence_guard_if_window_reappears_after_insertion(self):
        gamma = self.workspaces["gamma"]
        self.topology["workspaces"].pop(2)
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]

        def insert(index, name, epoch):
            receipt = self.insert_slot(index, name, epoch)
            self.topology["windows"].append(native(30, 0))
            return receipt

        self.insert.side_effect = insert
        with self.assertRaisesRegex(StateError, "checkpoint window reappeared"):
            self.controller.reconcile("gamma")
        after = self.store.read(gamma)
        self.assertEqual(after["phase"], "opening")
        self.assertTrue(after["transition"]["missing_slot_reconcile"])
        self.assertEqual(self.windows("Gamma"), [])
        self.assertEqual([window["id"] for window in self.windows("Alpha")], [30])
        with self.assertRaisesRegex(StateError, "checkpoint window is still present elsewhere"):
            self.controller.set("gamma", "active")
        with self.assertRaisesRegex(StateError, "checkpoint window is still present elsewhere"):
            self.controller.set("gamma", "parked")
        self.assertEqual(self.store.read(gamma), after)
        self.session.restore_workspace.assert_called_once()
        # Once the native witness is genuinely absent, the same interrupted
        # operation can verify and restore the space without another insertion.
        self.topology["windows"] = [window for window in self.topology["windows"] if window["id"] != 30]
        self.assertEqual(self.controller.set("gamma", "active")["observed"], "active")
        self.assertEqual([window["id"] for window in self.windows("Gamma")], [30])
        self.insert.assert_called_once()

    def test_compact_list_report_exposes_boolean_mode(self):
        self.assertIs(self.controller.list()["compact_workspaces"], True)
