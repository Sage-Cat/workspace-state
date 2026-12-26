from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fake_desktop import FakeDesktopMixin, GAMES, MAIN, STUDY, placement
from workspace_state import cli, discord_tray, providers, social_apps as social, steps, storage, util
from workspace_state.util import CommandError

# The real check; SocialAppTests replaces it so fixture PIDs never read host processes.
STEAM_GAME = social._steam_game
REAL_RUNNING_APPS = social.running_apps
STEAM = social.App("steam", "Steam", ("steam",), ("steam_steam",), ("steam",))


def records(**windows):
    """Saved apps: `slack=[placement(), …]`; the others are stopped."""
    saved = {app.id: {"running": False, "mode": "stopped", "windows": []} for app in social.APPS}
    saved.update({app: {"running": True, "mode": "windowed", "windows": rows} for app, rows in windows.items()})
    return saved


def visible(app="slack", window_id=1, **changes):
    return {**placement(), "id": window_id, "pid": 123, "app_ids": [app], **changes}


class SocialAppTests(FakeDesktopMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.launches = []
        self.opens = []  # What each start shows: (window id, app id, changes).
        self.enterContext(patch.object(social, "launch_graphical_service", side_effect=self.launch))
        self.enterContext(patch.object(social, "running_apps", return_value=set()))
        # The test process must never invoke the host's real tray menu.
        self.tray = self.enterContext(patch.object(discord_tray, "show_window", return_value=False))
        # The host's own launchers must never decide a test's outcome.
        self.source = self.enterContext(patch.object(social, "_desktop_source", return_value=Path("/fixture.desktop")))
        # Fixture PIDs may name any host process; only the dedicated test reads one.
        self.enterContext(patch.object(social, "_steam_game", return_value=False))
        self.enterContext(patch.object(social, "configured_apps", return_value=(*social.APPS, social.TRILIUM, STEAM)))

    def launch(self, command, purpose, **options):
        self.launches.append((command, options))
        if self.opens:
            window_id, app_id, changes = self.opens.pop(0)
            self.show(window_id, app_id, **changes)

    def run_rows(self, saved, desk=None):
        return self.restore(social.rows(saved), desk)

    # Opening

    def test_an_app_starts_once_and_its_window_moves_once(self):
        self.opens = [(7, "slack", {"workspace": MAIN})]
        self.assertEqual(([7], []), self.run_rows(records(slack=[placement()])))
        self.assertEqual([["/usr/bin/gtk-launch", "slack_slack"]], [command for command, _ in self.launches])
        self.assertEqual([(7, STUDY)], self.moves)

    def test_an_open_window_is_moved_and_not_opened_again(self):
        self.show(7, "slack", MAIN)
        self.assertEqual(([7], []), self.run_rows(records(slack=[placement()])))
        self.assertEqual([], self.launches)
        self.assertEqual([(7, STUDY)], self.moves)

    def test_two_windows_of_one_app_start_it_once(self):
        self.show(7, "slack")
        windows, notes = self.run_rows(records(slack=[placement(), placement(), placement()]))
        self.assertEqual(([7], ["Slack did not open"] * 2, 1), (windows, notes, len(self.launches)))

    def test_apps_without_a_visible_window_are_never_started(self):
        saved = records()
        saved["slack"] = {"running": True, "mode": "background", "windows": []}
        self.assertEqual([], social.rows(saved))
        self.assertEqual([], social.rows(None))

    def test_a_missing_window_is_one_sentence_and_the_next_app_still_opens(self):
        self.opens = [(7, "viber", {})]
        saved = records(viber=[placement()], mystery=[placement()], slack=[placement()])
        windows, notes = self.run_rows({key: saved[key] for key in reversed(saved)})
        self.assertEqual([7], windows)
        self.assertEqual(["Slack did not open", "mystery did not open: it is missing from desktop-apps.toml"], sorted(notes))

    def test_an_app_without_a_launcher_is_one_sentence(self):
        self.source.return_value = None
        self.assertEqual(([], ["Slack did not open: Slack: no installed desktop launcher found"]),
                         self.run_rows(records(slack=[placement()])))

    def test_an_app_open_on_another_workspace_is_left_there(self):
        self.show(7, "slack", GAMES)
        self.assertEqual(([], ["Slack is already open on Games"]),
                         self.run_rows(records(slack=[placement()]), steps.Desktop(others={GAMES})))
        self.assertEqual(([], []), (self.launches, self.moves))

    def test_rows_of_one_workspace(self):
        saved = records(slack=[placement(GAMES)], viber=[placement(STUDY)])
        self.assertEqual(["viber:1"], [row.identifier for row in social.rows(saved, workspace=STUDY)])

    def test_the_older_restore_command_uses_the_same_rows(self):
        self.show(7, "slack")
        arguments = type("Arguments", (), {"workspace": None, "dry_run": False, "no_place": False})
        reports = []
        count = providers.BY_NAME["social-apps"].restore(
            {"social_apps": records(slack=[placement()])}, arguments, lambda *report: reports.append(report), {})
        self.assertEqual((1, "ready"), (count, reports[-1][0]))

    # snapd

    def snap(self, *answers):
        self.source.return_value = social.SNAP_DESKTOP_ROOT / "applications/slack_slack.desktop"
        changes = [json.dumps({"type": "sync", "status-code": 200, "result": answer}) for answer in answers]
        return patch.object(social, "run", side_effect=lambda *_, **__: changes.pop(0) if len(changes) > 1 else changes[0])

    def test_a_start_waits_for_the_refresh_of_its_own_snap(self):
        self.opens = [(7, "slack", {})]
        busy = [{"kind": "auto-refresh", "ready": False}]
        with self.snap(busy, busy, []) as asked:
            self.assertEqual(([7], []), self.run_rows(records(slack=[placement()])))
        self.assertEqual((3, "/v2/changes?select=in-progress&for=slack"), (asked.call_count, asked.call_args.args[0][-1]))

    def test_a_refresh_that_does_not_end_is_one_sentence(self):
        with self.snap([{"kind": "refresh-snap", "ready": False}]), patch.object(social, "SNAP_REFRESH_WAIT", .01):
            self.assertEqual(([], ["Slack did not open: snap is still updating it"]),
                             self.run_rows(records(slack=[placement()])))
        self.assertEqual([], self.launches)

    def test_only_a_launcher_of_snapd_asks_snapd(self):
        self.opens = [(7, "slack", {})]
        with patch.object(social, "run") as asked:
            self.run_rows(records(slack=[placement()]))
        asked.assert_not_called()

    # Discord and Steam show more than their main window

    def test_the_discord_updater_is_not_the_saved_window(self):
        self.show(7, "discord", title="Discord Updater")
        self.opens = [(8, "discord", {"title": "Discord"})]
        self.assertEqual(([8], []), self.run_rows(records(discord=[placement()])))
        self.tray.assert_not_called()

    def test_discord_in_the_tray_is_asked_once_for_its_window(self):
        self.tray.side_effect = lambda: bool(self.tray.call_count == 3 and self.show(7, "discord", title="Discord"))
        self.assertEqual(([7], []), self.run_rows(records(discord=[placement()])))
        self.assertEqual(3, self.tray.call_count)

    def test_a_steam_window_is_told_by_its_title(self):
        self.show(7, "steam", title="Friends List")
        self.show(8, "steam", title="Steam")
        self.show(9, "steam", title="Alice", geometry={"x": 0, "y": 0, "width": 5, "height": 5})
        saved = records(steam=[placement(steam_title="Alice"), placement(steam_main=True)])
        self.assertEqual(([9, 8], []), self.run_rows(saved))

    def test_the_steam_updater_is_not_the_main_window(self):
        self.show(7, "steam", title="Steam")
        self.opens = [(8, "steam", {"title": "Steam"})]
        with patch.object(social, "_steam_updater", side_effect=lambda window: window["id"] == 7):
            self.assertEqual(([8], []), self.run_rows(records(steam=[placement(steam_main=True, steam_title="Steam")])))

    # Trilium: one process per notebook

    def trilium(self, **notebooks):
        """Processes by window number: `w7="/a"`."""
        table = {1000 + int(name[1:]): notebook for name, notebook in notebooks.items()}
        self.enterContext(patch.object(social, "trilium_notebook", side_effect=table.get))

    def test_each_notebook_opens_its_own_window(self):
        self.trilium(w3="/b", w7="/a", w8="/b", w9="/a")
        self.show(3, "trilium", GAMES)
        self.opens = [(7, "trilium", {}), (8, "trilium", {}), (9, "trilium", {})]
        saved = records(trilium=[placement(trilium_dir=notebook) for notebook in ("/a", "/b", "/a")])
        self.assertEqual(([7, 8, 9], []), self.run_rows(saved, steps.Desktop(others={GAMES})))
        wrapper = str(social.trilium_wrapper())
        self.assertEqual([[wrapper, "/a"], [wrapper, "/b"], [wrapper, "/a"]], [command for command, _ in self.launches])
        # A running process of the notebook opens a further window only when asked to.
        self.assertEqual([False, True, True], [bool(options["environment"]) for _, options in self.launches])

    def test_trilium_without_a_saved_notebook_uses_the_plain_launcher(self):
        self.trilium()
        self.opens = [(7, "trilium", {})]
        self.assertEqual(([7], []), self.run_rows(records(trilium=[placement()])))
        self.assertEqual(["/usr/bin/gtk-launch", "trilium"], self.launches[0][0])

    # Saving

    def test_capture_tells_windowed_background_and_stopped_apps(self):
        self.shell["windows"] = [visible(), visible("discord", 2, state="minimized")]
        with patch.object(social, "running_apps", return_value={"telegram"}):
            saved = social.capture_social_apps(self.shell)
        self.assertEqual("windowed", saved["slack"]["mode"])
        self.assertEqual(STUDY, saved["slack"]["windows"][0]["workspace_name"])
        self.assertEqual({"running": True, "mode": "background", "windows": []}, saved["discord"])
        self.assertEqual(("background", "stopped"), (saved["telegram"]["mode"], saved["viber"]["mode"]))

    def test_a_scoped_capture_ignores_other_windows_but_counts_them(self):
        zero = {"x": 0, "y": 0, "width": 0, "height": 0}
        self.shell["windows"] = [visible("slack", 11), visible("slack", 12, workspace=2),
                                 visible("discord", 13, workspace=2, geometry=zero, geometry_relative=zero)]
        capture = providers.BY_NAME["social-apps"].capture
        saved = capture(self.shell, {"include_native_ids": True}, {"native_window_ids": frozenset({11})})
        self.assertEqual([11], [item["_native_id"] for item in saved["slack"]["windows"]])
        self.assertEqual((2, 1), (saved["slack"]["_native_window_count"], saved["discord"]["_native_window_count"]))
        self.assertEqual("stopped", saved["discord"]["mode"])
        with self.assertRaisesRegex(ValueError, "Invalid social app window geometry: discord"):
            capture(self.shell, {"include_native_ids": True}, {})

    def test_an_updater_is_not_saved_as_the_app(self):
        self.shell["windows"] = [visible("discord", 19, title="Discord Updater"), visible("steam", 20, title="Steam"),
                                 visible("steam", 21, title="Steam")]
        with patch.object(social, "_steam_updater", side_effect=lambda window: window["id"] == 20):
            saved = social.capture_social_apps(self.shell, include_native_ids=True,
                                               native_window_ids=frozenset({19, 20, 21}))
        self.assertEqual(([], [21]), tuple([item["_native_id"] for item in saved[app]["windows"]]
                                           for app in ("discord", "steam")))

    def test_capture_records_steam_titles(self):
        self.shell["windows"] = [visible("steam", 1, title="Steam"), visible("steam", 2, title="Alice")]
        saved = social.capture_social_apps(self.shell)["steam"]["windows"]
        self.assertEqual([(True, "Steam"), (None, "Alice")], [(item.get("steam_main"), item["steam_title"]) for item in saved])

    def test_an_unavailable_shell_is_not_recorded_as_everything_stopped(self):
        with self.assertRaises(CommandError):
            social.capture_social_apps({"available": False})

    def test_trilium_is_a_default_app_that_old_saves_need_not_mention(self):
        social.validate_social_apps(records())
        social.validate_social_apps(records(trilium=[placement()]))
        self.assertTrue(social.TRILIUM.independent_windows)

    # Identities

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
