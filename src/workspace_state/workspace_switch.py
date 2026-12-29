"""The lock of a switch, and the part of a snapshot that belongs to some windows."""
from __future__ import annotations

import copy
import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path

from . import social_apps, storage
from .util import data_home


def _directory() -> Path:
    return data_home() / "workspaces"


@contextmanager
def _switch_lock(*, timeout: float | None = None):
    """Take the switch lock; with `timeout`, wait that long for a running switch."""
    directory = _directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    # Ensure first-use directory entries survive a power interruption after
    # the archive is committed and before all windows have closed.
    for parent in (directory.parent, directory.parent.parent):
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    fd = os.open(directory / "switch.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if deadline is None or time.monotonic() >= deadline:
                    raise storage.StateBusy("another workspace switch is running") from error
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def _busy() -> bool:
    try:
        with (_directory() / "switch.lock").open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True


def _identity_ids(window: dict) -> set[str]:
    values = {str(value).lower() for value in window.get("app_ids", [])}
    values.update(str(window.get(key) or "").lower() for key in ("app_id", "wm_class", "wm_class_instance"))
    return values


def _project(snapshot: dict, select, *, include_detached: bool) -> dict:
    """Project per-window recipes and session ownership without renumbering GNOME."""
    from . import agent_deck_restore, pending
    from .snapshot_view import BROWSER_KEY, _browser_state, _terminal_records

    result = copy.deepcopy(snapshot)
    terminal_rows = _terminal_records(result)
    selected_terminals = [item for item in terminal_rows if select(item, item.get("placement"))]
    attached = {item["session"] for item in terminal_rows}
    selected_sessions = {item["session"] for item in selected_terminals}
    hidden_sessions = set()
    result["terminals"] = selected_terminals
    sessions = result.get("sessions", [])
    result["sessions"] = []
    for session in sessions:
        name = session["name"]
        if (name in selected_sessions or
                (name not in attached and include_detached and select(session, session.get("placement")))):
            result["sessions"].append(session)
        else:
            hidden_sessions.add(name)
    if "agent_deck" in result:
        visible = agent_deck_restore.scopes(result["sessions"])
        hidden = agent_deck_restore.scopes([item for item in sessions if item["name"] in hidden_sessions])
        result["agent_deck"]["sessions"] = [
            row for row in result["agent_deck"]["sessions"]
            if any(agent_deck_restore.scope_contains(scope, row) for scope in visible)
            or (include_detached and not any(agent_deck_restore.scope_contains(scope, row) for scope in hidden))
        ]
    chrome = _browser_state(result)
    if chrome:
        changed = False
        profiles = []
        for profile in chrome.get("profiles", []):
            old = profile.get("windows", [])
            windows = [item for item in old if select(item, {
                "workspace": item.get("workspace_index"), "workspace_name": item.get("workspace"),
            })]
            changed |= len(old) != len(windows)
            if windows:
                profiles.append({**profile, "windows": windows})
        if changed:
            chrome = {key: value for key, value in chrome.items() if key != "latest_observation"}
            result["version"] = 4
            result["browsers"] = {BROWSER_KEY: {**chrome, "profiles": profiles}}
            result.pop("chrome", None)
    for key in ("file_manager", "vscode", "kitty_dashboards"):
        if key in result:
            result[key]["windows"] = [item for item in result[key]["windows"]
                                     if select(item, item.get("placement"))]
    for item in (result.get("social_apps") or {}).values():
        old = item["windows"]
        item["windows"] = [window for window in old if select(window, window)]
        if old and not item["windows"]:
            item.update(running=False, mode="stopped")
    if "pending" in result:
        live = pending.live_keys(result, pending.CATEGORIES)
        entries = result["pending"]
        result["pending"] = {key: val for key, val in entries.items() if key in live}
    return result
