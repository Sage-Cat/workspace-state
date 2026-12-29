from __future__ import annotations

from typing import Any

from .social_apps import validate_social_apps
from .file_manager import validate_file_manager
from .vscode import validate_vscode
from .tmux_names import validate_pane_names
from .checkpoint import migrate


class StateBusy(RuntimeError):
    """Another procedure still runs after the time that the caller waits for it."""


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
