from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .util import atomic_json, data_home
from .social_apps import validate_social_apps
from .file_manager import validate_file_manager
from .vscode import validate_vscode
from .tmux_names import validate_pane_names
from .checkpoint import migrate, keep_generation, newer_version

SNAPSHOT_NAME = "current"


def path_for() -> Path:
    """Return the one canonical workspace-state recipe."""
    return data_home() / "snapshots" / f"{SNAPSHOT_NAME}.json"


class StateBusy(RuntimeError):
    """Another save holds the state lock and the caller chose not to wait."""


@contextmanager
def state_lock(*, wait: bool = True) -> Iterator[None]:
    """Serialize capture-through-publication across manual and hook saves."""
    root = data_home()
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    path = root / "state.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise StateBusy("another workspace save is running") from error
        yield
    finally:
        os.close(descriptor)


@contextmanager
def capture_lock(*, wait: bool = True, timeout: float | None = None) -> Iterator[None]:
    """Serialize desktop captures; VS Code and Nemo capture mark live windows.

    `timeout` bounds the wait; a checkpoint holds this lock only while it
    captures.
    """
    root = data_home()
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    descriptor = os.open(root / "capture.lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            blocking = wait and deadline is None
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if not wait or time.monotonic() >= deadline:
                    raise StateBusy("another workspace capture is running") from error
                time.sleep(0.1)
        yield
    finally:
        os.close(descriptor)


def validate(snapshot: dict[str, Any]) -> None:
    migrate(snapshot)  # Reject unknown schemas before interpreting their fields.
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("sessions", []), list):
        raise ValueError("workspace state has an invalid sessions collection")
    if "social_apps" in snapshot:
        validate_social_apps(snapshot["social_apps"])
    if "file_manager" in snapshot:
        validate_file_manager(snapshot["file_manager"])
    if "vscode" in snapshot:
        validate_vscode(snapshot["vscode"])
    if "agent_deck" in snapshot:
        from .agent_deck import validate as validate_agent_deck
        validate_agent_deck(snapshot["agent_deck"])
    sessions: set[str] = set()
    for session in snapshot.get("sessions", []):
        if not isinstance(session, dict) or not isinstance(session.get("name"), str):
            raise ValueError("workspace state contains an invalid tmux session")
        if session["name"] in sessions:
            raise ValueError(f"workspace state contains duplicate tmux session {session['name']!r}")
        if not isinstance(session.get("windows", []), list):
            raise ValueError(f"tmux session {session['name']!r} has invalid windows")
        identity = session.get("tmux_identity")
        if identity is not None and (
            not isinstance(identity, dict)
            or not all(isinstance(identity.get(key), str) and identity[key]
                       for key in ("server_pid", "server_start_tick", "session_id", "boot_id"))
        ):
            raise ValueError("Invalid tmux runtime identity")
        sessions.add(session["name"])
        window_indexes: set[int] = set()
        for window in session.get("windows", []):
            if (
                not isinstance(window, dict)
                or not isinstance(window.get("name"), str)
                or not isinstance(window.get("layout"), str)
                or not isinstance(window.get("panes"), list)
                or not window["panes"]
            ):
                raise ValueError(f"tmux session {session['name']!r} has an invalid window")
            if len(window["name"]) > 16384 or "\0" in window["name"]:
                raise ValueError("Invalid tmux window name")
            if "automatic_rename" in window and not isinstance(window["automatic_rename"], bool):
                raise ValueError("Invalid tmux window automatic_rename")
            try:
                window_index = int(window["index"])
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"tmux session {session['name']!r} has an invalid window index") from error
            if window_index in window_indexes:
                raise ValueError(f"tmux session {session['name']!r} has duplicate window indexes")
            window_indexes.add(window_index)
            pane_indexes: set[int] = set()
            for pane in window["panes"]:
                if (
                    not isinstance(pane, dict)
                    or not isinstance(pane.get("cwd"), str)
                    or not isinstance(pane.get("command"), str)
                ):
                    raise ValueError(f"tmux session {session['name']!r} has an invalid pane")
                try:
                    pane_index = int(pane["index"])
                except (KeyError, TypeError, ValueError) as error:
                    raise ValueError(f"tmux session {session['name']!r} has an invalid pane index") from error
                if pane_index in pane_indexes:
                    raise ValueError(f"tmux session {session['name']!r} has duplicate pane indexes")
                pane_indexes.add(pane_index)
                validate_pane_names(pane)
                if "agent_deck" in pane:
                    from .agent_deck import validate_dashboard
                    validate_dashboard(pane["agent_deck"])
                codex = pane.get("codex")
                session_id = codex.get("session_id") if isinstance(codex, dict) else None
                if codex is not None and (
                    not isinstance(codex, dict)
                    or session_id is not None
                    and (not isinstance(session_id, str) or not session_id)
                ):
                    raise ValueError(f"tmux session {session['name']!r} has an invalid Codex identity")
                conversation = pane.get("conversation")
                if conversation is not None:
                    from .capture import UUID_RE
                    from .conversations import PROVIDERS
                    if (not isinstance(conversation, dict)
                            or conversation.get("provider") not in (*PROVIDERS, "ambiguous")
                            or (conversation.get("provider") == "ambiguous"
                                and conversation.get("session_id") is not None)
                            or (conversation.get("session_id") is not None
                                and (not isinstance(conversation["session_id"], str)
                                     or not UUID_RE.fullmatch(conversation["session_id"])))
                            or (codex is not None and conversation.get("session_id") is not None)):
                        raise ValueError(f"tmux session {session['name']!r} has an invalid conversation identity")
    terminals = snapshot.get("terminals", [])
    if not isinstance(terminals, list):
        raise ValueError("workspace state has an invalid terminals collection")
    unknown: set[str] = set()
    for terminal in terminals:
        if not isinstance(terminal, dict):
            unknown.add("<invalid>")
        elif terminal.get("session") not in sessions:
            unknown.add(str(terminal.get("session")))
    if unknown:
        raise ValueError("terminal records reference missing tmux sessions: " + ", ".join(unknown))

    if "kitty_dashboards" in snapshot:
        from .lifecycle_kitty import validate as validate_kitty_dashboards
        validate_kitty_dashboards(snapshot["kitty_dashboards"])

    browsers = snapshot.get("browsers")
    chrome = snapshot.get("chrome")
    if browsers is not None:
        if not isinstance(browsers, dict):
            raise ValueError("workspace state has an invalid browsers collection")
        chrome = browsers.get("google_chrome")
    if chrome is not None:
        if not isinstance(chrome, dict) or not isinstance(chrome.get("profiles", []), list):
            raise ValueError("workspace state has an invalid Google Chrome collection")
        for profile in chrome.get("profiles", []):
            if (
                not isinstance(profile, dict)
                or not isinstance(profile.get("profile"), str)
                or not isinstance(profile.get("windows", []), list)
            ):
                raise ValueError("workspace state contains an invalid Google Chrome profile")
            for window in profile.get("windows", []):
                if not isinstance(window, dict) or not isinstance(window.get("tabs", []), list):
                    raise ValueError(
                        f"Google Chrome profile {profile['profile']!r} contains an invalid window"
                    )
                if not all(isinstance(tab, dict) for tab in window.get("tabs", [])):
                    raise ValueError(
                        f"Google Chrome profile {profile['profile']!r} contains an invalid tab"
                    )
    from .pending import validate as validate_pending
    validate_pending(snapshot)


def save(snapshot: dict[str, Any]) -> Path:
    from .lifecycle_store import configured as lifecycle_configured
    if lifecycle_configured():
        raise ValueError("legacy checkpoint publication is fenced by Workspace Lifecycle Manager")
    path = path_for()
    value = migrate(snapshot)
    value["name"] = SNAPSHOT_NAME
    value.pop("archived", None)
    value.pop("capture_warnings", None)  # Reported by the save; not a checkpoint fact.
    validate(value)
    if path.is_file():
        try:
            previous = json.loads(path.read_text())
        except (OSError, ValueError):
            previous = None
        newer = newer_version(previous)
        if newer is not None:
            # An older release must never replace semantics it cannot read.
            raise ValueError(f"refusing to overwrite workspace checkpoint version {newer} "
                             "with an older wsctl; install the newer release")
        try:
            validate(previous)
        except (ValueError, TypeError, AttributeError):
            pass
        else:
            atomic_json(data_home() / "recovery" / "current.last-good.json", previous)
            keep_generation(data_home() / "recovery" / "history", migrate(previous))
    atomic_json(path, value)
    return path


def load() -> dict[str, Any]:
    return load_with_bytes()[0]


def load_history(path: Path) -> dict[str, Any]:
    """Read a verified generation without replacing the current checkpoint."""
    from .checkpoint import history_generations
    for name, snapshot in history_generations(path.parent):
        if name == path.name:
            value = migrate(snapshot)
            validate(value)
            return value
    raise ValueError("requested workspace history generation was not found")


def load_with_bytes() -> tuple[dict[str, Any], bytes]:
    """Return the checkpoint and the exact bytes it was read from."""
    path = path_for()
    try:
        raw = path.read_bytes()
    except FileNotFoundError as error:
        raise FileNotFoundError("workspace state has not been saved yet; run 'wsctl save'") from error
    value = migrate(json.loads(raw))
    validate(value)
    return value, raw


def saved_session_names(snapshot: dict[str, Any]) -> list[str]:
    """Names of the tmux sessions restore recreates (`cli._restore_items`)."""
    return [item["name"] for item in snapshot.get("sessions", [])
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]]


def current_bytes() -> bytes | None:
    try:
        return path_for().read_bytes()
    except FileNotFoundError:
        return None
