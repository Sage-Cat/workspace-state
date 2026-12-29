"""Keep Agent Deck session recovery separate from terminal window recovery."""
from __future__ import annotations

from typing import Any

from . import agent_deck


def scope_contains(recipe: dict[str, str], row: dict[str, Any]) -> bool:
    group = recipe["group"]
    return recipe["profile"] == row["profile"] and (
        not group or row["group"] == group or row["group"].startswith(group + "/"))


def scopes(sessions) -> list[dict]:
    return [pane["agent_deck"] for session in sessions for window in session.get("windows", [])
            for pane in window.get("panes", []) if "agent_deck" in pane]
