"""External application windows are observed but never owned by lifecycle."""

from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from workspace_state import cli, desktop, graphical_stop, lifecycle, lifecycle_external, lifecycle_force_park, lifecycle_session, workspace_switch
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
        self.load_config = self.enterContext(patch.object(lifecycle.state_store, "load_config", return_value=self.config))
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
            path.chmod(0o600)
            self.assertEqual(load_config(path).workspaces["alpha"].external_app_ids, EXTERNAL)
            for value in ('["fixture.*"]', '["a", "A"]', '[""]', '[5]', '"viewer"'):
                path.write_text(prefix + 'external_app_ids=' + value + '\n')
                with self.assertRaisesRegex(StateError, "external native application IDs"):
                    load_config(path)

    def configure_helper(self):
        self.alpha = replace(self.alpha, external_stop_argv=((EXTERNAL[0], ("/usr/bin/true",)),))
        self.config = replace(self.config, workspaces={"alpha": self.alpha, "beta": self.beta})
        self.load_config.return_value = self.config
        self.controller = lifecycle.Controller(self.config, self.store)
        self.identity = graphical_stop.Process(self.external["pid"], 1, 1234, (10, 42), os.getuid(), "/fixture/scope")
        self.enterContext(patch.object(graphical_stop, "process", return_value=self.identity))
        self.owner = self.enterContext(patch.object(lifecycle, "_require_owner"))

    def test_external_stop_configuration_rejects_unknown_alias_relative_argv_and_duplicates(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "lifecycle.toml"
            prefix = ('version=1\n[workspaces.alpha]\nname="Alpha"\nexternal_app_ids=["Fixture.Viewer"]\n'
                      '[workspaces.alpha.external_stop_argv]\n')
            path.write_text(prefix + '"FIXTURE.VIEWER"=["/usr/bin/true","--fixture"]\n')
            path.chmod(0o600)
            self.assertEqual(load_config(path).workspaces["alpha"].external_stop_argv,
                             (("fixture.viewer", ("/usr/bin/true", "--fixture")),))
            for wrong in ('"wrong"=["/usr/bin/true"]', '"fixture.viewer"=["relative"]', '"fixture.viewer"=[]',
                          '"fixture.viewer"=["/usr/bin/true"]\n"FIXTURE.VIEWER"=["/usr/bin/false"]'):
                path.write_text(prefix + wrong + '\n')
                with self.assertRaisesRegex(StateError, "external stop arguments"):
                    load_config(path)

    def test_only_explicit_verified_parking_invokes_helper_after_durable_request(self):
        self.configure_helper()
        self.initialize()
        self.initialize(self.beta)

        def stop(target, workspace, boot, epoch):
            self.assertEqual(target.window_id, 22)
            self.assertEqual(target.process, self.identity)
            self.assertEqual(workspace, self.alpha)
            receipt = self.store.read(self.alpha)["external_stop_receipts"][EXTERNAL[0]]
            self.assertEqual(receipt, target.receipt(boot, epoch, "requested"))
            self.state["windows"].remove(self.external)

        def close(entry, *, before_effect, **kwargs):
            before_effect()
            self.assertEqual(self.store.read(self.alpha)["external_stop_receipts"][EXTERNAL[0]]["state"], "verified")
            self.state["windows"].remove(self.managed)

        with (patch.object(lifecycle_external, "invoke", side_effect=stop) as invoke,
              patch.object(workspace_switch, "_verify_close_recipes"),
              patch.object(lifecycle_session, "close_workspace", side_effect=close)):
            self.controller.list()
            self.controller.checkpoint()
            self.controller.login()
            self.controller.set("alpha", "background")
            invoke.assert_not_called()
            state = self.controller.set("alpha", "parked")
            self.assertEqual(state["observed"], "parked")
            self.assertEqual(state["external_stop_receipts"][EXTERNAL[0]]["state"], "verified")
            self.controller.set("alpha", "parked")
            self.controller.login()
            invoke.assert_called_once()
        self.owner.assert_called()

    def test_ambiguous_or_unmapped_viewer_never_invokes_helper(self):
        self.configure_helper()
        before = self.initialize()
        with patch.object(lifecycle_external, "invoke") as invoke:
            # Same alias in another workspace with a separate PID is permitted,
            # but a shared process or another view in this workspace is not.
            for ambiguous in (native(23, 1, pid=self.external["pid"], app="fixture.viewer"),
                              native(23, 0, app="fixture.viewer"),
                              native(23, 0, app="fixture.quick-access")):
                self.state["windows"].append(ambiguous)
                with self.assertRaisesRegex(StateError, "ambiguous|without exactly one"):
                    self.controller.set("alpha", "parked")
                self.state["windows"].remove(ambiguous)
            invoke.assert_not_called()
        self.assertEqual(self.store.read(self.alpha), before)

    def test_nonzero_stop_with_disappeared_viewer_blocks_later_parking(self):
        self.configure_helper()
        self.initialize()

        def fail(*args):
            self.state["windows"].remove(self.external)
            raise StateError("external stop helper exited 3")

        with patch.object(lifecycle_external, "invoke", side_effect=fail) as invoke:
            with self.assertRaisesRegex(StateError, "exited 3"):
                self.controller.set("alpha", "parked")
            self.assertEqual(self.store.read(self.alpha)["external_stop_receipts"][EXTERNAL[0]]["state"], "failed")
            with self.assertRaisesRegex(StateError, "underlying resource state is unverified"):
                self.controller.set("alpha", "parked")
            invoke.assert_called_once()
        self.assertIn(self.managed, self.state["windows"])

    def test_synchronous_nonzero_stop_can_retry_same_verified_viewer(self):
        self.configure_helper()
        self.initialize()

        def success(*args):
            self.state["windows"].remove(self.external)

        def close(entry, *, before_effect, **kwargs):
            before_effect()
            self.state["windows"].remove(self.managed)

        with (patch.object(lifecycle_external, "invoke", side_effect=StateError("external stop helper exited 3")) as invoke,
              patch.object(workspace_switch, "_verify_close_recipes"),
              patch.object(lifecycle_session, "close_workspace", side_effect=close)):
            with self.assertRaisesRegex(StateError, "exited 3"):
                self.controller.set("alpha", "parked")
            invoke.side_effect = success
            state = self.controller.set("alpha", "parked")
            self.assertEqual(state["observed"], "parked")
            self.assertEqual(state["external_stop_receipts"][EXTERNAL[0]]["state"], "verified")
            self.assertEqual(invoke.call_count, 2)

    def test_moved_viewer_after_successful_callback_does_not_authorize_managed_closure(self):
        self.configure_helper()
        self.initialize()

        def move(*args):
            self.external["workspace"] = 1

        with patch.object(lifecycle_external, "invoke", side_effect=move) as invoke:
            with self.assertRaisesRegex(lifecycle_external.ExternalStopUncertain, "native result is unverified"):
                self.controller.set("alpha", "parked")
            self.assertEqual(self.store.read(self.alpha)["external_stop_receipts"][EXTERNAL[0]]["state"], "requested")
            with self.assertRaisesRegex(StateError, "unresolved in this boot"):
                self.controller.set("alpha", "parked")
            invoke.assert_called_once()
            self.close.assert_not_called()
        self.assertIn(self.managed, self.state["windows"])

    def test_competing_owner_refuses_before_durable_request_or_callback(self):
        self.configure_helper()
        before = self.initialize()
        self.owner.side_effect = StateError("competing restoration owner")
        with patch.object(lifecycle_external, "invoke") as invoke:
            with self.assertRaisesRegex(StateError, "competing restoration owner"):
                self.controller.set("alpha", "parked")
            invoke.assert_not_called()
        self.assertEqual(self.store.read(self.alpha), before)

    def test_timeout_requested_receipt_blocks_retry_even_with_same_live_viewer(self):
        self.configure_helper()
        self.initialize()
        with patch.object(lifecycle_external, "invoke", side_effect=lifecycle_external.ExternalStopUncertain("timed out")) as invoke:
            with self.assertRaisesRegex(StateError, "timed out"):
                self.controller.set("alpha", "parked")
            self.assertEqual(self.store.read(self.alpha)["external_stop_receipts"][EXTERNAL[0]]["state"], "requested")
            with self.assertRaisesRegex(StateError, "unresolved in this boot"):
                self.controller.set("alpha", "parked")
            self.state["windows"].remove(self.external)
            with self.assertRaisesRegex(StateError, "unresolved in this boot"):
                self.controller.set("alpha", "parked")
            invoke.assert_called_once()

    def test_blocked_owner_result_keeps_workspace_and_exact_retry_witness(self):
        self.configure_helper()
        before = self.initialize()
        owner_error = lifecycle_external.ExternalStopBlocked("shutdown was not started")
        with patch.object(lifecycle_external, "invoke", side_effect=owner_error) as invoke:
            with self.assertRaises(lifecycle_external.ExternalStopBlocked):
                self.controller.set("alpha", "parked")
            after = self.store.read(self.alpha)
            self.assertEqual((after["desired"], after["observed"], after["phase"]),
                             (before["desired"], before["observed"], before["phase"]))
            self.assertEqual(after["external_stop_receipts"][EXTERNAL[0]]["state"], "failed")
            self.assertIn(self.managed, self.state["windows"])
            self.assertIn(self.external, self.state["windows"])
            with self.assertRaises(lifecycle_external.ExternalStopBlocked):
                self.controller.set("alpha", "parked")
            self.assertEqual(invoke.call_count, 2)
            self.close.assert_not_called()

    def test_already_parked_unexpected_viewer_never_invokes_helper_on_login_or_explicit_retry(self):
        self.configure_helper()
        state = self.initialize()
        state.update(desired="parked", observed="parked")
        self.store.write(self.alpha, state)
        self.initialize(self.beta)
        with patch.object(lifecycle_external, "invoke") as invoke:
            self.assertEqual(self.controller.login()["alpha"]["state"], "failed")
            with self.assertRaisesRegex(StateError, "verified workspace"):
                self.controller.set("alpha", "parked")
            invoke.assert_not_called()

    def test_recover_preserves_unresolved_receipt_until_a_new_boot(self):
        self.configure_helper()
        state = self.initialize()
        target = lifecycle_external.plan(self.alpha, self.state, self.state["workspaces"][0], EXTERNAL)[0]
        receipt = target.receipt("fixture-boot", "current", "requested")
        state["external_stop_receipts"] = {target.alias: receipt}
        state = self.store.write(self.alpha, state)
        recovered = self.store.recover(self.alpha, state["checkpoint"])
        self.assertEqual(recovered["external_stop_receipts"], {target.alias: receipt})
        self.state["windows"].clear()
        with patch.object(lifecycle_external, "invoke") as invoke:
            with self.assertRaisesRegex(StateError, "unresolved in this boot"):
                self.controller.set("alpha", "parked")
            with patch.object(lifecycle.operations, "boot_id", return_value="new-boot"):
                self.assertEqual(self.controller.set("alpha", "parked")["observed"], "parked")
            invoke.assert_not_called()

    def test_damaged_external_state_remains_fenced_after_adoption(self):
        self.configure_helper()
        state = self.initialize()
        self.store._state_path(self.alpha).write_text("{damaged")
        recovered = self.store.recover(self.alpha, state["checkpoint"])
        self.assertEqual(recovered["external_stop_recovery_boot"], "fixture-boot")
        self.controller.adopt("alpha")
        self.assertEqual(self.store.read(self.alpha)["external_stop_recovery_boot"], "fixture-boot")
        with patch.object(lifecycle_external, "invoke") as invoke:
            with self.assertRaisesRegex(StateError, "damaged external stop intent"):
                self.controller.set("alpha", "parked")
            invoke.assert_not_called()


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
        # Beta does not exclude the viewer, so there it is merely unmanaged and unsaved.
        self.assertEqual((set(recipes), errors), ({"Alpha", "Beta"}, {}))
        self.assertEqual(workspace_switch._native_ids(recipes["Beta"]), [])
        with self.assertRaisesRegex(CommandError, "recovery provider"):
            lifecycle_session.capture_workspace("Beta")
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


class ExternalHelperTests(TestCase):
    def setUp(self):
        self.workspace = Workspace("research", "Research")
        self.identity = graphical_stop.Process(4321, 1, 5678, (10, 42), os.getuid(), "/fixture/scope")
        self.target = lifecycle_external.Target("fixture.viewer", ("/usr/bin/true", "fixture"), 21, 0, self.identity)
        self.worker = Mock(pid=9012)
        self.worker.wait.return_value = 0
        self.fd = self.enterContext(patch.object(lifecycle_external.os, "pidfd_open", return_value=99))
        self.close = self.enterContext(patch.object(lifecycle_external.os, "close"))
        self.identity_probe = self.enterContext(patch.object(graphical_stop, "process", return_value=self.identity))
        self.launch = self.enterContext(patch.object(lifecycle_external.subprocess, "Popen", return_value=self.worker))
        self.wait_result = self.enterContext(patch.object(lifecycle_external, "_wait_result", return_value=(0, b"", False)))
        self.select = self.enterContext(patch.object(lifecycle_external.select, "select", return_value=([99], [], [])))
        self.kill = self.enterContext(patch.object(lifecycle_external.os, "killpg"))

    def test_invocation_has_static_argv_exact_witness_and_pinned_viewer_exit(self):
        with patch.dict(os.environ, {"WSCTL_EXTERNAL_VERIFY_ONLY": "stale-inherited-value"}):
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")
        self.fd.assert_called_once_with(4321)
        self.identity_probe.assert_called_once_with(4321)
        self.assertEqual(self.launch.call_args.args[0], self.target.argv)
        kwargs = self.launch.call_args.kwargs
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)
        self.assertEqual({key: value for key, value in kwargs["env"].items() if key.startswith("WSCTL_EXTERNAL_")}, {
            "WSCTL_EXTERNAL_WINDOW_ID": "21", "WSCTL_EXTERNAL_WINDOW_PID": "4321", "WSCTL_EXTERNAL_START_TICKS": "5678",
            "WSCTL_EXTERNAL_EXECUTABLE_DEVICE": "10", "WSCTL_EXTERNAL_EXECUTABLE_INODE": "42", "WSCTL_EXTERNAL_CGROUP": "/fixture/scope",
            "WSCTL_EXTERNAL_BOOT_ID": "fixture-boot", "WSCTL_EXTERNAL_EPOCH": "epoch", "WSCTL_EXTERNAL_APP_ID": "fixture.viewer",
            "WSCTL_EXTERNAL_WORKSPACE_ID": "research", "WSCTL_EXTERNAL_WORKSPACE_NAME": "Research",
            "WSCTL_EXTERNAL_RESULT_VERSION": "1",
        })
        self.wait_result.assert_called_once_with(self.worker)
        self.worker.stdout.close.assert_called_once()
        self.worker.stderr.close.assert_called_once()
        self.select.assert_called_once_with([99], [], [], 2)
        self.close.assert_called_once_with(99)
        self.kill.assert_not_called()

    def test_helper_timeout_terminates_only_its_worker_group_and_remains_uncertain(self):
        self.wait_result.side_effect = subprocess.TimeoutExpired("fixture", lifecycle_external.TIMEOUT)
        with self.assertRaises(lifecycle_external.ExternalStopUncertain):
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")
        self.kill.assert_called_once_with(9012, signal.SIGKILL)
        self.close.assert_called_once_with(99)
        self.select.assert_not_called()

    def test_no_launch_after_pid_reuse_and_no_success_if_viewer_survives(self):
        self.identity_probe.return_value = replace(self.identity, started=6789)
        with self.assertRaisesRegex(StateError, "identity changed"):
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")
        self.launch.assert_not_called()
        self.identity_probe.return_value = self.identity
        self.select.return_value = ([], [], [])
        with self.assertRaisesRegex(StateError, "viewer process is still present"):
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")

    def test_legacy_nonzero_allows_only_exact_live_viewer_to_be_retried(self):
        self.wait_result.return_value = (1, b"private legacy output", False)
        self.select.return_value = ([], [], [])
        with self.assertRaisesRegex(StateError, "exited 1; verify") as caught:
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")
        self.assertNotIsInstance(caught.exception, lifecycle_external.ExternalStopUncertain)
        self.assertNotIn("private", str(caught.exception))
        self.select.return_value = ([99], [], [])
        with self.assertRaises(lifecycle_external.ExternalStopUncertain):
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")

    def test_typed_blocked_reports_safe_reason_and_requires_live_viewer(self):
        self.select.return_value = ([], [], [])
        for reason in ("busy", "verification-failed"):
            with self.subTest(reason=reason):
                payload = ('{"version":1,"outcome":"blocked","reason":"' + reason + '"}').encode()
                self.wait_result.return_value = (1, payload, False)
                with self.assertRaisesRegex(lifecycle_external.ExternalStopBlocked, "shutdown was not started"):
                    lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")
        self.select.return_value = ([99], [], [])
        with self.assertRaises(lifecycle_external.ExternalStopUncertain):
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")

    def test_invalid_inconsistent_or_uncertain_owner_result_is_never_verified(self):
        for result, payload, truncated in (
            (0, b'{"version":1,"outcome":"blocked","reason":"busy"}', False),
            (1, b'{"version":1,"outcome":"verified"}', False),
            (1, b'{"version":1,"outcome":"uncertain","reason":"shutdown-unverified"}', False),
            (1, b'{"version":1,"outcome":"started"}\n', False),
            (1, b'helper startup\n{"version":1,"outcome":"started"}\n', False),
            (0, b'{"version":1,"outcome":"started"}\ninvalid', False),
            (1, b'{"version":2,"outcome":"blocked","reason":"busy"}', False),
            (1, b'{"version":1,"outcome":"uncertain","outcome":"blocked","reason":"busy"}', False),
            (1, b'{"version":1,"outcome":"blocked","reason":"secret"}', False),
            (1, b'{"private":"data"', False),
            (0, b'{"version":1,"outcome":"verified"}', True),
            (-9, b"", False),
        ):
            with self.subTest(result=result, payload=payload, truncated=truncated):
                self.wait_result.return_value = (result, payload, truncated)
                with self.assertRaises(lifecycle_external.ExternalStopUncertain) as caught:
                    lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn("private", str(caught.exception))

    def test_typed_verified_still_requires_pinned_viewer_exit(self):
        self.wait_result.return_value = (
            0, b'{"version":1,"outcome":"started"}\n{"version":1,"outcome":"verified"}\n', False,
        )
        self.select.return_value = ([], [], [])
        with self.assertRaises(lifecycle_external.ExternalStopUncertain):
            lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")
        self.select.return_value = ([99], [], [])
        lifecycle_external.invoke(self.target, self.workspace, "fixture-boot", "epoch")


class ExternalHelperOutputTests(TestCase):
    def test_large_concurrent_streams_are_drained_with_fixed_memory(self):
        with subprocess.Popen(
            [sys.executable, "-c", "import os; os.write(2, b'x' * 1000000); os.write(1, b'y' * 1000000)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as worker:
            code, result, truncated = lifecycle_external._wait_result(worker)
        self.assertEqual(code, 0)
        self.assertEqual(result, b"y" * lifecycle_external.RESULT_LIMIT)
        self.assertTrue(truncated)

    def test_stderr_is_discarded_without_hiding_a_valid_small_result(self):
        with subprocess.Popen(
            [sys.executable, "-c", "import os; os.write(2, b'x' * 1000000); os.write(1, b'{}')"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as worker:
            code, result, truncated = lifecycle_external._wait_result(worker)
        self.assertEqual((code, result, truncated), (0, b"{}", False))
