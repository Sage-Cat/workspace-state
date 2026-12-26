from __future__ import annotations

import ast
import json
import os
import sys
import threading
import time
import uuid
from functools import wraps
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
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


_saved_monitor_topology = ContextVar("saved_monitor_topology", default=None)


@contextmanager
def saved_monitor_scope(monitors: list[dict[str, Any]]):
    """Carry the checkpoint topology through the existing provider call graph."""
    token = _saved_monitor_topology.set(monitors)
    try:
        yield
    finally:
        _saved_monitor_topology.reset(token)


DESKTOP_REQUIRED_CAPABILITIES = {
    "list_windows",
    "list_monitors",
    "list_workspaces",
    "place_window",
    "expect_window",
    "expectation_status",
    "monitor_recovery",
    "placement_lifecycle_v2",
    "staged_placement_handoff",
}


def _winctl(arguments: list[str], *, timeout: float | None = None, refusals: bool = False) -> Any:
    """Run gnome-winctl. With `refusals`, the JSON refusal that it prints to
    stdout before exiting with 1 is a result, not a failed command."""
    command = ["gnome-winctl", *arguments, "--json"]
    try:
        output = run(command) if timeout is None else run(command, timeout=timeout)
    except CommandError as error:
        try:
            refused = json.loads(getattr(error, "stdout", None) or "")
        except json.JSONDecodeError:
            raise error from None
        if not refusals or not isinstance(refused, dict) or refused.get("status") != "refused":
            raise error from None
        return refused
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
QUIET_LEASE_SECONDS = 60
QUIET_RENEW_SECONDS = 20


@contextmanager
def quiet_restore(app_ids: Iterable[str], *, label: str = "restore") -> Iterator[None]:
    """Keep restored windows from asking for attention while the block opens them.

    GNOME silences the "is ready" notifications of windows that the listed
    applications open during the lease. This is best effort: without the
    capability, or when a call fails, restoration proceeds as before. The lease
    lapses by itself within a minute if this process dies.
    """
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if address.startswith("unix:path=") and not Path(address.removeprefix("unix:path=").split(",")[0]).exists():
        yield  # No session bus, so no Shell to ask.
        return
    token = f"{label}-{uuid.uuid4().hex[:12]}"
    arguments = [argument for app_id in sorted({str(item) for item in app_ids if item})
                 for argument in ("--app-id", app_id)]

    def lease(seconds: int) -> None:
        _winctl(["quiet", "--token", token, "--seconds", str(seconds), *arguments], timeout=5)

    try:
        # An older Shell or CLI refuses the call; restoration then proceeds as before.
        lease(QUIET_LEASE_SECONDS)
    except (CommandError, FileNotFoundError) as error:
        print(f"wsctl: quiet restoration is unavailable: {error}", file=sys.stderr, flush=True)
        yield
        return
    stop = threading.Event()

    def renew() -> None:
        while not stop.wait(QUIET_RENEW_SECONDS):
            try:
                lease(QUIET_LEASE_SECONDS)
            except (CommandError, FileNotFoundError) as error:
                print(f"wsctl: quiet restoration lease was not renewed: {error}", file=sys.stderr, flush=True)

    renewal = threading.Thread(target=renew, name=f"quiet-{label}", daemon=True)
    renewal.start()
    try:
        yield
    finally:
        stop.set()
        renewal.join(timeout=10)
        try:
            lease(0)
        except (CommandError, FileNotFoundError) as error:
            print(f"wsctl: quiet restoration lease will lapse by itself: {error}", file=sys.stderr, flush=True)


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


class PlacementsPending(CommandError):
    """GNOME refuses to edit workspaces while window placements are pending."""


def _workspace_edit(verb: str, status: str, index: int, name: str, epoch: str) -> list[dict[str, Any]]:
    result = _winctl([verb, "--index", str(index), "--epoch", epoch, f"--workspace-name={name}"], refusals=True)
    if isinstance(result, dict) and result.get("reason") == "placements_pending":
        raise PlacementsPending("window placements are still in progress; retry in a moment")
    if not isinstance(result, dict) or result.get("status") != status:
        reason = result.get("message") or result.get("reason") if isinstance(result, dict) else None
        raise CommandError(f"GNOME refused to {verb.split('-', 1)[1]} workspace {name}"
                           + (f": {reason}" if reason else ""))
    workspaces = result.get("workspaces")
    if not isinstance(workspaces, list):
        raise CommandError("gnome-winctl returned no workspace list")
    return workspaces


def remove_workspace(index: int, name: str, epoch: str) -> list[dict[str, Any]]:
    """Remove one empty named workspace; GNOME refuses the last one."""
    return _workspace_edit("workspace-remove", "removed", index, name, epoch)


def insert_workspace(index: int, name: str, epoch: str) -> list[dict[str, Any]]:
    """Insert one empty named workspace at `index`."""
    return _workspace_edit("workspace-insert", "inserted", index, name, epoch)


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


def remap_monitor(
    placement: dict[str, Any],
    *,
    require_identity: bool = False,
    shell: dict[str, Any] | None = None,
    saved_monitors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    identity = placement.get("monitor_intent") or placement.get("monitor_identity")
    saved_identity = dict(identity or {})
    updated = dict(placement)
    if saved_identity:
        updated["monitor_identity"] = dict(saved_identity)
        updated["monitor_intent"] = dict(saved_identity)
    current = capture_shell() if shell is None else shell
    candidates = current.get("monitors", [])
    if saved_monitors is None:
        saved_monitors = _saved_monitor_topology.get()
    if not candidates:
        if require_identity and saved_monitors is not None:
            raise CommandError("GNOME display state is unavailable")
        return updated

    # A fingerprint shared by multiple outputs at capture time cannot become
    # unique merely because one of those outputs was disconnected. Retain the
    # captured connector as an additional discriminator in strict lifecycle
    # restoration. A genuinely unique fingerprint can still move connectors.
    connector = saved_identity.get("connector")
    fingerprint = {key: value for key, value in saved_identity.items() if key != "connector"}
    eligible = candidates
    saved_match = _monitor_for_identity(fingerprint, saved_monitors) if saved_monitors is not None else None
    if require_identity and saved_monitors is not None:
        if connector and (not saved_match or (saved_match.get("identity") or {}).get("connector") != connector):
            eligible = [item for item in candidates if (item.get("identity") or {}).get("connector") == connector]
        elif not connector and not saved_match:
            raise CommandError("saved physical display identity is ambiguous in the checkpoint topology")
    monitor = _monitor_for_identity(saved_identity, eligible) if saved_identity else None
    matched_identity = monitor is not None
    if require_identity and not saved_identity:
        raise CommandError("saved window has no physical display identity")
    if require_identity and monitor is None:
        label = (
            saved_identity.get("product")
            or saved_identity.get("serial")
            or saved_identity.get("connector")
            or "unknown display"
        )
        raise CommandError(f"saved physical display is not connected: {label}")
    if monitor is None and not saved_identity:
        try:
            saved_index = int(placement.get("monitor", -1))
        except (TypeError, ValueError):
            saved_index = -1
        monitor = next(
            (item for item in candidates if int(item.get("index", -2)) == saved_index),
            None,
        )

    if monitor is None:
        monitor = next((item for item in candidates if item.get("primary")), candidates[0])

    updated["monitor"] = monitor["index"]
    updated["monitor_geometry"] = {
        key: monitor[key]
        for key in ("index", "connector", "x", "y", "width", "height")
        if key in monitor
    }
    if saved_identity:
        intent = dict(saved_identity)
        if matched_identity:
            intent.update(monitor.get("identity") or {})
    else:
        intent = dict(monitor.get("identity") or {})
    if intent:
        updated["monitor_identity"] = dict(intent)
        # GNOME WinCtl resolves intent again inside the compositor. Pin the
        # already verified current connector there, since a shared serial or
        # EDID could otherwise become falsely unique during a hotplug race.
        if require_identity and saved_monitors is not None and matched_identity:
            native_identity = monitor.get("identity") or {}
            updated["monitor_intent"] = {key: native_identity[key] for key in ("connector", "vendor", "product")
                                         if native_identity.get(key)} or dict(intent)
        else:
            updated["monitor_intent"] = dict(intent)
    old_monitor = placement.get("monitor_geometry") or {}
    geometry = placement.get("geometry") or {}
    if old_monitor and geometry:
        updated["geometry"] = {
            **geometry,
            "x": int(monitor["x"]) + int(geometry["x"]) - int(old_monitor["x"]),
            "y": int(monitor["y"]) + int(geometry["y"]) - int(old_monitor["y"]),
        }
    return updated


def remap_workspace(
    placement: dict[str, Any], *, shell: dict[str, Any] | None = None,
) -> dict[str, Any]:
    name = placement.get("workspace_name")
    if not name:
        return placement
    names = workspace_names(shell=shell) if shell is not None else workspace_names()
    if name not in names:
        return placement
    updated = dict(placement)
    updated["workspace"] = names.index(name)
    return updated


def resolve_placement_target(
    placement: dict[str, Any], *, provider: str, shell: dict[str, Any],
    saved_monitors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve one saved target against one coherent topology observation.

    Window/content verification still reads fresh state after mutations. This
    snapshot lives only for target resolution and is never cached across jobs.
    """
    if not shell.get("available") or not shell.get("monitors"):
        raise CommandError("GNOME display state is unavailable")
    name = placement["workspace_name"]
    names = [item.get("name") for item in shell.get("workspaces", [])]
    if names.count(name) != 1:
        raise CommandError(f"Saved {provider} workspace is unavailable or ambiguous: {name}")
    return remap_monitor(remap_workspace(placement, shell=shell), require_identity=True, shell=shell,
                         **({"saved_monitors": saved_monitors} if saved_monitors is not None else {}))


def _place_result(selector: dict[str, Any], placement: dict[str, Any],
                  *, timeout: float | None = None) -> dict[str, Any]:
    try:
        arguments = [
            "place",
            "--selector-json", json.dumps(selector, separators=(",", ":")),
            "--target-json", json.dumps(placement, separators=(",", ":")),
        ]
        result = _winctl(arguments) if timeout is None else _winctl(arguments, timeout=timeout)
    except (CommandError, FileNotFoundError):
        return {"placed": False, "status": "unavailable"}
    return result if isinstance(result, dict) else {"placed": False, "status": "invalid"}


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


def _place(selector: dict[str, Any], placement: dict[str, Any]) -> bool:
    return bool(_place_result(selector, placement).get("placed"))


def place_by_title(title: str, placement: dict[str, Any]) -> bool:
    return _place({"title": title}, placement)


def expect_window(
    app_id: str,
    placement: dict[str, Any],
    *,
    title: str | None = None,
) -> str | None:
    selector = {"app_id": app_id}
    if title is not None:
        selector["title"] = title
    try:
        result = _winctl([
            "expect",
            "--selector-json", json.dumps(selector, separators=(",", ":")),
            "--target-json", json.dumps(placement, separators=(",", ":")),
            "--timeout", "20",
        ])
    except (CommandError, FileNotFoundError):
        return None
    if not isinstance(result, dict) or not result.get("token"):
        return None
    return str(result["token"])


def expected_window_status(expectation_id: str, *, timeout: float | None = None) -> str:
    try:
        command = ["expectation", expectation_id]
        result = _winctl(command) if timeout is None else _winctl(command, timeout=timeout)
    except (CommandError, FileNotFoundError):
        return "unknown"
    if not isinstance(result, dict):
        return "unknown"
    state = str(result.get("status") or "unknown")
    if result.get("deferred") and state not in {"verified", "cancelled", "expired", "failed"}:
        return "deferred"
    # Keep the legacy caller vocabulary while strengthening its meaning:
    # only compositor verification may be called placed.
    return "placed" if state == "verified" else state


def wait_for_scoped_handoff(request_id: str, deadline: float) -> bool:
    """Observe one placement request; never submit a second move while waiting."""
    from .provider_results import NATIVE_HANDOFF_PREFIX

    token = request_id.removeprefix(NATIVE_HANDOFF_PREFIX)
    # WinCtl has a ten-second native verification budget. Allow it to reach a
    # terminal observation, within the caller's own deadline.
    deadline = min(deadline, time.monotonic() + 11)
    while (remaining := deadline - time.monotonic()) > 0:
        state = expected_window_status(token, timeout=min(1, remaining))
        if state == "placed":
            return True
        if state in {"cancelled", "expired", "failed"}:
            raise CommandError(f"GNOME scoped placement {state}{_placement_reason(token)}")
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    return False


def _placement_reason(token: str) -> str:
    """WinCtl's own reason for a terminal placement, for the error a restore reports."""
    try:
        result = _winctl(["expectation", token], timeout=1)
    except (CommandError, FileNotFoundError):
        return ""
    message = result.get("message") if isinstance(result, dict) else None
    return f": {message[:200]}" if isinstance(message, str) and message else ""


def cancel_expected_window(expectation_id: str) -> bool:
    try:
        result = _winctl(["cancel", expectation_id])
    except (CommandError, FileNotFoundError):
        return False
    return isinstance(result, dict) and bool(result.get("cancelled"))


def move_window(window_id: int, placement: dict[str, Any]) -> bool:
    return _place({"id": int(window_id)}, placement)


def move_window_result(window_id: int, placement: dict[str, Any],
                       *, timeout: float | None = None) -> dict[str, Any]:
    if timeout is None:
        return _place_result({"id": int(window_id)}, placement)
    return _place_result({"id": int(window_id)}, placement, timeout=timeout)


def repair_normal_placement(window_id: int, target: dict[str, Any], deadline: float, *,
                            failed_handoff: str, expected_pid: int, expected_epoch: str) -> None:
    """Reset one stalled mapped editor's native configure, then verify its saved frame."""
    from .provider_results import (NATIVE_HANDOFF_PREFIX, PlacementPending, native_handoff_token,
                                   placement_accepted, placement_frame_matches)

    def budget() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CommandError("Normal-frame repair deadline elapsed")
        return min(remaining, 10)

    def observe():
        shell = capture_shell(timeout=budget())
        matches = [window for window in shell.get("windows", []) if window.get("id") == window_id]
        if (not shell.get("available") or shell.get("enable_epoch") != expected_epoch
                or len(matches) != 1 or matches[0].get("pid") != expected_pid or matches[0].get("sticky") is not False
                or matches[0].get("monitor") != target.get("monitor") or shell.get("screen_unavailable")):
            raise CommandError("Normal-frame repair lost its exact native window or monitor")
        return shell, matches[0]

    if (target.get("state") != "normal" or not isinstance(failed_handoff, str)
            or not failed_handoff.startswith(NATIVE_HANDOFF_PREFIX)
            or type(expected_pid) is not int or expected_pid <= 0 or not expected_epoch):
        raise CommandError("Normal-frame repair requires an exact failed placement")
    failure = _winctl(["expectation", failed_handoff.removeprefix(NATIVE_HANDOFF_PREFIX)], timeout=budget())
    if not isinstance(failure, dict):
        raise CommandError("Native placement failure could not be verified")
    failed_window = failure.get("window") or {}
    resolved = failure.get("resolved_target") or {}
    if (failure.get("status") != "failed" or failure.get("handoff_owned") is not True
            or failure.get("message") not in {"placement verification deadline elapsed", "placement did not verify against the current desktop"}
            or failed_window.get("id") != window_id or failed_window.get("pid") != expected_pid
            or any(resolved.get(key) != target.get(key) for key in ("workspace", "monitor", "state"))):
        raise CommandError("Native normal-frame resize failure could not be verified")

    shell, window = observe()
    if placement_frame_matches(window, target):
        return  # The final configure may have arrived after the deadline.
    if (window.get("state") != "normal" or window.get("workspace") != shell.get("active_workspace")
            or window.get("workspace") != failed_window.get("workspace")):
        raise CommandError("Normal-frame repair requires the same mapped staging window")
    topology = desktop_topology_signature(shell)
    staging_name = next((slot.get("name") for slot in shell["workspaces"] if slot.get("index") == window["workspace"]), None)
    if not isinstance(staging_name, str) or not staging_name:
        raise CommandError("Normal-frame repair requires the named staging workspace")
    staging = dict(target, workspace=window["workspace"], workspace_name=staging_name,
                   state="maximized", stage_before_handoff=True)

    def submit(placement, previous_state):
        current, native = observe()
        if (desktop_topology_signature(current) != topology or native.get("workspace") != staging["workspace"]
                or current.get("active_workspace") != staging["workspace"] or native.get("state") != previous_state):
            raise CommandError("Desktop topology changed during normal-frame repair")
        result = move_window_result(window_id, placement, timeout=budget())
        if not placement_accepted(result):
            raise CommandError("GNOME refused the exact normal-frame repair")
        if result.get("status") != "verified":
            token = native_handoff_token(result)
            try:
                settled = bool(token and wait_for_scoped_handoff(token, deadline))
            except CommandError as error:
                error.request_id = token
                raise
            if not settled:
                raise PlacementPending("GNOME is still verifying the normal-frame repair", token)
        current, native = observe()
        if desktop_topology_signature(current) != topology or not placement_frame_matches(native, placement):
            raise CommandError("The repaired native frame could not be verified")

    submit(staging, "normal")
    submit(dict(target, stage_before_handoff=True), "maximized")


def place_by_pid(pid: int, placement: dict[str, Any]) -> bool:
    return _place({"pid": int(pid)}, placement)
