from __future__ import annotations

import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from workspace_state import lifecycle_kitty as kitty, lifecycle_session as session, storage, workspace_switch as switch
from workspace_state.capture import _ProcessIdentity
from workspace_state.provider_results import (EvidenceState, PhaseEvidence, ProviderEffectNotStarted,
                                              ProviderItemResult)
from workspace_state.util import CommandError
from test_lifecycle_session import native, shell, FRAME, MONITOR

SCOPE = {"profile": "example", "group": "project/example"}
KITTY = Path("/opt/example/kitty")
DECK = Path("/opt/example/agent-deck")
PLACEMENT = {"workspace": 0, "workspace_name": "Alpha", "monitor": 0,
             "monitor_identity": MONITOR["identity"], "state": "normal",
             "geometry": FRAME, "geometry_relative": FRAME}


def window(wid=1, *, pid=100, space=0):
    return {**native(wid, space, pid=pid, app="kitty"), "client_type": "wayland"}


def desktop(*windows):
    return {**shell(*windows), "other_windows": []}


def dashboard_record(*items):
    return {"provider": "kitty-dashboard", "version": 1, "windows": list(items)}


def item(wid=1, *, scope=None):
    return {"_native_id": wid, "dashboard": scope or SCOPE, "placement": dict(PLACEMENT)}


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.children = {100: [101, 103], 101: [102], 102: [104]}
        self.identities = {
            100: _ProcessIdentity(1, 100, 100, 100, 0, -1, "/dev/null"),
            101: _ProcessIdentity(100, 101, 101, 101, 1, 102, "/dev/pts/1"),
            102: _ProcessIdentity(101, 102, 102, 101, 1, 102, "/dev/pts/1"),
            103: _ProcessIdentity(100, 103, 100, 100, 0, -1, "pipe"),
            104: _ProcessIdentity(102, 104, 104, 104, 2, 104, "/dev/pts/2"),
        }
        self.images = {100: KITTY, 101: Path("/usr/bin/zsh"), 102: DECK, 103: KITTY.with_name("kitten"), 104: Path("/usr/bin/tmux")}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.proc = Path(directory.name)
        (self.proc / "104").mkdir()
        (self.proc / "104/comm").write_text("tmux: client\n")
        self.enterContext(patch.object(kitty, "_binaries", return_value=(KITTY, DECK)))
        self.enterContext(patch.object(kitty, "_configuration", return_value={}))
        self.sleep = self.enterContext(patch.object(kitty.time, "sleep"))
        self.tree = self.enterContext(patch.object(kitty, "_children_map", side_effect=lambda _: self.children))
        self.enterContext(patch.object(kitty, "_process_identity", side_effect=lambda pid, _: self.identities.get(pid)))
        self.enterContext(patch.object(kitty, "_same_image", side_effect=lambda pid, image, _: self.images.get(pid) == image))
        self.enterContext(patch.object(kitty, "_pane_process_chain", return_value={}))
        self.scope = self.enterContext(patch.object(kitty, "_dashboard_scope", return_value=SCOPE))

    def capture(self, *windows):
        state = desktop(*windows)
        return kitty.capture(state, {row["id"]: row for row in windows}, proc_root=self.proc)

    def test_exact_dashboard_is_captured(self):
        self.state = window()
        self.state["geometry_relative"] = FRAME
        result, errors = self.capture(self.state)
        self.assertEqual(errors, {})
        self.assertEqual(result["windows"], [item()])
        self.scope.assert_called_once_with(102, DECK, self.proc)

    def test_idle_shell_window_is_an_ordinary_terminal_but_a_busy_one_is_not(self):
        self.children[200] = [201, 203]
        self.identities[200] = _ProcessIdentity(1, 200, 200, 200, 0, -1, "/dev/null")
        self.identities[201] = _ProcessIdentity(200, 201, 201, 201, 3, 201, "/dev/pts/3")
        self.identities[203] = _ProcessIdentity(200, 203, 200, 200, 0, -1, "pipe")
        self.images.update({200: KITTY, 201: Path("/usr/bin/zsh"), 203: KITTY.with_name("kitten")})
        terminal = window(2, pid=200)
        state = desktop(terminal)
        record, errors = kitty.capture(state, {2: terminal}, proc_root=self.proc)
        self.assertEqual((record["windows"], errors), ([], {}))
        self.assertEqual(kitty.ordinary_terminals(state, {2: terminal}, proc_root=self.proc), frozenset({2}))
        self.children[201] = [202]  # The shell runs a program, perhaps a dashboard through tmux.
        self.identities[202] = _ProcessIdentity(201, 202, 202, 201, 3, 202, "/dev/pts/3")
        self.images[202] = Path("/usr/bin/tmux")
        record, errors = kitty.capture(state, {2: terminal}, proc_root=self.proc)
        self.assertEqual((record["windows"], list(errors)), ([], [2]))
        self.assertEqual(kitty.ordinary_terminals(state, {2: terminal}, proc_root=self.proc), frozenset())

    def test_shared_pid_or_unknown_pane_is_not_captured(self):
        first, second = window(), window(2, pid=100, space=1)
        first["geometry_relative"] = second["geometry_relative"] = FRAME
        record, errors = self.capture(first, second)
        self.assertEqual(record["windows"], [])
        self.assertEqual(set(errors), {1, 2})
        self.children[100].append(105)
        self.identities[105] = _ProcessIdentity(100, 105, 105, 105, 5, 105, "/dev/pts/5")
        self.images[105] = Path("/usr/bin/zsh")
        record, errors = self.capture(first)
        self.assertEqual(record["windows"], [])
        self.assertIn("another pane", errors[1])

    def test_process_changes_are_not_validated_as_a_complete_capture(self):
        self.state = window()
        self.state["geometry_relative"] = FRAME
        changed = [self.children, {**self.children, 101: [102, 105]}]
        self.tree.side_effect = changed * 3
        record, errors = self.capture(self.state)
        self.assertEqual(record["windows"], [])
        self.assertIn("changed", errors[1])
        # A short-lived helper passes on a later attempt.
        self.tree.side_effect = [*changed, self.children, self.children]
        self.assertEqual(self.capture(self.state), (dashboard_record(item()), {}))

    def test_background_dashboard_is_not_a_foreground_pane(self):
        self.identities[102] = _ProcessIdentity(101, 102, 102, 101, 1, 101, "/dev/pts/1")
        state = window()
        state["geometry_relative"] = FRAME
        record, errors = self.capture(state)
        self.assertEqual(record["windows"], [])
        self.assertIn("foreground", errors[1])

    def nested_window(self):
        self.children[100].append(200)
        self.children[200] = [201]
        self.children[201] = [202]
        self.identities.update({
            200: _ProcessIdentity(100, 200, 200, 200, 0, -1, "/dev/null"),
            201: _ProcessIdentity(200, 201, 201, 201, 2, 202, "/dev/pts/2"),
            202: _ProcessIdentity(201, 202, 202, 201, 2, 202, "/dev/pts/2"),
        })
        self.images.update({200: KITTY, 201: Path("/usr/bin/zsh"), 202: DECK})
        self.scope.side_effect = lambda pid, *_: SCOPE if pid == 102 else {**SCOPE, "group": "other"}
        return {**window(2, pid=200, space=1), "geometry_relative": FRAME}

    def test_native_nested_kitty_windows_capture_their_independent_dashboards(self):
        child = self.nested_window()
        record, errors = self.capture({**window(), "geometry_relative": FRAME}, child)
        self.assertEqual(errors, {})
        self.assertEqual({row["_native_id"]: row["dashboard"] for row in record["windows"]},
                         {1: SCOPE, 2: {**SCOPE, "group": "other"}})

    def test_unproven_or_shared_nested_kitty_cannot_be_excluded(self):
        child = self.nested_window()
        first = {**window(), "geometry_relative": FRAME}
        for native_windows in ([first], [first, child, window(3, pid=200, space=1)]):
            with self.subTest(count=len(native_windows)):
                record, errors = kitty.capture(desktop(*native_windows), {1: first}, proc_root=self.proc)
                self.assertEqual(record["windows"], [])
                self.assertIn("exactly one", errors[1])

    def test_nested_dashboard_activity_does_not_change_parent_capture(self):
        child = self.nested_window()
        first = {**window(), "geometry_relative": FRAME}
        self.tree.side_effect = [self.children, {**self.children, 202: [203]}]
        record, errors = kitty.capture(desktop(first, child), {1: first}, proc_root=self.proc)
        self.assertEqual(errors, {})
        self.assertEqual(record["windows"], [item()])

    def test_parent_with_independent_kitty_window_cannot_close(self):
        child = self.nested_window()
        first = window()
        with self.assertRaisesRegex(CommandError, "independent native window"):
            kitty.require_safe_close(desktop(first, child), first, proc_root=self.proc)

    def test_unverified_terminal_pane_cannot_close(self):
        first = window()
        self.children[100].append(105)
        self.identities[105] = _ProcessIdentity(100, 105, 105, 105, 5, 105, "/dev/pts/5")
        self.images[105] = Path("/usr/bin/zsh")
        with self.assertRaisesRegex(CommandError, "another pane"):
            kitty.require_safe_close(desktop(first), first, proc_root=self.proc)
        self.assertEqual(self.sleep.call_count, 2)
        self.tree.side_effect = [dict(self.children), {**self.children, 100: [101, 103]},
                                 {**self.children, 100: [101, 103]}]
        kitty.require_safe_close(desktop(first), first, proc_root=self.proc)

    def test_managed_no_confirmation_close_requires_dedicated_service_and_safe_tree(self):
        first = window()
        pid = first["pid"]
        process = self.proc / str(pid)
        process.mkdir()
        (process / "cmdline").write_bytes(b"kitty\0-o\0confirm_os_window_close=0\0")
        ordinary = kitty.graphical_stop.Process(pid, 1, 42, (1, 2), os.getuid(), "/user/app-ordinary.scope")
        dedicated = kitty.graphical_stop.Process(pid, 1, 42, (1, 2), os.getuid(),
                            f"/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/"
                            "wsctl-app-kitty-dashboard-0123abcd.service")
        token = b"3" * 32
        with patch.object(kitty.graphical_stop, "process", return_value=ordinary) as identity, \
                patch.object(kitty, "_launch_environment", return_value=None) as environment, \
                patch.object(kitty, "workspace_launch_matches", return_value=True) as launch:
            self.assertFalse(kitty.managed_close(desktop(first), first, proc_root=self.proc))
            identity.return_value = dedicated
            self.assertFalse(kitty.managed_close(desktop(first), first, proc_root=self.proc))
            environment.return_value = [b"WSCTL_WORKSPACE_LAUNCH=" + token]
            launch.return_value = False
            self.assertFalse(kitty.managed_close(desktop(first), first, proc_root=self.proc))
            launch.return_value = True
            self.assertTrue(kitty.managed_close(desktop(first), first, proc_root=self.proc))
            child = self.nested_window()
            with self.assertRaisesRegex(CommandError, "independent native window"):
                kitty.managed_close(desktop(first, child), first, proc_root=self.proc)

class RecipeTests(unittest.TestCase):
    def test_scope_requires_exact_executable_and_open_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "agent-deck"
            binary.write_text("binary fixture")
            alias = root / "current"
            alias.symlink_to(binary)
            process = root / "102"
            process.mkdir()
            (process / "exe").symlink_to(binary)
            (process / "cmdline").write_bytes(b"\0".join([bytes(alias), b"-g", b"project/example", b"-p", b"example", b""]))
            with patch.object(kitty.agent_deck, "_opened_profile", return_value="example"):
                self.assertEqual(kitty._dashboard_scope(102, binary, root), SCOPE)
            with patch.object(kitty.agent_deck, "_opened_profile", return_value="different"):
                with self.assertRaisesRegex(CommandError, "scoped"):
                    kitty._dashboard_scope(102, binary, root)

    def test_recipe_has_no_replayable_command_and_rejects_duplicate_scope(self):
        valid = dashboard_record(item())
        kitty.validate(valid)
        with self.assertRaises(ValueError):
            kitty.validate(dashboard_record({**item(), "argv": ["a command"]}))
        with self.assertRaises(ValueError):
            kitty.validate(dashboard_record(item(), item(2)))


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.state = desktop()
        self.enterContext(patch.object(kitty, "_configuration", return_value={}))
        self.enterContext(patch.object(kitty, "_binaries", return_value=(KITTY, DECK)))
        self.verify_scope = self.enterContext(patch.object(kitty, "_verify_scope"))
        self.capture = self.enterContext(patch.object(kitty, "capture", return_value=(dashboard_record(), {})))
        self.launch = self.enterContext(patch.object(kitty, "launch_graphical_service"))
        self.capture_shell = self.enterContext(patch.object(kitty.desktop, "capture_shell", return_value=self.state))
        self.enterContext(patch.object(kitty.desktop, "resolve_placement_target", return_value=PLACEMENT))
        self.place = self.enterContext(patch.object(kitty.desktop, "move_window_result", return_value={"status": "verified", "placed": True}))
        self.token = self.enterContext(patch.object(kitty, "workspace_launch_matches", return_value=True))
        self.before = Mock()

    def test_existing_dashboard_or_unknown_kitty_blocks_new_launch(self):
        self.capture.return_value = (dashboard_record(item()), {})
        with self.assertRaisesRegex(CommandError, "already open"):
            kitty.restore(item(), self.state, before_effect=self.before)
        self.capture.return_value = (dashboard_record(), {2: "unknown"})
        with self.assertRaisesRegex(ProviderEffectNotStarted, r"rule out.*window 2: unknown"):
            kitty.restore(item(), self.state, before_effect=self.before)
        self.before.assert_not_called()
        self.launch.assert_not_called()

    def test_launch_scope_is_rechecked_after_group_verification(self):
        self.capture.side_effect = [(dashboard_record(), {}), (dashboard_record(item()), {})]
        with self.assertRaisesRegex(CommandError, "already open"):
            kitty.restore(item(), self.state, before_effect=self.before)
        self.launch.assert_not_called()

    def test_launch_uses_no_native_logout_restore_or_agent_task_replay(self):
        launched = window(10)
        self.capture_shell.side_effect = [desktop(), desktop(launched), desktop(launched)]
        self.capture.side_effect = [(dashboard_record(), {}), (dashboard_record(), {}),
                                    (dashboard_record(item(10)), {}), (dashboard_record(item(10)), {})]
        result = kitty.restore(item(), self.state, before_effect=self.before)
        self.assertTrue(result.success)
        self.assertEqual(result.native_window_id, 10)
        args = self.launch.call_args.args[0]
        self.assertEqual(args[args.index(str(KITTY)):], [str(KITTY), "--session", "none", "-o", "restore_session_after_logout=no",
                                                       "-o", "confirm_os_window_close=0",
                                                       "--", str(DECK), "-p", SCOPE["profile"], "-g", SCOPE["group"]])
        self.assertEqual(self.place.call_args.args[0], 10)
        self.assertEqual(self.token.call_args.args[1], self.launch.call_args.kwargs["workspace_launch"])
        self.assertEqual(self.before.call_count, 2)

    def test_wrong_native_token_is_never_placed(self):
        self.capture_shell.return_value = desktop(window(10))
        self.token.return_value = False
        with self.assertRaisesRegex(CommandError, "acknowledge"):
            kitty.restore(item(), self.state, before_effect=self.before, timeout=.01)
        self.place.assert_not_called()


class LifecycleKittyTests(unittest.TestCase):
    def setUp(self):
        self.state = desktop(window())
        self.enterContext(patch.object(session.desktop, "capture_shell", side_effect=lambda **_: copy.deepcopy(self.state)))
        self.enterContext(patch.object(session.cli, "configured_apps", return_value=[]))
        self.recipes = self.enterContext(patch.object(kitty, "capture", side_effect=self.capture))
        self.close = self.enterContext(patch.object(session.desktop, "close_window"))
        self.before = Mock()
        self.receipts = {}

    def capture(self, shell, windows):
        return dashboard_record(*(item(wid) for wid in windows)), {}

    def record(self, key, receipt):
        self.receipts[key] = receipt

    def test_archived_dashboard_requires_manual_close_and_retry_verifies_absence(self):
        entry = session.prepare_park("Alpha", "token")
        storage.validate(entry["snapshot"])
        self.assertEqual(switch._native_ids(entry["snapshot"]), [1])
        with self.assertRaisesRegex(CommandError, "manually"):
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()
        self.assertEqual(self.receipts["window-1"]["state"], "failed")
        self.state["windows"] = []
        session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.assertEqual(self.receipts["window-1"]["state"], "verified")
        self.assertEqual(switch._native_ids(entry["snapshot"]), [1])
        self.close.assert_not_called()

    def test_manual_dashboard_preflight_precedes_other_provider_close(self):
        from test_lifecycle_session import recipe
        snapshot = recipe((2, 0, "file:///example"))
        snapshot["kitty_dashboards"] = dashboard_record(item())
        kitty_window, nemo_window = window(), native(2)
        live = desktop(kitty_window, nemo_window)
        originals = {str(w["id"]): {"pid": w["pid"], "workspace": w["workspace"]} for w in live["windows"]}
        entry = {"name": "Alpha", "token": "token", "epoch": "current", "originals": originals,
                 "snapshot": snapshot, "close_safe_apps": []}
        with patch.object(session, "_remaining", return_value=(live, live["workspaces"][0],
                          {1: kitty_window, 2: nemo_window})), patch.object(session, "_capture_scoped") as capture:
            with self.assertRaisesRegex(CommandError, "manually"):
                session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.close.assert_not_called()
        capture.assert_not_called()

    def test_managed_dashboard_closes_natively_after_rechecking_guard(self):
        entry = session.prepare_park("Alpha", "token")
        self.close.side_effect = lambda *args, **kwargs: self.state.update(windows=[])
        with patch.object(kitty, "managed_close", return_value=True) as owned, \
                patch.object(session.lifecycle_force, "prepare_scope", side_effect=CommandError("protected Kitty")), \
                patch.object(session.lifecycle_force, "force_close") as force:
            session.close_workspace(entry, before_effect=self.before, record=self.record)
        self.assertGreaterEqual(owned.call_count, 3)
        self.close.assert_called_once()
        force.assert_not_called()
        self.assertEqual(self.receipts["window-1"]["state"], "verified")

    def test_restore_routes_to_dashboard_provider_and_reuses_exact_live_occurrence(self):
        snapshot = session.capture_workspace("Alpha")
        self.state["windows"] = []
        phase = PhaseEvidence(EvidenceState.VERIFIED)
        def restored(saved, shell, **kwargs):
            self.state["windows"] = [window(9)]
            return ProviderItemResult("kitty-dashboard", saved["_lifecycle_id"], phase, phase, phase,
                                      created=True, native_window_id=9)
        with patch.object(kitty, "restore", side_effect=restored) as restore:
            session.restore_workspace("Alpha", snapshot, "token", before_effect=self.before, record=self.record)
            session.restore_workspace("Alpha", snapshot, "token", before_effect=self.before, record=self.record, receipts=self.receipts)
            restore.assert_called_once()
        self.close.assert_not_called()
        self.assertEqual(self.receipts["window-1"]["witness"]["id"], 9)
