from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from gi.repository import GLib

from workspace_state import deployment, gnome_session, lifecycle_shutdown, lifecycle_store, operations
from test_gnome_session import FakeInhibitor, FakeLogind, FakeLoop, FakeProcess

PROJECT = Path(__file__).resolve().parents[1]
SERVICE_NAMES = (
    "wsctl-lifecycle-restore.service",
    "wsctl-lifecycle-checkpoint.service",
    "wsctl-lifecycle-checkpoint.timer",
    "wsctl-lifecycle-shutdown.service",
)


class ShutdownClientTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}))
        self.connection = MagicMock()
        self.connection.call_sync.return_value = GLib.Variant("(o)", ("/org/gnome/SessionManager/Client1",))
        self.inhibitor = FakeInhibitor()
        self.loop = FakeLoop()
        self.system = MagicMock()
        self.system.call_sync.side_effect = FakeLogind(30_000_000).call_sync
        self.client = lifecycle_shutdown.LifecycleShutdownClient(
            self.connection, self.loop, Path("/tools"),
            delay_inhibitor=self.inhibitor, system_connection=self.system,
        )

    def test_register_only_final_save_no_legacy_hud_or_login(self):
        with patch.object(gnome_session, "initialize_login_status") as initialize, \
             patch.object(gnome_session, "claim_startup_hud") as claim, \
             patch.object(gnome_session.GnomeSessionClient, "start_restore") as restore:
            self.client.register()
            self.assertTrue(self.inhibitor.active)
            self.assertEqual(self.client.client_path, "/org/gnome/SessionManager/Client1")
            call = self.connection.call_sync.call_args
            self.assertEqual(call.args[3], "RegisterClient")
            self.assertEqual(call.args[4].unpack()[0], lifecycle_shutdown.APP_ID)
            self.assertEqual(self.connection.signal_subscribe.call_args.args[1], gnome_session.CLIENT_INTERFACE)
            self.assertEqual(self.system.signal_subscribe.call_args.args[2], "PrepareForShutdown")
            initialize.assert_not_called()
            claim.assert_not_called()
            restore.assert_not_called()
            self.client.unregister()
        self.assertFalse(self.inhibitor.active)

    def test_readiness_notification_after_successful_registration(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
            address = str(Path(directory) / "notify.sock")
            listener.bind(address)
            listener.settimeout(1)
            with patch.dict(os.environ, {"NOTIFY_SOCKET": address}):
                lifecycle_shutdown._notify_ready()
            self.assertEqual(listener.recv(64), b"READY=1")

    def test_client_registration_and_handlers_precede_systemd_ready(self):
        events = []
        client = Mock(exit_code=0)
        client.register.side_effect = lambda: events.append("register")
        client.unregister.side_effect = lambda: events.append("unregister")
        loop = Mock()
        loop.run.side_effect = lambda: events.append("run")
        with patch.object(lifecycle_shutdown.GLib, "MainLoop", return_value=loop), \
                patch.object(lifecycle_shutdown.Gio, "bus_get_sync"), \
                patch.object(lifecycle_shutdown.session, "DelayInhibitor"), \
                patch.object(lifecycle_shutdown, "LifecycleShutdownClient", return_value=client), \
                patch.object(lifecycle_shutdown.GLib, "unix_signal_add", side_effect=lambda _priority, sig, _callback: events.append(sig)), \
                patch.object(lifecycle_shutdown, "_notify_ready", side_effect=lambda: events.append("ready")):
            self.assertEqual(lifecycle_shutdown._run_client(), 0)
        self.assertEqual(events, ["register", signal.SIGTERM, signal.SIGINT, "ready", "run", "unregister"])

    def test_legacy_and_new_final_commands_are_distinct(self):
        legacy = gnome_session.GnomeSessionClient(self.connection, self.loop, Path("/tools"))
        self.assertEqual(legacy._final_save_command(), ["/tools/wsctl", "save", "--auto", "--final"])
        self.assertEqual(self.client._final_save_command(),
                         ["/tools/wsctl", "lifecycle", "checkpoint", "--auto", "--final"])

    def test_one_final_save_and_bounded_process_group_then_positive_response(self):
        self.client.register()
        self.connection.call_sync.reset_mock()
        process = FakeProcess(4444)
        with patch("workspace_state.gnome_session.subprocess.Popen", return_value=process) as spawn, \
             patch.object(GLib, "child_watch_add") as watcher, \
             patch.object(GLib, "timeout_add", side_effect=[100, 101]) as timer, \
             patch.object(GLib, "source_remove"), \
             patch("workspace_state.gnome_session.os.killpg") as kill, \
             patch.dict(os.environ, {operations.CONTEXT_ENV: "old-startup-authority"}):
            self.client.handle_signal("QueryEndSession")
            self.client.handle_prepare_for_shutdown(True)
            self.client.handle_prepare_for_shutdown(True)
            self.client.handle_signal("EndSession")
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[0], self.client._final_save_command())
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertNotIn(operations.CONTEXT_ENV, spawn.call_args.kwargs["env"])
            self.assertEqual(watcher.call_args.args[1], process.pid)
            self.assertEqual(timer.call_args.args[0], 20000)
            self.assertFalse(self.loop.stopped)
            self.client.handle_signal("Stop")
            self.client._final_deadline()
            kill.assert_called_once_with(process.pid, signal.SIGTERM)
            self.assertEqual(timer.call_args.args[0], 1000)
            self.client._final_kill()
            kill.assert_called_with(process.pid, signal.SIGKILL)
            self.assertFalse(self.inhibitor.active)
            self.assertTrue(self.loop.stopped)
            self.assertEqual([call.args[4].unpack() for call in self.connection.call_sync.call_args_list],
                             [(True, ""), (True, "")])
        self.client.unregister()

    def test_cancelled_final_save_rearms_without_restoring(self):
        self.client.register()
        with patch("workspace_state.gnome_session.subprocess.Popen", side_effect=[FakeProcess(44), FakeProcess(45)]) as spawn, \
             patch.object(GLib, "child_watch_add"), patch.object(GLib, "timeout_add", return_value=100), \
             patch.object(GLib, "source_remove"):
            self.client.handle_prepare_for_shutdown(True)
            self.client.handle_signal("CancelEndSession")
            self.client._final_child_exited(44, 0)
            self.assertTrue(self.inhibitor.active)
            self.client.handle_prepare_for_shutdown(True)
            self.assertEqual(spawn.call_count, 2)
            self.client._final_child_exited(45, 0)
        self.client.unregister()


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.controller = types.ModuleType("workspace_state.lifecycle")
        self.controller.owner_conflicts = Mock(return_value=[])
        self.enterContext(patch.dict(sys.modules, {"workspace_state.lifecycle": self.controller}))
        self.configured = self.enterContext(patch.object(lifecycle_store, "configured", return_value=True))
        self.run_client = self.enterContext(patch.object(lifecycle_shutdown, "_run_client", return_value=0))

    def test_condition_disabled_does_not_consult_or_start_owner(self):
        self.configured.return_value = False
        self.assertEqual(lifecycle_shutdown.main(["--check"]), 1)
        self.assertEqual(lifecycle_shutdown.main([]), 0)
        self.controller.owner_conflicts.assert_not_called()
        self.run_client.assert_not_called()

    def test_condition_conflict_refuses_registration(self):
        self.controller.owner_conflicts.return_value = ["legacy startup still enabled"]
        self.assertEqual(lifecycle_shutdown.main(["--check"]), 1)
        self.assertEqual(lifecycle_shutdown.main([]), 0)
        self.run_client.assert_not_called()

    def test_condition_is_read_only_when_enabled_and_conflict_free(self):
        self.assertEqual(lifecycle_shutdown.main(["--check"]), 0)
        self.run_client.assert_not_called()

    def test_malformed_configuration_fails_closed(self):
        self.configured.side_effect = lifecycle_store.StateError("invalid config")
        self.assertEqual(lifecycle_shutdown.main(["--check"]), 1)
        self.assertEqual(lifecycle_shutdown.main([]), 2)
        self.run_client.assert_not_called()

    def test_client_refuses_competing_coordinator_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / "status.json"
            with patch.object(gnome_session, "status_path", return_value=status):
                with operations.coordinator_lock(status.parent / "coordinator.lock"):
                    self.assertEqual(lifecycle_shutdown.main([]), 2)
                    self.run_client.assert_not_called()
                self.assertEqual(lifecycle_shutdown.main([]), 0)
                self.run_client.assert_called_once()


class UnitTests(unittest.TestCase):
    def test_units_are_opt_in_and_do_not_stop_an_existing_owner(self):
        units = {name: (PROJECT / "systemd" / name).read_text() for name in SERVICE_NAMES}
        self.assertIn("WantedBy=graphical-session.target", units[SERVICE_NAMES[0]])
        for name, data in units.items():
            if name != SERVICE_NAMES[0]:
                self.assertNotIn("[Install]", data)
            self.assertIn("DefaultDependencies=no", data)
            self.assertIn("PartOf=graphical-session.target", data)
            self.assertIn("Conflicts=shutdown.target", data)
            if name.endswith(".service"):
                self.assertIn("workspace_state.lifecycle_shutdown --check", data)
                self.assertNotIn("wsctl save ", data)
                self.assertNotIn(" enable ", data)
        self.assertIn("wsctl lifecycle login", units[SERVICE_NAMES[0]])
        self.assertIn("wsctl lifecycle checkpoint --auto", units[SERVICE_NAMES[1]])
        self.assertIn("OnActiveSec=2min", units[SERVICE_NAMES[2]])
        self.assertIn("OnUnitInactiveSec=5min", units[SERVICE_NAMES[2]])
        self.assertIn("KillMode=mixed", units[SERVICE_NAMES[3]])
        self.assertIn("Type=notify", units[SERVICE_NAMES[3]])
        self.assertIn("Requires=wsctl-lifecycle-shutdown.service", units[SERVICE_NAMES[0]])
        self.assertIn("ExecCondition=/usr/bin/systemctl --user --quiet is-active wsctl-lifecycle-shutdown.service",
                      units[SERVICE_NAMES[0]])
        self.assertTrue(any(line.startswith("After=") and "wsctl-lifecycle-shutdown.service" in line for line in units[SERVICE_NAMES[0]].splitlines()))
        self.assertIn("TimeoutStopSec=30s", units[SERVICE_NAMES[3]])

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze unavailable")
    def test_unit_ordering_verifies_in_isolated_unit_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            units, runtime = root / "units", root / "runtime"
            units.mkdir()
            runtime.mkdir(mode=0o700)
            for name in SERVICE_NAMES:
                value = (PROJECT / "systemd" / name).read_text()
                # Use inert executables in the copy. No real user manager or
                # executable is invoked by this syntax/ordering verification.
                value = value.replace("%h/.local/bin/wsctl-python", "/usr/bin/true")
                value = value.replace("%h/.local/bin/wsctl", "/usr/bin/true")
                (units / name).write_text(value)
            for name in ("gnome-session-manager.target", "basic.target", "shutdown.target"):
                (units / name).write_text("[Unit]\nDefaultDependencies=no\n")
            (units / "graphical-session.target").write_text(
                "[Unit]\nRequires=basic.target\nWants=wsctl-lifecycle-restore.service\n")
            (units / "org.gnome.Shell@wayland.service").write_text(
                "[Unit]\nDefaultDependencies=no\n[Service]\nType=oneshot\nExecStart=/usr/bin/true\n")
            environment = {**os.environ, "HOME": str(root), "XDG_RUNTIME_DIR": str(runtime),
                           "SYSTEMD_UNIT_PATH": str(units),
                           "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/unused"}
            result = subprocess.run(["systemd-analyze", "--user", "verify", *(str(units / name) for name in SERVICE_NAMES),
                                     str(units / "graphical-session.target")],
                                    env=environment, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_existing_release_manifest_stages_and_installs_new_units_without_enabling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, data, config, state, prefix, runtime = [root / name for name in
                ("home", "data", "config", "state", "prefix", "runtime")]
            locations = deployment.Locations(home, data, config, state, prefix, runtime)
            # Use the exact production workspace-state component inventory,
            # substituting the source checkout for isolated tests.
            source_manifest = (PROJECT / "config/desktop-release.toml").read_text()
            header, component, _ = source_manifest.split("[[components]]", 2)
            manifest = root / "manifest.toml"
            manifest.write_text(header + "[[components]]" + component.replace(
                'source = "workspace-state"', "source = " + json.dumps(str(PROJECT))))
            staged = deployment.stage(manifest, root, locations)
            release = locations.releases / staged["revision"]
            for name in SERVICE_NAMES:
                actual = release / "components" / "workspace-state" / "systemd" / name
                self.assertEqual(actual.read_bytes(), (PROJECT / "systemd" / name).read_bytes())
            self.assertFalse((locations.releases / "current").exists())
            self.assertFalse(config.exists())
            # The filesystem API is deliberately confined to disposable roots.
            deployment.install(staged["revision"], locations, host_check=False)
            for name in SERVICE_NAMES:
                installed = config / "systemd" / "user" / name
                self.assertEqual(installed.read_bytes(), (PROJECT / "systemd" / name).read_bytes())
            self.assertFalse((config / "systemd" / "user" / "graphical-session.target.wants").exists())
