"""How a saved pane is launched: tab ID argv, dashboard directory and shell fallback."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from workspace_state import agent_deck, restore

SCOPE = {"profile": "work", "group": "project"}


def pane(index=0, **extra):
    return {"index": index, "id": f"%{index}", "cwd": "/tmp", "command": "zsh", **extra}


def window(index, name, *panes):
    return {"index": index, "name": name, "layout": "", "panes": list(panes) or [pane()]}


TAB = "0123456789abcdef0123456789abcdef"


class PaneLaunchTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict("os.environ", {"HOME": "/home/example", "SHELL": "/bin/zsh"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_plain_shell_with_a_tab_id_starts_as_argv_with_the_id_in_its_environment(self):
        self.assertEqual(restore._pane_tmux_command(pane(tab_id=TAB)),
                         ["env", f"WSCTL_TAB_ID={TAB}", "/bin/zsh"])

    def test_without_a_valid_tab_id_the_shell_starts_as_before(self):
        for extra in ({}, {"tab_id": "NOT-AN-ID"}, {"tab_id": TAB.upper()}, {"tab_id": TAB + "0"}, {"tab_id": 5}):
            with self.subTest(extra=extra):
                self.assertEqual(restore._pane_tmux_command(pane(**extra)), ["exec /bin/zsh"])

    def test_a_dashboard_never_gets_a_tab_id_and_leaves_a_shell(self):
        with patch.object(agent_deck, "dashboard_command", return_value=["agent-deck", "-p", "a b"]):
            self.assertEqual(restore._pane_tmux_command(pane(agent_deck=dict(SCOPE), tab_id=TAB)),
                             ["agent-deck -p 'a b'; exec /bin/zsh"])

    def test_tmux_commands_pass_the_argv_and_never_set_the_id_on_the_session(self):
        saved = {"name": "work", "windows": [window(2, "w", pane(0, tab_id=TAB), pane(1, tab_id=TAB)),
                                              window(4, "x", pane(0, tab_id=TAB))]}
        answers = {"#{window_id} #{window_index}": "@1 0\n"}
        with patch.object(restore.tmux_server, "new_session") as session, patch.object(
                restore, "run", side_effect=lambda argv: answers.get(argv[-1], "@4\n")) as run, patch.object(
                restore, "restore_pane_names"), patch.object(restore, "_finish_created_window_name"):
            restore.create_session(saved)
        commands = [call.args[0] for call in run.call_args_list]
        creating = [session.call_args.args[0]] + [argv for argv in commands if argv[1] in {"new-window", "split-window"}]
        self.assertEqual(len(creating), 3)
        for argv in creating:
            self.assertEqual(argv[-3:], ["env", f"WSCTL_TAB_ID={TAB}", "/bin/zsh"])
            self.assertNotIn("-e", argv)
        self.assertIn(["tmux", "move-window", "-s", "@1", "-t", "=work:2"], commands)

    def test_a_missing_agent_deck_executable_leaves_a_shell_not_a_failed_session(self):
        recipe = pane(agent_deck=dict(SCOPE))
        with patch.object(agent_deck, "dashboard_command", side_effect=agent_deck.AgentDeckError("missing")):
            self.assertEqual(restore._pane_tmux_command(recipe), ["exec /bin/zsh"])

    def test_a_dashboard_pane_starts_in_home_and_others_keep_their_directory(self):
        self.assertEqual(restore._pane_cwd(pane(agent_deck=dict(SCOPE))), "/home/example")
        self.assertEqual(restore._pane_cwd(pane()), "/tmp")


if __name__ == "__main__":
    unittest.main()
