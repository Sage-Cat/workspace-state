"""Edit physical GNOME slots without changing the lifecycle's logical identities."""
from __future__ import annotations

from collections.abc import Iterable

from . import desktop, workspace_switch as switch
from .lifecycle_store import StateError


def _topology(shell: dict) -> list[str]:
    """Return ordered explicit names, using empty strings for unnamed slots."""
    if shell.get("available") is not True:
        raise StateError("GNOME workspace topology is unavailable")
    switch._edit_ready(shell, "edit")
    workspaces = shell.get("workspaces")
    if not isinstance(workspaces, list) or not workspaces:
        raise StateError("GNOME returned no workspace topology")
    if any(not isinstance(item, dict) or type(item.get("index")) is not int
           or item["index"] != index or not isinstance(item.get("name"), str)
           or type(item.get("named")) is not bool or (item["named"] and not item["name"])
           for index, item in enumerate(workspaces)):
        raise StateError("GNOME returned an invalid workspace topology")
    return [switch._slot_name(item) for item in workspaces]


def slot(shell: dict, name: str) -> dict | None:
    """Distinguish a missing name from an ambiguous or unusable workspace."""
    _topology(shell)
    if not isinstance(name, str) or not name:
        raise StateError("workspace name is missing")
    matches = [item for item in shell["workspaces"] if item["name"].casefold() == name.casefold()]
    if not matches:
        return None
    if len(matches) != 1 or matches[0]["name"] != name or not matches[0]["named"]:
        raise StateError(f"workspace {name} is ambiguous or not explicitly named")
    return switch._slot(shell, name)


def _fresh(shell: dict) -> dict:
    """Refuse to use an edit index from a changed topology or compositor."""
    names = _topology(shell)
    current = desktop.capture_shell()
    if _topology(current) != names or current["enable_epoch"] != shell["enable_epoch"]:
        raise StateError("GNOME workspace topology changed before the edit; retry")
    return current


def _verify_edit(shell: dict, expected: list[str], receipt: list[dict]) -> dict:
    if receipt != [{"index": index, "name": name} for index, name in enumerate(expected)]:
        raise StateError("GNOME did not confirm the exact workspace edit")
    current = desktop.capture_shell()
    if _topology(current) != expected or current["enable_epoch"] != shell["enable_epoch"]:
        raise StateError("GNOME workspace topology did not confirm the edit; retry")
    return current


def insert(shell: dict, name: str, order: Iterable[str]) -> dict:
    """Insert by canonical configured name order; retain every other slot."""
    canonical = list(order)
    if (not canonical or any(not isinstance(item, str) or not item for item in canonical)
            or len({item.casefold() for item in canonical}) != len(canonical) or name not in canonical):
        raise StateError("invalid canonical workspace order")
    current = _fresh(shell)
    present = {item: slot(current, item) for item in canonical}
    positions = [item["index"] for item in present.values() if item is not None]
    if positions != sorted(positions):
        raise StateError("existing workspaces do not follow the canonical order")
    if present[name] is not None:
        return current
    names = _topology(current)
    successors = canonical[canonical.index(name) + 1:]
    index = next((present[item]["index"] for item in successors if present[item] is not None), len(names))
    # Adding before the next configured successor keeps every existing slot in
    # the same relative order, including unnamed and unconfigured workspaces.
    expected = names[:index] + [name] + names[index:]
    receipt = desktop.insert_workspace(index, name, current["enable_epoch"])
    after = _verify_edit(current, expected, receipt)
    if slot(after, name) is None:
        raise StateError(f"inserted workspace {name} is missing")
    return after


def remove(shell: dict, name: str) -> dict:
    """Remove only the exact empty slot; refuse to remove GNOME's last slot."""
    current = _fresh(shell)
    target = slot(current, name)
    if target is None:
        return current
    names = _topology(current)
    if len(names) <= 1:
        raise StateError("GNOME must retain at least one workspace")
    if not isinstance(current.get("windows"), list) or not switch._empty(current, target):
        raise StateError(f"workspace {name} is not verifiably empty")
    index = target["index"]
    # WinCtl checks blockers and pending/deferred placement again in the same
    # Shell callback as removal. A refusal is returned to the caller for retry.
    receipt = desktop.remove_workspace(index, name, current["enable_epoch"])
    after = _verify_edit(current, names[:index] + names[index + 1:], receipt)
    if slot(after, name) is not None:
        raise StateError(f"removed workspace {name} is still present")
    return after
