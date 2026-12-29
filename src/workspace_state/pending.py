"""Items that a save of the older commands kept although they were not open.

An item is a tmux session, a provider conversation, a VS Code window, a Nemo
window or a desktop app that had windows. The older checkpoints carried such an
item forward inline in its category and named it in the top-level `pending`
index. Nothing writes that index now; it is checked when an old checkpoint is
read, and `lifecycle migrate` uses it to tell what was really open.
"""
from __future__ import annotations

from collections.abc import Collection, Iterable
import hashlib
import json
import re
from typing import Any, Callable

from .capture import UUID_RE
from .conversations import PROVIDERS, identity, record

CATEGORIES = ("terminals", "vscode", "file-manager", "social-apps")
# A waiting launcher or a claimed Claude client that has not loaded its
# conversation is an attempt, not a live conversation: if it fails, the
# conversation must stay pending instead of counting as closed by the user.
UNSEEN_EVIDENCE = frozenset({"restore-wrapper", "resume-claim"})
_DIGEST = re.compile(r"[0-9a-f]{16}\Z")
_SOCIAL_ID = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")


def session_key(name: str) -> str:
    return f"session:{name}"


def conversation_item(found: tuple[str, str]) -> str:
    return f"{found[0]}:{found[1].lower()}"


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def deck_item(row: dict[str, Any]) -> str:
    fields = ("profile", "id", "tool", "native_id", "account", "group")
    return "agent-deck:" + _digest([row.get(key) for key in fields])


def dashboard_item(name: str, recipe: dict[str, str]) -> str:
    return "agent-deck-dashboard:" + _digest([name, recipe])


def vscode_key(item: dict[str, Any]) -> str:
    from .vscode import _identity
    try:
        value = _identity(item, wide=True)  # the same key for records with and without the text list
    except (KeyError, TypeError, AttributeError):
        value = item  # A record without the identity fields is its own identity.
    return "vscode:" + _digest(value)


def file_manager_key(window: dict[str, Any]) -> str:
    return "file-manager:" + _digest(window.get("locations"))


def social_key(app_id: str) -> str:
    return f"social-apps:{app_id}"


def category_of(item: object) -> str | None:
    """Return the category an item key belongs to; None for a malformed key."""
    if not isinstance(item, str):
        return None
    prefix, separator, rest = item.partition(":")
    if not separator or not rest:
        return None
    if prefix == "session":
        return "terminals"
    if prefix in PROVIDERS:
        return "terminals" if UUID_RE.fullmatch(rest) and rest == rest.lower() else None
    if prefix in {"agent-deck", "agent-deck-dashboard"}:
        return "terminals" if _DIGEST.fullmatch(rest) else None
    if prefix in {"vscode", "file-manager"}:
        return prefix if _DIGEST.fullmatch(rest) else None
    if prefix == "social-apps":
        return prefix if _SOCIAL_ID.fullmatch(rest) else None
    return None


def _panes(sessions: Iterable[dict[str, Any]]):
    for session in sessions:
        for window in session.get("windows", []):
            for pane in window.get("panes", []):
                yield session, window, pane


def live_keys(snapshot: dict[str, Any], categories: Collection[str]) -> set[str]:
    """Return the item keys that a fresh capture observed live."""
    keys: set[str] = set()
    if "terminals" in categories:
        keys.update(deck_item(row) for row in (snapshot.get("agent_deck") or {}).get("sessions", [])
                    if row["open"] and not row["archived"])
        for session in snapshot.get("sessions", []):
            keys.add(session_key(session["name"]))
        for session, _window, pane in _panes(snapshot.get("sessions", [])):
            if "agent_deck" in pane:
                keys.add(dashboard_item(session["name"], pane["agent_deck"]))
            found = identity(pane)
            if found and (record(pane) or {}).get("confidence") not in UNSEEN_EVIDENCE:
                keys.add(conversation_item(found))
    if "vscode" in categories:
        keys.update(vscode_key(item) for item in (snapshot.get("vscode") or {}).get("windows", []))
    if "file-manager" in categories:
        keys.update(file_manager_key(window)
                    for window in (snapshot.get("file_manager") or {}).get("windows", []))
    if "social-apps" in categories:
        keys.update(social_key(app_id) for app_id, value in (snapshot.get("social_apps") or {}).items()
                    if isinstance(value, dict) and value.get("mode") == "windowed")
    return keys


def _pane_items(name, pane):
    if "agent_deck" in pane:
        yield dashboard_item(name, pane["agent_deck"])
    if (found := identity(pane)) is not None:
        item = conversation_item(found)
        if category_of(item) is not None:
            yield item


def validate(snapshot: dict[str, Any]) -> None:
    """Every pending entry names exactly the saved data it keeps."""
    entries = snapshot.get("pending")
    if entries is None:
        return
    if not isinstance(entries, dict):
        raise ValueError("workspace state has an invalid pending index")
    sessions = {session["name"]: session for session in snapshot.get("sessions", [])}
    positions: dict[str, list[tuple[str, int]]] = {}
    for session, window, pane in _panes(sessions.values()):
        for item in _pane_items(session["name"], pane):
            positions.setdefault(item, []).append((session["name"], int(window["index"])))
    keys: dict[str, set[str]] = {}

    def category_keys(category: str, make: Callable[[dict[str, Any]], str]) -> set[str]:
        if category not in keys:
            windows = (snapshot.get(category.replace("-", "_")) or {}).get("windows", [])
            keys[category] = {make(window) for window in windows}
        return keys[category]

    for item, entry in entries.items():
        category = category_of(item)
        if (category is None or not isinstance(entry, dict) or entry.get("category") != category
                or not isinstance(entry.get("since"), str) or not entry["since"]):
            raise ValueError("workspace state has an invalid pending item")
        prefix, _separator, rest = item.partition(":")
        if prefix == "session":
            found = rest in sessions
        elif prefix in PROVIDERS:
            found = positions.get(item) == [(entry.get("session"), entry.get("window"))]
        elif prefix == "agent-deck-dashboard":
            found = (entry.get("session"), entry.get("window")) in positions.get(item, ())
        elif prefix == "agent-deck":
            found = any(deck_item(row) == item and row["open"] and not row["archived"]
                        for row in (snapshot.get("agent_deck") or {}).get("sessions", []))
        elif prefix == "vscode":
            found = item in category_keys("vscode", vscode_key)
        elif prefix == "file-manager":
            found = item in category_keys("file-manager", file_manager_key)
        else:
            found = ((snapshot.get("social_apps") or {}).get(rest) or {}).get("mode") == "windowed"
        if not found:
            raise ValueError(f"pending item {item} does not name saved data")
