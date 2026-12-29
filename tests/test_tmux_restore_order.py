import unittest
from unittest.mock import patch

from workspace_state import restore, tmux_names
from workspace_state.util import CommandError


class TmuxRestoreOrderTests(unittest.TestCase):
    def test_each_pane_splits_the_previous_one_after_the_space_is_shared_out(self):
        window = {"panes": [{"index": index, "cwd": "/tmp"} for index in range(1, 6)], "layout": "saved-layout"}
        fresh = iter(["%10\n", "%11\n", "%12\n", "%13\n", "%14\n"])
        with patch.object(restore, "run", side_effect=lambda argv: next(fresh) if "#{pane_id}" in argv else "") as run, \
                patch.object(restore, "restore_pane_names") as names:
            restore._create_window_panes("@4", window)
        commands = [call.args[0] for call in run.call_args_list]
        splits = [argv[argv.index("-t") + 1] for argv in commands if argv[1] == "split-window"]
        self.assertEqual(splits, ["%10", "%11", "%12", "%13"])
        self.assertEqual([call.args for call in names.call_args_list],
                         [(f"%{index + 9}", "@4", window["panes"][index - 1]) for index in range(1, 6)])
        self.assertIn(["tmux", "set-option", "-w", "-t", "@4", "pane-base-index", "1"], commands)
        self.assertEqual(commands.count(["tmux", "select-layout", "-t", "@4", "tiled"]), 4)
        self.assertEqual(commands[-1], ["tmux", "select-layout", "-t", "@4", "saved-layout"])

    def test_a_changed_window_name_is_set_again_as_a_literal(self):
        name = "tab #{pane_id} #(printf expanded) ;"
        with patch.object(restore, "run") as run, patch.object(
                restore, "read_window_names", return_value={"name": "startup app name"}):
            restore._finish_created_window_name("@4", {"name": name})
        run.assert_called_once_with(["tmux", "rename-window", "-t", "@4",
                                     tmux_names.literal_tmux_argument(name, expands_formats=True)])

    def test_matching_creation_name_keeps_literal_tabs_and_newlines(self):
        name = "tab\tname\nwith delimiters"
        with patch.object(restore, "read_window_names", return_value={"name": name}), patch.object(restore, "run") as run:
            restore._finish_created_window_name("@4", {"name": name})
        run.assert_not_called()

    def test_window_rename_policy_restores_captured_boolean(self):
        for policy in (True, False):
            with self.subTest(policy=policy), patch.object(restore, "run") as run, patch.object(
                restore, "read_window_names", return_value={"name": "tab", "automatic_rename": policy},
            ):
                restore._restore_window_rename_policy("@4", {"automatic_rename": policy})
                run.assert_called_once_with(["tmux", "set-option", "-w", "-t", "@4", "automatic-rename",
                                             "on" if policy else "off"])

    def test_window_rename_policy_refuses_invalid_value(self):
        with patch.object(restore, "run") as run, self.assertRaisesRegex(CommandError, "Invalid saved"):
            restore._restore_window_rename_policy("@4", {"automatic_rename": "off"})
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
