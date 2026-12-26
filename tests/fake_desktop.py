"""A pretend GNOME for provider tests: a window list, an app start that adds windows, and a record of moves."""
from __future__ import annotations

import io
from contextlib import nullcontext, redirect_stdout
from unittest.mock import patch

from workspace_state import desktop, steps

MAIN, STUDY, GAMES = "Main", "Study", "Games"


def placement(workspace=STUDY, **changes):
    return {"workspace": (MAIN, STUDY, GAMES).index(workspace), "workspace_name": workspace, "monitor": 2,
            "monitor_identity": {"connector": "HDMI-2", "serial": "display-1", "product": "Left"},
            "monitor_geometry": {"x": 1920, "y": 0, "width": 1920, "height": 1080},
            "geometry": {"x": 1920, "y": 0, "width": 1920, "height": 1080},
            "geometry_relative": {"x": 0, "y": 0, "width": 1920, "height": 1080}, "state": "maximized", **changes}


class FakeDesktopMixin:
    """Mix into a TestCase. Waits are short and real, so threads behave as they do on a desktop."""

    def setUp(self):
        super().setUp()
        self.shell = {"available": True, "active_workspace": 0, "enable_epoch": "fixture", "other_windows": [],
                      "workspaces": [{"index": index, "name": name} for index, name in enumerate((MAIN, STUDY, GAMES))],
                      "monitors": [{"index": 2}], "windows": []}
        self.moves = []
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(desktop, "capture_shell", side_effect=lambda **_: self.shell))
        self.enterContext(patch.object(desktop, "place", side_effect=self._move))
        self.enterContext(patch.object(desktop, "announced", return_value=nullcontext()))
        self.enterContext(patch.object(steps, "POLL_SECONDS", .001))
        self.enterContext(patch.object(steps, "WINDOW_SECONDS", .05))
        self.enterContext(patch.object(steps, "COMPANION_SECONDS", .05))

    def _move(self, window_id, target, *, key=None):
        self.moves.append((window_id, target["workspace_name"]))
        return {"status": "applied"}

    def show(self, window_id, app_id, workspace=STUDY, **changes):
        """A window that the app has just opened."""
        window = {**placement(workspace), "id": window_id, "pid": 1000 + window_id, "app_ids": [app_id],
                  "title": "", **changes}
        self.shell["windows"] = [*self.shell["windows"], window]
        return window

    def restore(self, rows, desk=None):
        """Restore every row like a procedure does; return the windows and the sentences."""
        desk = desk or steps.Desktop()
        windows, notes = [], []
        for row in rows:
            try:
                window_id, note = steps.restore(row, desk)
                windows.append(window_id)
            except steps.NotDone as error:
                note = str(error)
            if note:
                notes.append(note)
        return windows, notes
