from __future__ import annotations

import os
from pathlib import Path
import signal
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from workspace_state import graphical_stop, lifecycle_force as force, social_apps
from workspace_state.util import CommandError


class ApplicationEscalationTests(unittest.TestCase):
    def setUp(self):
        self.group = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/snap.viber.viber-aaa.scope"
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.root / self.group.lstrip("/")
        self.directory.mkdir(parents=True)
        (self.directory / "cgroup.procs").write_text("10\n11\n")
        (self.directory / "cgroup.events").write_text("populated 1\n")
        self.owner = graphical_stop.Process(10, 1, 42, (1, 10), os.getuid(), self.group)
        self.child = graphical_stop.Process(11, 10, 43, (1, 11), os.getuid(), self.group)
        self.members = {10: (self.owner, "/snap/viber/3/opt/viber/Viber"),
                        11: (self.child, "/snap/viber/3/lib/QtWebEngineProcess")}
        self.window = {"id": 12, "pid": 10, "workspace": 0, "sticky": False, "app_id": "viber"}
        self.inventory = Mock(return_value={"available": True, "windows": [self.window], "other_windows": []})
        self.before = Mock()
        self.record = Mock()
        self.enterContext(patch.object(force, "_CGROUP_ROOT", self.root))
        self.boot = self.enterContext(patch.object(force.operations, "boot_id", return_value="fixture-boot"))
        self.member = self.enterContext(patch.object(force, "_member", side_effect=lambda pid: self.members[pid]))
        self.open = self.enterContext(patch.object(force.os, "pidfd_open", side_effect=lambda pid: pid + 100))
        self.close = self.enterContext(patch.object(force.os, "close"))
        self.send = self.enterContext(patch.object(force.signal, "pidfd_send_signal"))
        self.poller = Mock()
        self.poller.poll.return_value = [(110, 1), (111, 1)]
        self.enterContext(patch.object(force.select, "poll", return_value=self.poller))
        self.wait = self.enterContext(patch.object(force.switch, "_wait_until", side_effect=self.empty_after_kill))

    def empty_after_kill(self, done, seconds):
        (self.directory / "cgroup.events").write_text("populated 0\n")
        return done()

    def proof(self):
        return {"group": self.group, "boot_id": "fixture-boot", "members": force._member_proof(self.members)}

    def force(self, prepared=None):
        force.force_close(self.window, inventory=self.inventory, before_effect=self.before,
                          record_scope=self.record, prepared_scope=prepared)

    def test_verified_members_are_pinned_and_all_must_exit(self):
        self.force()
        self.assertEqual([call.args for call in self.open.call_args_list], [(10,), (11,)])
        self.assertEqual([call.args for call in self.send.call_args_list], [(110, signal.SIGKILL), (111, signal.SIGKILL)])
        self.assertEqual(self.inventory.call_count, 2)
        self.before.assert_called_once()
        self.record.assert_called_once_with(self.proof())
        self.assertEqual({call.args[0] for call in self.close.call_args_list}, {110, 111})
        self.wait.assert_called_once()

    def test_scope_evidence_is_durable_before_signal_guard(self):
        def before():
            self.record.assert_called_once_with(self.proof())
            raise CommandError("parking effect revoked")

        self.before.side_effect = before
        with self.assertRaisesRegex(CommandError, "effect revoked"):
            self.force()
        self.send.assert_not_called()

    def test_recorded_scope_same_boot_requires_empty_or_absent(self):
        scope = {"group": self.group, "boot_id": "fixture-boot"}
        with self.assertRaisesRegex(CommandError, "still populated"):
            force.require_empty(scope)
        self.empty_after_kill(lambda: True, 0)
        force.require_empty(scope)
        (self.directory / "cgroup.events").unlink()
        with self.assertRaisesRegex(CommandError, "unverified"):
            force.require_empty(scope)
        self.directory.rename(self.directory.with_name("gone.scope"))
        force.require_empty(scope)

    def test_recorded_scope_other_boot_retires_but_unknown_boot_fails_closed(self):
        scope = {"group": self.group, "boot_id": "previous-boot"}
        force.require_empty(scope)
        for boot in ("", " ", None, 1):
            with self.subTest(boot=boot):
                with self.assertRaisesRegex(CommandError, "boot identity"):
                    force.require_empty({**scope, "boot_id": boot})
                self.boot.return_value = boot
                with self.assertRaisesRegex(CommandError, "boot identity"):
                    force.require_empty(scope)
                self.boot.return_value = "fixture-boot"

    def test_member_relocated_to_another_scope_prevents_every_signal(self):
        self.members[11] = graphical_stop.Process(11, 10, 43, (1, 11), os.getuid(), "/foreign/scope"), self.members[11][1]
        with self.assertRaisesRegex(CommandError, "outside its verified cgroup"):
            self.force()
        self.send.assert_not_called()
        self.open.assert_not_called()

    def test_shared_or_sticky_member_window_appearing_before_signal_is_refused(self):
        initial = self.inventory.return_value
        for extra in ({"id": 13, "pid": 10, "workspace": 1, "sticky": False},
                      {"id": 13, "pid": 11, "workspace": 0, "sticky": True}):
            with self.subTest(extra=extra):
                self.inventory.side_effect = [initial, {**initial, "other_windows": [extra]}]
                with self.assertRaisesRegex(CommandError, "another window"):
                    self.force()
                self.send.assert_not_called()

    def test_target_member_dialog_and_unrelated_foreign_window_are_permitted(self):
        self.inventory.return_value["other_windows"] = [
            {"id": 13, "pid": 11, "workspace": 0, "sticky": False},
            {"id": 14, "pid": 99, "workspace": 1, "sticky": False},
        ]
        self.force()
        self.assertEqual([call.args[0] for call in self.send.call_args_list], [110, 111])

    def test_prepare_is_read_only_and_tray_survivor_may_exit_after_original_is_gone(self):
        prepared = force.prepare_scope(self.window, inventory=self.inventory)
        self.assertEqual(prepared, self.proof())
        self.open.assert_not_called()
        self.send.assert_not_called()
        self.inventory.return_value["windows"] = []
        (self.directory / "cgroup.procs").write_text("11\n")
        self.members.pop(10)
        self.members[11] = graphical_stop.Process(11, 1, 43, (1, 11), os.getuid(), self.group), self.members[11][1]
        self.poller.poll.return_value = [(111, 1)]
        self.force(prepared)
        self.record.assert_called_once_with(self.proof())
        self.open.assert_called_once_with(11)
        self.send.assert_called_once_with(111, signal.SIGKILL)

    def test_absent_original_without_proof_cannot_be_escalated(self):
        self.inventory.return_value["windows"] = []
        with self.assertRaisesRegex(CommandError, "no previously verified scope"):
            self.force()
        self.send.assert_not_called()
        self.open.assert_not_called()

    def test_tray_scope_refuses_new_or_reused_member_and_live_window(self):
        prepared = force.prepare_scope(self.window, inventory=self.inventory)
        self.inventory.return_value["windows"] = []
        (self.directory / "cgroup.procs").write_text("11\n")
        self.members[11] = graphical_stop.Process(11, 1, 44, (1, 11), os.getuid(), self.group), self.members[11][1]
        with self.assertRaisesRegex(CommandError, "unverified process"):
            self.force(prepared)
        self.members[11] = self.child, self.members[11][1]
        self.members[15] = graphical_stop.Process(15, 11, 44, (1, 15), os.getuid(), self.group), self.members[11][1]
        (self.directory / "cgroup.procs").write_text("11\n15\n")
        with self.assertRaisesRegex(CommandError, "unverified process"):
            self.force(prepared)
        (self.directory / "cgroup.procs").write_text("11\n")
        self.inventory.return_value["other_windows"] = [{"id": 13, "pid": 11, "workspace": 0, "sticky": False}]
        with self.assertRaisesRegex(CommandError, "another window"):
            self.force(prepared)
        self.send.assert_not_called()
        self.open.assert_not_called()

    def test_legacy_scope_and_both_general_receipts_are_readable(self):
        legacy = {"group": self.group, "boot_id": "fixture-boot"}
        self.assertEqual(force.receipt_scope({"action": "close", "method": "viber-sigkill", "viber_scope": legacy}), legacy)
        proof = self.proof()
        for method in ("scope-close", "scope-sigkill"):
            with self.subTest(method=method):
                self.assertEqual(force.receipt_scope({"action": "close", "method": method, "force_scope": proof}), proof)
                with self.assertRaisesRegex(CommandError, "scope members"):
                    force.receipt_scope({"action": "close", "method": method, "force_scope": legacy})

    def test_changed_scope_membership_after_pinning_is_refused(self):
        self.inventory.side_effect = lambda: {"available": True, "windows": [self.window], "other_windows": []}
        self.before.side_effect = lambda: (self.directory / "cgroup.procs").write_text("10\n")
        with self.assertRaisesRegex(CommandError, "membership changed"):
            self.force()
        self.send.assert_not_called()
        self.assertEqual(self.close.call_count, 2)

    def test_reused_pid_identity_after_pinning_is_refused(self):
        self.before.side_effect = lambda: self.members.update({11: (
            graphical_stop.Process(11, 10, 44, (1, 11), os.getuid(), self.group), self.members[11][1])})
        with self.assertRaisesRegex(CommandError, "membership changed"):
            self.force()
        self.send.assert_not_called()

    def test_live_original_with_prior_scope_proof_cannot_reuse_owner_pid(self):
        prepared = force.prepare_scope(self.window, inventory=self.inventory)
        self.members[10] = graphical_stop.Process(10, 1, 999, (1, 10), os.getuid(), self.group), self.members[10][1]
        with self.assertRaisesRegex(CommandError, "owner identity changed"):
            self.force(prepared)
        self.open.assert_not_called()
        self.send.assert_not_called()

    def test_live_original_with_prior_scope_proof_refuses_new_member(self):
        prepared = force.prepare_scope(self.window, inventory=self.inventory)
        self.members[15] = graphical_stop.Process(15, 10, 44, (1, 15), os.getuid(), self.group), self.members[11][1]
        (self.directory / "cgroup.procs").write_text("10\n11\n15\n")
        with self.assertRaisesRegex(CommandError, "unverified process"):
            self.force(prepared)
        self.open.assert_not_called()
        self.send.assert_not_called()

    def test_scope_history_refuses_expansion_across_two_window_closes(self):
        prepared = self.proof()
        receipt = {"action": "close", "method": "scope-close", "force_scope": prepared}
        self.members[15] = graphical_stop.Process(15, 10, 44, (1, 15), os.getuid(), self.group), self.members[11][1]
        with self.assertRaisesRegex(CommandError, "cannot be reauthorized"):
            force.check_scope_history(self.proof(), {"first": receipt})
        self.members.pop(15)
        self.members.pop(10)
        force.check_scope_history(self.proof(), {"first": receipt})
        with self.assertRaisesRegex(CommandError, "cannot be reauthorized"):
            force.check_scope_history(self.proof(), {"first": receipt | {"method": "scope-sigkill"}})

    def test_shared_retention_requires_actual_known_member_window(self):
        prepared = force.prepare_scope(self.window, inventory=self.inventory)
        shell = self.inventory.return_value
        shell["enable_epoch"] = "current"
        shell["windows"] = [{"id": 13, "pid": 11, "workspace": 1, "sticky": False}]
        receipt = {"action": "close", "method": "scope-close", "state": "verified",
                   "scope_outcome": "shared-retained", "epoch": "current",
                   "witness": self.window, "force_scope": prepared}
        self.assertTrue(force.verify_scope_retained(receipt, shell))
        self.assertFalse(force.verify_scope_retained(receipt | {"epoch": "previous"}, shell))
        self.members[11] = graphical_stop.Process(11, 10, 44, (1, 11), os.getuid(), self.group), self.members[11][1]
        self.assertFalse(force.verify_scope_retained(receipt, shell))
        self.send.assert_not_called()
        self.open.assert_not_called()

    def test_new_scope_member_after_signal_prevents_success_without_targeting_it(self):
        def still_populated(done, seconds):
            (self.directory / "cgroup.procs").write_text("99\n")
            return done()

        self.wait.side_effect = still_populated
        with self.assertRaisesRegex(CommandError, "scope did not become empty"):
            self.force()
        self.assertEqual([call.args[0] for call in self.send.call_args_list], [110, 111])

    def test_empty_cgroup_alone_does_not_prove_every_pinned_process_exited(self):
        self.poller.poll.return_value = [(110, 1)]
        with self.assertRaisesRegex(CommandError, "scope did not become empty"):
            self.force()

    def test_incomplete_shell_inventory_prevents_escalation(self):
        initial = self.inventory.return_value
        for invalid in ({"windows": None}, {"other_windows": None}, {"other_windows": [None]},
                        {"other_windows": [dict(self.window)]}, {"other_windows": [{"id": 13}]},
                        {"other_windows": [{"id": 13, "pid": 0}]}):
            with self.subTest(invalid=invalid):
                self.inventory.return_value = initial | invalid
                with self.assertRaisesRegex(CommandError, "Complete GNOME"):
                    self.force()
        self.send.assert_not_called()


class SharedScopeProcessTests(unittest.TestCase):
    """A desktop app started by a browser lives in the browser's scope."""

    def setUp(self):
        self.group = f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/app-browser-10.scope"
        root = Path(self.enterContext(TemporaryDirectory()))
        directory = root / self.group.lstrip("/")
        directory.mkdir(parents=True)
        (directory / "cgroup.procs").write_text("10\n20\n21\n30\n")
        self.processes = {
            pid: graphical_stop.Process(pid, parent, pid, (1, pid), os.getuid(), self.group)
            for pid, parent in ((10, 1), (20, 10), (21, 20), (30, 10))}
        self.images = {10: "/usr/bin/browser", 20: "/opt/meeting/meeting", 21: "/opt/meeting/helper",
                       30: "/usr/bin/browser"}
        self.window = {"id": 12, "pid": 20, "workspace": 0, "sticky": False, "app_id": "meeting"}
        self.other = {"id": 13, "pid": 30, "workspace": 1, "sticky": False, "app_id": "browser"}
        self.windows = [self.window, self.other]
        app = social_apps.App("meeting", "Meeting", ("meeting",), ("meeting",), ("meeting",))
        self.enterContext(patch.object(force.social_apps, "configured_apps", return_value=(app,)))
        self.enterContext(patch.object(force, "_CGROUP_ROOT", root))
        self.enterContext(patch.object(force.operations, "boot_id", return_value="fixture-boot"))
        self.enterContext(patch.object(force.graphical_stop, "process", side_effect=self.processes.get))
        self.enterContext(patch.object(force, "_member", side_effect=lambda pid: (self.processes[pid], self.images[pid])))
        self.enterContext(patch.object(force, "_parent", side_effect=lambda pid: self.processes[pid].parent
                                       if pid in self.processes else 0))
        self.enterContext(patch.object(force.os, "pidfd_open", side_effect=lambda pid: pid + 100))
        self.enterContext(patch.object(force.os, "close"))
        self.send = self.enterContext(patch.object(force.signal, "pidfd_send_signal"))
        self.enterContext(patch.object(force.select, "poll"))
        self.wait = self.enterContext(patch.object(force.switch, "_wait_until", return_value=True))

    def inventory(self):
        return {"available": True, "windows": self.windows, "other_windows": []}

    def prepare(self):
        return force.prepare_process(self.window, inventory=self.inventory, closing=lambda: {12})

    def kill(self):
        force.kill_process(self.window, self.prepare(), inventory=self.inventory, closing=lambda: {12},
                           before_effect=Mock())

    def test_only_the_window_process_tree_is_terminated_then_killed(self):
        self.assertEqual(sorted(self.prepare()["members"]), ["20", "21"])
        self.wait.side_effect = [False, True]
        self.kill()
        self.assertEqual([call.args for call in self.send.call_args_list],
                         [(120, signal.SIGTERM), (121, signal.SIGTERM), (120, signal.SIGKILL), (121, signal.SIGKILL)])

    def test_survivor_of_sigkill_is_reported(self):
        self.wait.return_value = False
        with self.assertRaisesRegex(CommandError, "did not exit"):
            self.kill()

    def test_scope_main_process_foreign_image_and_outside_window_are_refused(self):
        self.images[20] = "/usr/bin/browser"
        with self.assertRaisesRegex(CommandError, "configured executable"):
            self.prepare()
        self.images[20] = "/opt/meeting/meeting"
        self.other["pid"] = 21
        with self.assertRaisesRegex(CommandError, "outside the authorized close"):
            self.prepare()
        self.other["pid"] = 30
        self.processes[10] = graphical_stop.Process(10, 1, 99, (1, 10), os.getuid(), self.group)
        with self.assertRaisesRegex(CommandError, "main process"):
            self.prepare()  # Now the oldest process of the scope.
        self.send.assert_not_called()


class ApplicationProcessIdentityTests(unittest.TestCase):
    def test_requires_same_user_and_exact_executable_but_local_images_are_valid(self):
        identity = graphical_stop.Process(10, 1, 42, (1, 10), os.getuid(), "/synthetic")
        info = {"st_mode": stat.S_IFREG | 0o755, "st_uid": 0, "st_dev": 1, "st_ino": 10}
        with patch.object(graphical_stop, "process", return_value=identity) as observed, \
                patch.object(force.os, "readlink", return_value="/snap/viber/3/opt/viber/Viber") as executable, \
                patch.object(Path, "stat", return_value=Mock(**info)) as metadata:
            self.assertEqual(force._member(10), (identity, executable.return_value))
            for change in ({"st_mode": stat.S_IFDIR | 0o755}, {"st_ino": 11}):
                metadata.return_value = Mock(**(info | change))
                with self.assertRaisesRegex(CommandError, "cannot be verified"):
                    force._member(10)
            metadata.return_value = Mock(**info)
            executable.return_value = "/usr/local/bin/Viber"
            self.assertEqual(force._member(10), (identity, executable.return_value))
            for target in ("/usr/bin/tmux (deleted)", "/usr/bin/gnome-shell", "/usr/lib/systemd/systemd",
                           "/opt/kitty/bin/kitty", "/opt/agent-deck/agent-deck"):
                executable.return_value = target
                with self.assertRaisesRegex(CommandError, "protected"):
                    force._member(10)
            executable.return_value = "/snap/viber/3/opt/viber/Viber"
            observed.return_value = graphical_stop.Process(10, 1, 42, (1, 10), os.getuid() + 1, "/synthetic")
            with self.assertRaisesRegex(CommandError, "cannot be verified"):
                force._member(10)

    def test_only_dedicated_graphical_user_units_are_accepted(self):
        base = f"/user.slice/user@{os.getuid()}.service/app.slice/"
        for unit in ("app-com.google.Chrome-123.scope", "snap.viber.viber-aaa.scope",
                     "wsctl-app-vscode-project-1234abcd.service"):
            self.assertEqual(force._scope_directory(base + unit), force._CGROUP_ROOT / (base + unit).lstrip("/"))
        for group in (base + "session.scope", base + "dbus.service", "/system.slice/app-example.scope",
                      base + "../app-example.scope"):
            with self.assertRaises(CommandError):
                force._scope_directory(group)
