from __future__ import annotations

import copy
import os
import unittest
from unittest.mock import Mock, patch

from workspace_state import lifecycle_force_park as park
from workspace_state.util import CommandError


def window(wid, *, pid=None, workspace=0, sticky=False, parent=None, client="wayland", **extra):
    return {"id": wid, "pid": pid or wid + 100, "workspace": workspace, "sticky": sticky,
            "transient_for": parent, "client_type": client, **extra}


class ForcedParkingTests(unittest.TestCase):
    def setUp(self):
        self.boot = self.enterContext(patch.object(park.operations, "boot_id", return_value="fixture-boot"))
        self.shell = {"available": True, "enable_epoch": "fixture-epoch", "capabilities": ["close_window"],
                      "dynamic_workspaces": False, "screen_unavailable": False,
                      "workspaces": [{"index": 0, "name": "Alpha", "named": True, "blockers": [], "blocking_windows": 0},
                                     {"index": 1, "name": "Bravo", "named": True, "blockers": [], "blocking_windows": 0}],
                      "windows": [], "other_windows": []}
        self.enterContext(patch.object(park.desktop, "capture_shell", side_effect=lambda: copy.deepcopy(self.shell)))
        self.close_native = self.enterContext(patch.object(park.desktop, "close_window", side_effect=self.remove))
        self.prepare_scope = self.enterContext(patch.object(park.lifecycle_force, "prepare_scope",
                                                           side_effect=CommandError("no exclusive scope")))
        self.force = self.enterContext(patch.object(park.lifecycle_force, "force_close"))
        self.empty = self.enterContext(patch.object(park.lifecycle_force, "require_empty"))
        self.before = Mock()
        self.receipts = {}
        self.group = f"/user.slice/user@{os.getuid()}.service/app.slice/app-fixture.scope"
        self.clock = 0
        self.enterContext(patch.object(park, "time", Mock(monotonic=self.monotonic)))

    def monotonic(self):
        self.clock += park.switch.CLOSE_WAIT_SECONDS + 1
        return self.clock

    def proof(self, *pids):
        return {"group": self.group, "boot_id": "fixture-boot",
                "members": {str(pid): {"started": 1, "executable": [1, pid], "uid": os.getuid(),
                                        "group": self.group, "target": "/synthetic/application"}
                            for pid in pids}}

    def remove(self, wid, **kwargs):
        self.shell["windows"] = [w for w in self.shell["windows"] if w["id"] != wid]
        self.shell["other_windows"] = [w for w in self.shell["other_windows"] if w["id"] != wid]
        slot = self.shell["workspaces"][0]
        slot["blockers"] = [item for item in slot["blockers"] if item != wid]
        slot["blocking_windows"] = len(slot["blockers"])

    def record(self, key, receipt):
        self.receipts[key] = receipt

    def test_shared_scope_window_that_will_not_close_has_its_own_tree_killed(self):
        self.shell["windows"] = [{"id": 11, "pid": 1100, "workspace": 0, "sticky": False, "close_blocker": None,
                                  "app_id": "fixture"}]
        self.close_native.side_effect = None
        proof = self.proof(1100)

        def kill(window, found, **kwargs):
            self.assertEqual((window["pid"], found, kwargs["closing"]()), (1100, proof, {11}))
            self.assertEqual(self.receipts["forced-window-11"]["state"], "requested")
            self.remove(11)

        with patch.object(park.lifecycle_force, "prepare_process", return_value=proof), \
                patch.object(park.lifecycle_force, "kill_process", side_effect=kill) as killed:
            self.park()
        killed.assert_called_once()
        self.force.assert_not_called()
        receipt = self.receipts["forced-window-11"]
        self.assertEqual((receipt["state"], receipt["method"], receipt["force_process"]),
                         ("verified", "process-kill", proof))

    def test_unproven_process_tree_leaves_the_window_open(self):
        self.shell["windows"] = [{"id": 11, "pid": 1100, "workspace": 0, "sticky": False, "close_blocker": None,
                                  "app_id": "fixture"}]
        self.close_native.side_effect = None
        with patch.object(park.lifecycle_force, "prepare_process", side_effect=CommandError("main process")), \
                patch.object(park.lifecycle_force, "kill_process") as killed:
            with self.assertRaisesRegex(CommandError, "no exclusive pre-close scope.*main process"):
                self.park()
        killed.assert_not_called()
        self.assertEqual(self.receipts["forced-window-11"]["state"], "failed")

    def park(self, entry=None):
        park.close(entry or park.prepare("Alpha", "fixture-token"), before_effect=self.before,
                   record=self.record, receipts=self.receipts)

    def dialog(self, wid, parent):
        self.shell["other_windows"].append(window(wid, pid=parent + 100, parent=parent, type="modal_dialog"))
        slot = self.shell["workspaces"][0]
        slot["blockers"].append(wid)
        slot["blocking_windows"] += 1

    def test_unknown_window_can_close_without_a_recovery_provider(self):
        self.shell["windows"] = [window(1), window(2, workspace=1)]
        self.park()
        self.assertEqual(self.shell["windows"], [window(2, workspace=1)])
        self.force.assert_not_called()
        self.assertEqual(self.receipts["forced-window-1"]["state"], "verified")

    def test_kitty_guard_protects_parent_before_forced_park_and_retry(self):
        parent = window(1, app_id="kitty")
        child = window(2, workspace=1, app_id="kitty")
        self.shell["windows"] = [parent, child]
        with patch.object(park.lifecycle_kitty, "require_safe_close") as safe:
            entry = park.prepare("Alpha", "fixture-token")
            safe.side_effect = CommandError("Kitty owns another independent native window")
            with self.assertRaisesRegex(CommandError, "another independent native window"):
                park.prepare("Alpha", "fixture-token")
            with self.assertRaisesRegex(CommandError, "another independent native window"):
                self.park(entry)
        self.close_native.assert_not_called()
        self.force.assert_not_called()
        self.prepare_scope.assert_not_called()
        self.assertEqual(self.shell["windows"], [parent, child])

    def test_absent_same_epoch_native_close_receipt_is_verified_without_replay(self):
        self.shell["windows"] = [window(1), window(2, workspace=1)]
        entry = park.prepare("Alpha", "fixture-token")
        self.receipts["forced-window-1"] = {"action": "close", "state": "failed",
            "epoch": entry["epoch"], "boot_id": entry["boot_id"],
            "witness": {"id": 1, "pid": self.shell["windows"][0]["pid"], "workspace": 0}}
        self.remove(1)
        self.park(entry)
        self.assertEqual(self.receipts["forced-window-1"]["state"], "verified")
        self.close_native.assert_not_called()
        self.force.assert_not_called()
        self.assertEqual(self.shell["windows"], [window(2, workspace=1)])

    def test_refused_native_close_escalates_exact_target_after_scope_receipt(self):
        self.shell["windows"] = [window(1), window(2, workspace=1)]
        proof = self.proof(101)
        self.prepare_scope.side_effect = None
        self.prepare_scope.return_value = proof
        self.close_native.side_effect = CommandError("GNOME refused to close")

        def force(witness, *, inventory, before_effect, record_scope, prepared_scope):
            self.assertEqual(witness["id"], 1)
            self.assertEqual(prepared_scope, proof)
            self.assertEqual(self.receipts["forced-window-1"]["method"], "scope-close")
            self.assertEqual(inventory()["windows"], self.shell["windows"])
            record_scope(proof)
            self.assertEqual(self.receipts["forced-window-1"]["method"], "scope-sigkill")
            before_effect()
            self.remove(1)

        self.force.side_effect = force
        self.park()
        self.force.assert_called_once()
        self.assertEqual(self.shell["windows"], [window(2, workspace=1)])
        self.assertEqual(self.receipts["forced-window-1"]["state"], "verified")

    def test_shared_wayland_client_can_close_only_its_target_window(self):
        self.shell["windows"] = [window(1, pid=500), window(2, pid=500, workspace=1)]
        self.park()
        self.assertEqual(self.shell["windows"], [window(2, pid=500, workspace=1)])
        self.force.assert_not_called()

    def test_shared_x11_pid_is_never_closed_or_killed_other_targets_still_close(self):
        self.shell["windows"] = [window(1, pid=500, client="x11"), window(2, pid=500, workspace=1), window(3)]
        with self.assertRaisesRegex(CommandError, "shares its client"):
            self.park()
        self.close_native.assert_called_once()
        self.assertEqual(self.close_native.call_args.args, (3,))
        self.force.assert_not_called()
        self.assertEqual(self.shell["windows"], [window(1, pid=500, client="x11"), window(2, pid=500, workspace=1)])

    def test_descendant_on_other_workspace_blocks_even_if_target_is_a_transient(self):
        self.shell["windows"] = [window(1, parent=2), window(2, workspace=1), window(3, workspace=1, parent=1)]
        with self.assertRaisesRegex(CommandError, "transient on another workspace"):
            self.park()
        self.close_native.assert_not_called()
        self.force.assert_not_called()

    def test_save_dialog_opened_during_native_close_can_be_force_closed_with_its_root(self):
        self.shell["windows"] = [window(1), window(2, workspace=1)]
        self.close_native.side_effect = lambda *args, **kwargs: self.dialog(10, 1)
        proof = self.proof(101)
        self.prepare_scope.side_effect = None
        self.prepare_scope.return_value = proof

        def force(witness, *, inventory, before_effect, record_scope, prepared_scope):
            self.assertEqual(inventory()["other_windows"][0]["transient_for"], 1)
            record_scope(proof)
            self.remove(1)
            self.remove(10)

        self.force.side_effect = force
        self.park()
        self.force.assert_called_once()
        self.assertEqual(self.shell["windows"], [window(2, workspace=1)])
        self.assertEqual(self.shell["other_windows"], [])

    def test_new_unrelated_window_refuses_escalation(self):
        self.shell["windows"] = [window(1)]
        self.close_native.side_effect = lambda *args, **kwargs: self.shell["windows"].append(window(2))
        with self.assertRaisesRegex(CommandError, "unassociated"):
            self.park()
        self.force.assert_not_called()

    def test_prepared_scope_tray_cleanup_waits_for_all_target_windows_and_runs_once(self):
        self.shell["windows"] = [window(1, pid=500), window(2, pid=500), window(3, workspace=1)]
        proof = self.proof(500)
        self.prepare_scope.side_effect = None
        self.prepare_scope.return_value = proof
        self.empty.side_effect = [CommandError("scope populated"), None]

        def force(witness, *, inventory, before_effect, record_scope, prepared_scope):
            self.assertEqual(self.close_native.call_count, 2)
            self.assertEqual(inventory()["windows"], [window(3, workspace=1)])
            self.assertEqual(prepared_scope, proof)
            record_scope(proof)

        self.force.side_effect = force
        self.park()
        self.force.assert_called_once()
        self.assertEqual(self.receipts["forced-window-2"]["method"], "scope-sigkill")
        self.assertTrue(all(receipt["state"] == "verified" for receipt in self.receipts.values()))

    def test_interrupted_escalation_with_absent_window_does_not_send_another_signal(self):
        self.shell["windows"] = [window(1)]
        entry = park.prepare("Alpha", "fixture-token")
        self.remove(1)
        proof = self.proof(101)
        self.receipts["forced-window-1"] = {"action": "close", "state": "failed", "epoch": "fixture-epoch",
                                            "boot_id": "fixture-boot", "method": "scope-sigkill", "force_scope": proof,
                                            "witness": {"id": 1, "pid": 101, "workspace": 0}}
        self.empty.side_effect = CommandError("scope populated")
        with self.assertRaisesRegex(CommandError, "scope populated"):
            self.park(entry)
        self.force.assert_not_called()
        self.close_native.assert_not_called()
        self.assertEqual(self.receipts["forced-window-1"]["state"], "failed")
        self.empty.side_effect = None
        self.park(entry)
        self.assertEqual(self.receipts["forced-window-1"]["state"], "verified")

    def test_native_close_refusal_without_prepared_scope_does_not_escalate(self):
        self.shell["windows"] = [window(1)]
        self.close_native.side_effect = CommandError("GNOME refused to close")
        with self.assertRaisesRegex(CommandError, "GNOME refused to close; no exclusive pre-close scope"):
            self.park()
        self.force.assert_not_called()

    def test_shared_scope_retention_verifies_window_without_signaling_survivors(self):
        self.shell["windows"] = [window(1), window(2, pid=101, workspace=1)]
        entry = park.prepare("Alpha", "fixture-token")
        self.remove(1)
        self.receipts["forced-window-1"] = {"action": "close", "state": "requested",
            "epoch": entry["epoch"], "boot_id": entry["boot_id"], "method": "scope-close",
            "witness": {"id": 1, "pid": 101, "workspace": 0}, "force_scope": self.proof(101)}
        self.empty.side_effect = CommandError("scope populated")
        with patch.object(park.lifecycle_force, "shared_scope_retained", return_value=True):
            self.park(entry)
        self.assertEqual(self.receipts["forced-window-1"]["scope_outcome"], "shared-retained")
        self.assertEqual(self.receipts["forced-window-1"]["state"], "verified")
        self.force.assert_not_called()
        self.close_native.assert_not_called()

    def test_existing_live_scope_close_cannot_bypass_group_escalation_fence(self):
        self.shell["windows"] = [window(1, pid=101), window(2, pid=101)]
        entry = park.prepare("Alpha", "fixture-token")
        self.remove(2)
        for wid, method in ((1, "scope-close"), (2, "scope-sigkill")):
            self.receipts[f"forced-window-{wid}"] = {
                "action": "close", "state": "requested", "epoch": entry["epoch"],
                "boot_id": entry["boot_id"], "method": method, "force_scope": self.proof(101),
                "witness": {"id": wid, "pid": 101, "workspace": 0}}
        self.close_native.side_effect = CommandError("GNOME refused to close")
        with self.assertRaisesRegex(CommandError, "cannot be reauthorized"):
            self.park(entry)
        self.force.assert_not_called()
        self.assertEqual(self.receipts["forced-window-2"]["method"], "scope-sigkill")

    def test_shared_retained_fence_survives_partial_group_write(self):
        self.shell["windows"] = [window(1, pid=101), window(2, pid=101)]
        entry = park.prepare("Alpha", "fixture-token")
        self.remove(1)
        self.remove(2)
        for wid in (1, 2):
            self.receipts[f"forced-window-{wid}"] = {
                "action": "close", "state": "requested", "epoch": entry["epoch"],
                "boot_id": entry["boot_id"], "method": "scope-close", "force_scope": self.proof(101),
                "witness": {"id": wid, "pid": 101, "workspace": 0}}
        self.receipts["forced-window-1"].update(state="verified", scope_outcome="shared-retained")
        self.empty.side_effect = CommandError("scope populated")
        with patch.object(park.lifecycle_force, "shared_scope_retained", return_value=False):
            with self.assertRaisesRegex(CommandError, "Earlier retained shared scope"):
                self.park(entry)
        self.force.assert_not_called()
        self.assertEqual(self.receipts["forced-window-1"]["scope_outcome"], "shared-retained")
        # Only observing empty retires the marker, without signaling.
        self.empty.side_effect = None
        self.park(entry)
        self.force.assert_not_called()
        self.assertNotIn("scope_outcome", self.receipts["forced-window-1"])

    def test_live_shared_retained_receipt_never_drops_fence_on_retry(self):
        self.shell["windows"] = [window(1)]
        entry = park.prepare("Alpha", "fixture-token")
        self.receipts["forced-window-1"] = {
            "action": "close", "state": "verified", "scope_outcome": "shared-retained",
            "epoch": entry["epoch"], "boot_id": entry["boot_id"],
            "method": "scope-close", "force_scope": self.proof(101),
            "witness": {"id": 1, "pid": 101, "workspace": 0}}
        self.close_native.side_effect = CommandError("GNOME refused")
        with self.assertRaisesRegex(CommandError, "cannot be reauthorized"):
            self.park(entry)
        self.force.assert_not_called()
        self.assertEqual(self.receipts["forced-window-1"]["scope_outcome"], "shared-retained")

    def test_recovery_normalizes_absent_receipt_and_preserves_survivor(self):
        from test_lifecycle_session import recipe
        self.shell["windows"] = [window(1), window(2)]
        entry = park.prepare("Alpha", "fixture-token")
        self.remove(1)
        receipt = {"action": "close", "state": "requested",
                   "epoch": entry["epoch"], "boot_id": entry["boot_id"],
                   "witness": {"id": 1, "pid": 101, "workspace": 0}}
        originals, normalized = park.recovery_receipts(entry, {"forced-window-1": receipt},
                                                       recipe((1, 0, "file:///one"), (2, 0, "file:///two")))
        self.assertEqual(originals, entry["originals"])
        self.assertEqual(normalized, {"window-1": receipt | {"state": "verified"}})
        self.close_native.assert_not_called()
        self.force.assert_not_called()

    def test_recovery_refuses_live_unknown_or_unresolved_escalation(self):
        from test_lifecycle_session import recipe
        self.shell["windows"] = [window(1)]
        entry = park.prepare("Alpha", "fixture-token")
        snapshot = recipe((1, 0, "file:///one"))
        receipt = {"action": "close", "state": "requested", "epoch": entry["epoch"],
                   "boot_id": entry["boot_id"], "method": "scope-sigkill", "force_scope": self.proof(101),
                   "witness": {"id": 1, "pid": 101, "workspace": 0}}
        self.empty.side_effect = CommandError("scope populated")
        with self.assertRaisesRegex(CommandError, "scope populated"):
            park.recovery_receipts(entry, {"forced-window-1": receipt}, snapshot)
        self.shell["windows"].append(window(3))
        with self.assertRaisesRegex(CommandError, "unassociated"):
            park.recovery_receipts(entry, {}, snapshot)
        self.close_native.assert_not_called()
        self.force.assert_not_called()

    def test_original_moved_or_same_boot_epoch_changed_refuses_every_effect(self):
        self.shell["windows"] = [window(1)]
        entry = park.prepare("Alpha", "fixture-token")
        self.shell["windows"][0]["workspace"] = 1
        with self.assertRaisesRegex(CommandError, "moved"):
            self.park(entry)
        self.shell["windows"] = []
        self.shell["enable_epoch"] = "new-epoch"
        with self.assertRaisesRegex(CommandError, "epoch or boot changed"):
            self.park(entry)
        self.close_native.assert_not_called()
        self.force.assert_not_called()
