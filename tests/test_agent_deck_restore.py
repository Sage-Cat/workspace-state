import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workspace_state import agent_deck, restore


PANEL = {"profile": "work", "group": "project"}


def pane(**changes):
    return dict({"index": 0, "cwd": "/tmp", "command": "zsh"}, **changes)


class AgentDeckRestoreTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}))
        self.config = directory / "workspace-state/agent-deck.toml"
        self.config.parent.mkdir()

    def test_saved_dashboard_preserves_shell_after_exit(self):
        with patch.object(agent_deck, "dashboard_command", return_value=["env", "agent-deck", "-p", "work"]), \
                patch.dict(os.environ, {"SHELL": "/bin/sh"}):
            self.assertEqual(restore._pane_tmux_command(pane(agent_deck=PANEL)),
                             ["env agent-deck -p work; exec /bin/sh"])
