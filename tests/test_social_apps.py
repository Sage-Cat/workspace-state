from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from workspace_state import cli, discord_tray, login_status, providers, social_apps as social, storage, util
from workspace_state.util import CommandError

# The real check; SocialAppTests replaces it so fixture PIDs never read host processes.
STEAM_GAME = social._steam_game

REAL_RUNNING_APPS = social.running_apps

def placement():
    return {"workspace": 1, "workspace_name": "Work", "monitor": 2,
            "monitor_identity": {"connector": "HDMI-2", "serial": "display-1"},
            "monitor_geometry": {"x": 1920, "y": 0, "width": 1920, "height": 1080},
            "geometry": {"x": 1920, "y": 0, "width": 1920, "height": 1080},
            "geometry_relative": {"x": 0, "y": 0, "width": 1920, "height": 1080},
            "state": "maximized"}


def records():
    return {app.id: {"running": False, "mode": "stopped", "windows": []} for app in social.APPS}


def visible(app="slack", window_id=1):
    return dict(placement(), id=window_id, pid=123, app_ids=[app])


def normal_placement(width, height):
    return dict(placement(), state="normal",
                geometry={"x": 1920, "y": 40, "width": width, "height": height},
                geometry_relative={"x": 0, "y": 40, "width": width, "height": height})


def snap_changes(*changes):
    return json.dumps({"type": "sync", "status-code": 200, "result": list(changes)})


class SocialAppTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.shell = {"available": True, "active_workspace": 0, "enable_epoch": "fixture",
                      "other_windows": [], "capabilities": ["staged_placement_handoff"],
                      "workspaces": [{"index": 1, "name": "Work"}],
                      "monitors": [{"index": 2}], "windows": []}
        self.stack.enter_context(patch.object(social, "capture_shell", side_effect=lambda **_kwargs: self.shell))
        self.running = self.stack.enter_context(patch.object(social, "running_apps", return_value=set()))
        self.launch = self.stack.enter_context(patch.object(social, "launch_graphical_service"))
        # The test process must never invoke the host's real tray menu.
        self.tray = self.stack.enter_context(patch.object(discord_tray, "show_window", return_value=False))
        self.desktop = self.stack.enter_context(patch.object(social, "desktop_id", return_value="slack_slack"))
        self.expect = self.stack.enter_context(patch.object(social, "expect_window", return_value="token"))
        # The host's own snap launchers must never decide a test's outcome.
        self.stack.enter_context(patch.object(social, "_desktop_source", return_value=None))
        # Fixture PIDs may name any host process; only the dedicated test reads one.
        self.stack.enter_context(patch.object(social, "_steam_game", return_value=False))
        self.cancel = self.stack.enter_context(patch.object(social, "cancel_expected_window"))
        self.stack.enter_context(patch("workspace_state.desktop.remap_monitor", side_effect=lambda item, **kw: item))
        self.stack.enter_context(patch("workspace_state.desktop.remap_workspace", side_effect=lambda item, **kwargs: item))
        self.clock = 0.0
        self.stack.enter_context(patch.object(social.time, "monotonic", side_effect=lambda: self.clock))
        self.stack.enter_context(patch.object(social.time, "sleep", side_effect=self.sleep))

    def sleep(self, seconds):
        self.clock += seconds

    def test_locked_app_uses_one_final_owned_handoff(self):
        self.shell['capabilities'] = ['staged_placement_handoff']
        self.shell['windows'] = [dict(visible(), workspace=0, monitor=0)]
        with patch.object(social, 'move_window_result', return_value={
                'status': 'deferred', 'token': 'final', 'handoff_owned': True}) as move:
            token = social._place_social_window(social.APPS[0], 1, placement(), 0, deadline=10)
        self.assertEqual(token, 'native-handoff:final')
        move.assert_called_once_with(1, dict(placement(), stage_before_handoff=True))

    def test_owned_handoff_survives_slow_reads_at_caller_deadline(self):
        self.shell['windows'] = [dict(visible(), workspace=0, monitor=0)]
        def slow_read():
            self.clock += .4
            return self.shell
        with patch.object(social, 'capture_shell', side_effect=slow_read), patch.object(
                social, 'move_window_result', return_value={
                    'status': 'deferred', 'token': 'final', 'handoff_owned': True}) as move:
            with self.assertRaises(social.PlacementPending) as pending:
                social._restore_window(social.APPS[0], placement(), claimed=set(),
                    deadline=2.3, no_place=False, settle_seconds=1, notify=lambda _: None)
        self.assertEqual(pending.exception.request_id, 'native-handoff:final')
        move.assert_called_once()
        self.assertGreaterEqual(self.clock, 2.3)

    def test_replaced_window_gets_its_own_handoff_receipt(self):
        self.shell['windows'] = [dict(visible(), workspace=0, monitor=0)]
        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= .4:
                self.shell['windows'] = [dict(visible(window_id=2), workspace=0, monitor=0)]
        def accept(window_id, _target):
            return {'status': 'deferred', 'token': str(window_id), 'handoff_owned': True}
        with patch.object(social.time, 'sleep', side_effect=sleep), patch.object(
                social, 'move_window_result', side_effect=accept) as move:
            with self.assertRaises(social.PlacementPending) as pending:
                social._restore_window(social.APPS[0], placement(), claimed=set(),
                    deadline=2, no_place=False, settle_seconds=1, notify=lambda _: None)
        self.assertEqual([call.args[0] for call in move.call_args_list], [1, 2])
        self.assertEqual(pending.exception.request_id, 'native-handoff:2')

    def test_scoped_ambiguity_waits_for_one_discord_window_without_relaunch(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        updater = dict(visible("discord", 19), workspace=4, state="normal")
        main = dict(visible("discord", 20), workspace=4)
        self.launch.side_effect = lambda *_a, **_k: self.shell["windows"].extend([updater, main])

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= .8:
                self.shell["windows"] = [main]

        def move(window_id, target):
            self.assertEqual(window_id, 20)
            self.assertGreaterEqual(self.clock, .8)
            main.update(target)
            return {"status": "verified", "handoff_owned": True}

        with patch.object(social, "workspace_launch_matches", return_value=True), \
                patch.object(social.time, "sleep", side_effect=sleep), \
                patch.object(social, "move_window_result", side_effect=move) as moved:
            result = social.restore_social_apps(saved, timeout=8, workspace="Work", workspace_switch=True)
        self.assertEqual([item.native_window_id for item in result.results], [20])
        moved.assert_called_once()
        self.launch.assert_called_once()
        self.assertEqual(updater["workspace"], 4)

    def test_scoped_persistent_ambiguity_expires_without_selection_or_move(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        windows = [dict(visible("discord", wid), workspace=4) for wid in (19, 20)]
        self.launch.side_effect = lambda *_a, **_k: self.shell["windows"].extend(windows)
        with patch.object(social, "workspace_launch_matches", return_value=True), \
                patch.object(social, "move_window_result") as moved:
            with self.assertRaisesRegex(social.ProviderRestoreError, "more than one window matches the scoped launch") as failed:
                social.restore_social_apps(saved, timeout=2, workspace="Work", workspace_switch=True)
        self.assertGreaterEqual(self.clock, 2)
        self.assertEqual([item.identity.state for item in failed.exception.results], [social.EvidenceState.FAILED])
        moved.assert_not_called()
        self.launch.assert_called_once()
        self.assertTrue(all(item["workspace"] == 4 for item in windows))

    def test_scoped_hidden_discord_opens_existing_tray_window_once(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        main = dict(visible("discord", 20), workspace=0, title="Discord")

        def show(*, deadline, before_effect):
            self.assertTrue(before_effect(main["pid"]))
            self.shell["windows"].append(main)
            return True

        def move(window_id, target):
            self.assertEqual(window_id, 20)
            main.update(target)
            return {"status": "verified"}

        self.tray.side_effect = show
        with patch.object(social, "workspace_launch_matches", return_value=True), \
                patch.object(social, "move_window_result", side_effect=move) as moved:
            result = social.restore_social_apps(saved, timeout=8, workspace="Work", workspace_switch=True)
        self.assertEqual([item.native_window_id for item in result.results], [20])
        self.tray.assert_called_once()
        self.launch.assert_called_once()
        moved.assert_called_once()

    def test_scoped_tray_request_without_window_is_not_repeated(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.tray.return_value = True
        with patch.object(social, "move_window_result") as moved:
            with self.assertRaisesRegex(social.ProviderRestoreError, "no matching window"):
                social.restore_social_apps(saved, timeout=4, workspace="Work", workspace_switch=True)
        self.tray.assert_called_once()
        self.launch.assert_called_once()
        moved.assert_not_called()

    def test_scoped_tray_action_requires_complete_native_inventory(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        del self.shell["other_windows"]
        with self.assertRaisesRegex(social.ProviderRestoreError, "no matching window"):
            social.restore_social_apps(saved, timeout=2, workspace="Work", workspace_switch=True)
        self.tray.assert_not_called()
        self.launch.assert_called_once()

    def test_scoped_tray_action_requires_one_saved_window(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement(), placement()]}
        with self.assertRaisesRegex(social.ProviderRestoreError, "no matching window"):
            social.restore_social_apps(saved, timeout=2, workspace="Work", workspace_switch=True)
        self.tray.assert_not_called()
        self.launch.assert_called_once()

    def test_lifecycle_projection_cannot_enable_tray_for_multiple_saved_windows(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        with self.assertRaisesRegex(social.ProviderRestoreError, "no matching window"):
            social.restore_social_apps(saved, timeout=2, workspace="Work", workspace_switch=True,
                                       lifecycle=True, allow_discord_tray=False)
        self.tray.assert_not_called()
        self.launch.assert_called_once()

    def test_fresh_foreign_window_is_a_confirmed_pre_effect_refusal(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [dict(visible("slack"), workspace=3)]
        with self.assertRaisesRegex(social.ProviderEffectNotStarted, "another window is open") as failure:
            social.restore_social_apps(saved, timeout=2, workspace="Work", workspace_switch=True, lifecycle=True)
        self.assertEqual(failure.exception.results[0].placement.state, social.EvidenceState.FAILED)
        self.launch.assert_not_called()

    def test_pre_effect_refusal_is_retained_alongside_pending_placement(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [visible("discord", 22)]
        self.desktop.side_effect = CommandError("no installed desktop launcher found")
        progress = []

        def pending(app, target, **kwargs):
            kwargs["on_selected"](22)
            raise social.PlacementPending("pending placement", "request")

        with patch.object(social, "_restore_window", side_effect=pending):
            with self.assertRaises(social.ProviderRestoreError) as failure:
                social.restore_social_apps(saved, timeout=2, reporter=lambda *args: progress.append(args))
        self.assertEqual({item.placement.state for item in failure.exception.results},
                         {social.EvidenceState.WAITING, social.EvidenceState.FAILED})
        self.assertFalse(social.waiting_only(failure.exception.results))
        self.assertEqual(progress[-1][0], "failed")
        self.launch.assert_not_called()

    def test_scoped_tray_action_rejects_changed_epoch_or_new_window(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}

        def show(*, deadline, before_effect):
            self.assertTrue(before_effect(123))
            self.shell["enable_epoch"] = "changed"
            self.assertFalse(before_effect(123))
            self.shell["enable_epoch"] = "fixture"
            self.shell["other_windows"] = [visible("discord", 20)]
            self.assertFalse(before_effect(123))
            return False

        self.tray.side_effect = show
        with patch.object(social, "workspace_launch_matches", return_value=True):
            with self.assertRaisesRegex(social.ProviderRestoreError, "no matching window"):
                social.restore_social_apps(saved, timeout=2, workspace="Work", workspace_switch=True)
        self.tray.assert_called_once()

    def test_scoped_snap_refresh_refusal_is_a_confirmed_no_effect(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        with patch.object(social, "_snap_name", return_value="discord"), \
                patch.object(social, "_snap_refresh_active", return_value=True):
            with self.assertRaisesRegex(social.ProviderEffectNotStarted, "snap refresh did not finish"):
                social.restore_social_apps(saved, timeout=2, workspace="Work", workspace_switch=True, lifecycle=True)
        self.launch.assert_not_called()
        self.tray.assert_not_called()

    def test_scoped_fresh_capture_ambiguity_prevents_move_until_resolved(self):
        main = dict(visible("discord", 20), workspace=4, title="Discord")
        updater = dict(visible("discord", 19), workspace=4, title="Discord Updater")
        self.shell["windows"] = [main]
        reads = 0

        def read():
            nonlocal reads
            reads += 1
            if reads == 2:  # the native placement preflight, after outer selection
                self.shell["windows"] = [main, updater]
            return self.shell

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 1.2:
                self.shell["windows"] = [main]

        def move(window_id, target):
            self.assertEqual(window_id, 20)
            self.assertGreaterEqual(self.clock, 1.2)
            main.update(target)
            return {"status": "verified"}

        with patch.object(social, "capture_shell", side_effect=read), \
                patch.object(social, "workspace_launch_matches", return_value=True), \
                patch.object(social.time, "sleep", side_effect=sleep), \
                patch.object(social, "move_window_result", side_effect=move) as moved:
            restored = social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(),
                                               deadline=5, no_place=False, settle_seconds=1,
                                               notify=lambda _: None, scoped=True, launch_token="fixture")
        self.assertEqual(restored, 20)
        moved.assert_called_once()
        self.assertEqual(updater["workspace"], 4)

    def test_scoped_fresh_capture_persistent_ambiguity_never_moves_either_window(self):
        main = dict(visible("discord", 20), workspace=4, title="Discord")
        updater = dict(visible("discord", 19), workspace=4, title="Discord Updater")
        self.shell["windows"] = [main]
        reads = 0

        def read():
            nonlocal reads
            reads += 1
            if reads == 2:
                self.shell["windows"] = [main, updater]
            return self.shell

        with patch.object(social, "capture_shell", side_effect=read), \
                patch.object(social, "workspace_launch_matches", return_value=True), \
                patch.object(social, "move_window_result") as moved:
            with self.assertRaisesRegex(CommandError, "more than one window matches the scoped launch") as failed:
                social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(),
                                       deadline=2, no_place=False, settle_seconds=1,
                                       notify=lambda _: None, scoped=True, launch_token="fixture")
        self.assertNotIsInstance(failed.exception, social.PlacementPending)
        moved.assert_not_called()
        self.assertTrue(all(w["workspace"] == 4 for w in (main, updater)))

    def test_scoped_fresh_capture_reuses_the_full_candidate_policy(self):
        main = dict(visible("discord", 20), workspace=4, pid=200)
        excluded = dict(visible("discord", 21), workspace=4, pid=200)
        foreign = dict(visible("discord", 22), workspace=4, pid=220)
        rejected = dict(visible("discord", 23), workspace=4, pid=200)
        self.shell["windows"] = [main]
        reads = 0

        def read():
            nonlocal reads
            reads += 1
            if reads == 2:
                self.shell["windows"] = [main, excluded, foreign, rejected]
            return self.shell

        def move(window_id, target):
            self.assertEqual(window_id, 20)
            main.update(target)
            return {"status": "verified"}

        with patch.object(social, "capture_shell", side_effect=read), \
                patch.object(social, "workspace_launch_matches", side_effect=lambda pid, _token: pid == 200), \
                patch.object(social, "move_window_result", side_effect=move) as moved:
            restored = social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(),
                                               deadline=4, no_place=False, settle_seconds=1,
                                               notify=lambda _: None, scoped=True, launch_token="fixture",
                                               excluded_windows=frozenset({21}), accept=lambda window: window["id"] != 23)
        self.assertEqual(restored, 20)
        moved.assert_called_once()
        self.assertTrue(all(w["workspace"] == 4 for w in (excluded, foreign, rejected)))

    def test_scoped_fresh_capture_rejects_changed_pid_for_same_window_id(self):
        app = social.APP_BY_ID["discord"]
        self.shell["windows"] = [dict(visible("discord", 20), workspace=4, pid=201)]
        with patch.object(social, "move_window_result") as moved:
            self.assertFalse(social._place_social_window(app, 20, placement(), 0,
                             deadline=3, scoped=True, expected_pid=200,
                             eligible_windows=lambda shell: social.matching_windows(app, shell)))
        moved.assert_not_called()

    def test_scoped_sole_discord_updater_cannot_settle_as_main(self):
        for no_place in (False, True):
            with self.subTest(no_place=no_place):
                self.clock = 0
                updater = dict(visible("discord", 19), title="Discord Updater")
                self.shell["windows"] = [updater]
                selected = []
                with patch.object(social, "move_window_result") as moved:
                    with self.assertRaisesRegex(CommandError, "only the Discord Updater") as failed:
                        social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(),
                            deadline=3, no_place=no_place, settle_seconds=1, notify=lambda _: None,
                            on_selected=selected.append, scoped=True, reusable=frozenset({19}))
                self.assertNotIsInstance(failed.exception, social.PlacementPending)
                self.assertGreaterEqual(self.clock, 3)
                self.assertEqual(selected, [])
                moved.assert_not_called()

    def test_scoped_discord_waits_for_main_after_long_lived_updater(self):
        updater = dict(visible("discord", 19), workspace=4, title="Discord Updater")
        main = dict(visible("discord", 20), workspace=4, title="Discord")
        self.shell["windows"] = [updater]
        selected = []

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 1.6:
                self.shell["windows"] = [main]

        def move(window_id, target):
            self.assertEqual(window_id, 20)
            main.update(target)
            return {"status": "verified"}

        with patch.object(social.time, "sleep", side_effect=sleep), \
                patch.object(social, "workspace_launch_matches", return_value=True), \
                patch.object(social, "move_window_result", side_effect=move) as moved:
            restored = social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(),
                                               deadline=5, no_place=False, settle_seconds=1,
                                               notify=lambda _: None, on_selected=selected.append,
                                               scoped=True, launch_token="fixture")
        self.assertEqual(restored, 20)
        self.assertEqual(selected, [20])
        moved.assert_called_once()
        self.assertEqual(updater["workspace"], 4)

    def test_scoped_native_move_without_candidate_policy_fails_closed(self):
        self.shell["windows"] = [dict(visible("discord", 20), workspace=4)]
        with patch.object(social, "move_window_result") as moved:
            self.assertFalse(social._place_social_window(social.APP_BY_ID["discord"], 20, placement(), 0,
                                                        deadline=3, scoped=True))
        moved.assert_not_called()

    def test_scoped_ambiguity_restarts_the_continuous_verification_timer(self):
        main = visible("discord", 20)
        updater = visible("discord", 19)
        self.shell["windows"] = [main]
        selected = []

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 1.2:
                self.shell["windows"] = [main]
            elif self.clock >= .4:
                self.shell["windows"] = [main, updater]

        with patch.object(social.time, "sleep", side_effect=sleep), \
                patch.object(social, "move_window_result") as moved:
            restored = social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(),
                                               deadline=4, no_place=False, settle_seconds=1,
                                               notify=lambda _: None, on_selected=selected.append,
                                               scoped=True, reusable=frozenset({19, 20}))
        self.assertEqual(restored, 20)
        self.assertEqual(selected, [20])
        self.assertGreaterEqual(self.clock, 2.2)
        moved.assert_not_called()

    def test_scoped_ambiguity_keeps_pending_handoff_for_still_present_window(self):
        main = dict(visible("discord", 20), monitor=0)
        updater = dict(visible("discord", 19), monitor=0)
        self.shell["windows"] = [main]
        selected = []

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= .4:
                self.shell["windows"] = [main, updater]

        with patch.object(social.time, "sleep", side_effect=sleep), \
                patch.object(social, "wait_for_scoped_handoff", return_value=False), \
                patch.object(social, "move_window_result", return_value={"status": "deferred", "token": "existing",
                                                                         "handoff_owned": True}) as moved:
            with self.assertRaises(social.PlacementPending) as pending:
                social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(), deadline=2,
                                       no_place=False, settle_seconds=1, notify=lambda _: None,
                                       on_selected=selected.append, scoped=True, reusable=frozenset({19, 20}))
        self.assertEqual(pending.exception.request_id, "native-handoff:existing")
        self.assertEqual(selected, [20])
        moved.assert_called_once()

    def test_scoped_ambiguity_drops_pending_handoff_only_when_its_window_disappears(self):
        self.shell["windows"] = [dict(visible("discord", 20), monitor=0)]
        selected = []

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= .4:
                self.shell["windows"] = [dict(visible("discord", wid), monitor=0) for wid in (21, 22)]

        with patch.object(social.time, "sleep", side_effect=sleep), \
                patch.object(social, "wait_for_scoped_handoff", return_value=False), \
                patch.object(social, "move_window_result", return_value={"status": "deferred", "token": "expired",
                                                                         "handoff_owned": True}) as moved:
            with self.assertRaisesRegex(CommandError, "more than one window matches the scoped launch") as failed:
                social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(), deadline=2,
                                       no_place=False, settle_seconds=1, notify=lambda _: None,
                                       on_selected=selected.append, scoped=True, reusable=frozenset({20, 21, 22}))
        self.assertNotIsInstance(failed.exception, social.PlacementPending)
        self.assertEqual(selected, [20])
        moved.assert_called_once()

    def test_scoped_discord_waits_for_nonzero_wayland_frame_before_placement(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        zero = {"x": 0, "y": 0, "width": 0, "height": 0}
        main = dict(visible("discord", 43), workspace=0, monitor=0, client_type="wayland",
                    geometry=zero, geometry_relative=zero)
        self.launch.side_effect = lambda *_a, **_k: self.shell["windows"].append(main)

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 1 and main["workspace"] == 0:
                main.update(geometry=placement()["geometry"], geometry_relative=placement()["geometry_relative"])

        def move(window_id, target):
            self.assertEqual(window_id, 43)
            self.assertGreaterEqual(self.clock, 1)
            self.assertTrue(social._window_frame_ready(main))
            main.update(target)
            return {"status": "verified", "handoff_owned": True}

        with patch.object(social, "workspace_launch_matches", return_value=True), \
                patch.object(social.time, "sleep", side_effect=sleep), \
                patch.object(social, "move_window_result", side_effect=move) as moved:
            result = social.restore_social_apps(saved, timeout=8, workspace="Work", workspace_switch=True)
        self.assertEqual([item.native_window_id for item in result.results], [43])
        self.assertEqual((main["workspace"], main["monitor"], main["state"]), (1, 2, "maximized"))
        self.launch.assert_called_once()
        moved.assert_called_once()

    def test_invalid_frame_is_never_selected_even_when_placement_disabled(self):
        zero = {"x": 0, "y": 0, "width": 0, "height": 0}
        self.shell["windows"] = [dict(visible("discord", 43), geometry=zero, geometry_relative=zero)]
        selected = []
        with patch.object(social, "move_window_result") as moved:
            with self.assertRaisesRegex(CommandError, "no valid frame yet"):
                social._restore_window(social.APP_BY_ID["discord"], placement(), claimed=set(), deadline=2,
                                       no_place=True, settle_seconds=1, notify=lambda _: None,
                                       on_selected=selected.append, scoped=True, reusable=frozenset({43}))
            self.assertFalse(social._place_social_window(social.APP_BY_ID["discord"], 43, placement(), 0,
                                                        deadline=6, scoped=True))
        self.assertEqual(selected, [])
        moved.assert_not_called()

    def test_capture_distinguishes_windows_background_minimized_and_stopped(self):
        self.shell["windows"] = [visible(), dict(visible("discord", 2), state="minimized")]
        with patch.object(social, "running_apps", return_value={"telegram"}):
            saved = social.capture_social_apps(self.shell)
        self.assertEqual(saved["slack"]["mode"], "windowed")
        self.assertEqual(saved["slack"]["windows"][0]["workspace_name"], "Work")
        self.assertEqual(saved["discord"], {"running": True, "mode": "background", "windows": []})
        self.assertEqual(saved["telegram"]["mode"], "background")
        self.assertEqual(saved["viber"]["mode"], "stopped")

    def test_scoped_social_capture_ignores_foreign_invalid_frame_but_keeps_full_native_count(self):
        zero = {"x": 0, "y": 0, "width": 0, "height": 0}
        self.shell["workspaces"].append({"index": 4, "name": "Neighbor"})
        self.shell["windows"] = [visible("slack", 11), dict(visible("slack", 12), workspace=4),
                                 dict(visible("discord", 13), workspace=4, geometry=zero, geometry_relative=zero)]
        provider = providers.BY_NAME["social-apps"]
        captured = provider.capture(self.shell, {"include_native_ids": True}, {"native_window_ids": frozenset({11})})
        self.assertEqual([item["_native_id"] for item in captured["slack"]["windows"]], [11])
        self.assertEqual(captured["slack"]["_native_window_count"], 2)
        self.assertEqual(captured["discord"]["_native_window_count"], 1)
        self.assertEqual(captured["discord"]["windows"], [])
        self.assertEqual(captured["discord"]["mode"], "stopped")
        with self.assertRaisesRegex(ValueError, "Invalid social app window geometry: discord"):
            provider.capture(self.shell, {"include_native_ids": True}, {})
        with self.assertRaisesRegex(ValueError, "Invalid social app window geometry: discord"):
            provider.capture(self.shell, {"include_native_ids": True}, {"native_window_ids": frozenset({13})})

    def test_scoped_capture_refuses_in_scope_discord_updater_without_omitting_foreign_inventory(self):
        self.shell["workspaces"].append({"index": 4, "name": "Neighbor"})
        main = dict(visible("discord", 20), title="Discord")
        updater = dict(visible("discord", 19), title="Discord Updater", workspace=4)
        self.shell["windows"] = [main, updater]
        original = copy.deepcopy(self.shell["windows"])
        captured = social.capture_social_apps(self.shell, include_native_ids=True,
                                              native_window_ids=frozenset({20}))["discord"]
        self.assertEqual([item["_native_id"] for item in captured["windows"]], [20])
        self.assertEqual(captured["_native_window_count"], 2)
        for selected in (frozenset({19}), frozenset({19, 20})):
            with self.subTest(selected=selected), self.assertRaisesRegex(CommandError, "Discord Updater"):
                social.capture_social_apps(self.shell, include_native_ids=True, native_window_ids=selected)
        legacy = social.capture_social_apps(self.shell, include_native_ids=True)["discord"]
        self.assertEqual([item["_native_id"] for item in legacy["windows"]], [19, 20])
        self.assertEqual(legacy["_native_window_count"], 2)
        self.assertEqual(self.shell["windows"], original)

    def test_process_probe_uses_executable_not_bot_name_or_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for pid, executable in ((1, "slack"), (2, "Discord"), (3, "telegram-desktop"), (4, "python3")):
                target = root / "bin" / executable
                target.parent.mkdir(exist_ok=True)
                target.touch()
                process = root / str(pid)
                process.mkdir()
                (process / "exe").symlink_to(target)
                (process / "cmdline").write_bytes(b"viber discord-server-bot")
            self.assertEqual(REAL_RUNNING_APPS(root), {"slack", "discord", "telegram"})

    def test_unavailable_shell_is_not_misrecorded_as_everything_background(self):
        with self.assertRaises(CommandError):
            social.capture_social_apps({"available": False})

    def test_background_and_stopped_never_launch_or_place_even_if_running_now(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "background", "windows": []}
        self.shell["windows"] = [visible()]
        with patch.object(social, "move_window_result") as move:
            self.assertEqual(social.restore_social_apps(saved), 0)
        self.launch.assert_not_called()
        self.desktop.assert_not_called()
        move.assert_not_called()

    def test_legacy_snapshot_never_guesses_apps_to_launch(self):
        self.assertEqual(social.restore_social_apps(None), 0)
        self.launch.assert_not_called()

    def test_existing_correct_window_is_reused_without_moving(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [visible()]
        with patch.object(social, "move_window_result") as move:
            self.assertEqual(social.restore_social_apps(saved), 1)
            self.assertEqual(social.restore_social_apps(saved), 1)
        self.launch.assert_not_called()
        move.assert_not_called()

    def test_missing_visible_app_launches_once_and_verifies_window(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.launch.side_effect = lambda *_args: self.shell["windows"].append(visible())
        self.assertEqual(social.restore_social_apps(saved), 1)
        self.launch.assert_called_once_with(["/usr/bin/gtk-launch", "slack_slack"], "social-slack")
        self.expect.assert_called_once()
        self.cancel.assert_called_once_with("token")

    def telegram_snap_records(self, source=None):
        self.desktop.return_value = social.TELEGRAM_SNAP_LAUNCHER
        source = source or social.SNAP_DESKTOP_ROOT / "applications" / f"{self.desktop.return_value}.desktop"
        self.stack.enter_context(patch.object(social, "_desktop_source", return_value=source))
        saved = records()
        saved["telegram"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        return saved

    def test_telegram_launch_waits_for_its_snap_refresh_to_finish(self):
        saved = self.telegram_snap_records()
        active = snap_changes({"kind": "auto-refresh", "ready": False})
        complete = snap_changes()

        def launch(*_args):
            self.assertGreaterEqual(self.clock, 11)
            self.shell["windows"].append(visible("telegram-desktop"))

        self.launch.side_effect = launch
        with patch.object(social, "run", side_effect=lambda *_args, **_kw: active if self.clock < 11 else complete) as changes:
            self.assertEqual(social.restore_social_apps(saved, timeout=20), 1)
        self.assertEqual(changes.call_args.args[0], ["/usr/bin/snap", "debug", "api", "--disable-auth", "--fail",
                                                   "/v2/changes?select=in-progress&for=telegram-desktop"])
        self.launch.assert_called_once_with(["/usr/bin/gtk-launch", social.TELEGRAM_SNAP_LAUNCHER], "social-telegram")

    def test_telegram_reuses_a_process_started_independently_while_waiting(self):
        saved = self.telegram_snap_records()
        self.running.side_effect = lambda **_kwargs: {"telegram"} if self.clock >= 1 else set()
        active = snap_changes({"kind": "refresh-snap", "ready": False})

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 1.5:
                self.shell["windows"] = [visible("telegram-desktop")]

        with patch.object(social, "run", return_value=active) as changes, patch.object(
            social.time, "sleep", side_effect=sleep
        ):
            self.assertEqual(social.restore_social_apps(saved, timeout=6), 1)
        self.assertEqual(changes.call_count, 2)
        self.launch.assert_not_called()
        self.expect.assert_not_called()

    def test_telegram_reuses_a_window_that_appears_at_the_refresh_wait_limit(self):
        saved = self.telegram_snap_records()
        active = snap_changes({"kind": "multi-update", "ready": False})

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= social.SNAP_REFRESH_WAIT:
                self.shell["windows"] = [visible("telegram-desktop")]

        with patch.object(social, "run", return_value=active), patch.object(social.time, "sleep", side_effect=sleep):
            self.assertEqual(social.restore_social_apps(saved, timeout=20), 1)
        self.assertGreaterEqual(self.clock, social.SNAP_REFRESH_WAIT)
        self.launch.assert_not_called()
        self.expect.assert_not_called()

    def test_telegram_registers_an_independent_window_during_the_first_probe(self):
        saved = self.telegram_snap_records()

        def probe(*_args, **_kwargs):
            self.shell["windows"] = [visible("telegram-desktop")]
            return snap_changes()

        with patch.object(social, "run", side_effect=probe):
            self.assertEqual(social.restore_social_apps(saved, timeout=6), 1)
        self.launch.assert_not_called()
        self.expect.assert_not_called()

    def test_telegram_launch_proceeds_without_evidence_of_refresh(self):
        saved = self.telegram_snap_records()
        install = snap_changes({"kind": "install-snap", "ready": False}, {"kind": "auto-refresh", "ready": True})

        def launch(*_args):
            self.assertEqual(self.clock, 0)
            self.shell["windows"].append(visible("telegram-desktop"))

        self.launch.side_effect = launch
        with patch.object(social, "run", return_value=install) as changes:
            self.assertEqual(social.restore_social_apps(saved, timeout=6), 1)
        changes.assert_called_once()
        self.launch.assert_called_once()

    def test_telegram_activates_an_already_running_tray_process_after_refresh(self):
        saved = self.telegram_snap_records()
        self.running.return_value = {"telegram"}
        self.launch.side_effect = lambda *_args: self.shell["windows"].append(visible("telegram-desktop"))
        active = snap_changes({"kind": "refresh-snap", "ready": False})
        with patch.object(social, "run", side_effect=[active, snap_changes()]) as changes:
            self.assertEqual(social.restore_social_apps(saved, timeout=6), 1)
        self.assertEqual(changes.call_count, 2)
        self.launch.assert_called_once()

    def test_telegram_reuses_the_window_opened_while_registering_placement(self):
        saved = self.telegram_snap_records()

        def expect(*_args):
            self.shell["windows"].append(visible("telegram-desktop"))
            return "token"

        self.expect.side_effect = expect
        with patch.object(social, "run", return_value=snap_changes()):
            self.assertEqual(social.restore_social_apps(saved, timeout=6), 1)
        self.launch.assert_not_called()
        self.cancel.assert_called_once_with("token")

    def test_failed_snap_probe_preserves_confirmed_refresh_until_a_good_response(self):
        saved = self.telegram_snap_records()
        active = snap_changes({"kind": "multi-update", "ready": False})

        def launch(*_args):
            self.assertEqual(self.clock, 3)
            self.shell["windows"].append(visible("telegram-desktop"))

        self.launch.side_effect = launch
        with patch.object(social, "run", side_effect=[
            active, CommandError("snap probe timed out"), snap_changes({"kind": "auto-refresh", "ready": "false"}),
            snap_changes(),
        ]):
            self.assertEqual(social.restore_social_apps(saved, timeout=8), 1)
        self.launch.assert_called_once()

    def test_expired_telegram_launch_cancels_an_already_registered_expectation(self):
        saved = self.telegram_snap_records()

        def expect(*_args):
            self.sleep(4)
            return "token"

        self.expect.side_effect = expect
        with patch.object(social, "run", return_value=snap_changes()):
            with self.assertRaisesRegex(CommandError, "deadline elapsed before launch"):
                social.restore_social_apps(saved, timeout=4)
        self.launch.assert_not_called()
        self.cancel.assert_called_once_with("token")

    def test_local_telegram_launcher_override_does_not_query_snap(self):
        saved = self.telegram_snap_records(Path("/tmp/fixture/applications/telegram-desktop_telegram-desktop.desktop"))
        self.launch.side_effect = lambda *_args: self.shell["windows"].append(visible("telegram-desktop"))
        with patch.object(social, "run") as changes:
            self.assertEqual(social.restore_social_apps(saved, timeout=6), 1)
        changes.assert_not_called()
        self.launch.assert_called_once()

    def test_telegram_refresh_wait_is_bounded_by_restore_deadline(self):
        saved = self.telegram_snap_records()
        active = snap_changes({"kind": "auto-refresh", "ready": False})
        with patch.object(social, "run", return_value=active):
            with self.assertRaisesRegex(CommandError, "snap refresh did not finish within the launch wait budget"):
                social.restore_social_apps(saved, timeout=4)
        self.assertEqual(self.clock, 4)
        self.launch.assert_not_called()
        self.expect.assert_not_called()

    def snap_records(self, app_id, launcher):
        self.desktop.return_value = launcher
        source = social.SNAP_DESKTOP_ROOT / "applications" / f"{launcher}.desktop"
        self.stack.enter_context(patch.object(social, "_desktop_source", return_value=source))
        saved = records()
        saved[app_id] = {"running": True, "mode": "windowed", "windows": [placement()]}
        return saved

    def test_every_snap_app_waits_only_for_changes_of_its_own_snap(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam_steam",), ("steam",))
        for app_id, launcher, snap in (("slack", "slack_slack", "slack"), ("discord", "discord_discord", "discord"),
                                       ("viber", "viber_viber", "viber"), ("steam", "steam_steam", "steam")):
            with self.subTest(app=app_id):
                self.clock = 0.0
                self.shell["windows"] = []
                self.launch.reset_mock()
                saved = self.snap_records(app_id, launcher)
                self.launch.side_effect = lambda *_args, app_id=app_id: self.shell["windows"].append(
                    dict(visible(app_id, 5), title="Steam" if app_id == "steam" else ""))
                active = snap_changes({"kind": "refresh-snap", "ready": False})
                with patch.object(social, "configured_apps", return_value=(*social.APPS, steam)), patch.object(
                        social, "run", side_effect=lambda *_a, **_k: active if self.clock < 4 else snap_changes()) as changes:
                    self.assertEqual(social.restore_social_apps(saved, timeout=20), 1)
                self.assertEqual(changes.call_args.args[0][-1], f"/v2/changes?select=in-progress&for={snap}")
                self.assertEqual(self.launch.call_count, 1)

    def test_launch_is_repeated_once_when_a_refresh_starts_after_the_probe(self):
        saved = self.snap_records("slack", "slack_slack")
        probes = iter([snap_changes(), snap_changes({"kind": "auto-refresh", "ready": False}),
                       snap_changes({"kind": "auto-refresh", "ready": False}), snap_changes()])
        launches = []

        def launch(*_args, **_kwargs):
            launches.append(self.clock)
            if len(launches) == 2:
                self.shell["windows"].append(visible("slack", 5))

        self.launch.side_effect = launch
        with patch.object(social, "run", side_effect=lambda *_a, **_k: next(probes)):
            self.assertEqual(social.restore_social_apps(saved, timeout=20), 1)
        self.assertEqual(len(launches), 2)
        self.assertGreater(launches[1], launches[0])

    def test_launch_is_never_repeated_more_than_once(self):
        saved = self.snap_records("slack", "slack_slack")
        refresh = snap_changes({"kind": "auto-refresh", "ready": False})
        probes = iter([snap_changes(), refresh, snap_changes()] + [snap_changes()] * 40)
        with patch.object(social, "run", side_effect=lambda *_a, **_k: next(probes)):
            with self.assertRaises(CommandError):
                social.restore_social_apps(saved, timeout=12)
        self.assertEqual(self.launch.call_count, 2)

    def scoped_snap_launch(self, probes, *, show_window):
        saved = self.snap_records("slack", "slack_slack")
        launches = []

        def launch(*_args, **kwargs):
            launches.append(kwargs.get("workspace_launch"))
            if show_window or len(launches) == 2:
                self.shell["windows"].append(dict(visible("slack", 5), pid=4242))

        self.launch.side_effect = launch
        queue = iter(probes + [snap_changes()] * 50)
        with patch.object(social, "run", side_effect=lambda *_a, **_k: next(queue)), \
                patch.object(social, "workspace_launch_matches", return_value=True):
            result = social.restore_social_apps(saved, timeout=20, workspace="Work", workspace_switch=True)
        return result, launches

    def test_scoped_launch_with_a_visible_window_is_never_repeated(self):
        refresh = snap_changes({"kind": "auto-refresh", "ready": False})
        for probes in ([snap_changes()], [snap_changes(), refresh]):
            with self.subTest(probes=len(probes)):
                self.shell["windows"] = []
                result, launches = self.scoped_snap_launch(probes, show_window=True)
                self.assertEqual((int(result), len(launches)), (1, 1))

    def test_scoped_launch_without_a_window_is_repeated_once_after_the_refresh(self):
        refresh = snap_changes({"kind": "auto-refresh", "ready": False})
        result, launches = self.scoped_snap_launch([snap_changes(), refresh, refresh], show_window=False)
        self.assertEqual((int(result), len(launches)), (1, 2))
        self.assertEqual(launches[0], launches[1])

    def receiptless_launch(self, *, unmarked, before=(), saved_windows=1):
        """A scoped launch whose window belongs to a process without this launch's receipt."""
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()] * saved_windows}
        self.shell["windows"] = list(before)
        self.launch.side_effect = lambda *_a, **_k: self.shell["windows"].append(dict(visible("slack", 5), pid=4242))
        with patch.object(social, "workspace_launch_matches", return_value=False), \
                patch.object(social, "workspace_launch_unmarked", side_effect=lambda pid: unmarked and pid == 4242):
            return social.restore_social_apps(saved, timeout=20, workspace="Work", workspace_switch=True)

    def test_scoped_launch_takes_the_window_of_a_process_that_lost_the_receipt(self):
        result = self.receiptless_launch(unmarked=True)
        self.assertEqual([item.native_window_id for item in result.results if item.native_window_id], [5])

    def test_scoped_launch_never_takes_a_window_marked_by_another_launch(self):
        with self.assertRaises(CommandError):
            self.receiptless_launch(unmarked=False)

    def test_window_without_a_receipt_is_not_taken_when_the_app_already_had_a_window(self):
        with self.assertRaises(CommandError):
            self.receiptless_launch(unmarked=True, before=[visible("slack", 2)], saved_windows=2)

    def test_launcher_outside_snapd_never_queries_snap_even_with_a_snap_like_name(self):
        saved = self.snap_records("slack", "slack_slack")
        self.stack.enter_context(patch.object(social, "_desktop_source",
                                              return_value=Path("/usr/share/applications/slack_slack.desktop")))
        self.launch.side_effect = lambda *_args: self.shell["windows"].append(visible("slack", 5))
        with patch.object(social, "run") as changes:
            self.assertEqual(social.restore_social_apps(saved, timeout=6), 1)
        changes.assert_not_called()

    def test_steam_window_must_keep_its_recorded_title(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam",), ("steam",))
        target = dict(normal_placement(740, 650), steam_title="Alice")
        foreign = dict(visible("steam", 40), **dict(normal_placement(740, 650), workspace=4), title="Friends List")
        saved = records()
        saved["steam"] = {"running": True, "mode": "windowed", "windows": [target]}
        self.shell["windows"] = [foreign]
        with patch.object(social, "configured_apps", return_value=(*social.APPS, steam)), patch.object(
                social, "move_window_result") as moved:
            with self.assertRaisesRegex(CommandError, "no Steam window matches the saved frame"):
                social.restore_social_apps(saved, timeout=2)
        moved.assert_not_called()
        foreign["title"] = "Alice"
        self.assertTrue(social._matches_steam_frame(foreign, target))
        self.assertFalse(social._matches_steam_frame(dict(foreign, title="Bob"), dict(target, state="maximized")))

    def test_old_steam_main_marker_without_a_title_still_requires_the_main_title(self):
        target = {"steam_main": True, "state": "maximized"}
        self.assertTrue(social._matches_steam_frame({"title": "Steam"}, target))
        self.assertFalse(social._matches_steam_frame({"title": "Friends List"}, target))

    def test_steam_capture_records_each_window_title(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam",), ("steam",))
        self.shell["windows"] = [dict(visible("steam", 1), title="Steam"), dict(visible("steam", 2), title="Alice")]
        with patch.object(social, "configured_apps", return_value=(*social.APPS, steam)):
            saved = social.capture_social_apps(self.shell)
        self.assertEqual([(item.get("steam_main"), item["steam_title"]) for item in saved["steam"]["windows"]],
                         [(True, "Steam"), (None, "Alice")])

    def test_steam_update_window_is_told_by_its_exact_process_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for pid, arguments in ((7, ["/x/steamrt64/steam", "-child-update-ui", "-child-update-ui-socket", "8"]),
                                   (8, ["/x/steamrt64/steamwebhelper", "-lang=en_US"]),
                                   (9, ["/x/steamrt64/steam", "-child-update-ui-socket", "8"])):
                (root / str(pid)).mkdir()
                (root / str(pid) / "cmdline").write_bytes("\0".join(arguments).encode() + b"\0")
            self.assertTrue(social._steam_updater({"pid": 7}, root))
            self.assertFalse(social._steam_updater({"pid": 8}, root))
            self.assertFalse(social._steam_updater({"pid": 9}, root))
            for pid in (10, None, "7", True, 0):
                self.assertFalse(social._steam_updater({"pid": pid}, root))

    def test_steam_game_window_is_told_by_its_executable(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam_steam",), ("steam", "steamwebhelper"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for pid, executable in ((7, "steamrt64/steamwebhelper"), (8, "proton/wine64-preloader"),
                                    (9, "steamrt64/steam")):
                program = root / "bin" / executable
                program.parent.mkdir(parents=True, exist_ok=True)
                program.touch()
                (root / str(pid)).mkdir()
                (root / str(pid) / "exe").symlink_to(program)
            self.assertFalse(STEAM_GAME(steam, {"pid": 7}, root))
            self.assertTrue(STEAM_GAME(steam, {"pid": 8}, root))
            self.assertFalse(STEAM_GAME(steam, {"pid": 9}, root))
            for pid in (10, None, "8", True, 0):
                self.assertFalse(STEAM_GAME(steam, {"pid": pid}, root))
            unnamed = social.App("steam", "Steam", ("steam",), ("steam_steam",), ())
            self.assertFalse(STEAM_GAME(unnamed, {"pid": 8}, root))

    def test_a_game_that_steam_started_is_not_a_steam_window(self):
        steam = social.App("steam", "Steam", ("steam", "steam_steam"), ("steam_steam",), ("steam", "steamwebhelper"))
        slack = social.App("slack", "Slack", ("slack",), ("slack_slack",), ("slack",))
        client = dict(visible("steam_steam", 18), title="Steam")
        game = dict(visible("steam_steam", 38), title="[Example Game]  ", state="fullscreen")
        chat = visible("slack", 40)
        with patch.object(social, "_steam_game", side_effect=lambda _app, window: window["id"] == 38) as told:
            self.assertEqual(social.matching_windows(steam, {"windows": [game, client, chat]}), [client])
            self.assertEqual(social.matching_windows(slack, {"windows": [game, client, chat]}), [chat])
        self.assertEqual({call.args[1]["id"] for call in told.call_args_list}, {18, 38})

    def test_steam_update_window_never_stands_in_for_the_main_window(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam",), ("steam",))
        saved = records()
        saved["steam"] = {"running": True, "mode": "windowed",
                          "windows": [dict(placement(), steam_main=True, steam_title="Steam")]}
        updater = dict(visible("steam", 166), workspace=4, title="Steam")
        main = dict(visible("steam", 170), workspace=4, title="Steam")
        self.desktop.return_value = "steam"
        self.launch.side_effect = lambda *_args: self.shell["windows"].append(updater)

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 9 and updater in self.shell["windows"]:
                self.shell["windows"] = [main]  # The update is installed; the client opens its window.

        def move(window_id, target):
            next(item for item in self.shell["windows"] if item["id"] == window_id).update(target)
            return {"status": "verified", "handoff_owned": True}

        with patch.object(social, "configured_apps", return_value=(*social.APPS, steam)), patch.object(
            social, "_steam_updater", side_effect=lambda window: window["id"] == 166
        ), patch.object(social.time, "sleep", side_effect=sleep), patch.object(
            social, "move_window_result", side_effect=move
        ) as moved:
            outcome = social.restore_social_apps(saved, timeout=20)
        self.assertEqual(outcome, 1)
        self.assertEqual([item.native_window_id for item in outcome.results], [170])
        self.assertEqual([call.args[0] for call in moved.call_args_list], [170])
        self.assertEqual(updater["workspace"], 4)

    def test_scoped_capture_refuses_while_steam_installs_an_update(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam",), ("steam",))
        self.shell["windows"] = [dict(visible("steam", 19), title="Steam")]
        with patch.object(social, "configured_apps", return_value=(*social.APPS, steam)), patch.object(
                social, "_steam_updater", side_effect=lambda window: window["id"] == 19):
            with self.assertRaisesRegex(CommandError, "Steam is installing an update"):
                social.capture_social_apps(self.shell, include_native_ids=True, native_window_ids=frozenset({19}))
            self.shell["windows"][0]["id"] = 20
            saved = social.capture_social_apps(self.shell, include_native_ids=True,
                                               native_window_ids=frozenset({20}))["steam"]
        self.assertEqual([(item["_native_id"], item.get("steam_main")) for item in saved["windows"]], [(20, True)])

    def test_wrong_workspace_submits_only_saved_destination(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [dict(visible(), workspace=3, monitor=0)]
        def move(_window_id, target):
            self.shell["windows"][0].update(target)
            return {"status": "verified", "handoff_owned": True}
        with patch.object(social, "move_window_result", side_effect=move) as moved:
            self.assertEqual(social.restore_social_apps(saved), 1)
        self.assertEqual([call.args[1]["workspace"] for call in moved.call_args_list], [1])
        self.launch.assert_not_called()


    def test_maximized_work_area_ignores_stale_saved_rectangle(self):
        target = placement()
        window = visible()
        area = {"x": 1920, "y": 30, "width": 1920, "height": 1050}
        window["monitor_work_area"] = area
        self.assertFalse(social._placement_matches(window, target))
        window["geometry"] = area
        self.assertTrue(social._placement_matches(window, target))

    def test_slow_native_read_cannot_submit_after_app_deadline(self):
        self.shell["windows"] = [dict(visible("viber", 25), monitor=0)]
        def read():
            self.clock = 8
            return self.shell
        with patch.object(social, "capture_shell", side_effect=read), patch.object(social, "move_window_result") as move:
            with self.assertRaisesRegex(CommandError, "deadline elapsed before submission"):
                social._place_social_window(social.APP_BY_ID["viber"], 25, placement(), 0, deadline=7)
        move.assert_not_called()

    def test_latest_native_state_avoids_repeating_completed_placement(self):
        self.shell["windows"] = [visible("viber", 25)]
        with patch.object(social, "move_window_result") as move:
            self.assertFalse(social._place_social_window(
                social.APP_BY_ID["viber"], 25, placement(), 0, deadline=7))
        move.assert_not_called()

    def test_launch_expectation_final_destination_completes_staging(self):
        saved = records()
        saved["viber"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        window = dict(visible("viber", 25), monitor=0)
        self.shell["windows"] = [window]
        def move(_window_id, target):
            window.update(target, state="normal")
            return {"placed": False, "status": "applied", "token": "owned", "handoff_owned": True}
        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= .3:
                window.update(placement())
        with patch.object(social, "move_window_result", side_effect=move) as moved, patch.object(
            social.time, "sleep", side_effect=sleep,
        ):
            self.assertEqual(social.restore_social_apps(saved, timeout=5), 1)
        moved.assert_called_once()
        self.assertGreaterEqual(self.clock, 1.3)

    def test_discord_splash_is_replaced_by_main_window_without_relaunch(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        splash = dict(visible("discord", 19), workspace=4, state="normal")
        main = dict(visible("discord", 20), workspace=4)
        self.launch.side_effect = lambda *_args: self.shell["windows"].append(splash)
        def sleep(seconds):
            self.sleep(seconds)
            # The updater has a NORMAL GNOME window, but cannot be maximized.
            # It goes away before the real main window appears.
            if self.clock >= .8:
                self.shell["windows"] = [main]
            elif self.clock >= .4:
                self.shell["windows"] = []
        def move(window_id, target):
            if window_id == 20:
                main.update(target)
            return {"status": "verified", "handoff_owned": True}
        messages = []
        with patch.object(social.time, "sleep", side_effect=sleep), patch.object(
            social, "move_window_result", side_effect=move
        ):
            self.assertEqual(social.restore_social_apps(saved, timeout=8,
                reporter=lambda *event: messages.append(event)), 1)
        self.assertEqual(main["workspace"], 1)
        self.assertTrue(any("replacement" in event[1] for event in messages))
        self.assertLess(self.clock, 8)
        self.launch.assert_called_once()
        self.cancel.assert_called_once_with("token")

    def test_newly_launched_splash_cannot_report_ready_before_main_window(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        splash = visible("discord", 19)
        main = dict(visible("discord", 20), workspace=4)
        self.launch.side_effect = lambda *_args: self.shell["windows"].append(splash)
        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 1.6:
                self.shell["windows"] = [main]
        def move(_window_id, target):
            self.shell["windows"][0].update(target)
            return {"status": "verified", "handoff_owned": True}
        with patch.object(social.time, "sleep", side_effect=sleep), patch.object(
            social, "move_window_result", side_effect=move
        ):
            self.assertEqual(social.restore_social_apps(saved, timeout=8), 1)
        self.assertEqual(self.shell["windows"][0]["id"], 20)
        self.assertEqual(main["workspace"], 1)

    def test_disappeared_window_times_out_with_useful_error(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [visible("discord", 19)]
        def sleep(seconds):
            self.sleep(seconds)
            self.shell["windows"] = []
        with patch.object(social.time, "sleep", side_effect=sleep):
            with self.assertRaisesRegex(CommandError, "window 19 disappeared.*replacement"):
                social.restore_social_apps(saved, timeout=2)
        self.launch.assert_not_called()

    def test_window_replacement_during_move_is_reacquired(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [dict(visible("discord", 19), workspace=4)]
        def move(window_id, target):
            if window_id == 19:
                self.shell["windows"] = [dict(visible("discord", 20), workspace=4)]
                return {"placed": False, "status": "not-found"}
            self.shell["windows"][0].update(target)
            return {"status": "verified", "handoff_owned": True}
        with patch.object(social, "move_window_result", side_effect=move):
            self.assertEqual(social.restore_social_apps(saved, timeout=4), 1)
        self.assertEqual(self.shell["windows"][0]["id"], 20)
        self.assertEqual(self.shell["windows"][0]["workspace"], 1)
        self.launch.assert_not_called()

    def test_living_window_placement_rejection_remains_failed(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [dict(visible("discord", 20), workspace=4)]
        with patch.object(social, "move_window_result", return_value={
                "placed": False, "status": "failed", "message": "the requested display is unavailable"}):
            with self.assertRaisesRegex(CommandError, "GNOME rejected the final saved placement.*display is unavailable"):
                social.restore_social_apps(saved)

    def test_steam_waits_for_saved_chat_and_leaves_earlier_windows_alone(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam",), ("steam",))
        main = dict(visible("steam", 36), title="Steam", state="normal", workspace=4)
        offer = dict(visible("steam", 37), **normal_placement(706, 830))
        offer["workspace"] = 4
        chat = dict(visible("steam", 38), **normal_placement(740, 650))
        chat["workspace"] = 4
        friends = dict(visible("steam", 39), **normal_placement(300, 650))
        friends["workspace"] = 4
        saved = records()
        saved["steam"] = {"running": True, "mode": "windowed",
                          "windows": [placement(), normal_placement(740, 650)]}
        self.desktop.return_value = "steam"
        self.launch.side_effect = lambda *_args: self.shell["windows"].extend([main, offer, friends])

        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= 4 and chat not in self.shell["windows"]:
                self.shell["windows"].append(chat)

        def move(window_id, target):
            window = next(item for item in self.shell["windows"] if item["id"] == window_id)
            window.update(target)
            return {"status": "verified", "handoff_owned": True}

        with patch.object(social, "configured_apps", return_value=(*social.APPS, steam)), patch.object(
            social.time, "sleep", side_effect=sleep
        ), patch.object(social, "move_window_result", side_effect=move) as moved:
            outcome = social.restore_social_apps(saved, timeout=20)
        self.assertEqual(outcome, 2)
        self.assertEqual([item.native_window_id for item in outcome.results], [36, 38])
        self.assertEqual([call.args[0] for call in moved.call_args_list], [36, 38])
        self.assertEqual(offer["workspace"], 4)
        self.assertEqual(friends["workspace"], 4)
        self.expect.assert_not_called()
        self.launch.assert_called_once()

    def test_steam_leaves_ambiguous_same_size_windows_unmoved(self):
        steam = social.App("steam", "Steam", ("steam",), ("steam",), ("steam",))
        target = normal_placement(740, 650)
        saved = records()
        saved["steam"] = {"running": True, "mode": "windowed", "windows": [target]}
        self.shell["windows"] = [dict(visible("steam", window_id), **target) for window_id in (37, 38)]
        for window in self.shell["windows"]:
            window["workspace"] = 4
        with patch.object(social, "configured_apps", return_value=(*social.APPS, steam)), patch.object(
            social, "move_window_result"
        ) as moved:
            with self.assertRaisesRegex(CommandError, "more than one Steam window matches the saved frame"):
                social.restore_social_apps(saved, timeout=2)
        moved.assert_not_called()
        self.launch.assert_not_called()

    def test_steam_candidate_must_remain_unique_before_move(self):
        target = normal_placement(740, 650)
        steam = social.App("steam", "Steam", ("steam",), ("steam",), ("steam",))
        self.shell["windows"] = [dict(visible("steam", 13), **normal_placement(740, 651))]
        self.shell["windows"][0]["workspace"] = 4
        later = dict(self.shell["windows"][0], id=14)
        def sleep(seconds):
            self.sleep(seconds)
            if self.clock >= .4 and len(self.shell["windows"]) == 1:
                self.shell["windows"].append(later)
        with patch.object(social.time, "sleep", side_effect=sleep), patch.object(social, "move_window_result") as moved:
            with self.assertRaisesRegex(CommandError, "more than one Steam window"):
                social._restore_window(steam, target, claimed=set(), deadline=self.clock + 2,
                                       no_place=False, settle_seconds=1, notify=lambda _s: None)
        moved.assert_not_called()
        self.assertTrue(social._matches_steam_frame(
            {"title": "Steam", "state": "normal"}, {"steam_main": True, "state": "maximized"}))

    def test_replacement_never_steals_an_already_claimed_window(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement(), placement()]}
        self.shell["windows"] = [visible("discord", 18), dict(visible("discord", 19), workspace=4)]
        def move(window_id, target):
            if window_id == 19:
                self.shell["windows"] = [self.shell["windows"][0], dict(visible("discord", 20), workspace=4)]
                return {"placed": False, "status": "not-found"}
            self.shell["windows"][1].update(target)
            return {"status": "verified", "handoff_owned": True}
        with patch.object(social, "move_window_result", side_effect=move):
            self.assertEqual(social.restore_social_apps(saved, timeout=5), 2)
        self.assertEqual([item["id"] for item in self.shell["windows"]], [18, 20])
        self.assertTrue(all(item["workspace"] == 1 for item in self.shell["windows"]))
        self.launch.assert_not_called()

    def test_wrong_placement_timeout_reports_expected_and_observed_state(self):
        saved = records()
        saved["discord"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [dict(visible("discord", 20), workspace=4)]
        with patch.object(social, "move_window_result", return_value={"status": "deferred", "token": "owned", "handoff_owned": True}):
            with self.assertRaisesRegex(CommandError, "expected workspace Work.*observed workspace 4"):
                social.restore_social_apps(saved, timeout=2)

    def test_launch_failure_does_not_skip_other_apps_and_remains_failed(self):
        saved = records()
        for app in ("slack", "discord"):
            saved[app] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.shell["windows"] = [visible("discord", 2)]
        self.launch.side_effect = CommandError("not installed")
        messages = []
        with self.assertRaisesRegex(CommandError, "not installed"):
            social.restore_social_apps(saved, reporter=lambda *args: messages.append(args))
        self.assertTrue(any("Discord: restored" in event[1] for event in messages))
        self.assertEqual(messages[-1][0], "failed")

    def test_missing_display_fails_before_launch_instead_of_using_another(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        with patch("workspace_state.desktop.remap_monitor", side_effect=CommandError("display missing")):
            with self.assertRaisesRegex(CommandError, "display missing"):
                social.restore_social_apps(saved)
        self.launch.assert_not_called()

    def test_dry_run_does_not_launch_or_place(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        self.assertEqual(social.restore_social_apps(saved, dry_run=True), 1)
        self.launch.assert_not_called()
        self.expect.assert_not_called()

    def test_inconsistent_background_record_is_rejected(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "background", "windows": [placement()]}
        with self.assertRaises(ValueError):
            storage.validate({"sessions": [], "social_apps": saved})

    def test_terminal_autosave_retains_social_checkpoint(self):
        saved = records()
        previous = {"sessions": [], "social_apps": saved}
        with patch.object(cli, "load", return_value=previous), patch.object(cli, "capture", return_value={"sessions": []}), patch.object(
            cli, "_terminal_problems", return_value=[]
        ), patch.object(cli, "state_lock") as lock, patch.object(cli, "save") as save:
            cli._autosave_from_tmux()
        self.assertEqual(save.call_args.args[0]["social_apps"], saved)

    def trilium_records(self, windows=2):
        saved = records()
        saved["trilium"] = {"running": True, "mode": "windowed", "windows": [placement() for _ in range(windows)]}
        return saved

    def test_trilium_is_a_default_app_that_old_recipes_need_not_mention(self):
        by_id = {app.id: app for app in social.configured_apps()}
        self.assertTrue(by_id["trilium"].independent_windows)
        self.assertEqual((by_id["trilium"].aliases, by_id["trilium"].desktop_ids), (("trilium",), ("trilium",)))
        social.validate_social_apps(records())
        social.validate_social_apps(self.trilium_records())
        window = dict(visible("trilium", 4), wm_class="trilium")
        self.assertEqual([item["id"] for item in social.matching_windows(by_id["trilium"], {"windows": [window]})], [4])

    def trilium_launcher(self, notebooks):
        """Launches that open one window each, as a process of that notebook."""
        self.notebooks = {}
        launches = []

        def launch(command, purpose, **kwargs):
            launches.append((command, kwargs))
            number = len(launches)
            self.notebooks[8000 + number] = notebooks[number - 1]
            self.shell["windows"].append(dict(visible("trilium", 10 + number), pid=8000 + number))

        self.launch.side_effect = launch
        self.desktop.return_value = "trilium"
        self.stack.enter_context(patch.object(social, "trilium_notebook", side_effect=self.notebooks.get))
        return launches

    def test_windows_of_one_notebook_start_one_after_another_and_the_second_asks_for_a_new_window(self):
        launches = self.trilium_launcher(["/a", "/b", "/a"])
        saved = self.trilium_records(3)
        for window, notebook in zip(saved["trilium"]["windows"], ("/a", "/b", "/a")):
            window["trilium_dir"] = notebook
        wrapper = str(social.trilium_wrapper())
        result = social.restore_social_apps(saved, timeout=20, workspace="Work", workspace_switch=True)
        self.assertEqual(int(result), 3)
        self.assertEqual([item[0] for item in launches], [[wrapper, "/a"], [wrapper, "/b"], [wrapper, "/a"]])
        flags = [item[1].get("environment", {}).get("TRILIUM_ELECTRON_FLAGS") for item in launches]
        self.assertEqual(flags, [None, None, "--ozone-platform=wayland --new-window"])
        self.assertTrue(all(item[1].get("graceful") for item in launches))

    def test_a_new_window_is_taken_once_its_process_opens_the_saved_notebook(self):
        launches = self.trilium_launcher(["/a"])
        saved = self.trilium_records(1)
        saved["trilium"]["windows"][0]["trilium_dir"] = "/a"
        answers = iter([None, None])
        seen = []

        def notebook(pid):
            seen.append(pid)
            return next(answers, self.notebooks.get(pid))

        with patch.object(social, "trilium_notebook", side_effect=notebook):
            result = social.restore_social_apps(saved, timeout=20, workspace="Work", workspace_switch=True)
        self.assertEqual((int(result), len(launches)), (1, 1))
        self.assertGreaterEqual(seen.count(8001), 2)

    def test_an_existing_window_is_never_taken_or_moved_for_a_new_launch(self):
        self.shell["windows"] = [dict(visible("trilium", 2), pid=7000, workspace=3)]
        launches = self.trilium_launcher(["/a"])
        self.notebooks[7000] = "/a"
        saved = self.trilium_records(1)
        saved["trilium"]["windows"][0]["trilium_dir"] = "/a"
        with patch.object(social, "move_window_result") as moved:
            result = social.restore_social_apps(saved, timeout=20, workspace="Work", workspace_switch=True)
        self.assertEqual([item.native_window_id for item in result.results], [11])
        moved.assert_not_called()
        self.assertEqual(launches[0][1]["environment"]["TRILIUM_ELECTRON_FLAGS"],
                         "--ozone-platform=wayland --new-window")

    def test_trilium_without_a_notebook_is_skipped_quietly_when_one_already_runs(self):
        self.shell["windows"] = [dict(visible("trilium", 2), pid=7000, workspace=3)]
        launches = self.trilium_launcher([])
        self.notebooks[7000] = None
        progress = []
        result = social.restore_social_apps(self.trilium_records(1), timeout=20, workspace="Work",
                                            workspace_switch=True, reporter=lambda *a: progress.append(a))
        self.assertEqual((int(result), launches), (0, []))
        self.assertTrue(any("already running" in item[1] for item in progress))

    def test_lifecycle_trilium_without_notebook_reports_no_effect(self):
        self.shell["windows"] = [dict(visible("trilium", 2), pid=7000, workspace=3)]
        launches = self.trilium_launcher([])
        self.notebooks[7000] = None
        with self.assertRaisesRegex(social.ProviderEffectNotStarted, "already running"):
            social.restore_social_apps(self.trilium_records(1), timeout=20, workspace="Work",
                                       workspace_switch=True, lifecycle=True)
        self.assertEqual(launches, [])

    def test_trilium_without_a_notebook_starts_the_plain_launcher_when_none_runs(self):
        launches = self.trilium_launcher([None])
        social.restore_social_apps(self.trilium_records(1), timeout=20, workspace="Work", workspace_switch=True)
        self.assertEqual(launches[0][0], ["/usr/bin/gtk-launch", "trilium"])

    def test_a_window_that_never_appears_fails_only_its_item(self):
        launches = self.trilium_launcher(["/a"])
        self.launch.side_effect = lambda *a, **k: launches.append(a)
        with self.assertRaises(social.ProviderRestoreError):
            social.restore_social_apps(self.trilium_records(1), timeout=3, workspace="Work", workspace_switch=True)

    def test_trilium_login_restores_each_window_and_never_takes_one_of_another_workspace(self):
        self.shell["windows"] = [dict(visible("trilium", 20), pid=6000, workspace=3)]
        launches = self.trilium_launcher(["/a"])
        self.notebooks[6000] = "/b"
        saved = self.trilium_records(1)
        saved["trilium"]["windows"][0]["trilium_dir"] = "/a"
        self.assertEqual(int(social.restore_social_apps(saved, timeout=20)), 1)
        self.assertEqual(len(launches), 1)
        self.assertEqual([window["id"] for window in self.shell["windows"] if window["workspace"] == 3], [20])

    def test_a_failed_trilium_launch_only_degrades_its_item(self):
        self.desktop.return_value = "trilium"
        self.launch.side_effect = CommandError("no launcher")
        with self.assertRaises(social.ProviderRestoreError):
            social.restore_social_apps(self.trilium_records(1), timeout=3)

    def test_a_window_of_another_workspace_is_no_obstacle_to_the_scoped_launch(self):
        self.shell["windows"] = [dict(visible("trilium", 30), pid=7000, workspace=3)]
        self.trilium_launcher(["/a"])
        self.notebooks[7000] = "/b"
        saved = self.trilium_records(1)
        saved["trilium"]["windows"][0]["trilium_dir"] = "/a"
        result = social.restore_social_apps(saved, timeout=20, workspace="Work", workspace_switch=True)
        self.assertEqual([item.native_window_id for item in result.results], [11])
        # Another app with a window elsewhere still has no independent launch.
        self.shell["windows"] = [dict(visible("slack", 32), pid=7002, workspace=3)]
        other = records()
        other["slack"] = {"running": True, "mode": "windowed", "windows": [placement()]}
        with self.assertRaisesRegex(CommandError, "no independent launch"):
            social.restore_social_apps(other, timeout=5, workspace="Work", workspace_switch=True)


class TriliumNotebookTests(unittest.TestCase):
    """Which notebook a Trilium process works on, from a synthetic /proc."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.process = self.root / "4242"
        (self.process / "fd").mkdir(parents=True)

    def open_file(self, number, target):
        (self.process / "fd" / str(number)).symlink_to(target)

    def environment(self, *values):
        (self.process / "environ").write_bytes(b"\0".join(value.encode() for value in values) + b"\0")

    def test_the_open_database_names_the_notebook_when_the_environment_is_overwritten(self):
        # Chromium writes its process title over the environment area.
        self.environment("electron --type=browser" + " " * 64)
        self.open_file(3, "/notes/thesis/.trilium/data/document.db-wal")
        self.open_file(4, "/notes/thesis/.trilium/data/document.db")
        self.open_file(5, "/notes/thesis/.trilium/data/log/trilium.log")
        self.assertEqual(social.trilium_notebook(4242, self.root), "/notes/thesis")

    def test_databases_of_two_notebooks_name_none(self):
        self.open_file(3, "/notes/a/.trilium/data/document.db")
        self.open_file(4, "/notes/b/.trilium/data/document.db")
        self.environment("TRILIUM_DATA_DIR=/notes/a/.trilium/data")
        self.assertIsNone(social.trilium_notebook(4242, self.root))

    def test_without_an_open_database_the_environment_still_names_it(self):
        self.open_file(3, "/notes/a/.trilium/data/document.db (deleted)")
        self.environment("HOME=/home/user", "TRILIUM_DATA_DIR=/notes/a/.trilium/data")
        self.assertEqual(social.trilium_notebook(4242, self.root), "/notes/a")

    def test_a_default_profile_names_no_notebook(self):
        self.open_file(3, "/home/user/.local/share/trilium-data/document.db")
        self.environment("HOME=/home/user")
        self.assertIsNone(social.trilium_notebook(4242, self.root))

    def test_a_missing_process_names_no_notebook(self):
        self.assertIsNone(social.trilium_notebook(999, self.root))

class LaunchReceiptTests(unittest.TestCase):
    def spawn(self, **extra):
        env = {key: value for key, value in os.environ.items() if key != util.WORKSPACE_LAUNCH_ENV}
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env={**env, **extra})
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child.pid

    def test_only_a_readable_process_without_any_receipt_is_unmarked(self):
        token = "0123456789abcdef0123456789abcdef"
        plain = self.spawn()
        marked = self.spawn(**{util.WORKSPACE_LAUNCH_ENV: token})
        self.assertTrue(util.workspace_launch_unmarked(plain))
        self.assertFalse(util.workspace_launch_unmarked(marked))
        self.assertTrue(util.workspace_launch_matches(marked, token))
        self.assertFalse(util.workspace_launch_matches(plain, token))
        for pid in (1, 0, -1, None, "123"):
            self.assertFalse(util.workspace_launch_unmarked(pid))
