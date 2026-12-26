from __future__ import annotations

import argparse
import unittest
from unittest.mock import patch

from fake_desktop import FakeDesktopMixin, GAMES, MAIN, STUDY, placement
from workspace_state import agent_deck, restore, steps, tmux_server
from workspace_state.util import CommandError

CONVERSATION = "11111111-1111-4111-8111-111111111111"


def session(name, *panes):
    return {"name": name, "windows": [{"index": 0, "name": "shell", "panes": list(panes) or [{"index": 0}]}]}


def recipe(*terminals, sessions=None):
    names = dict.fromkeys(name for name, _ in terminals)
    return {"desktop": {"workspace_names": [MAIN, STUDY, GAMES]},
            "sessions": sessions or [session(name) for name in names],
            "terminals": [{"session": name, "placement": placement(workspace)} for name, workspace in terminals]}


class TerminalRowTests(FakeDesktopMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.live = set()  # tmux sessions that exist.
        self.clients = {}  # Alacritty processes attached per session.
        self.tokens = {}
        self.launches = []
        self.enterContext(patch.object(agent_deck, "enabled", return_value=False))
        self.enterContext(patch.object(tmux_server, "server_running", return_value=False))
        self.enterContext(patch.object(restore, "_tmux_exists", side_effect=lambda name: name in self.live))
        self.create = self.enterContext(patch.object(restore, "recreate_tmux", side_effect=self.recreate))
        self.enterContext(patch.object(restore, "attached_pids",
                                       side_effect=lambda name: frozenset(self.clients.get(name, ()))))
        self.enterContext(patch.object(restore, "workspace_launch_matches",
                                       side_effect=lambda pid, token: self.tokens.get(pid) == token))
        self.launch = self.enterContext(patch.object(restore, "launch_graphical_service", side_effect=self.start))

    def recreate(self, value):
        if value["name"] == "broken":
            raise CommandError("cannot create it")
        self.live.add(value["name"])
        return value["name"], []

    def start(self, command, _purpose, *, workspace_launch):
        name = command[command.index("--title") + 1]
        self.launches.append(command)
        if name != "silent":
            window = self.show(40 + len(self.launches), "Alacritty")
            self.tokens[window["pid"]] = workspace_launch
            self.clients.setdefault(name, []).append(window["pid"])

    def test_rows_announce_label_identity_and_place_and_filter_by_workspace(self):
        snapshot = recipe(("work", STUDY), ("play", GAMES))
        first, second = restore.rows(snapshot)
        self.assertEqual((first.identifier, first.label), ("alacritty:1", "Terminal work"))
        self.assertIn("alacritty", first.app_ids)
        self.assertEqual(second.placement["workspace_name"], GAMES)
        self.assertEqual([row.identifier for row in restore.rows(snapshot, workspace=GAMES)], ["alacritty:2"])
        self.launch.assert_not_called()

    def test_a_missing_session_is_created_once_and_each_window_opened_and_moved_once(self):
        windows, notes = self.restore(restore.rows(recipe(("work", STUDY), ("work", GAMES))))
        self.assertEqual((sorted(windows), notes), ([41, 42], []))
        self.create.assert_called_once()
        self.assertEqual(sorted(self.moves), [(41, STUDY), (42, GAMES)])
        self.assertEqual(self.launches[0], restore.terminal_command("work"))
        self.assertIn("=work:", self.launches[0])

    def test_attached_windows_are_taken_and_a_live_session_is_left_as_it_is(self):
        self.live.add("work")
        window = self.show(7, "Alacritty")
        self.show(8, "Alacritty")  # Shows something else.
        self.clients["work"] = [window["pid"]]
        self.assertEqual(self.restore(restore.rows(recipe(("work", STUDY)))), ([7], []))
        self.create.assert_not_called()
        self.launch.assert_not_called()
        self.assertEqual(self.moves, [(7, STUDY)])

    def test_one_of_two_saved_windows_is_open_so_one_more_starts(self):
        self.live.add("work")
        self.clients["work"] = [self.show(7, "Alacritty")["pid"]]
        windows, _ = self.restore(restore.rows(recipe(("work", STUDY), ("work", STUDY))))
        self.assertEqual(sorted(windows), [7, 41])
        self.launch.assert_called_once()

    def test_a_window_that_does_not_appear_and_a_session_that_cannot_return_are_one_sentence_each(self):
        rows = restore.rows(recipe(("silent", STUDY), ("broken", STUDY), ("work", STUDY)))
        windows, notes = self.restore(rows)
        self.assertEqual(len(windows), 1)
        self.assertEqual(notes, ["Terminal silent did not open",
                                 "Terminal broken did not open: cannot create it"])

    def test_tabs_come_back_without_conversations_and_dashboards_stay(self):
        dashboard = {"profile": "example", "group": "project"}
        saved = session("work", {"index": 0, "codex": {"session_id": CONVERSATION},
                                 "conversation": {"provider": "codex", "session_id": CONVERSATION}},
                        {"index": 1, "agent_deck": dashboard})
        sockets = []
        self.create.side_effect = lambda value: (sockets.append(tmux_server.on_workspace_socket(["tmux"])),
                                                 self.recreate(value))[1]
        snapshot = {**recipe(("work", STUDY), sessions=[saved]), "agent_deck": {}}
        self.restore(restore.rows(snapshot))
        panes = self.create.call_args.args[0]["windows"][0]["panes"]
        self.assertEqual(panes, [{"index": 0}, {"index": 1, "agent_deck": dashboard}])
        self.assertEqual(saved["windows"][0]["panes"][0]["codex"]["session_id"], CONVERSATION)
        self.assertEqual(sockets, [["tmux", "-L", "default"]])


class AttachedClientTests(unittest.TestCase):
    def test_attached_processes_come_from_the_clients_of_the_exact_session(self):
        with patch.object(restore, "run", return_value="11\n12\n") as run, \
                patch.object(restore, "_alacritty_ancestor", side_effect={11: 5, 12: None}.get):
            self.assertEqual(restore.attached_pids("1"), {5})
        self.assertEqual(run.call_args.args[0][:4], ["tmux", "list-clients", "-t", "=1:"])


class WindowWitnessTests(unittest.TestCase):
    def test_only_identity_and_workspace_are_compared_so_a_tmux_title_change_is_no_change(self):
        from workspace_state.workspace_switch import _witness
        window = {"pid": 10, "workspace": 2, "title": "main", "monitor": 0,
                  "geometry": {"x": 0}, "state": "normal"}
        before = _witness({7: window})
        self.assertEqual(before, {"7": {"pid": 10, "workspace": 2}})
        changed = dict(window, title="renamed", monitor=1, geometry={"x": 5}, state="maximized")
        self.assertEqual(_witness({7: changed}), before)
        self.assertNotEqual(_witness({7: dict(window, workspace=3)}), before)
        self.assertNotEqual(_witness({7: dict(window, pid=11)}), before)
        self.assertNotEqual(_witness({8: window}), before)
