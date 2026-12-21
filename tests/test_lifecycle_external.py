"""External application windows are observed but never owned by lifecycle."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from workspace_state import cli, desktop, lifecycle, lifecycle_force_park, lifecycle_session, workspace_switch
from workspace_state.lifecycle_store import Configuration, StateError, Store, Workspace, initial_state, load_config
from workspace_state.util import CommandError
from test_lifecycle_session import native, recipe, shell


EXTERNAL = ("fixture.viewer", "fixture.quick-access")


class ExternalLifecycleTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.alpha = Workspace("alpha", "Alpha", external_app_ids=EXTERNAL)
        self.beta = Workspace("beta", "Beta")
        self.config = Configuration({"alpha": self.alpha, "beta": self.beta}, {}, {}, enabled=True)
        self.store = Store(Path(directory) / "lifecycle")
        self.controller = lifecycle.Controller(self.config, self.store)
        self.content = "file:///fixture/notes"
        self.managed = native(11, 0)
        self.external = native(22, 0, app="fixture.viewer")
        self.state = shell(self.managed, self.external)
        self.enterContext(patch.object(desktop, "capture_shell", side_effect=lambda: deepcopy(self.state)))
        self.enterContext(patch.object(lifecycle, "_ending", return_value=None))
        self.enterContext(patch.object(lifecycle.state_store, "load_config", return_value=self.config))
        self.enterContext(patch.object(lifecycle.operations, "boot_id", return_value="fixture-boot"))
        self.capture = self.enterContext(patch.object(cli, "_capture_all", side_effect=self.capture_live))
        self.restore = self.enterContext(patch.object(cli, "_restore"))
        self.close = self.enterContext(patch.object(desktop, "close_window"))

    def capture_live(self, **kwargs):
        self.assertNotIn(22, kwargs["native_window_ids"])
        return recipe(*[(window["id"], window["workspace"], self.content) for window in self.state["windows"]
                        if window["id"] in kwargs["native_window_ids"]])

    def initialize(self, workspace=None):
        workspace = workspace or self.alpha
        state = initial_state(workspace)
        state.update(observed="active", observation={"boot_id": "fixture-boot", "epoch": "current"})
        snapshot = recipe((11, 0, self.content)) if workspace == self.alpha else recipe()
        return self.store.publish(workspace, state, snapshot)

    def test_external_configuration_exact_aliases_and_validation(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "lifecycle.toml"
            prefix = 'version=1\n[workspaces.alpha]\nname="Alpha"\n'
            path.write_text(prefix + 'external_app_ids=["Fixture.Viewer", "fixture.quick-access"]\n')
            self.assertEqual(load_config(path).workspaces["alpha"].external_app_ids, EXTERNAL)
            for value in ('["fixture.*"]', '["a", "A"]', '[""]', '[5]', '"viewer"'):
                path.write_text(prefix + 'external_app_ids=' + value + '\n')
                with self.assertRaisesRegex(StateError, "external native application IDs"):
                    load_config(path)

    def test_checkpoint_and_restore_ignore_external_window_and_verify_managed_content(self):
        original = deepcopy(self.external)
        results = self.controller.checkpoint(initialize=True)
        self.assertEqual(results, {"alpha": {"state": "verified"}, "beta": {"state": "verified"}})
        saved = self.store.recipe(self.alpha, self.store.read(self.alpha))
        self.assertEqual(workspace_switch._native_ids(saved), [11])
        report = self.controller.list()["workspaces"][0]
        self.assertEqual((report["windows"], report["external_windows"]), (1, 1))
        self.assertNotIn("differ", report["detail"])
        lifecycle_session.restore_workspace("Alpha", saved, "fixture", external_app_ids=EXTERNAL,
                                            before_effect=Mock(), record=Mock())
        self.restore.assert_not_called()
        self.close.assert_not_called()
        self.assertEqual(self.external, original)
        self.assertTrue(all(22 not in call.kwargs["native_window_ids"] for call in self.capture.call_args_list))

    def test_external_capture_exclusion_is_local_and_cannot_override_known_provider(self):
        self.external["workspace"] = 1
        recipes, errors = lifecycle_session.capture_workspaces(["Alpha", "Beta"], external_apps={"Alpha": EXTERNAL})
        self.assertEqual(set(recipes), {"Alpha"})
        self.assertEqual(set(errors), {"Beta"})
        with self.assertRaisesRegex(CommandError, "overlaps a managed recovery provider"):
            lifecycle_session.capture_workspace("Alpha", external_app_ids=("nemo",))

    def test_parking_refuses_even_if_viewer_moved_to_an_unconfigured_slot(self):
        alpha, beta = self.initialize(), self.initialize(self.beta)
        with patch.object(lifecycle_session, "prepare_park") as prepare, patch.object(lifecycle_force_park, "prepare") as forced:
            with self.assertRaisesRegex(StateError, "external application windows remain"):
                self.controller.set("alpha", "parked")
            self.external["workspace"] = 1
            with self.assertRaisesRegex(StateError, "external application windows remain"):
                self.controller.set("beta", "parked")
            prepare.assert_not_called()
            forced.assert_not_called()
            self.close.assert_not_called()
        self.assertEqual(self.store.read(self.alpha), alpha)
        self.assertEqual(self.store.read(self.beta), beta)

    def test_late_external_window_prevents_force_fallback_before_intent_publication(self):
        self.state["windows"].remove(self.external)
        before = self.initialize()

        def prepare(*args, **kwargs):
            self.state["windows"].append(self.external)
            raise CommandError("capture failed")

        with (patch.object(lifecycle_session, "prepare_park", side_effect=prepare),
              patch.object(lifecycle_force_park, "prepare") as forced):
            with self.assertRaisesRegex(StateError, "external application windows remain"):
                self.controller.set("alpha", "parked")
            forced.assert_not_called()
            self.close.assert_not_called()
        self.assertEqual(self.store.read(self.alpha), before)

    def test_late_external_window_prevents_close_and_forced_retry(self):
        self.state["windows"].remove(self.external)
        self.initialize()

        def close(entry, *, before_effect, **kwargs):
            self.state["windows"].append(self.external)
            before_effect()
            self.fail("a parking effect was authorized after an external window arrived")

        with (patch.object(workspace_switch, "_verify_close_recipes"),
              patch.object(lifecycle_session, "close_workspace", side_effect=close),
              patch.object(lifecycle_force_park, "prepare") as forced):
            with self.assertRaisesRegex(StateError, "external application windows remain"):
                self.controller.set("alpha", "parked")
            forced.assert_not_called()
            self.close.assert_not_called()
        state = self.store.read(self.alpha)
        self.assertEqual((state["phase"], state["observed"]), ("parking", "partial"))
        self.assertIn(self.external, self.state["windows"])
