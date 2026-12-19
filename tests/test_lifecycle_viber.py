from __future__ import annotations

import os
from pathlib import Path
import signal
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from workspace_state import graphical_stop, lifecycle_viber as viber
from workspace_state.util import CommandError


class ViberEscalationTests(unittest.TestCase):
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
        self.enterContext(patch.object(viber, "_CGROUP_ROOT", self.root))
        self.boot = self.enterContext(patch.object(viber.operations, "boot_id", return_value="fixture-boot"))
        self.member = self.enterContext(patch.object(viber, "_member", side_effect=lambda pid: self.members[pid]))
        self.open = self.enterContext(patch.object(viber.os, "pidfd_open", side_effect=lambda pid: pid + 100))
        self.close = self.enterContext(patch.object(viber.os, "close"))
        self.send = self.enterContext(patch.object(viber.signal, "pidfd_send_signal"))
        self.poller = Mock()
        self.poller.poll.return_value = [(110, 1), (111, 1)]
        self.enterContext(patch.object(viber.select, "poll", return_value=self.poller))
        self.wait = self.enterContext(patch.object(viber.switch, "_wait_until", side_effect=self.empty_after_kill))

    def empty_after_kill(self, done, seconds):
        (self.directory / "cgroup.events").write_text("populated 0\n")
        return done()

    def force(self):
        viber.force_close(self.window, inventory=self.inventory, before_effect=self.before,
                          record_scope=self.record)

    def test_verified_members_are_pinned_and_all_must_exit(self):
        self.force()
        self.assertEqual([call.args for call in self.open.call_args_list], [(10,), (11,)])
        self.assertEqual([call.args for call in self.send.call_args_list], [(110, signal.SIGKILL), (111, signal.SIGKILL)])
        self.assertEqual(self.inventory.call_count, 2)
        self.before.assert_called_once()
        self.record.assert_called_once_with({"group": self.group, "boot_id": "fixture-boot"})
        self.assertEqual({call.args[0] for call in self.close.call_args_list}, {110, 111})
        self.wait.assert_called_once()

    def test_scope_evidence_is_durable_before_signal_guard(self):
        def before():
            self.record.assert_called_once_with({"group": self.group, "boot_id": "fixture-boot"})
            raise CommandError("parking effect revoked")

        self.before.side_effect = before
        with self.assertRaisesRegex(CommandError, "effect revoked"):
            self.force()
        self.send.assert_not_called()

    def test_recorded_scope_same_boot_requires_empty_or_absent(self):
        scope = {"group": self.group, "boot_id": "fixture-boot"}
        with self.assertRaisesRegex(CommandError, "still populated"):
            viber.require_empty(scope)
        self.empty_after_kill(lambda: True, 0)
        viber.require_empty(scope)
        (self.directory / "cgroup.events").unlink()
        with self.assertRaisesRegex(CommandError, "unverified"):
            viber.require_empty(scope)
        self.directory.rename(self.directory.with_name("gone.scope"))
        viber.require_empty(scope)

    def test_recorded_scope_other_boot_retires_but_unknown_boot_fails_closed(self):
        scope = {"group": self.group, "boot_id": "previous-boot"}
        viber.require_empty(scope)
        for boot in ("", " ", None, 1):
            with self.subTest(boot=boot):
                with self.assertRaisesRegex(CommandError, "boot identity"):
                    viber.require_empty({**scope, "boot_id": boot})
                self.boot.return_value = boot
                with self.assertRaisesRegex(CommandError, "boot identity"):
                    viber.require_empty(scope)
                self.boot.return_value = "fixture-boot"

    def test_foreign_executable_or_revision_in_scope_prevents_every_signal(self):
        self.members[11] = self.child, "/snap/viber/4/opt/viber/Viber"
        with self.assertRaisesRegex(CommandError, "outside its verified Snap revision"):
            self.force()
        self.send.assert_not_called()
        self.open.assert_not_called()

    def test_shared_or_additional_window_appearing_before_signal_is_refused(self):
        initial = self.inventory.return_value
        for extra in ({"id": 13, "pid": 99, "workspace": 1, "app_id": "viber"},
                      {"id": 13, "pid": 11, "workspace": 0, "app_id": "dialog"}):
            with self.subTest(extra=extra):
                self.inventory.side_effect = [initial, {**initial, "other_windows": [extra]}]
                with self.assertRaisesRegex(CommandError, "another window"):
                    self.force()
                self.send.assert_not_called()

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


class ViberProcessIdentityTests(unittest.TestCase):
    def test_requires_same_user_root_owned_unwritable_snap_executable(self):
        identity = graphical_stop.Process(10, 1, 42, (1, 10), os.getuid(), "/synthetic")
        info = {"st_mode": stat.S_IFREG | 0o755, "st_uid": 0, "st_dev": 1, "st_ino": 10}
        with patch.object(graphical_stop, "process", return_value=identity) as observed, \
                patch.object(viber.os, "readlink", return_value="/snap/viber/3/opt/viber/Viber") as executable, \
                patch.object(Path, "stat", return_value=Mock(**info)) as metadata:
            self.assertEqual(viber._member(10), (identity, executable.return_value))
            for change in ({"st_mode": stat.S_IFREG | 0o775}, {"st_uid": 123}, {"st_ino": 11}):
                metadata.return_value = Mock(**(info | change))
                with self.assertRaisesRegex(CommandError, "cannot be verified"):
                    viber._member(10)
            metadata.return_value = Mock(**info)
            executable.return_value = "/usr/local/bin/Viber"
            with self.assertRaisesRegex(CommandError, "cannot be verified"):
                viber._member(10)
            executable.return_value = "/snap/viber/3/opt/viber/Viber"
            observed.return_value = graphical_stop.Process(10, 1, 42, (1, 10), os.getuid() + 1, "/synthetic")
            with self.assertRaisesRegex(CommandError, "cannot be verified"):
                viber._member(10)
