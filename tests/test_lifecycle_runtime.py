from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, Mock

from workspace_state import lifecycle_runtime as runtime
from workspace_state.lifecycle_store import Application, Workspace, StateError


class RuntimeTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root_patch = patch.object(runtime, "CGROUP_ROOT", self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.boot_patch = patch.object(runtime, "boot_id", return_value="boot")
        self.boot_patch.start()
        self.addCleanup(self.boot_patch.stop)
        self.ws = Workspace("writing", "Writing")
        self.app = Application("worker", self.ws.id, ("/usr/bin/sleep", "10"), stateless=True)
        self.plan = runtime.prepare_launch(self.ws, self.app)
        self.group = f"/user.slice/user@1000.service/{self.plan['slice']}/{self.plan['unit']}"
        self.directory = self.root / self.group.lstrip("/")
        self.directory.mkdir(parents=True)
        (self.directory / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        (self.directory / "memory.current").write_text("16384\n")
        self.properties = {"LoadState": "loaded", "ActiveState": "active", "InvocationID": "a" * 32,
                           "ControlGroup": self.group, "Slice": self.plan["slice"], "Transient": "yes",
                           "SendSIGKILL": "no", "KillMode": "control-group", "Restart": "no", "Type": "exec", "ExitType": "cgroup"}
        self.receipt = {**self.plan, "state": "running", "invocation_id": "a" * 32, "control_group": self.group}

    def test_launch_is_exact_unit_with_no_forced_kill(self):
        before = Mock()
        with patch.object(runtime, "_show", side_effect=[{"LoadState": "not-found"}, self.properties, self.properties]), \
                patch.object(runtime, "_command") as command:
            actual = runtime.launch(self.ws, self.app, self.plan, before_effect=before)
        self.assertEqual(actual["invocation_id"], "a" * 32)
        self.assertTrue(actual["measured"]["populated"])
        argv = command.call_args.args[0]
        self.assertIn("--property=SendSIGKILL=no", argv)
        self.assertIn("--expand-environment=no", argv)
        self.assertEqual(argv[-2:], list(self.app.argv))
        before.assert_called_once()

    def test_unconfirmed_launch_refuses_repeat_or_stop(self):
        with patch.object(runtime, "_show", return_value=self.properties), patch.object(runtime, "_command") as command:
            with self.assertRaises(StateError):
                runtime.launch(self.ws, self.app, self.plan, before_effect=lambda: None)
            with self.assertRaises(StateError):
                runtime.stop(self.ws, self.app, self.plan, shell_supplier=lambda: {}, before_effect=lambda: None)
        command.assert_not_called()

    def test_unconfirmed_absence_on_new_boot_and_explicit_retirement(self):
        with patch.object(runtime, "_show", return_value={"LoadState": "not-found"}):
            runtime.verify_absent(self.ws, self.app.id, self.plan)
            with self.assertRaises(StateError):
                runtime.observe(self.ws, self.app, self.plan)
            with patch.object(runtime, "boot_id", return_value="new-boot"):
                result = runtime.observe(self.ws, self.app, self.plan)
                self.assertEqual(result["state"], "stopped")
                self.assertTrue(result["absence_after_boot"])

    def test_retire_refuses_populated_or_loaded_unit(self):
        with patch.object(runtime, "_show", return_value=self.properties):
            with self.assertRaises(StateError):
                runtime.verify_absent(self.ws, self.app.id, self.receipt)
        with patch.object(runtime, "_show", return_value={"LoadState": "not-found"}):
            with self.assertRaises(StateError):
                runtime.verify_absent(self.ws, self.app.id, self.receipt)
            with self.assertRaises(StateError):
                runtime.verify_absent(self.ws, self.app.id, {**self.receipt, "boot_id": "damaged"})
            (self.directory / "cgroup.events").write_text("populated 0\n")
            runtime.verify_absent(self.ws, self.app.id, self.receipt)

    def test_stop_rejects_changed_invocation_or_policy_or_window(self):
        no_effect = Mock()
        with patch.object(runtime, "_show", return_value={**self.properties, "InvocationID": "b" * 32}), \
                patch.object(runtime, "_command") as command:
            with self.assertRaises(StateError):
                runtime.stop(self.ws, self.app, self.receipt, shell_supplier=lambda: {}, before_effect=no_effect)
            command.assert_not_called()
        with patch.object(runtime, "_show", return_value=self.properties), \
                patch.object(runtime, "_window_in_group", return_value=True), patch.object(runtime, "_command") as command:
            with self.assertRaises(StateError):
                runtime.stop(self.ws, self.app, self.receipt, shell_supplier=lambda: {}, before_effect=no_effect)
            command.assert_not_called()
        manual = Application(self.app.id, self.ws.id, self.app.argv, stateless=False)
        with self.assertRaises(StateError):
            runtime.stop(self.ws, manual, self.receipt, shell_supplier=lambda: {}, before_effect=no_effect)
        no_effect.assert_not_called()

    def test_stop_measures_population_before_and_after(self):
        def command(*args, **kwargs):
            (self.directory / "cgroup.events").write_text("populated 0\n")
            (self.directory / "memory.current").write_text("0\n")
            self.properties["ActiveState"] = "inactive"
            return ""
        with patch.object(runtime, "_show", return_value=self.properties), \
                patch.object(runtime, "_window_in_group", return_value=False), patch.object(runtime, "_command", side_effect=command) as run:
            result = runtime.stop(self.ws, self.app, self.receipt, shell_supplier=lambda: {}, before_effect=lambda: None)
        self.assertEqual(result["state"], "stopped")
        self.assertFalse(result["measured"]["populated"])
        self.assertEqual(result["before_stop"]["memory_bytes"], 16384)
        self.assertEqual(run.call_args.args[0][-2:], ["stop", self.receipt["unit"]])

    def test_nonstateless_stop_requires_explicit_parking_permission(self):
        manual = Application(self.app.id, self.ws.id, self.app.argv, stateless=False)
        receipt = {**self.receipt, "argv_digest": runtime._argv_digest(manual)}
        before_effect = Mock()

        def command(*args, **kwargs):
            (self.directory / "cgroup.events").write_text("populated 0\n")
            self.properties["ActiveState"] = "inactive"
            return ""

        with patch.object(runtime, "_show", return_value=self.properties), \
                patch.object(runtime, "_window_in_group", return_value=False), \
                patch.object(runtime, "_command", side_effect=command) as run:
            with self.assertRaisesRegex(StateError, "not declared safe"):
                runtime.stop(self.ws, manual, receipt, shell_supplier=lambda: {}, before_effect=before_effect)
            run.assert_not_called()
            before_effect.assert_not_called()
            result = runtime.stop(self.ws, manual, receipt, shell_supplier=lambda: {}, before_effect=before_effect,
                                  allow_nonstateless=True)
        self.assertEqual(result["state"], "stopped")
        self.assertFalse(result["measured"]["populated"])
        run.assert_called_once_with([runtime.SYSTEMCTL, "--user", "stop", receipt["unit"]], timeout=12)
        before_effect.assert_called_once()

    def test_parking_escalates_a_refused_stop_only_for_the_verified_unit(self):
        manual = Application(self.app.id, self.ws.id, self.app.argv, stateless=False)
        receipt = {**self.receipt, "argv_digest": runtime._argv_digest(manual)}
        before_effect = Mock()

        def command(argv, **kwargs):
            if argv[2] == "stop" and self.properties["ActiveState"] == "active":
                raise StateError("stop timed out")
            if argv[2] == "kill":
                self.assertEqual(argv[3:], ["--kill-whom=all", "--signal=SIGKILL", receipt["unit"]])
                (self.directory / "cgroup.events").write_text("populated 0\n")
                self.properties["ActiveState"] = "inactive"
            return ""

        with patch.object(runtime, "_show", return_value=self.properties), \
                patch.object(runtime, "_window_in_group", return_value=False) as inventory, \
                patch.object(runtime, "_command", side_effect=command) as run:
            result = runtime.stop(self.ws, manual, receipt, shell_supplier=lambda: {}, before_effect=before_effect,
                                  allow_nonstateless=True)
        self.assertEqual(result["state"], "stopped")
        self.assertFalse(result["measured"]["populated"])
        self.assertEqual([call.args[0][2] for call in run.call_args_list], ["stop", "kill", "stop"])
        self.assertEqual(before_effect.call_count, 3)
        self.assertEqual(inventory.call_count, 3)

    def test_parking_permission_cannot_authorize_changed_invocation_or_gui_window(self):
        manual = Application(self.app.id, self.ws.id, self.app.argv, stateless=False)
        receipt = {**self.receipt, "argv_digest": runtime._argv_digest(manual)}
        before_effect = Mock()
        with patch.object(runtime, "_show", return_value={**self.properties, "InvocationID": "b" * 32}), \
                patch.object(runtime, "_command") as run:
            with self.assertRaises(StateError):
                runtime.stop(self.ws, manual, receipt, shell_supplier=lambda: {}, before_effect=before_effect,
                             allow_nonstateless=True)
            run.assert_not_called()
        with patch.object(runtime, "_show", return_value=self.properties), \
                patch.object(runtime, "_window_in_group", return_value=True), patch.object(runtime, "_command") as run:
            with self.assertRaises(StateError):
                runtime.stop(self.ws, manual, receipt, shell_supplier=lambda: {}, before_effect=before_effect,
                             allow_nonstateless=True)
            run.assert_not_called()
        before_effect.assert_not_called()

    def test_parking_rechecks_inventory_and_ownership_before_forced_stop(self):
        for changed_invocation in (False, True):
            with self.subTest(changed_invocation=changed_invocation):
                def command(argv, **kwargs):
                    self.assertEqual(argv[2:], ["stop", self.receipt["unit"]])
                    if changed_invocation:
                        self.properties["InvocationID"] = "b" * 32
                    raise StateError("stop timed out")

                self.properties["InvocationID"] = "a" * 32
                before_effect = Mock()
                with patch.object(runtime, "_show", return_value=self.properties), \
                        patch.object(runtime, "_window_in_group", side_effect=[False, True]), \
                        patch.object(runtime, "_command", side_effect=command) as run:
                    with self.assertRaises(StateError):
                        runtime.stop(self.ws, self.app, self.receipt, shell_supplier=lambda: {},
                                     before_effect=before_effect, allow_nonstateless=True)
                run.assert_called_once_with([runtime.SYSTEMCTL, "--user", "stop", self.receipt["unit"]], timeout=12)
                before_effect.assert_called_once()

    def test_normal_stop_never_escalates_and_park_verifies_empty_cgroup(self):
        for allow_nonstateless in (False, True):
            with self.subTest(allow_nonstateless=allow_nonstateless), \
                    patch.object(runtime, "_show", return_value=self.properties), \
                    patch.object(runtime, "_window_in_group", return_value=False), \
                    patch.object(runtime, "_command", return_value="") as run:
                with self.assertRaisesRegex(StateError, "remains populated"):
                    runtime.stop(self.ws, self.app, self.receipt, shell_supplier=lambda: {}, before_effect=lambda: None,
                                 allow_nonstateless=allow_nonstateless)
                self.assertEqual([call.args[0][2] for call in run.call_args_list],
                                 ["stop", "kill", "stop"] if allow_nonstateless else ["stop"])

    def test_empty_active_unit_cannot_be_replaced(self):
        (self.directory / "cgroup.events").write_text("populated 0\n")
        with patch.object(runtime, "_show", return_value=self.properties):
            with self.assertRaisesRegex(StateError, "inactive terminal state"):
                runtime.observe(self.ws, self.app, self.receipt)

    def test_weights_verify_kernel_and_shared_slice_refused(self):
        parent = self.directory.parent
        (parent / "cpu.weight").write_text("100\n")
        def command(*args, **kwargs):
            self.assertIn("CPUWeight=20", args[0])
            (parent / "cpu.weight").write_text("20\n")
            return ""
        with patch.object(runtime, "_show", return_value=self.properties), patch.object(runtime, "_command", side_effect=command):
            result = runtime.priorities(self.ws, [(self.app, self.receipt)], "background", before_effect=lambda: None)
        self.assertEqual(result["cpu"], "verified")
        self.assertEqual(result["io"], "unsupported")
        (parent / "unknown.scope").mkdir()
        with patch.object(runtime, "_show", return_value=self.properties), patch.object(runtime, "_command") as run:
            with self.assertRaises(StateError):
                runtime.priorities(self.ws, [(self.app, self.receipt)], "background", before_effect=lambda: None)
            run.assert_not_called()
