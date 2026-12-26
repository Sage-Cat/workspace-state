"""A pretend session for lifecycle tests: GNOME with slots, desktop apps that open and close windows, a store."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from fake_desktop import FakeDesktopMixin, GAMES, MAIN, STUDY
from workspace_state import browser, desktop, discord_tray, lifecycle, lifecycle_runtime, lifecycle_store, social_apps, steps
from workspace_state.lifecycle_store import Configuration, Store, Workspace

SPARE = "Spare"


class LifecycleMixin(FakeDesktopMixin):
    """Starting an app shows the windows of `self.starts[app]`; closing a window removes it."""

    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root / "run"), "HOME": str(root),
                                                  "XDG_CONFIG_HOME": str(root / "config"),
                                                  "XDG_DATA_HOME": str(root / "data")}))
        (root / "run").mkdir(mode=0o700)
        self.main, self.study, self.games = (
            Workspace(name.lower(), name) for name in (MAIN, STUDY, GAMES))
        self.config = Configuration(
            {item.id: item for item in (self.main, self.study, self.games)},
            {"work": {"main": "active", "study": "active", "games": "parked"},
             "play": {"main": "background", "study": "parked", "games": "active"}}, {}, True, True)
        self.store = Store(root / "lifecycle")
        self.controller = lifecycle.Controller(self.config, self.store)
        self.starts: dict[str, list[tuple[int, dict]]] = {}
        self.launched: list[str] = []
        self.weights_at_start: list[int | None] = []
        self.closed: list[int] = []
        self.stubborn: set[int] = set()  # These windows ignore a request to close.
        self.edits: list[dict] = []
        self.announcements: list[list[dict]] = []
        self.weights: list[tuple] = []
        self.shell["capabilities"] = [desktop.MOVER_CAPABILITY]
        self.shell["monitors"] = [{"index": 2, "identity": {"connector": "HDMI-2", "serial": "display-1"}}]
        self.lock = threading.Lock()
        for target, name, effect in (
                (lifecycle_store, "session_id", lambda: "session"), (desktop, "close_window", self.close),
                (desktop, "edit_workspaces", self.edit), (social_apps, "launch_graphical_service", self.launch),
                (social_apps, "running_apps", lambda **_: set()), (discord_tray, "show_window", lambda: False),
                (social_apps, "_desktop_source", lambda _: Path("/fixture.desktop")),
                (lifecycle, "owner_conflicts", lambda **_: []),
                (lifecycle_runtime, "set_weights", lambda *arguments: self.weights.append(arguments))):
            self.enterContext(patch.object(target, name, side_effect=effect))
        self.enterContext(patch.object(desktop, "announced", self.announce))
        self.enterContext(patch.object(browser, "rows", return_value=[], create=True))
        self.enterContext(patch.object(steps, "CLOSE_SECONDS", .03))
        self.enterContext(patch.object(steps, "READ_SECONDS", 1))
        self.enterContext(patch.object(lifecycle, "MONITOR_STABLE_SECONDS", .002))
        self.enterContext(patch.object(lifecycle, "MONITOR_SECONDS", .02))
        self.end_app = self.enterContext(patch.object(lifecycle.lifecycle_force, "end_app", return_value=False))

    # GNOME

    def index(self, name):
        return next(slot["index"] for slot in self.shell["workspaces"] if slot["name"] == name)

    def names(self):
        return [slot["name"] for slot in self.shell["workspaces"]]

    def show(self, window_id, app_id, workspace=STUDY, **changes):
        with self.lock:
            window = super().show(window_id, app_id, workspace, **changes)
            window["workspace"] = self.index(workspace)
            return window

    def _move(self, window_id, target, *, key=None):
        with self.lock:
            window = next(item for item in self.shell["windows"] if item["id"] == window_id)
            window["workspace"] = self.index(target["workspace_name"])
        return super()._move(window_id, target, key=key)

    def close(self, window, *, workspace, epoch):
        self.closed.append(window["id"])
        if window["id"] not in self.stubborn:
            with self.lock:
                self.shell["windows"] = [item for item in self.shell["windows"] if item["id"] != window["id"]]
        return None

    def edit(self, shell, *, insert=(), remove=(), order=()):
        insert, remove = list(insert), list(remove)
        self.edits.append({"insert": insert, "remove": remove})
        with self.lock:
            used = {self.names()[window["workspace"]] for window in self.shell["windows"]}
            homes = {window["id"]: self.names()[window["workspace"]] for window in self.shell["windows"]}
            names = [name for name in order if name in insert or name in self.names()]
            names = [name for name in names if name not in remove or name in used]
            self.shell["workspaces"] = [{"index": index, "name": name} for index, name in enumerate(names)]
            for window in self.shell["windows"]:
                window["workspace"] = names.index(homes[window["id"]])
        return [{"name": name, "reason": "workspace_blocked"} for name in remove if name in used]

    def announce(self, windows, *, seconds, label="restore"):
        from contextlib import nullcontext
        self.announcements.append(list(windows))
        return nullcontext()

    def launch(self, command, purpose, **_):
        app = purpose.removeprefix("social-")
        self.launched.append(app)
        self.weights_at_start.append(lifecycle.LAUNCH_CPU_WEIGHT.get())
        for window_id, changes in self.starts.get(app, []):
            self.show(window_id, app, **changes)

    # Shortcuts

    def open_session(self, **states):
        """Workspaces that are open and saved, such as study="active"; the windows shown so far are theirs."""
        targets = {self.config.workspaces[key]: value for key, value in states.items()}
        self.store.choose(targets, None)
        for workspace, state in targets.items():
            self.store.join(workspace, state, {})
        self.assertIsNone(self.controller.checkpoint()["error"])

    def new_login(self):
        """The session has ended and another one begins: no window is open."""
        self.shell["windows"] = []
        self.closed.clear()
        self.moves.clear()

    def saved(self, workspace):
        """The desktop apps of the current save of a workspace, with their number of windows."""
        snapshot = self.store.recipe(workspace, self.store.read(workspace)["checkpoint"])
        return {app: len(record["windows"]) for app, record in snapshot.get("social_apps", {}).items()
                if record["windows"]}

    def row(self, report, workspace):
        return next(row for row in report["rows"] if row["id"] == workspace.id)
