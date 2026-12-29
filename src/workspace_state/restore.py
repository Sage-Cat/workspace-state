"""tmux sessions and the Alacritty windows that show them."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import uuid
from collections.abc import Collection
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any

from . import tmux_server
from .capture import _alacritty_ancestor
from .snapshot_view import _named_placement, _terminal_records
from .steps import Desktop, Row
from .tmux_names import literal_tmux_argument, read_window_names, restore_pane_names
from .util import CommandError, launch_graphical_service, run as _run, workspace_launch_matches


def run(argv: list[str]) -> str:
    command = tmux_server.on_workspace_socket(argv)
    # A command that creates a pane runs with the server environment: tmux
    # hands a pane the PATH of a detached client, whatever `-e` says.
    environment = tmux_server.pane_environment(command)
    return _run(command) if environment is None else _run(command, env=environment)


def _tmux_exists(name: str) -> bool:
    argv = tmux_server.on_workspace_socket(["tmux", "has-session", "-t", f"={name}:"])
    return subprocess.run(argv, capture_output=True).returncode == 0


TAB_ID_RE = re.compile(r"[0-9a-f]{32}")


def _dashboard_launch(pane: dict[str, Any]) -> list[str] | None:
    """The dashboard command, or None when the pane has none or Agent Deck is gone."""
    if "agent_deck" not in pane:
        return None
    from .agent_deck import AgentDeckError, dashboard_command
    try:
        return dashboard_command(pane["agent_deck"])
    except AgentDeckError:
        # The tab still opens as a shell; the missing dashboard is reported.
        return None


def _pane_tmux_command(pane: dict[str, Any]) -> list[str]:
    """The trailing arguments of a tmux command that creates `pane`.

    A shell with a saved tab ID is started as argv, so the pane process is the
    shell itself and carries the ID in its own environment. The ID is never set
    with `new-session -e`: tmux would put it in the session environment and
    every later tab would inherit it.
    """
    shell = os.environ.get("SHELL", "/bin/sh")
    if (dashboard := _dashboard_launch(pane)) is not None:
        # The end of the dashboard must not remove the saved tab.
        return [f"{shlex.join(dashboard)}; exec {shlex.quote(shell)}"]
    tab_id = pane.get("tab_id")
    if isinstance(tab_id, str) and TAB_ID_RE.fullmatch(tab_id):
        return ["env", f"WSCTL_TAB_ID={tab_id}", shell]
    return [f"exec {shlex.quote(shell)}"]


def _pane_cwd(pane: dict[str, Any]) -> str:
    """A dashboard always starts in the home directory, never in a stale cwd."""
    if "agent_deck" in pane:
        return os.environ.get("HOME") or str(Path.home())
    return pane["cwd"]


def _restore_window_rename_policy(target: str, window: dict[str, Any]) -> None:
    if "automatic_rename" not in window:
        return
    policy = window["automatic_rename"]
    if not isinstance(policy, bool):
        raise CommandError("Invalid saved tmux automatic_rename policy")
    run(["tmux", "set-option", "-w", "-t", target, "automatic-rename", "on" if policy else "off"])


def _finish_created_window_name(target: str, window: dict[str, Any]) -> None:
    # A creation name is already literal and disables automatic rename. Avoid
    # a redundant rename: tmux sanitizes tabs/newlines in rename-window, whereas
    # new-window -n can preserve a captured name containing those characters.
    if read_window_names(target, command_runner=run)["name"] != window["name"]:
        run(["tmux", "rename-window", "-t", target,
             literal_tmux_argument(window["name"], expands_formats=True)])
    _restore_window_rename_policy(target, window)


def _create_window_panes(target: str, window: dict[str, Any]) -> None:
    """Split the new window into the saved panes and give them their names and layout."""
    panes = sorted(window["panes"], key=lambda pane: int(pane["index"]))
    pane_id = run(["tmux", "display-message", "-p", "-t", target, "#{pane_id}"]).strip()
    created = {int(panes[0]["index"]): pane_id}
    # Pane indexes are relative to this window's base, which may differ
    # from the new server's global configuration.
    run(["tmux", "set-option", "-w", "-t", target, "pane-base-index", str(panes[0]["index"])])
    layout = window.get("layout") if len(panes) > 1 else None
    if layout:
        # Apply the saved dimensions before splitting. Tmux safely prunes
        # excess layout cells while this window still has one pane.
        run(["tmux", "select-layout", "-t", target, layout])
    for pane in panes[1:]:
        # Distribute space before the next split instead of repeatedly
        # halving one small pane until even a five-pane restore fails.
        run(["tmux", "select-layout", "-t", target, "tiled"])
        pane_id = run(["tmux", "split-window", "-d", "-t", pane_id, "-c", _pane_cwd(pane),
                       "-P", "-F", "#{pane_id}", *_pane_tmux_command(pane)]).strip()
        created[int(pane["index"])] = pane_id
    for pane in panes:
        restore_pane_names(created[int(pane["index"])], target, pane)
    if layout:
        # Layout strings are generated by tmux itself; tmux validates them.
        run(["tmux", "select-layout", "-t", target, layout])
    active = next((pane for pane in panes if pane.get("active")), None)
    if active:
        run(["tmux", "select-pane", "-t", created[int(active["index"])]])


def create_session(session: dict[str, Any]) -> None:
    """Create a saved tmux session that is not there, with its windows and panes."""
    name = session["name"]
    active = None
    for position, window in enumerate(session["windows"]):
        index = int(window["index"])
        first = min(window["panes"], key=lambda pane: int(pane["index"]))
        described = ["-n", literal_tmux_argument(window["name"], expands_formats=True), "-c", _pane_cwd(first)]
        if position:
            target = run(["tmux", "new-window", "-d", "-t", f"={name}:{index}", *described,
                          "-P", "-F", "#{window_id}", *_pane_tmux_command(first)]).strip()
        else:
            tmux_server.new_session(["-d", "-s", name, *described, *_pane_tmux_command(first)])
            target, actual = run(["tmux", "display-message", "-p", "-t", f"={name}:",
                                  "#{window_id} #{window_index}"]).split()
            if int(actual) != index:
                run(["tmux", "move-window", "-s", target, "-t", f"={name}:{index}"])
        _create_window_panes(target, window)
        _finish_created_window_name(target, window)
        if window.get("active"):
            active = target
    if active:
        run(["tmux", "select-window", "-t", active])


ALACRITTY = ("alacritty", "alacritty.desktop")


def terminal_command(name: str) -> list[str]:
    """Alacritty on the exact saved session; tmux sets the title and follows renames."""
    return ["/usr/bin/alacritty", "--title", name, "-o", "window.dynamic_title=true",
            "-e", "tmux", "attach-session", "-t", f"={name}:"]


def start_terminal(name: str) -> str:
    """Launch one Alacritty; return the random receipt that only its processes carry."""
    token = uuid.uuid4().hex
    launch_graphical_service(terminal_command(name), f"alacritty-{name}", workspace_launch=token)
    return token


def attached_pids(name: str) -> frozenset[int]:
    """The Alacritty processes that show this tmux session now."""
    clients = run(["tmux", "list-clients", "-t", f"={name}:", "-F", "#{client_pid}"]).split()
    return frozenset(pid for client in clients if (pid := _alacritty_ancestor(int(client))) is not None)


def _is_alacritty(window: dict[str, Any]) -> bool:
    values = [*window.get("app_ids", []), window.get("app_id"), window.get("wm_class")]
    return any(str(value).casefold() in ALACRITTY for value in values)


def open_terminal(name: str, attached: Collection[int], desk: Desktop) -> tuple[int, bool]:
    """Take a window that already shows the session, or open one; also say which it was.

    `attached` must be read before any launch of this procedure, so that two
    saved windows of one session never take each other's new window.
    """
    window_id = desk.take(lambda window: _is_alacritty(window) and window.get("pid") in attached)
    if window_id is not None:
        return window_id, True
    desk.check()
    token = start_terminal(name)
    return desk.wait_window(lambda: desk.take(
        lambda window: _is_alacritty(window) and workspace_launch_matches(window.get("pid"), token)),
        f"Terminal {name}"), False


def _bring_back(session: dict[str, Any], desk: Desktop) -> str:
    """Create a missing tmux session; a live one is attached as it is."""
    name = session["name"]
    if _tmux_exists(name):
        return name
    # The first session starts the tmux server, so only one goes first.
    with nullcontext() if tmux_server.server_running() else desk.turn("tmux-server"):
        create_session(session)
    return name


def _open_row(session: dict[str, Any], deck: bool, desk: Desktop) -> int:
    with tmux_server.workspace_socket() if deck else nullcontext():
        name = desk.once(("tmux", session["name"]), partial(_bring_back, session, desk))
        attached = desk.once(("attached", name), partial(attached_pids, name))
        return open_terminal(name, attached, desk)[0]


def rows(snapshot: dict[str, Any]) -> list[Row]:
    """The saved terminal windows. Their tabs come back as shells and dashboards.

    No conversation is resumed and no old command runs; the recipe keeps the
    native conversation IDs for a manual recovery.
    """
    from . import agent_deck
    names = snapshot.get("desktop", {}).get("workspace_names", [])
    sessions = {session["name"]: {**session, "windows": [
        {**window, "panes": [{key: value for key, value in pane.items() if key not in {"codex", "conversation"}}
                             for pane in window.get("panes", [])]}
        for window in session.get("windows", [])
    ]} for session in snapshot.get("sessions", [])}
    deck = "agent_deck" in snapshot or agent_deck.enabled()
    result = []
    for index, terminal in enumerate(_terminal_records(snapshot), 1):
        session = sessions.get(terminal["session"])
        placement = _named_placement(terminal.get("placement"), names)
        if not (placement or {}).get("workspace_name"):
            placement = None  # Nothing says where it belongs: it opens and is not moved.
        if session is None:
            continue
        result.append(Row(f"alacritty:{index}", f"Terminal {session['name']}", ALACRITTY, placement,
                          partial(_open_row, session, deck)))
    return result
