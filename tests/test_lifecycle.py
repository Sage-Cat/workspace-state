from __future__ import annotations

import io
import json
import os
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fake_desktop import GAMES, MAIN, STUDY
from lifecycle_fixture import LifecycleMixin
from workspace_state import cli, desktop, lifecycle, login_status, steps
from workspace_state.lifecycle_store import StateError
from workspace_state.util import CommandError


class ApplyTests(LifecycleMixin, unittest.TestCase):
    def test_a_switch_saves_and_closes_one_workspace_and_opens_another(self):
        self.show(1, "viber", GAMES)
        self.open_session(games="active")
        self.store.leave(["games"])
        self.shell["windows"] = []
        self.show(7, "slack", STUDY)
        self.open_session(main="active", study="active")
        self.edit(self.shell, remove=[GAMES], order=[MAIN, STUDY, GAMES])
        self.starts["viber"] = [(8, {"workspace": GAMES})]

        report = self.controller.apply(self.config.profiles["play"], "play")

        self.assertEqual(("ready", "Finished", "play"), (report["state"], report["message"], report["profile"]))
        self.assertEqual({"main": "Background", "study": "Parked", "games": "Open"},
                         {row["id"]: row["message"] for row in report["rows"]})
        self.assertEqual([7], self.closed)
        self.assertEqual([(8, GAMES)], self.moves)
        self.assertEqual({"slack": 1}, self.saved(self.study))
        self.assertEqual([MAIN, GAMES], self.names())
        self.assertEqual({"main": "background", "games": "active"},
                         {key: item.state for key, item in self.store.opened().items()})
        self.assertEqual("play", self.controller.list()["current_profile"])

    def test_a_missing_window_is_one_yellow_line_and_the_workspace_still_opens(self):
        self.show(7, "slack")
        self.show(8, "viber")
        self.open_session(study="active")
        self.new_login()
        self.store.clear_opened()
        self.starts["viber"] = [(9, {})]
        report = self.controller.apply({"study": "active"})
        row = self.row(report, self.study)
        self.assertEqual(("degraded", "Open", ["Slack did not open"], 2, 2),
                         (row["state"], row["message"], row["notes"], row["current"], row["total"]))
        self.assertEqual("degraded", report["state"])
        self.assertEqual("active", self.store.opened()["study"].state)

    def test_each_window_is_announced_with_its_key_and_workspace(self):
        self.show(7, "slack")
        self.open_session(study="active")
        self.store.clear_opened()
        self.controller.apply({"study": "active"})
        self.assertEqual([[("study/slack:1", STUDY)]],
                         [[(item["key"], item["workspace"]) for item in windows] for windows in self.announcements])

    def test_an_app_starts_with_the_weight_of_its_workspace(self):
        self.show(7, "slack")
        self.open_session(study="active")
        self.new_login()
        self.store.clear_opened()
        self.starts["slack"] = [(9, {})]
        self.controller.apply({"study": "background"})
        self.assertEqual([20], self.weights_at_start)
        windows, _ = self.weights[-1]
        self.assertEqual([(1009, 20)], windows)

    def test_a_change_between_active_and_background_touches_no_window(self):
        self.show(7, "slack")
        self.open_session(study="active")
        report = self.controller.apply({"study": "background"})
        self.assertEqual(("ready", "Background"), (report["state"], self.row(report, self.study)["message"]))
        self.assertEqual(([], [], []), (self.closed, self.moves, self.launched))
        self.assertEqual("background", self.store.opened()["study"].state)
        self.assertEqual([(1007, 20)], self.weights[-1][0])

    def test_the_other_open_workspaces_keep_their_windows(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        self.store.leave(["study"])
        self.edit(self.shell, order=[MAIN, STUDY, GAMES])
        self.shell["windows"] = []
        self.show(8, "slack", MAIN)
        self.open_session(main="active")
        report = self.controller.apply({"study": "active"})
        self.assertEqual(["Slack is already open on Main"], self.row(report, self.study)["notes"])
        self.assertEqual([], self.moves)

    def test_the_last_choice_counts_when_a_switch_waits_for_another(self):
        self.open_session(main="active")
        started, go = threading.Event(), threading.Event()
        run = self.controller._run

        def slow(*arguments, **options):
            started.set()
            go.wait(5)
            run(*arguments, **options)

        answers = {}
        with patch.object(self.controller, "_run", side_effect=slow):
            first = threading.Thread(target=lambda: answers.update(first=self.controller.apply({"study": "active"})))
            first.start()
            started.wait(5)
            second = threading.Thread(target=lambda: answers.update(second=self.controller.apply({"games": "active"})))
            second.start()
            while self.store.read(self.games)["desired"] != "active":
                pass
            go.set()
            first.join(5)
            second.join(5)
        self.assertEqual({"main", "study", "games"}, set(self.store.opened()))
        self.assertEqual({"ready"}, {answer["state"] for answer in answers.values()})

    def test_a_choice_that_the_running_switch_applies_too_gets_its_result(self):
        self.show(7, "slack")
        self.open_session(study="active")
        self.new_login()
        self.store.clear_opened()
        started, go, run = threading.Event(), threading.Event(), self.controller._run

        def slow(*arguments, **options):
            started.set()
            go.wait(5)
            run(*arguments, **options)

        answers, clock = {}, (f"2030-01-01T00:00:{second:02}+00:00" for second in range(60))
        with patch.object(self.controller, "_run", side_effect=slow), \
                patch.object(login_status, "_now", side_effect=lambda: next(clock)):
            first = threading.Thread(target=lambda: self.controller.apply({"study": "active"}))
            first.start()
            started.wait(5)
            revision = self.store.read(self.study)["revision"]
            second = threading.Thread(target=lambda: answers.update(self.controller.apply({"study": "active"})))
            second.start()
            while self.store.read(self.study)["revision"] == revision:
                pass
            go.set()
            first.join(5)
            second.join(5)
        self.assertEqual(["Slack did not open"], self.row(answers, self.study)["notes"])

    def test_a_choice_that_is_already_applied_changes_nothing(self):
        self.show(7, "slack")
        self.open_session(study="active")
        report = self.controller.apply({"study": "active"})
        self.assertEqual(("ready", []), (report["state"], report["rows"]))
        self.assertEqual([], self.launched)

    def test_an_app_that_left_a_workspace_opens_on_the_newest_one(self):
        self.show(7, "discord", STUDY)
        self.open_session(study="active")
        self.store.leave(["study"])
        with patch("workspace_state.lifecycle_save.snapshot_time", return_value="2030-01-01T00:00:00+00:00"):
            self.shell["windows"] = []
            self.show(8, "discord", GAMES)
            self.open_session(games="active")
        self.new_login()
        self.store.clear_opened()
        self.starts["discord"] = [(9, {})]
        report = self.controller.apply({"study": "active", "games": "active"})
        self.assertEqual("ready", report["state"])
        self.assertEqual([(9, GAMES)], self.moves)

    def test_an_app_with_windows_on_two_workspaces_opens_on_both_after_a_power_off_during_a_login(self):
        self.show(7, "viber", STUDY)
        self.show(8, "viber", GAMES)
        self.open_session(study="active", games="active")
        self.store.join(self.study, "opening", {})
        with patch("workspace_state.lifecycle_save.snapshot_time", return_value="2030-01-01T00:00:00+00:00"):
            self.assertIsNone(self.controller.checkpoint(final=True)["error"])
        self.new_login()
        self.store.clear_opened()
        self.starts["viber"] = [(9, {}), (10, {})]
        report = self.controller.apply({"study": "active", "games": "active"})
        self.assertEqual("ready", report["state"])
        self.assertEqual([STUDY, GAMES], sorted((name for _, name in self.moves), key=[STUDY, GAMES].index))

    def test_the_other_windows_of_a_workspace_that_an_app_left_keep_their_records(self):
        self.show(7, "discord", STUDY)
        self.show(6, "viber", STUDY)
        self.open_session(study="active")
        self.store.leave(["study"])
        with patch("workspace_state.lifecycle_save.snapshot_time", return_value="2030-01-01T00:00:00+00:00"):
            self.shell["windows"] = []
            self.show(8, "discord", GAMES)
            self.open_session(games="active")
        self.new_login()
        self.store.clear_opened()
        self.starts = {"discord": [(9, {})], "viber": [(10, {})]}
        self.controller.apply({"study": "active", "games": "active"})
        records = [key for key, _ in lifecycle.lifecycle_save.records(
            self.store.recipe(self.study, self.store.read(self.study)["checkpoint"]))]
        self.assertEqual({10: records.index(("social_apps", "viber"))}, self.store.opened()["study"].windows)

    # Parking

    def test_a_window_that_stays_is_named_and_the_workspace_counts_as_parked(self):
        self.show(7, "slack", title="Fixture team")
        self.open_session(main="active", study="active")
        self.stubborn = {7}
        report = self.controller.apply({"study": "parked"})
        row = self.row(report, self.study)
        self.assertEqual(("degraded", "Parked", ["Slack “Fixture team” stays open"]),
                         (row["state"], row["message"], row["notes"]))
        self.assertNotIn("study", self.store.opened())
        self.assertIn(STUDY, self.names())
        self.assertEqual({7}, self.end_app.call_args.args[2])

    def test_a_window_that_gnome_does_not_ask_to_close_stays_and_its_app_goes_on(self):
        self.show(7, "slack")
        self.open_session(study="active")
        with patch.object(desktop, "close_window", return_value="it is on another workspace now"):
            report = self.controller.apply({"study": "parked"})
        self.assertEqual(["Slack stays open: it is on another workspace now"], self.row(report, self.study)["notes"])
        self.end_app.assert_not_called()

    def test_a_window_that_you_moved_away_protects_its_app(self):
        self.show(7, "slack")
        self.show(8, "slack")
        self.open_session(main="active", study="active")
        self.stubborn = {7}
        close = self.close

        def moved(window, **options):
            if window["id"] == 8:
                self.shell["windows"][1]["workspace"] = self.index(MAIN)
                return "it is on another workspace now"
            return close(window, **options)

        with patch.object(desktop, "close_window", side_effect=moved):
            self.controller.apply({"study": "parked"})
        self.assertEqual({7}, self.end_app.call_args.args[2])

    def test_a_window_that_stays_protects_its_app_from_the_other_windows(self):
        self.show(7, "slack")
        self.show(8, "slack")
        self.open_session(study="active")
        self.stubborn = {7}
        close = self.close
        with patch.object(desktop, "close_window", side_effect=lambda window, **options:
                          "the window cannot be closed" if window["id"] == 8 else close(window, **options)):
            self.controller.apply({"study": "parked"})
        self.assertEqual({7}, self.end_app.call_args.args[2])

    def test_a_small_window_on_another_workspace_protects_its_app(self):
        """GNOME lists dialogs and tool windows apart from the others."""
        self.show(7, "slack")
        self.open_session(main="active", study="active")
        self.stubborn = {7}
        self.shell["other_windows"] = [
            {"id": 20, "pid": 1, "workspace": self.index(MAIN), "sticky": False},
            {"id": 21, "pid": 1, "workspace": self.index(STUDY), "sticky": False},
            {"id": 22, "pid": 1, "workspace": self.index(MAIN), "sticky": True}]
        self.controller.apply({"study": "parked"})
        self.assertEqual([7, 20], [window["id"] for window in self.end_app.call_args.args[1]])

    def test_a_window_that_opens_after_the_save_stays_open(self):
        self.show(7, "slack")
        self.open_session(study="active")
        self.stubborn = {7}
        save = self.store.save

        def saved(workspaces):
            self.show(8, "slack", title="New")
            return save(workspaces)

        with patch.object(self.store, "save", side_effect=saved):
            report = self.controller.apply({"study": "parked"})
        self.assertEqual({"Slack stays open: it opened after the save", "Slack stays open"},
                         set(self.row(report, self.study)["notes"]))
        self.assertEqual([7], self.closed)
        self.assertEqual({7}, self.end_app.call_args.args[2])  # The new window protects its app.
        self.assertIn(STUDY, self.names())

    def test_an_external_app_is_left_open_with_a_line(self):
        self.study = replace(self.study, external_app_ids=("viewer",))
        self.config.workspaces["study"] = self.study
        self.show(7, "slack")
        self.show(8, "viewer", wm_class="Viewer")
        self.open_session(study="active")
        report = self.controller.apply({"study": "parked"})
        self.assertEqual(["Viewer stays open: external_app_ids excludes it"], self.row(report, self.study)["notes"])
        self.assertEqual([7], self.closed)
        self.assertIn(STUDY, self.names())

    def test_an_app_that_can_be_ended_leaves_no_line(self):
        self.show(7, "slack")
        self.open_session(study="active")
        self.stubborn = {7}
        self.end_app.return_value = True
        self.assertEqual("ready", self.controller.apply({"study": "parked"})["state"])

    def test_the_windows_of_one_app_share_its_end(self):
        self.show(7, "slack")
        self.show(8, "slack")
        self.shell["windows"][1]["pid"] = self.shell["windows"][0]["pid"]
        self.open_session(study="active")
        self.stubborn = {7, 8}
        self.end_app.side_effect = [True, False]  # The app has already ended for the second window.
        self.assertEqual("ready", self.controller.apply({"study": "parked"})["state"])
        self.end_app.assert_called_once()

    def test_a_workspace_that_cannot_be_saved_stays_open(self):
        self.show(7, "slack")
        self.open_session(main="active", study="active")
        path = self.store._state_path(self.study)
        self.store.choose({self.study: "parked"}, None)
        with patch.object(self.store, "save", return_value={"study": "the state of Study is damaged"}):
            report = self.controller.apply({"main": "background"})
        self.assertTrue(path.exists())
        self.assertEqual("failed", self.row(report, self.study)["state"])
        self.assertEqual("ready", self.row(report, self.main)["state"])
        self.assertEqual([], self.closed)
        self.assertIn("study", self.store.opened())

    def test_a_half_opened_workspace_is_parked_without_a_save(self):
        self.show(7, "slack")
        self.open_session(study="active")
        digest = self.store.read(self.study)["checkpoint"]
        self.store.join(self.study, "opening", {})
        self.show(8, "viber")
        report = self.controller.apply({"study": "parked"})
        self.assertEqual(["It was not fully open, so its previous save is kept"], self.row(report, self.study)["notes"])
        self.assertEqual(digest, self.store.read(self.study)["checkpoint"])
        self.assertEqual({7, 8}, set(self.closed))

    def test_an_app_opens_elsewhere_only_after_its_window_has_closed(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        self.store.leave(["study"])
        self.shell["windows"] = []
        self.show(8, "slack", GAMES)
        self.open_session(games="active")
        self.starts["slack"] = [(9, {})]
        order = []
        launch, close = self.launch, self.close
        with patch.object(lifecycle.social_apps, "launch_graphical_service",
                          side_effect=lambda *a, **k: (order.append("start"), launch(*a, **k))), \
                patch.object(desktop, "close_window", side_effect=lambda *a, **k: (order.append("close"), close(*a, **k))[1]):
            report = self.controller.apply({"study": "active", "games": "parked"})
        self.assertEqual(("ready", ["close", "start"]), (report["state"], order))

    # Critical

    def test_a_silent_window_mover_is_red_and_the_workspace_is_not_saved(self):
        self.show(7, "slack")
        self.open_session(study="active")
        digest = self.store.read(self.study)["checkpoint"]
        self.store.clear_opened()
        with patch.object(desktop, "place", side_effect=CommandError("no answer")):
            report = self.controller.apply({"study": "active"})
        self.assertEqual("failed", report["state"])
        self.assertEqual("opening", self.store.opened()["study"].state)
        self.shell["windows"] = []
        self.controller.checkpoint()
        self.assertEqual(digest, self.store.read(self.study)["checkpoint"])
        self.show(7, "slack")
        self.assertEqual("ready", self.controller.apply({"study": "active"})["state"])

    def test_a_refused_slot_leaves_the_workspaces_to_park_open(self):
        self.show(7, "slack")
        self.open_session(study="active")
        with patch.object(desktop, "edit_workspaces", return_value=[{"name": GAMES, "reason": "dynamic_workspaces"}]):
            self.assertEqual("failed", self.controller.apply({"study": "parked", "games": "active"})["state"])
        self.assertEqual("active", self.store.opened()["study"].state)
        self.controller.apply({"study": "parked", "games": "active"})  # Apply again finishes it.
        self.assertEqual([7], self.closed)

    def test_a_silent_shell_a_conflict_and_a_refused_slot_are_red(self):
        self.open_session(main="active")
        for target, name, answer in ((desktop, "capture_shell", {"available": False, "windows": [], "workspaces": []}),
                                     (lifecycle, "owner_conflicts", ["Another tool also restores windows"]),
                                     (desktop, "edit_workspaces", [{"name": STUDY, "reason": "dynamic_workspaces"}])):
            with self.subTest(name), patch.object(target, name, return_value=answer), redirect_stderr(io.StringIO()):
                report = self.controller.apply({"study": "active"})
                self.assertEqual("failed", report["state"])
                self.assertTrue(report["message"])

    def test_the_time_limit_is_red(self):
        self.show(7, "slack")
        self.open_session(study="active")
        self.new_login()
        self.store.clear_opened()
        with patch.object(lifecycle, "LIMIT_SECONDS", .02), patch.object(steps, "WINDOW_SECONDS", 5):
            report = self.controller.apply({"study": "active"})
        self.assertEqual("failed", report["state"])
        self.assertIn("Not finished", report["message"])

    def test_a_damaged_state_is_red_and_the_others_still_open(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active", games="active")
        self.store._state_path(self.games).write_text("{")
        self.store.clear_opened()
        for targets in ({"study": "active"}, {"games": "background", "study": "active"}):
            with self.subTest(targets):
                self.store.clear_opened()
                report = self.controller.apply(targets, "play")
                self.assertEqual({"study": "ready", "games": "failed"},
                                 {row["id"]: row["state"] for row in report["rows"]})
                self.assertEqual("play", self.store.profile())

    def test_an_unexpected_error_in_one_step_does_not_stop_the_others(self):
        self.show(7, "slack")
        self.show(8, "viber")
        self.open_session(study="active")
        self.store.clear_opened()
        restore = steps.restore

        def broken(row, *arguments, **options):
            if row.label == "Slack":
                raise KeyError("surprise")
            return restore(row, *arguments, **options)

        with patch.object(steps, "restore", side_effect=broken), redirect_stderr(io.StringIO()):
            report = self.controller.apply({"study": "active"})
        self.assertEqual("degraded", report["state"])
        self.assertEqual([(8, STUDY)], self.moves)


class LoginTests(LifecycleMixin, unittest.TestCase):
    def status(self):
        return json.loads(login_status.status_path().read_text())

    def test_login_opens_every_workspace_that_is_not_parked(self):
        self.show(7, "slack", STUDY)
        self.show(8, "viber", MAIN)
        self.show(9, "telegramdesktop", GAMES)
        self.open_session(main="active", study="background", games="active")
        self.store.choose({self.games: "parked"}, None)
        self.new_login()
        self.starts = {"slack": [(1, {"workspace": MAIN})], "viber": [(2, {"workspace": MAIN})]}
        report = self.controller.login()
        self.assertEqual("ready", report["state"])
        self.assertEqual({(1, STUDY), (2, MAIN)}, set(self.moves))
        self.assertEqual([MAIN, STUDY], self.names())
        document = self.status()
        self.assertEqual(("ready", "completed", ["main", "study"]), (
            document["overall_state"], document["operation_state"], [row["id"] for row in document["stages"]]))
        self.assertEqual({"main": {2: 0}, "study": {1: 0}},
                         {key: item.windows for key, item in self.store.opened().items()})

    def test_login_removes_only_browser_locks_from_an_earlier_boot(self):
        booted = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        locks = {}
        for profile, age in (("google-chrome", -60), ("Codex", 60), ("other", -60)):
            locks[profile] = Path(os.environ["XDG_CONFIG_HOME"], profile, "SingletonLock")
            locks[profile].parent.mkdir(parents=True)
            locks[profile].symlink_to("example-1234")
            os.utime(locks[profile], (booted + age,) * 2, follow_symlinks=False)
        self.controller.login()
        self.assertEqual(["Codex", "other"], [profile for profile, lock in locks.items() if lock.is_symlink()])

    def test_login_finishes_an_interrupted_switch(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        self.store.choose({self.study: "parked", self.games: "active"}, "play")
        self.new_login()
        self.assertEqual("ready", self.controller.login()["state"])
        self.assertEqual(["games"], [*self.store.opened()])
        self.assertEqual([], self.launched)

    def test_login_shows_what_the_last_save_could_not_do(self):
        self.store.write_last_save(["Study: Viber: 1 window was not saved"])
        self.assertEqual("degraded", self.controller.login()["state"])
        self.assertEqual([("last-save", "degraded", ["Study: Viber: 1 window was not saved"])],
                         [(row["id"], row["state"], row["notes"]) for row in self.status()["stages"]])
        self.store.write_last_save([], "disk is full")
        self.assertEqual("failed", self.controller.login()["state"])

    def test_login_waits_a_little_for_a_saved_monitor_and_goes_on_without_it(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        self.new_login()
        self.starts = {"slack": [(1, {})]}
        self.shell["monitors"] = []
        with patch.object(desktop, "place", return_value={"status": "displaced"}):
            self.controller.login()
        self.assertEqual(["Slack waits for monitor Left"], self.status()["stages"][0]["notes"])

    def test_a_window_mover_of_another_version_is_red(self):
        self.shell["capabilities"] = []
        self.open_session(main="active")
        self.assertEqual("failed", self.controller.login()["state"])
        self.assertIn("log out", self.status()["overall_message"])

    def test_a_log_out_that_you_cancel_lets_the_restore_go_on(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        self.new_login()
        self.starts = {"slack": [(1, {})]}
        ending = threading.Event()

        def marker():
            if not ending.is_set() and "study" in self.store.opened():
                ending.set()
                self.assertEqual({"notes": [], "error": None}, self.controller.checkpoint(final=True))
                return "shutdown"
            return None

        with patch.object(lifecycle, "marker_active", side_effect=marker):
            self.assertEqual("ready", self.controller.login()["state"])
        self.assertTrue(ending.is_set())
        self.assertEqual("active", self.store.opened()["study"].state)

    def test_no_step_begins_while_the_session_ends(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        self.new_login()
        with patch.object(lifecycle, "marker_active", return_value="shutdown"), \
                patch.object(lifecycle, "LIMIT_SECONDS", .05):
            self.controller.login()
        self.assertEqual([], self.launched)

    def test_a_restore_that_you_stop_still_knows_every_window_that_opened(self):
        self.show(7, "slack", STUDY)
        self.show(8, "viber", STUDY)
        self.open_session(study="active")
        self.new_login()
        self.starts = {"slack": [(1, {})], "viber": [(2, {})]}
        with patch.object(lifecycle.startup_control, "abort_requested", side_effect=lambda _: len(self.moves) > 1):
            self.controller.login()
        self.assertEqual({1, 2}, set(self.store.opened()["study"].windows))

    def test_a_restore_that_you_stop_leaves_what_is_open_and_saves_it_from_now_on(self):
        self.show(7, "slack", STUDY)
        self.show(8, "viber", STUDY)
        self.open_session(study="active")
        complete = self.store.read(self.study)["checkpoint"]
        for early in (True, False):
            with self.subTest(early=early):
                self.store.select(self.study, complete)
                self.new_login()
                self.moves.clear()
                self.starts = {"slack": [(1, {})]}
                stopped = patch.object(lifecycle.startup_control, "abort_requested",
                                       side_effect=lambda _: early or bool(self.moves))
                with stopped:
                    self.controller.login()
                document = self.status()
                self.assertEqual((True, "cancelled", "degraded"),
                                 (document["cancelled"], document["operation_state"], document["overall_state"]))
                self.assertEqual("active", self.store.opened()["study"].state)
                self.assertEqual([], self.controller.checkpoint(final=True)["notes"])
                self.assertEqual({} if early else {"slack": 1}, self.saved(self.study))
                self.assertIn(complete, self.store.read(self.study)["openings"])


class SaveTests(LifecycleMixin, unittest.TestCase):
    def test_a_save_covers_exactly_the_open_workspaces(self):
        self.show(7, "slack", STUDY)
        self.show(8, "viber", GAMES)
        self.open_session(study="active")
        self.assertEqual({"slack": 1}, self.saved(self.study))
        self.assertIsNone(self.store.read(self.games)["checkpoint"])

    def test_a_save_records_the_running_services(self):
        app = lifecycle.state_store.Application("worker", "study", ("/usr/bin/sleep", "9"), True)
        self.config.applications["worker"] = app
        with patch.object(lifecycle.runtime, "states", return_value={"worker": "running"}):
            self.open_session(study="active")
        self.assertEqual(["worker"], self.store.read(self.study)["services"])
        self.store.clear_opened()
        with patch.object(lifecycle.runtime, "states", return_value={"worker": "stopped"}), \
                patch.object(lifecycle.runtime, "start") as start, patch.object(lifecycle.runtime, "stop_all") as stop:
            self.controller.apply({"study": "active"})
            self.assertEqual([(self.study, app)], [call.args for call in start.call_args_list])
            self.controller.apply({"study": "parked"})
            stop.assert_called_once_with(self.study)

    def test_a_failed_save_is_kept_for_the_next_login(self):
        self.open_session(study="active")
        with patch.object(self.store, "save", side_effect=OSError("disk is full")):
            self.assertEqual("disk is full", self.controller.checkpoint(final=True)["error"])
        self.assertEqual("disk is full", self.store.last_save()["error"])

    def test_a_save_does_not_replace_the_older_one_that_was_chosen_meanwhile(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        chosen = self.store.read(self.study)["checkpoint"]
        self.show(8, "viber", STUDY)
        save = self.store.save

        def recovered(workspaces):
            self.store.join(self.study, "opening", {})
            return save(workspaces)

        with patch.object(self.store, "save", side_effect=recovered):
            self.controller.checkpoint(final=True)
        self.assertEqual(chosen, self.store.read(self.study)["checkpoint"])

    def test_a_final_save_that_is_stopped_is_red_at_the_next_login(self):
        self.open_session(study="active")
        with patch.object(self.store, "save", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.controller.checkpoint(final=True)
        self.assertEqual("The power-off save did not finish", self.store.last_save()["error"])
        self.controller.checkpoint(final=True)
        self.assertIsNone(self.store.last_save()["error"])

    def test_the_periodic_save_gives_way_to_the_final_one(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        digest = self.store.read(self.study)["checkpoint"]
        self.show(8, "viber", STUDY)
        with patch.object(lifecycle, "marker_active", return_value="shutdown"):
            self.assertIn("skipped", self.controller.checkpoint())
            self.assertEqual(digest, self.store.read(self.study)["checkpoint"])
            self.assertIsNone(self.controller.checkpoint(final=True)["error"])
        self.assertEqual({"slack": 1, "viber": 1}, self.saved(self.study))

    def test_the_final_save_in_the_middle_of_a_switch(self):
        self.show(1, "viber", GAMES)
        self.open_session(games="active")
        complete = self.store.read(self.games)["checkpoint"]
        self.store.leave(["games"])
        self.shell["windows"] = []
        self.show(7, "slack", STUDY)
        self.show(6, "telegramdesktop", MAIN)
        self.open_session(main="active", study="active")
        self.show(5, "discord", MAIN)
        answers = []

        def start(*arguments, **options):
            answers.append(self.controller.checkpoint(final=True))
            return self.launch(*arguments, **options)

        self.starts["viber"] = [(8, {"workspace": GAMES})]
        with patch.object(lifecycle.social_apps, "launch_graphical_service", side_effect=start):
            self.assertEqual("ready", self.controller.apply({"study": "parked", "games": "active"})["state"])
        self.assertEqual([{"notes": [], "error": None}], answers)
        self.assertEqual({"telegram": 1, "discord": 1}, self.saved(self.main))
        self.assertEqual({"slack": 1}, self.saved(self.study))
        self.assertEqual(complete, self.store.read(self.games)["checkpoint"])
        self.assertEqual("active", self.store.read(self.games)["desired"])

    def test_one_workspace_can_be_saved_and_a_closed_one_not(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active", main="active")
        before = self.store.last_save()
        self.assertIsNone(self.controller.checkpoint(workspace_id="study")["error"])
        self.assertEqual("Games is not open", self.controller.checkpoint(workspace_id="games")["error"])
        self.assertEqual(before, self.store.last_save())


class CommandTests(LifecycleMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(lifecycle.state_store, "load_config", return_value=self.config))
        self.enterContext(patch.object(lifecycle.state_store, "config_path", return_value=Path(__file__)))
        self.enterContext(patch.object(lifecycle, "Store", return_value=self.store))

    def run_text(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = lifecycle.cmd_lifecycle(cli.parser().parse_args(["lifecycle", *arguments]))
        return code, output.getvalue()

    def run_command(self, *arguments):
        code, text = self.run_text(*arguments)
        return code, json.loads(text)

    def test_apply_takes_a_profile_or_states_and_answers_with_its_result(self):
        self.assertEqual("work", self.run_command("apply", "--profile", "work")[1]["profile"])
        code, report = self.run_command("apply", "study=parked", "games=background")
        self.assertEqual((0, None, {"study", "games"}), (code, report["profile"], {row["id"] for row in report["rows"]}))
        self.assertEqual("ready", self.run_command("set", "games", "active")[1]["state"])
        self.assertEqual("play", self.run_command("profile", "play")[1]["profile"])
        for wrong in (["apply"], ["apply", "study=open"], ["apply", "--profile", "work", "study=active"]):
            with self.subTest(wrong), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_command(*wrong)
        with self.assertRaisesRegex(StateError, "unknown profile"):
            self.run_command("apply", "--profile", "missing")

    def test_the_exit_code_tells_yellow_from_red(self):
        for state, code in (("ready", 0), ("degraded", 3), ("failed", 1)):
            with patch.object(lifecycle.Controller, "apply", return_value={"state": state}):
                self.assertEqual(code, self.run_command("set", "main", "active")[0])

    def test_the_periodic_save_skips_while_a_switch_runs_and_the_final_one_does_not(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        with lifecycle.procedure_lock(0):
            code, result = self.run_command("checkpoint", "--auto")
            self.assertEqual((0, True), (code, "skipped" in result))
            self.show(8, "viber", STUDY)
            self.assertEqual(0, self.run_command("checkpoint", "--auto", "--final")[0])
        self.assertEqual({"slack": 1, "viber": 1}, self.saved(self.study))

    def test_list_answers_for_the_dialog(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        document = self.run_command("list", "--json")[1]
        self.assertEqual((2, True, False, True, ["work", "play"]), tuple(document[key] for key in (
            "version", "enabled", "busy", "compact_workspaces", "profiles")))
        self.assertEqual({"id": "study", "name": STUDY, "desired": "active", "open": True, "windows": 1,
                          "runtime": [], "checkpoint": True}, document["workspaces"][1])
        self.assertEqual(["main", "study"], document["profile_workspaces"]["work"])
        self.store._state_path(self.study).write_text("{")
        self.assertEqual("unknown", self.run_command("list")[1]["workspaces"][1]["desired"])

    def test_recover_goes_back_to_an_older_save(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        old = self.store.read(self.study)["checkpoint"]
        self.shell["windows"] = []
        self.controller.checkpoint()
        self.assertEqual({}, self.saved(self.study))
        self.starts["slack"] = [(9, {})]
        history = self.run_command("history", "study")[1]["generations"]
        self.assertEqual({old}, {row["digest"] for row in history if not row["current"]})
        self.assertEqual(0, self.run_command("recover", "study", old)[0])
        self.assertEqual([(9, STUDY)], self.moves)

    def test_windows_shows_what_the_saves_hold_and_writes_nothing(self):
        self.show(7, "slack", STUDY)
        self.show(8, "viber", STUDY, state="normal")
        self.open_session(study="active")
        old = self.store.read(self.study)["checkpoint"]
        self.shell["windows"] = self.shell["windows"][:1]
        self.controller.checkpoint()

        def files():
            return {str(path): (path.stat().st_mtime_ns, path.is_file() and path.read_bytes())
                    for path in [self.store.root, *self.store.root.rglob("*")]}

        before = files()
        with patch.object(desktop, "capture_shell", side_effect=AssertionError("reads files only")):
            code, text = self.run_text("windows")
            self.assertEqual((0, ["Main: no save yet", "Games: no save yet"]),
                             (code, [line for line in text.splitlines() if "no save" in line]))
            self.assertRegex(text, r"(?m)^Study: saved \d{4}-\d\d-\d\d \d\d:\d\d, windows: 1$")
            self.assertRegex(text, r"(?m)^  Slack  Left, maximized$")
            code, document = self.run_command("windows", "study", old, "--json")
        self.assertEqual((0, 1, [old]), (code, document["version"], [row["digest"] for row in document["workspaces"]]))
        self.assertEqual([("study/slack/1", "Slack", "maximized"), ("study/viber/1", "Viber", "normal")],
                         [(window["id"], window["label"], window["place"]["state"])
                          for window in document["workspaces"][0]["windows"]])
        self.assertEqual(before, files())

    def test_windows_names_a_save_that_it_cannot_read_and_shows_the_others(self):
        self.show(7, "slack", STUDY)
        self.show(8, "viber", GAMES)
        self.open_session(study="active", games="active")
        self.store._save_path(self.study, self.store.read(self.study)["checkpoint"]).unlink()
        code, text = self.run_text("windows")
        self.assertEqual(1, code)
        self.assertIn("Study: a save of Study is missing\n", text)
        self.assertIn("  Viber  Left, maximized\n", text)
        for digest, message in (("../state", "name a save by its digest"), ("0" * 64, "is missing")):
            code, text = self.run_text("windows", "games", digest)
            self.assertEqual(1, code)
            self.assertIn(message, text)
        with self.assertRaisesRegex(StateError, "unknown workspace"):
            self.run_command("windows", "missing")

    def test_a_page_title_cannot_control_the_terminal(self):
        self.show(7, "slack", STUDY)
        self.open_session(study="active")
        window = {"id": "slack/1", "app": "slack", "label": 'Chrome window "a\x1b]0;b\x07\nc"', "place": {},
                  "content": {"tabs": [{}, {}]}}
        with patch.object(lifecycle.lifecycle_save, "listed", return_value=[window]):
            text = self.run_text("windows", "study")[1]
        self.assertEqual('  Chrome window "a ]0;b  c"  no saved monitor, tabs: 2', text.splitlines()[1])

    def test_a_service_starts_only_in_an_open_workspace(self):
        app = lifecycle.state_store.Application("worker", "study", ("/usr/bin/sleep", "9"))
        self.config.applications["worker"] = app
        with patch.object(lifecycle.runtime, "start") as start, \
                patch.object(lifecycle.runtime, "states", return_value={"worker": "running"}):
            with self.assertRaisesRegex(StateError, "parked"):
                self.run_command("launch", "study", "worker")
            self.store.choose({self.study: "active"}, None)
            self.assertEqual({"application": "worker", "state": "running"},
                             self.run_command("launch", "study", "worker")[1])
            start.assert_called_once_with(self.study, app)
        self.assertEqual(["worker"], self.store.read(self.study)["services"])


if __name__ == "__main__":
    unittest.main()
