from __future__ import annotations

import ast
import json
import sys
import threading
import uuid
from functools import wraps
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from .util import CommandError, run


def serialized_identification():
    """One provider's marker UI stays serialized; native placement owns its queue."""
    lock = threading.RLock()
    def decorate(function):
        @wraps(function)
        def locked(*args, **kwargs):
            with lock:
                return function(*args, **kwargs)
        return locked
    return decorate


def _winctl(arguments: list[str], *, timeout: float | None = None) -> Any:
    """Run gnome-winctl; a refusal of the window mover is an answer, not a failed command."""
    command = ["gnome-winctl", *arguments, "--json"]
    output = run(command) if timeout is None else run(command, timeout=timeout)
    try:
        result = json.loads(output)
    except json.JSONDecodeError as error:
        raise CommandError("gnome-winctl returned invalid JSON") from error
    if isinstance(result, dict) and result.get("ok") is False:
        raise CommandError(str(result.get("error") or "gnome-winctl operation failed"))
    return result


def _gsettings(schema: str, key: str) -> str:
    return run(["gsettings", "get", schema, key]).strip()


def workspace_names(*, shell: dict[str, Any] | None = None) -> list[str]:
    if shell is None:
        shell = capture_shell()
    workspaces = shell.get("workspaces", [])
    if workspaces:
        return [str(item.get("name") or item.get("index", "")) for item in workspaces]
    try:
        raw = _gsettings("org.gnome.desktop.wm.preferences", "workspace-names")
        return [str(item) for item in ast.literal_eval(raw)]
    except (CommandError, FileNotFoundError, SyntaxError, ValueError):
        return []


MOVER_CAPABILITY = "one_way_v1"
def capture_shell(*, timeout: float | None = None) -> dict[str, Any]:
    try:
        result = _winctl(["state"]) if timeout is None else _winctl(["state"], timeout=timeout)
    except (CommandError, FileNotFoundError):
        return {"available": False, "windows": [], "monitors": [], "workspaces": []}
    if not isinstance(result, dict):
        return {"available": False, "windows": [], "monitors": [], "workspaces": []}
    result["available"] = True
    return result


def close_window(window: dict[str, Any], *, workspace: str, epoch: str) -> str | None:
    """Ask a window and its dialogs once to close; return GNOME's reason if it refuses to ask."""
    answer = _winctl(["close", str(window["id"]), "--pid", str(window["pid"]), "--epoch", epoch,
                      f"--workspace-name={workspace}", "--allow-x11", "--allow-transient"])
    return str(answer.get("message") or answer.get("reason")) if answer["status"] == "refused" else None


def list_windows() -> list[dict[str, Any]]:
    result = capture_shell().get("windows", [])
    return result if isinstance(result, list) else []


def desktop_topology_signature(shell: dict[str, Any]) -> str:
    """Return the display/workspace state that must settle before login restore."""
    monitors = [
        {
            key: item.get(key)
            for key in ("index", "connector", "x", "y", "width", "height", "scale", "primary")
        } | {"identity": item.get("identity") or {}}
        for item in shell.get("monitors", [])
        if isinstance(item, dict)
    ]
    workspaces = [
        {"index": item.get("index"), "name": item.get("name")}
        for item in shell.get("workspaces", [])
        if isinstance(item, dict)
    ]
    return json.dumps(
        {"monitors": monitors, "workspaces": workspaces},
        sort_keys=True,
        separators=(",", ":"),
    )


def desktop_readiness(
    shell: dict[str, Any],
    capabilities: set[str] | None = None,
) -> tuple[bool, str]:
    """Describe whether GNOME's display/workspace placement service is ready."""
    if not shell.get("available"):
        return False, "GNOME window placement service"
    required = capabilities or set()
    available = set(shell.get("capabilities", []))
    missing = sorted(required - available)
    if missing:
        return False, "GNOME window placement capabilities: " + ", ".join(missing)
    monitors = shell.get("monitors", [])
    if not isinstance(monitors, list) or not monitors:
        return False, "GNOME display topology"
    workspaces = shell.get("workspaces", [])
    if not isinstance(workspaces, list) or not workspaces:
        return False, "GNOME workspaces"
    if any(item.get("index") is None or item.get("name") is None for item in workspaces):
        return False, "GNOME workspace names"
    policy = shell.get("monitor_policy")
    if "monitor_recovery" in required and not isinstance(policy, dict):
        return False, "GNOME display recovery status"
    if isinstance(policy, dict):
        if policy.get("screen_unavailable"):
            return False, "unlocked GNOME desktop"
        if (
            policy.get("display_identity_ready") is False
            or (
                "monitor_recovery" in required
                and policy.get("display_identity_ready") is not True
            )
        ):
            return False, "physical display identities"
        if (
            policy.get("display_identity_cache_valid") is False
            or (
                "monitor_recovery" in required
                and policy.get("display_identity_cache_valid") is not True
            )
        ):
            return False, "physical display identity cache"
        if policy.get("display_identity_refreshing"):
            return False, "physical display identity refresh"
        if policy.get("display_identity_retry_pending"):
            return False, "physical display identity retry"
        if policy.get("recovery_active"):
            return False, "GNOME display recovery"
    return True, "GNOME displays and workspaces"


def _unique_monitor(
    candidates: list[dict[str, Any]],
    identity: dict[str, Any],
) -> dict[str, Any] | None:
    if len(candidates) == 1:
        return candidates[0]
    connector = str(identity.get("connector") or "")
    if connector:
        connector_matches = [
            item for item in candidates
            if str((item.get("identity") or {}).get("connector") or "") == connector
        ]
        if len(connector_matches) == 1:
            return connector_matches[0]
    return None


def _monitor_for_identity(
    identity: dict[str, Any],
    monitors: list[dict[str, Any]],
) -> dict[str, Any] | None:
    for field in ("edid_hash", "edid_checksum"):
        value = str(identity.get(field) or "")
        comparable = any((item.get("identity") or {}).get(field) for item in monitors)
        if value and comparable:
            matches = [
                item for item in monitors
                if str((item.get("identity") or {}).get(field) or "") == value
            ]
            return _unique_monitor(matches, identity)

    serial = str(identity.get("serial") or "")
    comparable_serial = any(
        (item.get("identity") or {}).get("serial") for item in monitors
    )
    if serial and comparable_serial:
        matches = [
            item for item in monitors
            if str((item.get("identity") or {}).get("serial") or "") == serial
            and (
                not identity.get("vendor")
                or (item.get("identity") or {}).get("vendor") == identity.get("vendor")
            )
            and (
                not identity.get("product")
                or (item.get("identity") or {}).get("product") == identity.get("product")
            )
        ]
        return _unique_monitor(matches, identity)

    connector = str(identity.get("connector") or "")
    if connector:
        matches = [
            item for item in monitors
            if str((item.get("identity") or {}).get("connector") or "") == connector
            and (
                not identity.get("vendor")
                or (item.get("identity") or {}).get("vendor") == identity.get("vendor")
            )
            and (
                not identity.get("product")
                or (item.get("identity") or {}).get("product") == identity.get("product")
            )
        ]
        return _unique_monitor(matches, identity)

    vendor = str(identity.get("vendor") or "")
    product = str(identity.get("product") or "")
    if vendor or product:
        matches = [
            item for item in monitors
            if (not vendor or (item.get("identity") or {}).get("vendor") == vendor)
            and (not product or (item.get("identity") or {}).get("product") == product)
        ]
        return _unique_monitor(matches, identity)
    return None


def _monitor_identity(placement: dict[str, Any]) -> dict[str, str]:
    """What the save knows about the monitor of a window; empty when it knows nothing."""
    identity = placement.get("monitor_intent") or placement.get("monitor_identity") or {}
    return {key: identity[key] for key in ("connector", "vendor", "product", "serial") if identity.get(key)}


def monitor_label(placement: dict[str, Any]) -> str:
    """How the user knows the monitor of a saved window."""
    identity = _monitor_identity(placement)
    return str(identity.get("product") or identity.get("connector") or "of the save")


def move_target(placement: dict[str, Any], *, key: str | None = None) -> dict[str, Any]:
    """One saved place as the window mover takes it: names instead of numbers, relative to the monitor."""
    target = {"workspace": placement["workspace_name"]}
    if identity := _monitor_identity(placement):
        target["monitor"] = identity
    geometry, origin = placement.get("geometry"), placement.get("monitor_geometry") or {}
    if geometry:
        target["geometry"] = {**{side: int(geometry[side]) for side in ("width", "height")},
                              **{axis: int(geometry[axis]) - int(origin.get(axis, 0)) for axis in ("x", "y")}}
    if placement.get("state"):
        target["state"] = placement["state"]
    if key:
        target["key"] = key
    return target


def place(window_id: int, placement: dict[str, Any], *, key: str | None = None) -> dict[str, Any]:
    """Ask the window mover for one move; it answers at once and never reports where the window ended."""
    return _winctl(["place", "--selector-json", json.dumps({"id": int(window_id)}),
                    "--target-json", json.dumps(move_target(placement, key=key))])


@contextmanager
def announced(windows: Iterable[dict[str, Any]], *, seconds: int, label: str = "restore") -> Iterator[None]:
    """Tell the window mover which windows will open, each `{"key", "app_ids", "workspace"}`.

    It gives each of them its workspace before GNOME shows it, and keeps them
    from asking for attention. The announcement lapses by itself.
    """
    windows = list(windows)
    token = f"{label}-{uuid.uuid4().hex[:12]}"
    app_ids = sorted({app_id for window in windows for app_id in window["app_ids"]})
    _winctl(["quiet", "--token", token, "--seconds", str(seconds),
             *(argument for app_id in app_ids for argument in ("--app-id", app_id)),
             "--windows-json", json.dumps(windows)])
    try:
        yield
    finally:
        try:
            _winctl(["quiet", "--token", token, "--seconds", "0"])
        except (CommandError, FileNotFoundError) as error:
            print(f"wsctl: the window announcement lapses by itself: {error}", file=sys.stderr, flush=True)


def edit_workspaces(shell: dict[str, Any], *, insert: Iterable[str] = (), remove: Iterable[str] = (),
                    order: Iterable[str] = ()) -> list[dict[str, str]]:
    """Add and remove workspace slots in one call; return the refused ones as `{"name", "reason"}`."""
    request = {"insert": list(insert), "remove": list(remove), "order": list(order)}
    if not request["insert"] and not request["remove"]:
        return []
    return _winctl(["workspaces-edit", "--epoch", shell["enable_epoch"],
                    "--request-json", json.dumps(request)])["refused"]


