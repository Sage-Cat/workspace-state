from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import copy
import contextlib
import io
import json

from workspace_state import cli, lifecycle, lifecycle_store, storage, workspace_switch
from workspace_state.lifecycle_store import Workspace, Configuration, StateError, Store, initial_state
from test_lifecycle_session import shell, recipe, native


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

    def test_profile_continues_independently_after_park_failure(self):
        self.session.prepare_park.side_effect = StateError("dirty document")
        before = self.store.read(self.beta)
        outcomes = self.controller.profile("focus")
        self.assertEqual(outcomes["beta"]["state"], "failed")
        self.assertEqual(outcomes["alpha"], {"state": "verified", "desired": "active"})
        self.assertEqual(outcomes["beta"]["desired"], "parked")
        self.assertEqual(self.store.read(self.beta), before)
        self.assertEqual(json.loads((self.store.root / "profile.json").read_text())["outcomes"], outcomes)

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


class LegacyFenceTests(TestCase):
    def test_absent_config_reports_disabled_for_ui(self):
        with TemporaryDirectory() as directory, \
                patch.object(lifecycle_store, "config_path", return_value=Path(directory) / "absent.toml"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["lifecycle", "list", "--json"]), 0)
        self.assertFalse(json.loads(output.getvalue())["enabled"])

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
