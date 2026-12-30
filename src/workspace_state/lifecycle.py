"""Coordinator of the workspace lifecycle, and its commands.

A save, a restore and a switch each run one way: every step is done once, a
step that surely did not happen becomes one sentence, and the rest goes on. Only
a system that does not respond, or a saved state that cannot be used, is critical.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, nullcontext, redirect_stdout, suppress
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
import json
import subprocess
import sys
import time
import traceback
from typing import Any

from . import (browser, desktop, lifecycle_external, lifecycle_force, lifecycle_runtime as runtime, lifecycle_save,
               lifecycle_store as state_store, login_status, social_apps, startup_control, steps, storage,
               workspace_switch)
from .lifecycle_hud import LoginReport, Report, SwitchReport, shown, switch_path
from .lifecycle_store import STATES, Configuration, StateError, Store, Workspace
from .session_ending import marker_active
from .steps import Critical, NotDone, Stopped
from .util import LAUNCH_CPU_WEIGHT, CommandError, environment_path

LIMIT_SECONDS = 3 * 60  # One restore or switch.
LOCK_SECONDS = 2 * LIMIT_SECONDS + 60  # The running procedure, and one that was already waiting.
SHELL_SECONDS = 60
MONITOR_SECONDS, MONITOR_STABLE_SECONDS = 10, .5
EXIT_CODES = {"ready": 0, "degraded": 3, "failed": 1}


def _session_ending() -> str | None:
    return "The session is ending" if marker_active() else None


def _check_session() -> None:
    if reason := _session_ending():
        raise Stopped(reason)


def _remove_old_browser_locks() -> None:
    """Remove the profile locks of Chrome and ChatGPT that are older than this boot.

    Such a lock names its process only by number. If another program has that
    number now, the app kills it: ChatGPT has ended a starting Chrome this way.
    """
    booted = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    for profile in ("google-chrome", "Codex"):
        lock = environment_path("XDG_CONFIG_HOME", Path.home() / ".config") / profile / "SingletonLock"
        with suppress(OSError):
            if lock.lstat().st_mtime < booted:
                lock.unlink()


@contextmanager
def procedure_lock(seconds: float) -> Iterator[None]:
    """Only one restore, switch or periodic save runs at a time. The final save never waits for it."""
    with workspace_switch._switch_lock(timeout=seconds):
        yield


# Another program that restores the same windows would open them twice.
COMPETING_UNITS = ("wsctl-gnome-session.service", "wsctl-checkpoint.timer", "wsctl-checkpoint.service",
                   "wsctl-login-finalize.service", "wsctl-shutdown-save.service", "wsctl-tmux-shutdown.service",
                   "kitty-restore-prepare.service", "kitty-restore-place.service")
OWNER_PROBE_SECONDS = 20


def _read_command(argv: list[str]) -> str:
    try:
        result = subprocess.run(argv, text=True, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise StateError(f"{argv[0]} does not answer") from error
    if result.returncode:
        raise StateError(f"{argv[0]} does not answer")
    return result.stdout


def _activity_workspaces_managed() -> bool:
    """Only a running overview in managed mode may share compact slots."""
    try:
        reply = _read_command(["/usr/bin/gdbus", "call", "--session", "--dest", "org.gnome.Shell",
                               "--object-path", "/org/sagecat/ActivityWorkspaces",
                               "--method", "org.sagecat.ActivityWorkspaces1.GetState"])
        state = json.loads(ast.literal_eval(reply.strip())[0])
        return state["version"] == 1 and state["managed_mode"] is True
    except (StateError, IndexError, KeyError, TypeError, ValueError, SyntaxError):
        return False


def _competing_units() -> Iterator[str]:
    for block in _read_command(["/usr/bin/systemctl", "--user", "show", "-p", "Id", "-p", "ActiveState",
                                "-p", "UnitFileState", "-p", "Job", *COMPETING_UNITS]).split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if (values.get("ActiveState") not in {"inactive", "failed"} or values.get("Job")
                or values.get("UnitFileState") in {"enabled", "enabled-runtime"}):
            yield f"{values.get('Id')} also restores windows"


def owner_conflicts(*, compact_workspaces: bool = False) -> list[str]:
    """Other programs that restore windows or own the workspace row. Raises StateError if a check has no answer."""
    conflicts = list(_competing_units())
    config = environment_path("XDG_CONFIG_HOME", Path.home() / ".config")
    data = environment_path("XDG_DATA_HOME", Path.home() / ".local/share")
    for directory, pattern, problem in (
            (config / "autostart", "*awsm*.desktop",
             lambda lines: "Hidden=true" not in lines and "starts Another Window Session Manager"),
            (data / "applications", "*chrome*.desktop",
             lambda lines: any(line.startswith("Exec=") and "--restore-last-session" in line for line in lines)
             and "lets Chrome restore its own windows")):
        for file in directory.glob(pattern):
            try:
                found = problem([line.strip() for line in file.read_text().splitlines()])
            except OSError:
                found = "cannot be read"
            if found:
                conflicts.append(f"{file.name} {found}")
    def extensions(state: str) -> list[str]:
        return _read_command(["/usr/bin/gnome-extensions", "list", f"--{state}"]).splitlines()

    if "another-window-session-manager@gmail.com" in extensions("enabled"):
        conflicts.append("Another Window Session Manager also restores windows")
    # GNOME turns the overview off while the screen is locked; it then owns nothing.
    if (compact_workspaces and "activity-workspaces@sagecat.local" in extensions("active")
            and not _activity_workspaces_managed()):
        conflicts.append("Activity Workspaces owns the workspace row; turn on its managed mode")
    try:  # Without a tmux server there is nothing to ask, and none is started.
        tmux = subprocess.run(["tmux", "show-options", "-gqv", "@continuum-restore"],
                              text=True, capture_output=True, timeout=3)
        if tmux.returncode == 0 and tmux.stdout.strip().lower() == "on":
            conflicts.append("tmux Continuum also restores terminals")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return conflicts


def _require_owner(config: Configuration, seconds: float = 0) -> None:
    """At login GNOME Shell can answer some seconds before it lists its extensions."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            conflicts = owner_conflicts(compact_workspaces=config.compact_workspaces)
            break
        except StateError as error:
            if time.monotonic() >= deadline:
                raise Critical(str(error)) from error
        time.sleep(1)
    if conflicts:
        raise Critical("; ".join(conflicts))


def _on(shell: dict, workspace: Workspace) -> list[dict]:
    """The windows on a workspace, without those that GNOME shows on all."""
    slots = {slot["index"] for slot in shell["workspaces"] if slot["name"] == workspace.name}
    return [window for window in shell["windows"] if window["workspace"] in slots and not window.get("sticky")]


def _leaving(shell: dict, workspace: Workspace) -> dict[int, dict]:
    """The windows that parking a workspace closes; an external app closes only through its helper."""
    return {window["id"]: window for window in _on(shell, workspace)
            if not lifecycle_save.external(workspace, window) or lifecycle_external.helper(workspace, window)}


class Controller:
    def __init__(self, config: Configuration, store: Store):
        self.config = config
        self.store = store

    def _applications(self, workspace: Workspace) -> list[state_store.Application]:
        return [app for app in self.config.applications.values() if app.workspace == workspace.id]

    # Saves

    def _save(self, workspaces: Collection[Workspace], check: Callable[[], None], *,
              final: bool = False) -> tuple[dict[str, list[str]], dict[str, str]]:
        """Read these workspaces once and write them together.

        Return what was not read, and why a workspace was not saved, both by workspace ID.
        """
        shell = desktop.capture_shell(timeout=2 if final else None)
        if not shell["available"]:
            raise Critical("GNOME Shell does not respond")
        opened = self.store.opened()
        previous, recorded = {}, {}
        for key, workspace in self.config.workspaces.items():  # A window may have come from any open workspace.
            try:
                if key in opened:
                    state = self.store.read(workspace)
                    recorded[key] = state["services"]
                    if state["checkpoint"]:
                        previous[key] = self.store.recipe(workspace, state["checkpoint"]), opened[key].windows
            except (OSError, RuntimeError, ValueError):
                pass  # Nothing to fall back on.
        services = {workspace.id: sorted(
            identifier for identifier, state in runtime.states(workspace, self._applications(workspace)).items()
            if state == "running" or state == "unknown" and identifier in recorded.get(workspace.id, ()))
            for workspace in workspaces}
        saved = lifecycle_save.save(shell, workspaces, previous, check, final=final)
        check()
        errors = self.store.save({workspace: (saved[workspace.id].snapshot, saved[workspace.id].windows,
                                              services[workspace.id]) for workspace in workspaces})
        return {identifier: item.notes for identifier, item in saved.items()}, errors

    def checkpoint(self, *, final: bool = False, workspace_id: str | None = None) -> dict:
        """Save every open workspace, or one of them."""
        if workspace_id:
            self.config.workspace(workspace_id)
        notes, failure = [], None
        try:
            if final:  # Stays true if the power-off stops this save.
                self.store.write_last_save([], "The power-off save did not finish")
            opened = self.store.opened()
            workspaces = [workspace for key, workspace in self.config.workspaces.items()
                          if key in opened and opened[key].state != "opening" and workspace_id in {None, key}]
            if workspace_id and not workspaces:
                raise StateError(f"{self.config.workspace(workspace_id).name} is not open")
            found, errors = self._save(workspaces, (lambda: None) if final else _check_session, final=final)
            notes = [f"{workspace.name}: {note}" for workspace in workspaces for note in found[workspace.id]]
            failure = "; ".join(f"{self.config.workspaces[key].name}: {text}" for key, text in errors.items()) or None
        except Stopped as error:
            return {"notes": [], "error": None, "skipped": str(error)}  # The final save takes over.
        except (OSError, RuntimeError, ValueError) as error:
            failure = str(error)
        if workspace_id is None:
            self.store.write_last_save(shown(notes), failure)
        return {"notes": notes, "error": failure}

    # Restore and switch

    def login(self) -> dict:
        """Open every workspace that was not parked."""
        report = LoginReport()
        report.last_save(self.store.last_save())
        with self._reported(report), procedure_lock(LOCK_SECONDS):
            self.store.clear_opened()
            _remove_old_browser_locks()
            self._run(report, lambda: startup_control.abort_requested(report.context), login=True)
        return {"state": report.state, "message": report.message, "rows": report.rows}

    def apply(self, targets: dict[str, str], profile: str | None = None) -> dict:
        """Record a choice and bring every workspace to its chosen state."""
        chosen_at = login_status._now()
        self.store.choose({self.config.workspace(key): state for key, state in targets.items()}, profile)
        report = SwitchReport(profile)
        with self._reported(report), procedure_lock(LOCK_SECONDS):
            if not any(self._work()) and (done := _finished_since(chosen_at)):
                return done  # The switch that ran before this one has already applied it.
            self._run(report, lambda: False)
        return report.document()

    def recover(self, workspace_id: str, digest: str) -> dict:
        """Take an older save; a workspace that is not parked opens what is missing."""
        workspace = self.config.workspace(workspace_id)
        report = SwitchReport(None)
        with procedure_lock(LOCK_SECONDS):
            self.store.select(workspace, digest)
            self.store.leave([workspace_id])
            with self._reported(report):
                self._run(report, lambda: False)
        return report.document()

    @contextmanager
    def _reported(self, report: Report) -> Iterator[None]:
        """Whatever ends a procedure early is its red result."""
        try:
            yield
        except Stopped as error:
            report.end(str(error))
        except Exception as error:
            if not isinstance(error, (CommandError, OSError)):
                traceback.print_exc(file=sys.stderr)
            report.end(str(error) or type(error).__name__, failed=True)

    def _work(self) -> tuple[dict[Workspace, str], dict[Workspace, str], dict[Workspace, str], dict[Workspace, str]]:
        """What to park, open and re-weight, and the workspaces whose state cannot be read, each with its state."""
        opened = self.store.opened()
        park, start, weigh, damaged = {}, {}, {}, {}
        for key, workspace in self.config.workspaces.items():
            try:
                desired = self.store.read(workspace)["desired"]
            except (OSError, StateError) as error:
                damaged[workspace] = str(error)
                continue
            current = opened[key].state if key in opened else None
            if desired == "parked":
                if current:
                    park[workspace] = current
            elif current in {None, "opening"}:
                start[workspace] = desired
            elif current != desired:
                weigh[workspace] = desired
        return park, start, weigh, damaged

    def _run(self, report: Report, aborted: Callable[[], bool], *, login: bool = False) -> None:
        """One pass. The caller holds the procedure lock."""
        deadline = time.monotonic() + LIMIT_SECONDS

        def stop() -> str | None:
            while True:
                if aborted():
                    return "You stopped the restore"
                if time.monotonic() >= deadline:
                    raise Critical(f"Not finished within {LIMIT_SECONDS // 60} minutes")
                if not _session_ending():
                    return None
                time.sleep(steps.POLL_SECONDS)  # No step begins now; a cancelled log-out lets the rest go on.

        park, start, weigh, damaged = self._work()
        for workspace, message in ((workspace, message) for group, message in (
                (park, "Parking"), (start, "Opening"), (weigh, "Changing the priority")) for workspace in group):
            report.add(workspace.id, workspace.name, message=message)
        for workspace, message in damaged.items():
            report.add(workspace.id, workspace.name)
            report.update(workspace.id, state="failed", message=message)
        report.progress("Restoring workspaces" if login else "Switching workspaces")
        touched = {workspace.name for workspace in (*park, *start)}
        names = {key: workspace.name for key, workspace in self.config.workspaces.items()}
        desk = steps.Desktop(others={names[key] for key in self.store.opened() if key in names} - touched, stop=stop)
        windows: dict[Workspace, dict[int, int]] = {workspace: {} for workspace in start}
        try:
            if login:
                _wait_for_shell(desk)
            if park or start or weigh:
                _require_owner(self.config, OWNER_PROBE_SECONDS if login else 0)
            saves = self._saves_to_open(report, start)
            if login:
                _wait_for_monitors(desk, saves.values())
            present = {window["id"] for window in desk.shell()["windows"]} if park else set()
            self._add_slots(desk, saves)
            self._save_and_leave(report, park, desk)
            self._open_and_close(report, desk, park, present, {
                workspace: (start[workspace], saves[workspace]) for workspace in saves}, windows)
        except Stopped:
            self._stay_as_they_are(start, windows)
            raise
        for workspace, state in weigh.items():
            self.store.join(workspace, state)
            report.update(workspace.id, state="ready", message=state.capitalize())
        self._set_weights()
        self._remove_slots()
        report.end("Finished")

    def _stay_as_they_are(self, start: dict[Workspace, str], windows: dict[Workspace, dict[int, int]]) -> None:
        """You stopped the restore: from now on a workspace is what is open on it, and its last save is history."""
        opened = self.store.opened()
        for workspace, state in start.items():
            if workspace.id not in opened:
                try:
                    self.store.start_opening(workspace)
                except StateError:
                    continue
            elif opened[workspace.id].state != "opening":
                continue
            self.store.join(workspace, state, windows[workspace])

    def _saves_to_open(self, report: Report, start: Collection[Workspace]) -> dict[Workspace, dict]:
        """The save of each workspace to open. Its opening has begun, so the autosave leaves it alone."""
        saves = {}
        for workspace in start:
            try:
                digest = self.store.start_opening(workspace)["checkpoint"]
                saves[workspace] = self.store.recipe(workspace, digest) if digest else {}
            except (StateError, ValueError) as error:
                report.update(workspace.id, state="failed", message=str(error))
                continue
            self.store.join(workspace, "opening", {})
        return saves

    def _left(self, saves: dict[Workspace, dict]) -> set[tuple[Workspace, str]]:
        """An app such as Discord has one window, but an older save may still show it on a workspace it has left."""
        apps = {app.id for app in social_apps.configured_apps() if not app.independent_windows}
        saved_at = {workspace: self.store.read(workspace)["saved_at"] or "" for workspace in saves}
        newest: dict[str, str] = {}
        for workspace, snapshot in saves.items():
            for app, record in (snapshot.get("social_apps") or {}).items():
                if record["windows"] and not record.get("elsewhere"):
                    newest[app] = max(newest.get(app, ""), saved_at[workspace])
        return {(workspace, app) for workspace, snapshot in saves.items() for app in snapshot.get("social_apps") or ()
                if app in apps and saved_at[workspace] < newest.get(app, "")}

    def _save_and_leave(self, report: Report, park: dict[Workspace, str], desk: steps.Desktop) -> None:
        """Save what is about to close. A workspace that could not be saved keeps its windows."""
        for workspace, state in park.items():
            if state == "opening":
                report.update(workspace.id, note="It was not fully open, so its previous save is kept")
        if whole := [workspace for workspace, state in park.items() if state != "opening"]:
            notes, errors = self._save(whole, desk.check)
            for workspace in whole:
                for note in notes[workspace.id]:
                    report.update(workspace.id, note=note)
                if workspace.id in errors:
                    report.update(workspace.id, state="failed", message=f"Not saved, so it stays open: {errors[workspace.id]}")
                    del park[workspace]
        self.store.leave([workspace.id for workspace in park])

    def _add_slots(self, desk: steps.Desktop, start: Collection[Workspace]) -> None:
        shell = desk.shell()
        present = {slot["name"] for slot in shell["workspaces"]}
        refused = desktop.edit_workspaces(shell, insert=[item.name for item in start if item.name not in present],
                                          order=[item.name for item in self.config.workspaces.values()])
        if refused:
            raise Critical(f"GNOME did not add the workspace {refused[0]['name']}: {refused[0]['reason']}")

    def _remove_slots(self) -> None:
        """Compact mode shows no empty parked workspaces. GNOME keeps one that still has a window."""
        if not self.config.compact_workspaces:
            return
        shell, opened = desktop.capture_shell(), self.store.opened()
        present = {slot["name"] for slot in shell["workspaces"]}
        desktop.edit_workspaces(shell, order=[item.name for item in self.config.workspaces.values()], remove=[
            item.name for key, item in self.config.workspaces.items() if key not in opened and item.name in present])

    def _open_and_close(self, report: Report, desk: steps.Desktop, park: Collection[Workspace], present: set[int],
                        start: dict[Workspace, tuple[str, dict]], windows: dict[Workspace, dict[int, int]]) -> None:
        """Every window is a job of its own, and all of them run at the same time.

        Only a window that was `present` before the save closes: a newer one may not be in it.
        """
        shell, jobs, rows = desk.shell(), {}, []
        leaving = {window_id: (workspace, window) for workspace in park
                   for window_id, window in _leaving(shell, workspace).items() if window_id in present}
        closing = {window_id: window for window_id, (_, window) in leaving.items()}
        kept = {window_id for workspace in park for window_id in _leaving(shell, workspace)} - leaving.keys()
        for window_id, (workspace, window) in leaving.items():
            desk.claim(window_id)
            jobs[workspace, "close", window_id] = partial(
                self._close, workspace, window, desk, closing, kept, park, shell["enable_epoch"])
        for workspace in park:
            for window in _on(shell, workspace):
                if window["id"] not in leaving:
                    reason = "external_app_ids excludes it" if window["id"] in present else "it opened after the save"
                    report.update(workspace.id, note=f"{lifecycle_save.label(window)} stays open: {reason}")
        for workspace in park:
            if self._applications(workspace):
                jobs[workspace, "stop", None] = partial(runtime.stop_all, workspace)
        left_apps = self._left({workspace: snapshot for workspace, (_, snapshot) in start.items()})
        together = [snapshot for _, snapshot in start.values()]
        for workspace, (state, snapshot) in start.items():
            services = self.store.read(workspace)["services"]
            for app in self._applications(workspace):
                if app.stateless and app.id in services:
                    jobs[workspace, "start", app.id] = partial(runtime.start, workspace, app)
            for position, (_, app), row in lifecycle_save.rows(snapshot, together):
                if (workspace, app) in left_apps:
                    continue
                rows.append(replace(row, identifier=f"{workspace.id}/{row.identifier}",
                                    placement={**(row.placement or {}), "workspace_name": workspace.name}))
                jobs[workspace, "open", position] = partial(
                    self._open, rows[-1], desk, closing, workspace.cpu_weight(state))
        left = Counter(workspace for workspace, _, _ in jobs)

        def finish(workspace: Workspace) -> None:
            if workspace in start:
                self.store.join(workspace, start[workspace][0], windows[workspace])
            notes = next(row["notes"] for row in report.rows if row["id"] == workspace.id)
            report.update(workspace.id, state="degraded" if notes else "ready",
                          message="Open" if workspace in start else "Parked")

        for workspace in (*park, *start):
            report.update(workspace.id, total=left[workspace])
            if not left[workspace]:
                finish(workspace)
        with steps.announced(rows):
            for (workspace, kind, item), answer, error in steps.side_by_side(jobs, desk.check):
                if isinstance(error, (Critical, Stopped)):
                    raise error
                note = str(error) if error else None
                if error and not isinstance(error, NotDone):
                    traceback.print_exception(error, file=sys.stderr)
                    note = f"One step of {workspace.name} failed: {note or type(error).__name__}"
                if kind == "open" and answer:
                    window_id, note = answer
                    windows[workspace][window_id] = item
                report.update(workspace.id, done=1, note=note)
                left[workspace] -= 1
                if not left[workspace]:
                    finish(workspace)

    def _open(self, row: steps.Row, desk: steps.Desktop, closing: dict[int, dict],
              weight: int) -> tuple[int, str | None]:
        LAUNCH_CPU_WEIGHT.set(weight)

        def free() -> bool | None:
            """An app that is still closing its window would show that one instead of a new one."""
            return None if any(workspace_switch._identity_ids(window) & set(row.app_ids)
                               for window in list(closing.values())) else True

        desk.wait(free, LIMIT_SECONDS)
        return steps.restore(row, desk)

    def _close(self, workspace: Workspace, window: dict, desk: steps.Desktop, closing: dict[int, dict],
               kept: set[int], park: Collection[Workspace], epoch: str) -> None:
        label = lifecycle_save.label(window)
        if title := window.get("title"):
            label = f"{label} “{title[:60]}”"

        def gone() -> bool | None:
            return True if window["id"] not in {item["id"] for item in desk.shell()["windows"]} else None

        try:
            desk.check()
            if lifecycle_external.helper(workspace, window):
                lifecycle_external.stop(workspace, window, epoch, label)
                return
            try:
                refused = desktop.close_window(window, workspace=workspace.name, epoch=epoch)
            except CommandError as error:
                raise Critical(f"the window mover does not respond: {error}") from error
            if refused:  # The app was not asked, for example because you have just moved its window.
                raise NotDone(f"{label} stays open: {refused}")

            def end() -> bool:
                shell, names = desk.shell(), {other.name for other in park}
                parked = {slot["index"] for slot in shell["workspaces"] if slot["name"] in names}
                small = [item for item in shell["other_windows"]  # Dialogs and tool windows.
                         if not item["sticky"] and item["workspace"] not in parked]
                return lifecycle_force.end_app(window, [*shell["windows"], *small], {
                    window_id for other in park for window_id in _leaving(shell, other)} - kept)

            # The windows of one app share its end.
            if not desk.wait(gone, steps.CLOSE_SECONDS) and not desk.once(("end", window["pid"]), end):
                raise NotDone(f"{label} stays open")
        except NotDone:  # Another window of its app must not end the app now.
            kept.add(window["id"])
            raise
        finally:
            closing.pop(window["id"], None)

    def _set_weights(self) -> None:
        """An app gets the higher weight of the workspaces that it has windows on."""
        shell, opened = desktop.capture_shell(), self.store.opened()
        states = {workspace: opened[key].state for key, workspace in self.config.workspaces.items()
                  if key in opened and opened[key].state in STATES}
        weights = {workspace.name: workspace.cpu_weight(state) for workspace, state in states.items()}
        slots = {slot["index"]: slot["name"] for slot in shell["workspaces"]}
        runtime.set_weights(
            [(window["pid"], weights.get(slots.get(window["workspace"]), 100)) for window in shell["windows"]],
            [(workspace, state) for workspace, state in states.items() if self._applications(workspace)])

    # Other commands

    def list(self) -> dict:
        shell = desktop.capture_shell()
        slots = {slot["index"]: slot["name"] for slot in shell["workspaces"]}
        windows = Counter(slots.get(window["workspace"]) for window in shell["windows"] if not window.get("sticky"))
        try:
            opened = self.store.opened()
        except StateError:
            opened = {}
        rows = []
        for key, workspace in self.config.workspaces.items():
            try:
                state = self.store.read(workspace)
            except (OSError, StateError):
                state = {"desired": "unknown", "checkpoint": None}
            rows.append({"id": key, "name": workspace.name, "desired": state["desired"],
                         "open": key in opened and opened[key].state in STATES, "windows": windows[workspace.name],
                         "runtime": [{"id": app, "state": value} for app, value in runtime.states(
                             workspace, self._applications(workspace)).items()],
                         "checkpoint": state["checkpoint"] is not None})
        return {"version": 2, "enabled": self.config.enabled, "busy": workspace_switch._busy(),
                "compact_workspaces": self.config.compact_workspaces, "profiles": [*self.config.profiles],
                "profile_workspaces": {name: [key for key in self.config.workspaces if targets[key] != "parked"]
                                       for name, targets in self.config.profiles.items()},
                "current_profile": self._current_profile({row["id"]: row["desired"] for row in rows}),
                "last_save": self.store.last_save(), "workspaces": rows}

    def windows(self, workspace_id: str | None = None, digest: str | None = None) -> dict:
        """What the current saves hold, or one older save. Reads files only."""
        rows = []
        for workspace in [self.config.workspace(workspace_id)] if workspace_id else self.config.workspaces.values():
            row = {"id": workspace.id, "name": workspace.name, "digest": digest, "saved_at": None,
                   "windows": [], "error": None}
            rows.append(row)
            try:
                state = {} if digest else self.store.read(workspace)
                row["digest"] = digest or state["checkpoint"]
                if row["digest"]:
                    snapshot = self.store.recipe(workspace, row["digest"])
                    row["windows"] = [{**window, "id": f"{workspace.id}/{window['id']}"}
                                      for window in lifecycle_save.listed(snapshot)]
                    row["saved_at"] = state.get("saved_at") or snapshot.get("created_at")
            except (OSError, ValueError, RuntimeError) as error:
                row["error"] = str(error)
        return {"version": 1, "workspaces": rows}

    def _current_profile(self, desired: dict[str, str]) -> str | None:
        matches = [name for name, targets in self.config.profiles.items() if targets == desired]
        chosen = self.store.profile()
        return chosen if chosen in matches else matches[0] if len(matches) == 1 else None

    def launch(self, workspace_id: str, app_id: str) -> dict:
        """Start a configured background service of an open workspace."""
        workspace = self.config.workspace(workspace_id)
        app = self.config.applications.get(app_id)
        if app is None or app.workspace != workspace_id:
            raise StateError(f"{app_id} is not configured for {workspace.name}")
        if self.store.read(workspace)["desired"] == "parked":
            raise StateError(f"{workspace.name} is parked")
        runtime.start(workspace, app)
        self.store.add_service(workspace, app_id)
        self._set_weights()
        return {"application": app_id, "state": runtime.states(workspace, [app])[app_id]}

    def migrate(self, *, source: Path, apply: bool) -> dict:
        """Import the state of the older commands. A workspace with an unfinished switch there starts parked."""
        from .lifecycle_migration import plan_migration
        manifest = plan_migration(source, {key: item.name for key, item in self.config.workspaces.items()})
        entries = {self.config.workspace(key): {**entry, "desired": "parked" if entry.get("transition")
                                                or entry.get("attention") else entry["desired"]}
                   for key, entry in manifest["workspaces"].items()}
        conflicts = [workspace.id for workspace in entries if self.store.exists(workspace)]
        if apply:
            if self.config.enabled:
                raise StateError("disable lifecycle mode before importing legacy state")
            if conflicts:
                raise StateError("these workspaces already have a state: " + ", ".join(conflicts))
            self.store.save_migration(manifest, entries)
        # The manifest holds private saves and is not printed.
        return {"workspace_count": len(entries), "unassigned": len(manifest["unassigned"]),
                "warnings": len(manifest["warnings"]), "applied": apply, "destination_conflicts": conflicts,
                "workspaces": [{"id": workspace.id, "desired": entry["desired"],
                                "recipe": entry.get("snapshot") is not None,
                                "attention_count": len(entry.get("attention", []))}
                               for workspace, entry in entries.items()]}


def _finished_since(chosen_at: str) -> dict | None:
    """The result of the last switch, if it ended after this choice."""
    try:
        document = json.loads(switch_path().read_text())
        if (document["state"] != "running"
                and datetime.fromisoformat(document["updated_at"]) >= datetime.fromisoformat(chosen_at)):
            return document
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return None


def _wait_for_shell(desk: steps.Desktop) -> None:
    shell = desk.wait(lambda: state if (state := desktop.capture_shell())["available"] else None, SHELL_SECONDS)
    if shell is None:
        raise Critical("GNOME Shell does not respond")
    if desktop.MOVER_CAPABILITY not in shell.get("capabilities", []):
        raise Critical("The window mover of this session is another version; log out and in again")


def _wait_for_monitors(desk: steps.Desktop, saves: Collection[dict]) -> None:
    """Wait until the saved monitors are connected and settled, or go on with those that are there."""
    wanted = [identity for snapshot in saves for _, record in lifecycle_save.records(snapshot)
              if (identity := desktop._monitor_identity(browser.browser_window_placement(record) or record.get("placement") or record))]
    since: tuple[str, float] = ("", 0)

    def settled() -> bool | None:
        nonlocal since
        shell = desk.shell()
        signature = desktop.desktop_topology_signature(shell)
        if signature != since[0]:
            since = signature, time.monotonic()
        ready = all(desktop._monitor_for_identity(identity, shell["monitors"]) for identity in wanted)
        return True if ready and time.monotonic() - since[1] >= MONITOR_STABLE_SECONDS else None

    desk.wait(settled, MONITOR_SECONDS)


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _print_windows(workspaces: list[dict]) -> None:
    """The saved windows as a table; titles come from web pages, so nothing unprintable goes to the terminal."""
    def line(text: str) -> None:
        print("".join(character if character.isprintable() else " " for character in text).rstrip())

    for row in workspaces:
        if row["error"] or not row["digest"]:
            line(f"{row['name']}: {row['error'] or 'no save yet'}")
            continue
        saved_at = row["saved_at"] and datetime.fromisoformat(row["saved_at"]).astimezone().strftime("%Y-%m-%d %H:%M")
        line(f"{row['name']}: saved {saved_at or 'earlier'}, windows: {len(row['windows'])}")
        width = max((len(window["label"]) for window in row["windows"]), default=0)
        for window in row["windows"]:
            place, tabs = window["place"], window["content"].get("tabs")
            identity = place.get("monitor")
            monitor = desktop.monitor_label({"monitor_identity": identity}) if identity else "no saved monitor"
            line("  ".join(("", window["label"].ljust(width), ", ".join(filter(None, (
                monitor, place.get("state"), f"tabs: {len(tabs)}" if tabs else None))))))


def cmd_lifecycle(args: argparse.Namespace) -> int:
    command = args.lifecycle_command
    path = state_store.config_path()
    if command == "list" and not path.exists() and not path.is_symlink():
        state_store.configured()  # A missing configuration beside saved states is an error.
        _print({"version": 2, "enabled": False, "busy": False, "compact_workspaces": False, "profiles": [],
                "profile_workspaces": {}, "current_profile": None, "last_save": None, "workspaces": []})
        return 0
    try:
        config = state_store.load_config()
        if not config.enabled and command not in {"list", "doctor", "history", "windows", "migrate"}:
            raise StateError("workspace lifecycle is disabled in lifecycle.toml")
    except StateError as error:
        if command == "login":
            LoginReport().end(str(error), failed=True)
        raise
    controller = Controller(config, Store())
    code = 0
    # The providers print their progress; stdout holds one JSON document.
    with redirect_stdout(sys.stderr):
        if command == "list":
            result = controller.list()
        elif command == "doctor":
            result = {"enabled": config.enabled, "workspaces": [*config.workspaces],
                      "conflicts": owner_conflicts(compact_workspaces=config.compact_workspaces)}
        elif command == "history":
            result = {"workspace": args.workspace,
                      "generations": controller.store.history(config.workspace(args.workspace))}
        elif command == "windows":
            result = controller.windows(args.workspace, args.digest)
            code = 1 if any(row["error"] for row in result["workspaces"]) else 0
        elif command == "migrate":
            result = controller.migrate(source=args.source or state_store.data_home(), apply=args.apply)
        elif command == "launch":
            result = controller.launch(args.workspace, args.application)
        elif command == "checkpoint":
            try:
                with nullcontext() if args.final else procedure_lock(0 if args.auto else LOCK_SECONDS):
                    result = controller.checkpoint(final=args.final, workspace_id=args.workspace)
            except storage.StateBusy as error:
                if not args.auto:
                    raise
                result = {"notes": [], "error": None, "skipped": str(error)}
            code = 1 if result["error"] else 0
        else:
            if command == "login":
                result = controller.login()
            elif command == "recover":
                result = controller.recover(args.workspace, args.digest)
            elif command == "set":
                result = controller.apply({args.workspace: args.state})
            else:
                profile = args.profile
                if profile is not None and profile not in config.profiles:
                    raise StateError(f"unknown profile {profile!r}")
                result = controller.apply(config.profiles[profile] if profile else dict(args.targets), profile)
            code = EXIT_CODES[result["state"]]
    if command == "windows" and not args.json:
        _print_windows(result["workspaces"])
    else:
        _print(result)
    return code


def _target(value: str) -> tuple[str, str]:
    workspace, _, state = value.partition("=")
    if state not in STATES:
        raise argparse.ArgumentTypeError(f"write WORKSPACE=STATE with one of {', '.join(sorted(STATES))}")
    return workspace, state


def add_parser(sub) -> None:
    parser = sub.add_parser("lifecycle", help="save, restore and switch whole workspaces")
    commands = parser.add_subparsers(dest="lifecycle_command", required=True)
    commands.add_parser("list", help="show every workspace, profile and the last save").add_argument(
        "--json", action="store_true", help="structured output (default)")
    commands.add_parser("doctor", help="look for other programs that restore windows")
    change = commands.add_parser("apply", help="apply a profile or the chosen state of some workspaces")
    group = change.add_mutually_exclusive_group(required=True)
    group.add_argument("--profile")
    group.add_argument("targets", nargs="*", default=[], type=_target, metavar="WORKSPACE=STATE")
    one = commands.add_parser("set", help="activate, background or park one workspace")
    one.add_argument("workspace")
    one.add_argument("state", choices=sorted(STATES))
    commands.add_parser("profile", help="apply a profile").add_argument("profile")
    save = commands.add_parser("checkpoint", help="save the open workspaces")
    save.add_argument("--workspace", help="save only this one")
    save.add_argument("--auto", action="store_true", help="skip the save while a restore or a switch runs")
    save.add_argument("--final", action="store_true", help="the session is ending: save at once")
    commands.add_parser("login", help="open the workspaces that are not parked")
    migrate = commands.add_parser("migrate", help="inspect the state of the older commands, or import it")
    migrate.add_argument("--source", type=Path)
    migrate.add_argument("--apply", action="store_true")
    commands.add_parser("history", help="list the kept saves of a workspace").add_argument("workspace")
    windows = commands.add_parser("windows", help="show the windows that the saves hold; changes nothing")
    windows.add_argument("workspace", nargs="?")
    windows.add_argument("digest", nargs="?", help="an older save from `wsctl lifecycle history`")
    windows.add_argument("--json", action="store_true", help="structured output with the whole content")
    recovery = commands.add_parser("recover", help="go back to an older save")
    recovery.add_argument("workspace")
    recovery.add_argument("digest")
    launch = commands.add_parser("launch", help="start a configured background service of a workspace")
    launch.add_argument("workspace")
    launch.add_argument("application")
    parser.set_defaults(func=cmd_lifecycle)
