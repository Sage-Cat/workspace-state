"""Scoped desktop capture, close and restoration for permanent workspace slots.

The lifecycle controller owns persistence and locking. This module supplies
observed recipes and effect receipts without changing the legacy checkpoint.
"""
from __future__ import annotations

import argparse
import copy
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from contextlib import contextmanager, nullcontext
from functools import partial

from . import browser, cli, desktop, lifecycle_force, lifecycle_kitty, operations, storage, workspace_switch as switch
from .checkpoint import CaptureContext, CURRENT_VERSION, migrate
from .concurrency import completed_jobs
from .lifecycle_store import StateError, external_window_ids
from .provider_results import (EvidenceState, NATIVE_HANDOFF_PREFIX, ProviderEffectNotStarted,
                               ProviderRestoreError, placement_frame_matches)
from .util import CommandError

Record = Callable[[str, dict], None]


class RestoreAbort(StateError):
    """Restoration was stopped before the next attempt was journaled."""


# Workspaces restore concurrently. A new window first appears on the active
# workspace, and GNOME then moves it to its target workspace. An observation that
# may meet such a window, before any receipt of its own, looks again for this long.
SETTLE_SECONDS = 8
SETTLE_PAUSE = .25


class _Unsettled(CommandError):
    """The observed workspace changed while it was captured."""


def _group(key: tuple) -> tuple:
    """A provider lane: one restoration at a time, as the legacy category workers ran."""
    return key[:2] if key[0] in {"chrome", "desktop app"} else key[:1]


_lanes: dict[tuple, threading.Lock] = {}
_lanes_lock = threading.Lock()
# Exact Chrome capture marks every companion window wherever it is, and the
# companion refuses a capture during another identification: Chrome restoration
# and every Chrome capture take turns. The holder may observe again.
_chrome = threading.RLock()
_effects: dict[int, int] = {}  # Threads with a provider effect in flight.


def _lane(key: tuple) -> threading.Lock:
    # Same-lane windows never overlap, so one in transit to another workspace
    # is never adopted here, and providers keep their serial launch contracts.
    with _lanes_lock:
        return _lanes.setdefault(_group(key), threading.Lock())


@contextmanager
def _effect():
    me = threading.get_ident()
    with _lanes_lock:
        _effects[me] = _effects.get(me, 0) + 1
    try:
        yield
    finally:
        with _lanes_lock:
            _effects[me] -= 1
            if not _effects[me]:
                del _effects[me]


@contextmanager
def _marked(threads: set):
    me = threading.get_ident()
    threads.add(me)
    try:
        yield
    finally:
        threads.discard(me)


def _transit_possible(name: str) -> bool:
    """Another workspace's new window can pass only through the active workspace."""
    with _lanes_lock:
        if not any(thread != threading.get_ident() for thread in _effects):
            return False
    try:
        shell = desktop.capture_shell()
        return shell.get("active_workspace") == switch._slot(shell, name)["index"]
    except (OSError, RuntimeError, ValueError):
        return False


def _of_group(window: dict, group: tuple) -> bool:
    """Whether a native window can belong to this provider lane."""
    if group[0] == "kitty-dashboard" or lifecycle_kitty.matches(window):
        return group[0] == "kitty-dashboard" and lifecycle_kitty.matches(window)
    if group[0] == "desktop app":
        return any(app.id == group[1] and cli.matching_social_windows(app, {"windows": [window]})
                   for app in cli.configured_apps())
    categories = switch._capture_categories(cli, {window["id"]: window}) - {"terminals"}
    return not categories if group[0] == "terminal" else _category(group) in categories


def _native_chrome(shell: dict, slot: dict) -> set[int]:
    windows = list(switch._windows(shell, slot).values())
    return {window["id"] for window in browser._chrome_shell_windows([], {"windows": windows})}


def _bootstrap_row(row: dict, key: tuple) -> bool:
    return key[0] == "chrome" and len(row["tabs"]) == 1 and browser.is_bootstrap_url(row["tabs"][0].get("url"))


def _classified(shell: dict, name: str, external_app_ids: tuple[str, ...],
                hidden: frozenset[int] = frozenset()) -> tuple[dict, dict[int, dict], dict[int, dict], list[str]]:
    slot = switch._slot(shell, name)
    if slot["name"] != name:
        raise CommandError("Workspace name changed")
    # Older WinCtl releases classify every closable window as known. Only
    # an actual supported provider can authorize parking it.
    apps = cli.configured_apps()
    external = external_window_ids(shell, slot, external_app_ids)
    # External identities are for independent, unmanaged applications. A
    # supported provider must never adopt or launch an excluded application.
    if any(switch._known_identity(cli, apps, {"app_id": alias, "wm_class": alias}, lifecycle=True)
           for alias in external_app_ids) or any(
               window["id"] in external and switch._known_identity(cli, apps, window, lifecycle=True)
               for window in shell["windows"]):
        raise CommandError("External application identity overlaps a managed recovery provider")
    known, unknown, problems = switch._classify(cli, shell, slot, lifecycle=True,
                                                excluded_windows=frozenset(external) | hidden)
    ordinary = lifecycle_kitty.ordinary_terminals(shell, known)
    for wid, window in known.items():
        if wid in ordinary or not switch._known_identity(cli, apps, window, lifecycle=True):
            unknown[wid] = window
    return slot, known, unknown, problems


def unmanaged_window_ids(shell: dict, name: str, external_app_ids: tuple[str, ...]) -> frozenset[int]:
    """Windows without a recovery provider: never saved, restored or closed."""
    return frozenset(_classified(shell, name, external_app_ids)[2])


def _has_bootstrap_tab(window: dict) -> bool:
    return any(browser.is_bootstrap_url(tab.get("url")) for tab in window["tabs"])


def _refuse_bootstrap(recipe: dict) -> None:
    if any(_has_bootstrap_tab(row) for _, row in browser.browser_windows(switch.snapshot_view._browser_state(recipe))):
        raise StateError("Close the empty Chrome bootstrap window; the previous checkpoint is retained")


def _inventory(shell: dict, name: str, *, external_app_ids: tuple[str, ...] = (), unmanaged_ok: bool = False,
               hidden: frozenset[int] = frozenset()) -> tuple[dict, dict[int, dict]]:
    slot, known, unknown, problems = _classified(shell, name, external_app_ids, hidden)
    if unmanaged_ok:
        known = {wid: window for wid, window in known.items() if wid not in unknown}
    else:
        problems.extend(f"{name}: {switch._describe(window)} has no verified recovery provider"
                        for window in unknown.values())
    if slot["blocking_windows"]:
        problems.append(f"{name}: GNOME reports additional blocking windows")
    if problems:
        raise switch.SwitchBlocked(problems)
    return slot, known


def _empty_recipe(shell: dict) -> dict:
    from .capture import snapshot_time

    return {"version": CURRENT_VERSION, "name": "current", "created_at": snapshot_time(),
            "desktop": {"workspace_names": desktop.workspace_names(shell=shell), "shell_companion": True,
                        "monitors": copy.deepcopy(shell.get("monitors", []))},
            "sessions": [], "terminals": []}


def _identify(snapshot: dict) -> dict:
    """Assign immutable occurrence IDs within one recipe generation."""
    used_ids = set()
    native_ids = set()
    for index, item in enumerate(switch._records(snapshot), 1):
        key = item.setdefault("_lifecycle_id", f"window-{index}")
        if not isinstance(key, str) or not key or key in used_ids:
            raise CommandError("Workspace recipe contains invalid or duplicate item identities")
        used_ids.add(key)
        # The existing scoped launch markers need a numeric occurrence.
        # A negative synthetic ID is never interpreted as a native witness.
        native = item.setdefault("_native_id", -index)
        if type(native) is not int or native in native_ids:
            raise CommandError("Workspace recipe contains duplicate native occurrences")
        native_ids.add(native)
    return snapshot


def _project_capture(captured: dict, slot: dict, windows: dict[int, dict], *, for_close: bool,
                     inventory: dict[int, dict] | None = None) -> dict:
    """Project `windows`; provider errors for any window of `inventory` still refuse."""
    inventory = windows if inventory is None else inventory
    problems = [detail for wid, detail in captured.get("capture_errors", {}).get("kitty_dashboards", {}).items()
                if wid in inventory]
    if problems:
        raise switch.SwitchBlocked(problems)
    others = {wid: window for wid, window in inventory.items() if not lifecycle_kitty.matches(window)}
    recipe = switch._project_capture(cli, captured, slot, windows, switch._capture_categories(cli, others),
                                     for_close=for_close, require_complete=True)
    # A tray/background record has no window ownership in this slot.
    for item in (recipe.get("social_apps") or {}).values():
        if not item["windows"]:
            item.update(running=False, mode="stopped")
    return _identify(recipe)


def _capture(shell: dict, windows: dict[int, dict], *, for_close: bool = False, passive_browser: bool = False) -> dict:
    others = {wid: window for wid, window in windows.items() if not lifecycle_kitty.matches(window)}
    categories = switch._capture_categories(cli, others)
    captured = (cli._capture_all(only=categories, browsers="browsers" in categories,
                                 context=CaptureContext.begin(shell=shell), include_native_ids=True,
                                 native_window_ids=frozenset(others),
                                 **({"browsers_by_title": True} if passive_browser and "browsers" in categories else {}),
                                 **({"strict_close": True} if for_close and "vscode" in categories else {}))
                if others else _empty_recipe(shell))
    if len(others) != len(windows):
        dashboards, errors = lifecycle_kitty.capture(shell, windows)
        captured["kitty_dashboards"] = dashboards
        if errors:
            captured.setdefault("capture_errors", {})["kitty_dashboards"] = errors
    return captured


def _capture_scoped(shell: dict, slot: dict, windows: dict[int, dict], *, for_close: bool,
                    passive_browser: bool = False) -> dict:
    if not windows:
        return _empty_recipe(shell)
    recipe = _project_capture(_capture(shell, windows, for_close=for_close, passive_browser=passive_browser),
                              slot, windows, for_close=for_close)
    _targets(recipe, slot["name"], shell)
    return recipe


def _check_capture(shell: dict, slot: dict, windows: dict[int, dict], current: dict, *,
                   external_app_ids: tuple[str, ...] = (), unmanaged_ok: bool = False,
                   hidden: frozenset[int] = frozenset()) -> None:
    latest_slot, latest_windows = _inventory(current, slot["name"], external_app_ids=external_app_ids,
                                             unmanaged_ok=unmanaged_ok, hidden=hidden)
    if (current["enable_epoch"] != shell["enable_epoch"] or latest_slot["index"] != slot["index"]
            or desktop.desktop_topology_signature(current) != desktop.desktop_topology_signature(shell)
            or switch._witness(latest_windows) != switch._witness(windows)):
        raise _Unsettled("Workspace windows or topology changed during capture")


def capture_workspace(name: str, *, shell=None, for_close: bool = False,
                      external_app_ids: tuple[str, ...] = ()) -> dict:
    """Capture every window of one unique, permanent slot, or refuse."""
    shell = desktop.capture_shell() if shell is None else shell
    if for_close and external_app_ids:
        raise CommandError("External application exclusions cannot authorize parking")
    slot, windows = _inventory(shell, name, external_app_ids=external_app_ids)
    snapshot = _capture_scoped(shell, slot, windows, for_close=for_close)
    _check_capture(shell, slot, windows, desktop.capture_shell(), external_app_ids=external_app_ids)
    _refuse_bootstrap(snapshot)
    return snapshot


def _saveable(captured: dict, group: dict[int, dict]) -> tuple[dict[int, dict], list[int]]:
    """The windows a capture holds, and the ones no provider captured."""
    ids = {item.get("_native_id") for item in switch._records(captured)}
    unsaved = sorted(wid for wid in group if wid not in ids)
    return {wid: window for wid, window in group.items() if wid in ids}, unsaved


def capture_workspaces(names: Iterable[str], *, external_apps: dict[str, tuple[str, ...]] | None = None,
                       passive_browser: bool = False) -> tuple[dict[str, dict], dict[str, str]]:
    """Share an inventory and provider capture; keep per-workspace failures.

    A recipe lists the windows no provider captured under `_unsaved_windows`;
    the caller decides whether it may be saved without them.
    """
    shell = desktop.capture_shell()
    external_apps = external_apps or {}
    targets = {}
    recipes, errors = {}, {}
    for name in dict.fromkeys(names):
        try:
            targets[name] = _inventory(shell, name, external_app_ids=external_apps.get(name, ()), unmanaged_ok=True)
        except (OSError, RuntimeError, ValueError) as error:
            errors[name] = str(error)
    windows = {wid: window for _, group in targets.values() for wid, window in group.items()}
    captured = None
    capture_error = None
    if windows:
        try:
            captured = _capture(shell, windows, passive_browser=passive_browser)
        except (OSError, RuntimeError, ValueError) as error:
            capture_error = str(error)
    current = desktop.capture_shell()
    retried = False
    for name, (slot, group) in targets.items():
        try:
            _check_capture(shell, slot, group, current, external_app_ids=external_apps.get(name, ()), unmanaged_ok=True)
            if group:
                try:
                    if captured is None:
                        raise CommandError(capture_error or "Provider capture unavailable")
                    required, unsaved = _saveable(captured, group)
                    if unsaved and captured.get("capture_errors") and len(targets) > 1:
                        raise CommandError("a provider failed in the combined capture")  # Retried below.
                    recipe = _project_capture(captured, slot, required, for_close=False, inventory=group)
                    _targets(recipe, name, shell)
                except (OSError, RuntimeError, ValueError):
                    # A provider can fail for one window in a combined capture.
                    # Retry once with the original verified workspace inventory
                    # so its failure does not prevent healthy checkpoints.
                    if len(targets) < 2 or (captured is not None and not captured.get("capture_errors")):
                        raise
                    retried = True
                    scoped = _capture(shell, group, passive_browser=passive_browser)
                    required, unsaved = _saveable(scoped, group)
                    recipe = _project_capture(scoped, slot, required, for_close=False, inventory=group)
                    _targets(recipe, name, shell)
                    _check_capture(shell, slot, group, desktop.capture_shell(),
                                   external_app_ids=external_apps.get(name, ()), unmanaged_ok=True)
                _refuse_bootstrap(recipe)
                if unsaved:
                    recipe["_unsaved_windows"] = unsaved
                recipes[name] = recipe
            else:
                recipes[name] = _empty_recipe(shell)
        except (OSError, RuntimeError, ValueError) as error:
            errors[name] = str(error)
    if retried:
        # A slow scoped retry can outlive another accepted inventory.
        final = desktop.capture_shell()
        for name in list(recipes):
            slot, group = targets[name]
            try:
                _check_capture(shell, slot, group, final, external_app_ids=external_apps.get(name, ()), unmanaged_ok=True)
            except (OSError, RuntimeError, ValueError) as error:
                del recipes[name]
                errors[name] = str(error)
    return recipes, errors


def _verify_safe_apps(snapshot: dict, shell: dict, slot: dict, approved: Collection[str]) -> None:
    apps = {app.id: app for app in cli.configured_apps()}
    for app, recipe in (snapshot.get("social_apps") or {}).items():
        if not recipe["windows"]:
            continue
        if app not in approved or app not in apps:
            raise CommandError(f"{app}: no explicit stateless desktop-app close approval")
        if any(window["workspace"] != slot["index"] or window.get("sticky")
               for window in cli.matching_social_windows(apps[app],
                   {"windows": list(switch._everything(shell).values())})):
            raise CommandError(f"{app}: also has a window outside this workspace")


def prepare_park(name: str, token: str, *, close_safe_apps: Collection[str] = ()) -> dict:
    """Provide the pre-close checkpoint and exact same-epoch witnesses."""
    shell = desktop.capture_shell()
    slot, windows = _inventory(shell, name)
    snapshot = _capture_scoped(shell, slot, windows, for_close=True)
    current = desktop.capture_shell()
    _check_capture(shell, slot, windows, current)
    _refuse_bootstrap(snapshot)
    _verify_safe_apps(snapshot, current, slot, close_safe_apps)
    return {"name": name, "token": token, "epoch": shell["enable_epoch"],
            "originals": switch._witness(windows), "snapshot": snapshot,
            "boot_id": operations.boot_id(), "close_safe_apps": sorted(set(close_safe_apps))}


def _remaining(entry: dict, *, slot_index: int | None = None) -> tuple[dict, dict, dict[int, dict]]:
    shell = desktop.capture_shell()
    slot, windows = _inventory(shell, entry["name"])
    if slot_index is not None and slot["index"] != slot_index:
        raise CommandError("Workspace index changed during close; retry parking")
    if shell["enable_epoch"] != entry["epoch"]:
        if windows or entry.get("boot_id") == operations.boot_id():
            raise CommandError("Workspace epoch changed; no window is authorized for close")
        return shell, slot, windows
    originals = entry["originals"]
    # The durable witness index describes the earlier topology. The unique
    # named slot selects current membership, including after a preceding edit.
    if any(not isinstance(original := originals.get(str(wid)), dict)
           or type(original.get("workspace")) is not int or original.get("pid") != window["pid"]
           for wid, window in windows.items()):
        raise CommandError("Workspace contains a changed or newly opened window")
    for wid, window in switch._everything(shell).items():
        if str(wid) in originals and wid not in windows:
            raise CommandError("An original window moved elsewhere or is no longer a regular window")
    return shell, slot, windows


def _receipt(action: str, state: str, epoch: str, **fields) -> dict:
    return {"action": action, "state": state, "epoch": epoch, "boot_id": operations.boot_id(), **fields}


def _window_witness(window: dict) -> dict:
    return {"id": window["id"], "pid": window["pid"], "workspace": window["workspace"]}


def _clear_browser_marker(profile: str, token: str, before_effect: Callable[[], None],
                          *, browser_id: int) -> None:
    before_effect()
    response = cli.request_browser("cancel_workspace_window", {
        "marker": browser._workspace_marker(token), "window_id": browser_id,
    }, profile=profile, timeout=2)
    if not isinstance(response, dict) or response.get("cancelled") is not True:
        raise CommandError("Chrome could not safely clear the exact workspace marker")


def close_workspace(entry: dict, *, before_effect: Callable[[], None], record: Record,
                    close_safe_apps: Collection[str] = (), receipts: dict | None = None) -> None:
    """Close only archived windows in their original epoch, retaining the slot."""
    snapshot = _identify(copy.deepcopy(entry["snapshot"]))
    storage.validate(snapshot)
    records = {item["_native_id"]: item for item in switch._records(snapshot)}
    if set(map(str, records)) != set(entry["originals"]):
        raise CommandError("Park recipe does not match its original window witnesses")
    browser_windows = switch._browser_windows(cli, {**entry, "snapshot": snapshot})
    approved = set(close_safe_apps) & set(entry.get("close_safe_apps", ()))
    receipts = receipts or {}
    scope_receipts = dict(receipts)
    pending_scopes = []
    # Manual-only dashboards block the entire close sequence until their
    # original windows are absent. Avoid closing other windows first.
    shell, slot, windows = _remaining(entry)
    slot_index = slot["index"]
    for wid, saved in records.items():
        if wid in windows and "dashboard" in saved:
            if not lifecycle_kitty.matches(windows[wid]):
                raise CommandError("The saved Kitty dashboard identity changed; all windows were left open")
            if lifecycle_kitty.managed_close(shell, windows[wid]):
                continue
            scope = saved["dashboard"]
            detail = (f"Close the archived Kitty dashboard ({switch._text(scope['profile'])}/"
                      f"{switch._text(scope['group'])}, window {wid}) manually after detaching any active work; retry parking")
            record(saved["_lifecycle_id"], _receipt("close", "failed", entry["epoch"],
                                                  witness=_window_witness(windows[wid]), detail=detail))
            raise CommandError(detail)
    for wid, saved in records.items():
        shell, slot, windows = _remaining(entry, slot_index=slot_index)
        key = saved["_lifecycle_id"]
        prior = receipts.get(key, {})
        prior_scope = lifecycle_force.receipt_scope(prior)
        force_fields = ({"method": prior["method"],
                         "viber_scope" if prior["method"] == "viber-sigkill" else "force_scope": prior_scope}
                        if prior_scope is not None else {})
        if prior.get("scope_outcome") == "shared-retained" and prior["method"] == "scope-close":
            force_fields["scope_outcome"] = "shared-retained"

        def verified(epoch: str) -> None:
            witness = {"id": wid, **entry["originals"][str(wid)]}
            if force_fields:
                pending_scopes.append((key, epoch, force_fields.copy(), witness))
            else:
                record(key, _receipt("close", "verified", epoch, witness=witness))

        if wid not in windows:
            verified(shell["enable_epoch"])
            continue
        if force_fields and force_fields["method"] != "scope-close":
            raise CommandError("An earlier application escalation is unresolved; do not signal its scope again")

        _verify_safe_apps(snapshot, shell, slot, approved)
        # An interrupted close may have left this exact token in Chrome.
        if wid in browser_windows:
            profile, browser_saved, token = browser_windows[wid]
            _clear_browser_marker(profile, token, before_effect, browser_id=browser_saved["_browser_window_id"])
        before_effect()
        fresh = _capture_scoped(shell, slot, {wid: windows[wid]}, for_close=True)
        expected = switch._project(snapshot, lambda item, _: item.get("_native_id") == wid,
                                   include_detached=False)
        if switch._recipe(fresh) != switch._recipe(expected):
            raise CommandError("A window changed after its verified checkpoint")
        saved_item, saved_key, _ = next(switch._window_recipes(expected))
        current_item, current_key, _ = next(switch._window_recipes(fresh))
        if not _matches(saved_item, saved_key, current_item, current_key):
            raise CommandError("A window's provider identity changed after capture")
        shell, slot, candidates = _remaining(entry, slot_index=slot_index)
        if wid not in candidates:
            verified(shell["enable_epoch"])
            continue
        witness = _window_witness(candidates[wid])
        if saved_key[0] == "kitty-dashboard" and not lifecycle_kitty.managed_close(shell, candidates[wid]):
            # We know the exact dashboard recipe but cannot prove the lossless
            # close of every Kitty pane using the available native interface.
            # Keep the prepared archive; re-observation after manual closure
            # will verify the absent original without touching agent tasks.
            scope = saved["dashboard"]
            detail = (f"Close the archived Kitty dashboard ({switch._text(scope['profile'])}/"
                      f"{switch._text(scope['group'])}, window {wid}) manually after detaching any active work; retry parking")
            record(key, _receipt("close", "failed", entry["epoch"], witness=witness, detail=detail))
            raise CommandError(detail)

        def inventory() -> dict:
            latest, target, _ = _remaining(entry, slot_index=slot_index)
            _verify_safe_apps(snapshot, latest, target, approved)
            return latest

        if not force_fields:
            try:
                prepared = lifecycle_force.prepare_scope(witness, inventory=inventory)
                lifecycle_force.check_scope_history(prepared, scope_receipts)
            except (CommandError, OSError, ValueError):
                # A shared or otherwise unverified scope can still close a
                # specific native window normally.
                pass
            else:
                force_fields.update(method="scope-close", force_scope=prepared)
        requested = _receipt("close", "requested", entry["epoch"], witness=witness, **force_fields)
        record(key, requested)
        scope_receipts[key] = requested
        try:
            if wid in browser_windows:
                # Chrome verifies content in its native API immediately before
                # close; refresh the runtime Chrome ID from this capture.
                current, = switch._records(fresh)
                before_effect()
                browser.prepare_workspace_window(profile, {**browser_saved,
                    "_browser_window_id": current["_browser_window_id"]}, token)
            else:
                from . import file_manager, vscode
                for provider in (file_manager, vscode):
                    field = "file_manager" if provider is file_manager else "vscode"
                    for item in (fresh.get(field) or {}).get("windows", []):
                        before_effect()
                        provider.verify_switch_close(item, **({"strict": True} if provider is vscode else {}))
            shell, slot, candidates = _remaining(entry, slot_index=slot_index)
            if wid in candidates:
                _verify_safe_apps(snapshot, shell, slot, approved)
                before_effect()
                if saved_key[0] == "kitty-dashboard":
                    shell, slot, candidates = _remaining(entry, slot_index=slot_index)
                    if wid not in candidates:
                        verified(shell["enable_epoch"])
                        continue
                    _verify_safe_apps(snapshot, shell, slot, approved)
                    if not lifecycle_kitty.managed_close(shell, candidates[wid]):
                        raise CommandError("Managed Kitty dashboard ownership changed before close")
                desktop.close_window(wid, workspace=slot["index"], name=slot["name"],
                                     pid=candidates[wid]["pid"], epoch=entry["epoch"],
                                     **({"allow_x11": True} if switch._x11(candidates[wid]) else {}))
            deadline = time.monotonic() + switch.CLOSE_WAIT_SECONDS
            escalated = False
            while True:
                shell, _, candidates = _remaining(entry, slot_index=slot_index)
                if wid not in candidates:
                    verified(shell["enable_epoch"])
                    break
                if time.monotonic() >= deadline:
                    if escalated:
                        raise CommandError("An archived window is still open; resolve its save prompt")
                    if not force_fields:
                        raise CommandError("Native close did not finish; no exclusive pre-close scope to escalate")
                    prepared_scope = lifecycle_force.receipt_scope({"action": "close", **force_fields})
                    lifecycle_force.check_scope_history(prepared_scope, scope_receipts, members=False)

                    def record_scope(scope: dict) -> None:
                        lifecycle_force.check_scope_history(scope, scope_receipts)
                        previous_scope = lifecycle_force.receipt_scope({"action": "close", **force_fields})
                        if previous_scope and any(previous_scope.get(field) != scope.get(field) for field in ("group", "boot_id")):
                            lifecycle_force.require_empty(previous_scope)
                        force_fields.clear()
                        force_fields.update(method="scope-sigkill", force_scope=scope)
                        requested = _receipt("close", "requested", entry["epoch"], witness=witness, **force_fields)
                        record(key, requested)
                        scope_receipts[key] = requested

                    lifecycle_force.force_close(witness, inventory=inventory, before_effect=before_effect,
                                                record_scope=record_scope,
                                                prepared_scope=prepared_scope)
                    escalated = True
                    deadline = time.monotonic() + switch.CLOSE_WAIT_SECONDS
                time.sleep(.1)
        except (OSError, RuntimeError, ValueError) as error:
            record(key, _receipt("close", "failed", entry["epoch"], witness=witness, detail=str(error),
                                 **force_fields))
            # A kept marker is recoverable on retry; never cancel a marker
            # whose original native window has moved elsewhere.
            if wid in browser_windows:
                try:
                    if wid in _remaining(entry, slot_index=slot_index)[2]:
                        _clear_browser_marker(profile, token, before_effect, browser_id=browser_saved["_browser_window_id"])
                except (OSError, RuntimeError, ValueError):
                    pass
            raise
    if _remaining(entry, slot_index=slot_index)[2]:
        raise CommandError("Workspace still contains windows")
    for key, epoch, fields, witness in pending_scopes:
        scope = lifecycle_force.receipt_scope({"action": "close", **fields})
        try:
            lifecycle_force.require_empty(scope)
            fields.pop("scope_outcome", None)
        except CommandError:
            shell, _, _ = _remaining(entry, slot_index=slot_index)
            earlier_escalation = any(
                prior.get("method") in {"scope-sigkill", "viber-sigkill"}
                and (previous := lifecycle_force.receipt_scope(prior)) is not None
                and all(previous[field] == scope[field] for field in ("boot_id", "group"))
                for prior in scope_receipts.values()
            )
            if (fields["method"] != "scope-close" or epoch != shell["enable_epoch"]
                    or entry.get("boot_id") != operations.boot_id()
                    or earlier_escalation
                    or not lifecycle_force.shared_scope_retained(witness, scope, shell)):
                raise
            fields["scope_outcome"] = "shared-retained"
        verified_scope = _receipt("close", "verified", epoch, witness=witness, **fields)
        record(key, verified_scope)
        scope_receipts[key] = verified_scope


def _verify_force_replay(name: str, receipt: dict, shell: dict) -> None:
    scope = lifecycle_force.receipt_scope(receipt)
    if scope is None:
        return
    if lifecycle_force.verify_scope_retained(receipt, shell):
        return
    witness = receipt.get("witness")
    # A user explicitly returning to the still-live original can retain it.
    # An absent original cannot authorize a new launch until the earlier scope
    # is empty (or belongs to a positively known earlier boot).
    if (isinstance(witness, dict) and scope["boot_id"] == operations.boot_id()
            and shell.get("available") and receipt.get("epoch") == shell.get("enable_epoch")):
        window = switch._everything(shell).get(witness.get("id"))
        if (window is not None and window.get("pid") == witness.get("pid")
                and any(slot.get("name") == name and slot.get("index") == window.get("workspace")
                        for slot in shell["workspaces"])):
            return
    lifecycle_force.require_empty(scope)


def verify_force_activation(name: str, receipts: dict) -> None:
    """Keep a refused activation in parking so its exact close can be retried."""
    shell = desktop.capture_shell()
    for receipt in receipts.values():
        _verify_force_replay(name, receipt, shell)


def _category(key: tuple) -> str:
    return {"terminal": "terminals", "chrome": "browsers", "nemo": "file-manager",
            "vscode": "vscode", "desktop app": "social-apps"}[key[0]]


def _matches(saved: dict, key: tuple, live: dict, live_key: tuple) -> bool:
    if not switch._shows_recipe(saved, key, live, live_key):
        return False
    if key[0] == "desktop app":
        # Native notebook/window identity is part of the independent app recipe.
        return all(saved.get(field) == live.get(field) for field in ("trilium_dir", "steam_title", "steam_main"))
    return True


def _targets(snapshot: dict, name: str, shell: dict) -> list[tuple[dict, tuple, dict]]:
    if {item["name"] for item in snapshot["sessions"]} - {item["session"] for item in snapshot["terminals"]}:
        raise CommandError("Workspace recipe contains an unassigned tmux session")
    result = []
    for item, key, placement in switch._window_recipes(snapshot):
        if not placement or placement.get("workspace_name") != name:
            raise CommandError("Saved window is not unambiguously assigned to this workspace")
        result.append((item, key, desktop.resolve_placement_target(placement, provider=key[0], shell=shell,
                                                    saved_monitors=snapshot.get("desktop", {}).get("monitors", []))))
    return result


def _observe(name: str, before_effect: Callable[[], None], *, external_app_ids: tuple[str, ...] = (),
             group: tuple | None = None) -> tuple[dict, dict, list]:
    """Capture the workspace, or only one provider lane of it.

    While other lanes of the same workspace restore, their windows appear and
    change at any time, so a lane's own observation leaves them out.
    """
    before_effect()
    shell = desktop.capture_shell()
    scoped = {} if group is None else {"group": group}
    if (group is not None and group[0] != "chrome") or not _native_chrome(shell, switch._slot(shell, name)):
        return _observe_shell(name, shell, external_app_ids, **scoped)
    with _chrome:
        before_effect()
        return _observe_shell(name, desktop.capture_shell(), external_app_ids, **scoped)


def _observe_shell(name: str, shell: dict, external_app_ids: tuple[str, ...],
                   group: tuple | None = None) -> tuple[dict, dict, list]:
    # Without a companion a native Chrome window has no provider identity. It is
    # left out here only; restore_workspace then launches no Chrome item there.
    hidden = frozenset(_native_chrome(shell, switch._slot(shell, name)))
    if hidden and browser.connected_profiles():
        hidden = frozenset()

    def scope_of(observed: dict) -> dict:
        others = frozenset() if group is None else frozenset(
            wid for wid, window in switch._windows(observed, switch._slot(observed, name)).items()
            if not _of_group(window, group))
        return {"external_app_ids": external_app_ids, "unmanaged_ok": True, "hidden": hidden | others}

    slot, windows = _inventory(shell, name, **scope_of(shell))
    try:
        snapshot = _capture_scoped(shell, slot, windows, for_close=False)
    except StateError:
        raise
    except (OSError, RuntimeError, ValueError):
        # A provider may refuse a window that left during its capture.
        latest = desktop.capture_shell()
        _check_capture(shell, slot, windows, latest, **scope_of(latest))
        raise
    current = desktop.capture_shell()
    _check_capture(shell, slot, windows, current, **scope_of(current))
    return current, snapshot, list(switch._window_recipes(snapshot))


def _native_receipt_window(receipt: dict, shell: dict, slot: dict) -> int | None:
    if receipt.get("epoch") != shell["enable_epoch"]:
        return None
    witness = receipt.get("witness")
    if not isinstance(witness, dict):
        return None
    window = switch._everything(shell).get(witness.get("id"))
    if window is None:
        return None
    # A receipt identifies the native window in the named logical workspace.
    # Its old numeric index may shift between restoration attempts.
    if (type(witness.get("workspace")) is not int or window["pid"] != witness.get("pid")
            or window["workspace"] != slot["index"]):
        raise CommandError("A previously claimed window changed identity or moved elsewhere")
    return window["id"]


def _known_boot_id(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _other_boot(boot_id: str | None) -> bool:
    current = operations.boot_id()
    return _known_boot_id(boot_id) and _known_boot_id(current) and boot_id != current


def _original_close(receipt: dict, epoch: str | None, boot_id: str | None) -> dict:
    """Retain the exact close proof when a later restore replaces its receipt."""
    proof = receipt.get("original_close") if receipt.get("action") == "restore" else receipt
    if (isinstance(proof, dict) and proof.get("action") == "close" and proof.get("state") == "verified"
            and epoch and proof.get("epoch") == epoch
            and _known_boot_id(boot_id) and _known_boot_id(operations.boot_id())
            and proof.get("boot_id") == boot_id):
        return {"original_close": {key: proof[key] for key in ("action", "state", "epoch", "boot_id")}}
    return {}


def _same_session_resume_receipt(receipt: dict, epoch: str | None = None) -> bool:
    return (receipt.get("action") == "restore" and receipt.get("state") in {"requested", "failed"}
            and _known_boot_id(receipt.get("boot_id")) and receipt["boot_id"] == operations.boot_id()
            and isinstance(receipt.get("epoch"), str) and bool(receipt["epoch"])
            and (epoch is None or receipt["epoch"] == epoch))


def _editor_handoff(evidence: list) -> str | None:
    if not isinstance(evidence, list):
        raise CommandError("Previous VS Code placement evidence is invalid")
    tokens = {item["placement"]["request_id"] for item in evidence
              if isinstance(item, dict) and item.get("provider") == "vscode"
              and isinstance(item.get("placement"), dict)
              and isinstance(item["placement"].get("request_id"), str)
              and item["placement"]["request_id"].startswith(NATIVE_HANDOFF_PREFIX)
              and item["placement"]["request_id"] != NATIVE_HANDOFF_PREFIX}
    if len(tokens) > 1:
        raise CommandError("Previous VS Code placement requests are ambiguous")
    return next(iter(tokens), None)


def _restore_item(snapshot: dict, name: str, item: dict, key: tuple, *, token: str,
                  shell: dict, excluded: set[int], before_effect: Callable[[], None],
                  resume_only: bool = False, previous_handoff: str | None = None) -> list:
    if key[0] == "kitty-dashboard":
        return [lifecycle_kitty.restore(item, shell, before_effect=before_effect)]
    scoped = switch._project(snapshot, lambda row, _: row.get("_native_id") == item["_native_id"],
                            include_detached=False)
    args = argparse.Namespace(category=_category(key), workspace=name, session=None, select=False,
                              dry_run=False, no_place=False, verify_codex=False, wait=45,
                              workspace_switch=True, lifecycle=True, switch_token=token,
                              lifecycle_before_effect=before_effect,
                              allow_discord_tray=(key != ("desktop app", "discord")
                                                  or len(snapshot["social_apps"]["discord"]["windows"]) == 1),
                              vscode_resume_only=resume_only,
                              vscode_resume_epoch=shell["enable_epoch"],
                              vscode_previous_handoff=previous_handoff,
                              excluded_windows=frozenset(excluded),
                              workspace_names=tuple(desktop.workspace_names(shell=shell)))
    counts = cli._restore(scoped, args)
    result = counts[_category(key)]
    evidence = list(getattr(result, "results", ()))
    if int(result) != 1 or len(evidence) != 1:
        raise ProviderRestoreError("Provider did not verify exactly one requested window", evidence)
    if not counts.get("codex_verified", True):
        raise ProviderRestoreError("Provider could not verify the terminal context", evidence)
    return evidence


def _verified(evidence: list) -> bool:
    return len(evidence) == 1 and evidence[0].success and (
        evidence[0].identity.state is EvidenceState.VERIFIED
        and evidence[0].placement.state is EvidenceState.VERIFIED)


def _redirect_match(saved: dict, key: tuple, live: dict, observed_key: tuple, proof: tuple) -> bool:
    from .browser_reconciliation import same_claimed_redirected_window
    browser_id, redirects = proof
    return (key[0] == "chrome" and observed_key[:2] == key[:2]
            and live.get("_browser_window_id") == browser_id
            and same_claimed_redirected_window(saved, live, redirects))


def _candidate(saved: dict, key: tuple, items: list, claimed: set[int], preferred: int | None,
               redirect_proof: tuple | None = None, *, edited: bool = False) -> list:
    return [item for item, observed_key, _ in items
            if item["_native_id"] not in claimed and (preferred is None or item["_native_id"] == preferred)
            and (_matches(saved, key, item, observed_key)
                 or (edited and observed_key[0] == key[0])
                 or (preferred is not None and redirect_proof is not None
                     and _redirect_match(saved, key, item, observed_key, redirect_proof)))]


def _edited_windows(targets: list, receipts: dict, shell: dict, slot: dict) -> dict[int, str]:
    """Windows this restoration verified in this compositor epoch, by provider.

    Native identity proves such a window is still its saved item after the
    user edits it, so its changed content is neither foreign nor ambiguous.
    """
    result = {}
    for saved, key, _ in targets:
        receipt = receipts.get(saved["_lifecycle_id"], {})
        if receipt.get("action") == "restore" and receipt.get("state") == "verified":
            try:
                window = _native_receipt_window(receipt, shell, slot)
            except CommandError:
                continue  # A changed identity is refused where its own item is restored.
            if window is not None:
                result[window] = key[0]
    return result


def _redirect_receipt(item: dict, receipt: dict) -> tuple | None:
    evidence = receipt.get("evidence", {})
    if not isinstance(evidence, dict) or not evidence.get("chrome_redirects"):
        return None
    if type(evidence.get("chrome_window_id")) is not int:
        raise CommandError("Invalid Chrome redirect receipt")
    from .browser_reconciliation import claimed_redirects
    try:
        redirects = claimed_redirects(item, [dict(zip(("index", "saved", "found"), row, strict=True))
                                             for row in evidence["chrome_redirects"]])
    except (ValueError, TypeError, KeyError) as error:
        raise CommandError("Invalid Chrome redirect receipt") from error
    return evidence["chrome_window_id"], redirects


def _by_id(shell: dict, wid: int) -> dict:
    return {window["id"]: window for window in shell["windows"]}[wid]


def _session_record(snapshot: dict, item: dict) -> dict:
    sessions = [session for session in snapshot["sessions"] if session["name"] == item["session"]]
    if len(sessions) != 1:
        raise CommandError("Terminal recipe lacks an exact tmux session")
    return sessions[0]


def _tmux_identity(snapshot: dict, item: dict, allowed: list[dict]) -> dict | None:
    """Refuse a live name collision even when its layout happens to match."""
    from . import agent_deck, restore, tmux_server

    name = item["session"]
    context = tmux_server.workspace_socket() if "agent_deck" in snapshot or agent_deck.enabled() else nullcontext()
    with context:
        identity = restore.tmux_runtime_identity(name)
        if identity is None:
            if restore._tmux_exists(name):
                raise CommandError("Cannot verify the live tmux session identity")
            return None
    if identity not in allowed:
        raise CommandError("A live tmux session uses the saved name without verified ownership")
    return identity


def _terminal_content(saved: dict, live: dict, item: dict) -> bool:
    from .restore import _session_fingerprint
    sessions = [{session["name"]: session for session in recipe["sessions"]} for recipe in (saved, live)]
    name = item["session"]
    if not all(name in rows for rows in sessions):
        return False
    first, second = (rows[name] for rows in sessions)
    # A still-live detached tmux session can evolve while its UI is parked.
    # The provider's exact session identity protects the live work.
    if first.get("tmux_identity") is not None and first["tmux_identity"] == second.get("tmux_identity"):
        return True

    def structure(value):
        value = copy.deepcopy(value)
        for window in value["windows"]:
            for pane in window["panes"]:
                pane.pop("conversation", None)
                pane.pop("codex", None)
        return _session_fingerprint(value)

    return structure(first) == structure(second)


def _verify_item(snapshot: dict, live: dict, shell: dict, item: dict, key: tuple,
                 target: dict, candidate: dict) -> None:
    if not placement_frame_matches(_by_id(shell, candidate["_native_id"]), target):
        raise CommandError("Window is present but its saved physical placement has not been verified")
    if key[0] == "terminal" and not _terminal_content(snapshot, live, item):
        raise CommandError("Terminal session identity or layout is not verified")


def _chrome_claim(snapshot: dict, item: dict, token: str, live: dict, *,
                  resume_window_id: int | None = None, redirect_proof: tuple | None = None) -> int | None:
    for profile, saved in browser.browser_windows(switch.snapshot_view._browser_state(snapshot)):
        if saved["_native_id"] != item["_native_id"]:
            continue
        claim = f"{token}:{profile['profile']}:{saved['id']}"
        if resume_window_id is not None:
            status = browser.workspace_resume_status(profile["profile"], saved, claim,
                                                     expected_window_id=resume_window_id)
        else:
            status = cli.request_browser("restore_status", {"restore_token": claim,
                "marker": browser._workspace_marker(claim), "window": saved}, profile=profile["profile"], timeout=2)
        if not isinstance(status, dict) or status.get("exists") is not True or type(status.get("window_id")) is not int:
            raise CommandError("Chrome restore claim could not be verified")
        if redirect_proof is not None and (status.get("created") is not True or status.get("urls_restored") is not True
                or status.get("group_warnings") != []
                or (status["window_id"], browser.workspace_redirect_evidence(saved, status)) != redirect_proof):
            raise CommandError("Chrome redirect evidence changed before native verification")
        matches = [window["_native_id"] for found, window in browser.browser_windows(switch.snapshot_view._browser_state(live))
                   if found["profile"] == profile["profile"] and window.get("_browser_window_id") == status["window_id"]]
        if len(matches) != 1:
            raise CommandError("Chrome restore claim does not identify one local window")
        return matches[0]
    return None


def _resume_chrome_item(snapshot: dict, item: dict, key: tuple, token: str, target: dict,
                        expected_window_id: int, before_effect: Callable[[], None]) -> list:
    profile = next(profile for profile, saved in browser.browser_windows(switch.snapshot_view._browser_state(snapshot))
                   if saved["_native_id"] == item["_native_id"])
    app_id = str(item.get("app_id") or profile.get("app_id") or "google-chrome")
    return [browser.resume_workspace_placement(
        profile=key[1], window=item, restore_token=f"{token}:{key[1]}:{item['id']}",
        app_id=app_id, placement=target, expected_window_id=expected_window_id,
        authority_guard=before_effect)]


def restore_workspace(name: str, snapshot: dict, token: str, *, originals: dict | None = None,
                      epoch: str | None = None, original_boot_id: str | None = None,
                      receipts: dict | None = None, trusted_tmux: dict | None = None,
                      external_app_ids: tuple[str, ...] = (),
                      before_effect: Callable[[], None], record: Record,
                      progress: Callable[[str], None] | None = None, blocked: dict | None = None,
                      notice: Callable[[str], None] | None = None,
                      abort_check: Callable[[], None] | None = None) -> None:
    """Restore one recipe using existing scoped providers and durable item claims.

    Never launch again after an uncertain attempt in the same or an unknown
    boot. Observe existing content first, and leave missing or ambiguous
    evidence for explicit repair.

    Provider groups restore at the same time; the items of one group stay in
    order. One failed item does not stop the others; StateError stops every
    group before its next item. `before_effect`, `record` and `progress` are
    never called concurrently. A refused provider group collects in `blocked`,
    keyed ("chrome", profile), ("desktop app", id) or (provider,), and gets no
    further launch.

    A window outside the recipe stops a launch only within the same provider
    group. Windows of other groups stay open and are reported to `notice`.
    """
    snapshot = _identify(migrate(snapshot))
    storage.validate(snapshot)
    receipts = receipts or {}
    originals = originals or {}
    from . import vscode
    editor_claims = {vscode._marker_for(token, item["_native_id"])[0]: (item, receipt["epoch"])
                     for item, key, _ in switch._window_recipes(snapshot) if key[0] == "vscode"
                     and _same_session_resume_receipt(receipt := receipts.get(item["_lifecycle_id"], {}))}

    blocked = {} if blocked is None else blocked
    last: dict = {}  # Per observed scope: desktop witness, recipe and items of its last capture.
    shared = threading.RLock()  # The caller's durable state and the claims of every group.
    in_flight: set[int] = set()  # Group threads of this workspace with a provider effect.
    fatal: list[BaseException] = []
    concurrent = len({_group(key) for _, key, _ in switch._window_recipes(snapshot)}) > 1
    check_effect, write_receipt, report_progress = before_effect, record, progress
    if concurrent:  # One group's authority check never sees another group's half-written receipt.
        def before_effect() -> None:
            with shared:
                check_effect()

    if report_progress is not None:
        def progress(phase: str) -> None:
            with shared:
                report_progress(phase)

    def witness_of(shell: dict) -> tuple:
        return (shell.get("enable_epoch"), desktop.desktop_topology_signature(shell),
                {wid: tuple(window.get(field) for field in ("pid", "workspace", "title", "geometry"))
                 for wid, window in switch._everything(shell).items()})

    def observe(*, reuse: bool = False, group: tuple | None = None):
        if reuse and group in last:
            witness, recipe, rows = last[group]
            before_effect()
            current = desktop.capture_shell()
            if witness_of(current) == witness:
                return current, recipe, rows
        deadline = None
        while True:
            try:
                # This context is limited to the read-only restoration observation;
                # checkpoints/parking cannot capture these in-progress markers.
                with vscode.lifecycle_restore_observation(token, editor_claims):
                    result = _observe(name, before_effect,
                                      **({"external_app_ids": external_app_ids} if external_app_ids else {}),
                                      **({} if group is None else {"group": group}))
                break
            except (_Unsettled, switch.SwitchBlocked) as error:
                if group is not None and in_flight - {threading.get_ident()}:
                    # Another group's window, such as a splash screen, may
                    # block this workspace until its provider finishes.
                    deadline = None
                    time.sleep(SETTLE_PAUSE)
                    continue
                # A window changed during capture, or another workspace's new
                # window, not yet capturable, is passing through this one.
                deadline = deadline or time.monotonic() + SETTLE_SECONDS
                if (time.monotonic() >= deadline
                        or not isinstance(error, _Unsettled) and not _transit_possible(name)):
                    raise
                time.sleep(SETTLE_PAUSE)
        last[group] = (witness_of(result[0]), *result[1:])
        return result

    shell, live, items = observe()
    slot = switch._slot(shell, name)
    targets = _targets(snapshot, name, shell)
    targets.sort(key=lambda target: target[1][0] == "chrome")  # The slowest and most fragile provider goes last.
    claimed: set[int] = set()
    assignments = {}
    edited_items: set[str] = set()
    redirect_proofs = {}
    trusted_sessions = {name: [identity] for name, identity in (trusted_tmux or {}).items()
                        if identity.get("boot_id") == operations.boot_id()}
    for receipt in receipts.values():
        if (receipt.get("action") == "restore" and receipt.get("state") == "verified"
                and receipt.get("boot_id") == operations.boot_id() and isinstance(receipt.get("tmux_identity"), dict)
                and isinstance(receipt.get("tmux_session"), str)):
            trusted_sessions.setdefault(receipt["tmux_session"], []).append(receipt["tmux_identity"])
    restored_epoch = shell["enable_epoch"]
    states: dict[str, str] = {}
    journaled: Counter = Counter()  # Receipts written per item.
    # A recipe's own bootstrap tab is a saved window, so its profile keeps every blank.
    disposed_profiles = {profile["profile"] for profile, saved in
                         browser.browser_windows(switch.snapshot_view._browser_state(snapshot))
                         if _has_bootstrap_tab(saved)}

    def record(key: str, value: dict) -> None:
        with shared:
            write_receipt(key, value)
            states[key] = value["state"]
            journaled[key] += 1

    def restore_one(item: dict, key: tuple, shell: dict, live: dict, items: list, slot: dict) -> None:
        group = _group(key)
        scope = group if concurrent else None
        item_id = item["_lifecycle_id"]
        target = desktop.resolve_placement_target(
            next(place for row, _, place in switch._window_recipes(snapshot) if row["_lifecycle_id"] == item_id),
            provider=key[0], shell=shell, saved_monitors=snapshot.get("desktop", {}).get("monitors", []))
        receipt = receipts.get(item_id, {})
        _verify_force_replay(name, receipt, shell)
        original = originals.get(str(item["_native_id"]))
        close_proof = _original_close(receipt, epoch, original_boot_id) if original is not None else {}
        preferred = _native_receipt_window(receipt, shell, slot) if receipt.get("action") == "restore" else None
        edited = preferred is not None and receipt.get("state") == "verified"
        redirect_proof = (_redirect_receipt(item, receipt)
                          if key[0] == "chrome" and preferred is not None and receipt.get("state") == "verified" else None)
        if preferred is None and epoch == shell["enable_epoch"] and original is not None:
            window = switch._everything(shell).get(item["_native_id"])
            if window is not None:
                if (window["pid"] != original.get("pid") or window["workspace"] != slot["index"]):
                    raise CommandError("A surviving original window changed identity or moved elsewhere")
                preferred = window["id"]
        trusted_identity = None
        if key[0] == "terminal":
            saved_identity = _session_record(snapshot, item).get("tmux_identity")
            allowed = [saved_identity] if isinstance(saved_identity, dict) and saved_identity.get("boot_id") == operations.boot_id() else []
            allowed.extend(trusted_sessions.get(item["session"], []))
            trusted_identity = _tmux_identity(snapshot, item, allowed)
        editor_resume = key[0] == "vscode" and _same_session_resume_receipt(receipt, shell["enable_epoch"])
        chrome_resume = key[0] == "chrome" and _same_session_resume_receipt(receipt, shell["enable_epoch"])
        if (key[0] in {"vscode", "chrome"} and receipt.get("action") == "restore"
                and receipt.get("state") in {"requested", "failed"} and not (editor_resume or chrome_resume)
                and not _other_boot(receipt.get("boot_id"))):
            provider = "VS Code" if key[0] == "vscode" else "Chrome"
            raise CommandError(f"Previous {provider} restore attempt is unresolved in an unverified compositor session")
        matches = [] if editor_resume else _candidate(item, key, items, claimed, preferred, redirect_proof,
                                                      edited=edited)
        chrome_resume_id = None
        claim = f"{token}:{key[1]}:{item.get('id')}" if chrome_resume else None
        if chrome_resume and len(matches) == 1:
            # Preserve ordinary adoption of an already settled local window.
            # Its disposable marker may have been removed after placement;
            # the complete local content and native frame need no move.
            try:
                _verify_item(snapshot, live, shell, item, key, target, matches[0])
            except CommandError:
                pass
            else:
                before_effect()
                status = cli.request_browser("restore_status", {"restore_token": claim,
                    "marker": browser._workspace_marker(claim), "window": item}, profile=key[1], timeout=2)
                if (not isinstance(status, dict) or type(status.get("exists")) is not bool
                        or (status["exists"] and status.get("window_id") != matches[0].get("_browser_window_id"))):
                    raise CommandError("Chrome local match conflicts with its existing restore claim")
                chrome_resume = False
        if chrome_resume:
            before_effect()
            status = browser.workspace_resume_status(key[1], item, claim)
            chrome_resume_id = status["window_id"]
            redirects = browser.workspace_redirect_evidence(item, status)
            if redirects:
                redirect_proof = chrome_resume_id, redirects
            local_claims = [row for row, observed_key, _ in items
                            if observed_key[:2] == key[:2] and row.get("_browser_window_id") == chrome_resume_id]
            if len(local_claims) > 1 or any(row["_native_id"] in claimed for row in local_claims):
                raise CommandError("Chrome resume claim has ambiguous or already assigned native identity")
            if any(row["_native_id"] not in claimed and row.get("_browser_window_id") != chrome_resume_id
                   and _matches(item, key, row, observed_key) for row, observed_key, _ in items):
                raise CommandError("Chrome resume target already contains an unclaimed matching window")
        resume_only = editor_resume or chrome_resume
        if resume_only:
            matches = []
        if not resume_only and (len(matches) > 1 or (preferred is not None and not matches)):
            raise CommandError("The saved window has ambiguous or changed live content")
        evidence = None
        if matches:
            current = matches[0]
            if redirect_proof is not None:
                before_effect()
                if _chrome_claim(snapshot, item, token, live, redirect_proof=redirect_proof) != current["_native_id"]:
                    raise CommandError("Chrome redirect proof no longer identifies the verified window")
            if preferred is None and any(
                saved["_lifecycle_id"] != item_id and saved["_lifecycle_id"] not in assignments
                and _matches(saved, saved_key, current, key)
                for saved, saved_key, _ in targets
            ):
                raise CommandError("A live window could represent several saved occurrences")
        else:
            if key[0] == "chrome" and _native_chrome(shell, slot) - {row["_native_id"] for row, _, _ in items}:
                # The companion could connect mid-attempt and duplicate that window.
                blocked.setdefault(group, "a Chrome window is open without a connected companion")
            if group in blocked:
                raise CommandError(f"Not started after an earlier refusal: {blocked[group]}")
            # An unaccounted window of this provider could be the saved one, or
            # become its duplicate. Another application's window cannot.
            edited_windows = _edited_windows(targets, receipts, shell, slot)
            owned_editor = None
            marker = None
            previous_handoff = None
            if editor_resume:
                owned_editor = vscode._read_launch_record(vscode._launch_record(token, item["_native_id"]))
                marker = vscode._marker_for(token, item["_native_id"])[0]
                previous_handoff = (_editor_handoff(receipt.get("resume_evidence", []))
                                    or _editor_handoff(receipt.get("evidence", [])))
            if any(not any(_matches(saved, saved_key, row, observed_key)
                           for saved, saved_key, _ in targets)
                   and not (chrome_resume and redirect_proof is not None
                            and _redirect_match(item, key, row, observed_key, redirect_proof))
                   and not (editor_resume and observed_key[:2] == key[:2]
                            and (owned_editor == (row["_native_id"], row.get("_vscode_instance"))
                                 or row.get("_vscode_resume_marker") == marker))
                   and edited_windows.get(row["_native_id"]) != observed_key[0]
                   for row, observed_key, _ in items
                   if row["_native_id"] not in claimed and not _bootstrap_row(row, observed_key)
                   and _group(observed_key) == group):
                raise _Unsettled("Workspace contains a window not accounted for by its recipe")
            if (receipt.get("action") == "restore" and receipt.get("state") != "not_started"
                    and not resume_only
                    and (receipt.get("epoch") == shell["enable_epoch"] or not _other_boot(receipt.get("boot_id")))):
                raise CommandError("Previous restore attempt is unresolved; no duplicate window was launched")
            if (original is not None and epoch != shell["enable_epoch"]
                    and not _other_boot(original_boot_id) and not close_proof):
                raise CommandError("Original window has no verified close in its previous compositor epoch; "
                                   "no duplicate window was launched")
            if key[0] == "desktop app":
                # These read-only provider preconditions can establish that
                # no launch is possible before publishing an effect receipt.
                # The provider repeats them on its fresh native observation.
                from . import social_apps
                app = next((app for app in cli.configured_apps() if app.id == key[1]), None)
                if app is None:
                    raise CommandError(f"{key[1]}: saved desktop app is not configured")
                existing = social_apps.matching_windows(app, shell)
                if app.independent_windows:
                    if not item.get("trilium_dir"):
                        if any(social_apps.trilium_notebook(window.get("pid")) is None for window in existing):
                            raise CommandError(f"{app.label}: a Trilium without a saved notebook is already running")
                        social_apps.desktop_id(app)
                else:
                    with shared:
                        taken = frozenset(claimed)
                    reusable = social_apps.scoped_reusable_windows(app, existing, target["workspace"], taken)
                    if not reusable:
                        social_apps.desktop_id(app)
            before_effect()
            if not resume_only:
                if abort_check is not None:
                    abort_check()
                record(item_id, _receipt("restore", "requested", shell["enable_epoch"], **close_proof))
            # A refusal after journaling but before the provider is still an
            # observed no-effect outcome. A crash before this write would
            # leave requested in place and continue to fence replay.
            try:
                before_effect()
            except (OSError, RuntimeError, ValueError) as error:
                if not resume_only:
                    record(item_id, _receipt("restore", "not_started", restored_epoch, detail=str(error), **close_proof))
                raise
            try:
                if progress is not None:
                    progress("restoring-applications")
                last.pop(scope, None)  # An effect always requires a new capture.
                with desktop.saved_monitor_scope(snapshot.get("desktop", {}).get("monitors", [])), _effect(), \
                        _marked(in_flight):
                    with shared:
                        taken = set(claimed)
                    if chrome_resume_id is not None:
                        evidence = _resume_chrome_item(snapshot, item, key, token, target,
                                                       chrome_resume_id, before_effect)
                    else:
                        evidence = _restore_item(snapshot, name, item, key, token=token,
                                                 shell=shell, excluded=taken, before_effect=before_effect,
                                                 resume_only=editor_resume, previous_handoff=previous_handoff)
                if not _verified(evidence):
                    raise ProviderRestoreError("Provider did not verify identity, content and placement", evidence)
                if progress is not None:
                    progress("placing-windows")
                shell, live, items = observe(group=scope)
                slot = switch._slot(shell, name)
                if shell["enable_epoch"] != restored_epoch:
                    raise CommandError("GNOME session changed during restoration")
                targets_now = _targets(snapshot, name, shell)
                target = next(value for row, _, value in targets_now if row["_lifecycle_id"] == item_id)
                preferred = evidence[0].native_window_id
                if key[0] == "chrome":
                    if evidence[0].chrome_redirects:
                        result_proof = evidence[0].chrome_window_id, evidence[0].chrome_redirects
                        if redirect_proof is not None and result_proof != redirect_proof:
                            raise CommandError("Chrome redirect proof changed at placement")
                        redirect_proof = result_proof
                    preferred = _chrome_claim(snapshot, item, token, live, resume_window_id=chrome_resume_id,
                                              redirect_proof=redirect_proof)
                if preferred is None:
                    raise CommandError("Restore did not identify the exact new native window")
                matches = _candidate(item, key, items, claimed, preferred, redirect_proof)
                if len(matches) != 1:
                    raise CommandError("Provider receipt does not identify a matching local window")
                current = matches[0]
                if key[0] == "terminal":
                    identity = _session_record(live, current).get("tmux_identity")
                    if not isinstance(identity, dict) or (trusted_identity is not None and identity != trusted_identity):
                        raise CommandError("The restored terminal has an unverified tmux session")
                    trusted_identity = identity
                _verify_item(snapshot, live, shell, item, key, target, current)
            except (OSError, RuntimeError, ValueError) as error:
                state = "not_started" if isinstance(error, ProviderEffectNotStarted) else "failed"
                # An observation that could not judge a provider-verified window blames no provider.
                observed = (evidence is not None and _verified(evidence)
                            and isinstance(error, (_Unsettled, switch.SwitchBlocked)))
                if ((state == "failed" and not resume_only and not observed)
                        or (key[0] == "chrome" and key[1] not in browser.connected_profiles())):
                    blocked[group] = str(error)
                if resume_only:
                    if editor_resume and isinstance(error, ProviderRestoreError):
                        latest = [result.to_dict() for result in error.results]
                        if _editor_handoff(latest):
                            record(item_id, {**receipt, "resume_evidence": latest})
                    raise  # No new launch occurred; keep the previous effect receipt intact.
                failure = _receipt("restore", state, restored_epoch, detail=str(error), **close_proof)
                if isinstance(error, ProviderRestoreError):
                    failure["evidence"] = [result.to_dict() for result in error.results]
                record(item_id, failure)
                raise
        if progress is not None and evidence is None:
            progress("placing-windows")
        _verify_item(snapshot, live, shell, item, key, target, current)
        wid = current["_native_id"]
        witness = _window_witness(_by_id(shell, wid))
        with shared:
            claimed.add(wid)
            assignments[item_id] = witness
            if edited:
                edited_items.add(item_id)
            if redirect_proof is not None:
                redirect_proofs[item_id] = redirect_proof
        verified = _receipt("restore", "verified", shell["enable_epoch"], witness=witness, **close_proof)
        if evidence is not None:
            verified["evidence"] = evidence[0].to_dict()
        elif redirect_proof is not None:
            verified["evidence"] = receipt["evidence"]
        if key[0] == "terminal":
            if not isinstance(trusted_identity, dict) or _session_record(live, current).get("tmux_identity") != trusted_identity:
                raise CommandError("The observed terminal has no verified tmux session")
            trusted_sessions.setdefault(item["session"], []).append(trusted_identity)
            verified.update(tmux_session=item["session"], tmux_identity=trusted_identity)
        if key[0] == "vscode" and current.get("_vscode_resume_marker"):
            raise CommandError("The scoped VS Code launch marker is still present")
        record(item_id, verified)
        if key[0] == "vscode" and isinstance(current.get("_vscode_instance"), str):
            editor_claims.pop(vscode._marker_for(token, item["_native_id"])[0], None)
            vscode.clear_lifecycle_launch_record(token, item["_native_id"], wid, current["_vscode_instance"])
        if key[0] == "chrome":
            # Persist identity before releasing the browser's own claim.
            profile = key[1]
            _clear_browser_marker(profile, f"{token}:{profile}:{item['id']}", before_effect,
                                  browser_id=current["_browser_window_id"])
            if profile not in disposed_profiles:
                disposed_profiles.add(profile)
                if browser.dispose_stale_bootstraps(profile, before_effect):
                    time.sleep(.3)  # Let the closed native window leave the next capture.

    def attempt(item: dict, key: tuple, errors: list) -> tuple[str, str] | None:
        """Restore one item: its outcome and reason, or None if no later item can launch."""
        deadline = None
        item_id = item["_lifecycle_id"]
        while True:
            try:
                shell, live, items = observe(reuse=True, group=_group(key) if concurrent else None)
                slot = switch._slot(shell, name)
            except StateError:
                raise
            except (OSError, RuntimeError, ValueError) as error:
                errors.append(error)  # Without an inventory no later item can launch safely.
                return None
            if shell["enable_epoch"] != restored_epoch:
                raise CommandError("GNOME session changed during restoration")
            with shared:
                assigned = list(assignments.values())
            if any(not (window := switch._everything(shell).get(saved["id"])) or _window_witness(window) != saved
                   for saved in assigned):
                raise CommandError("A previously assigned window moved or disappeared")
            written = journaled[item_id]
            try:
                restore_one(item, key, shell, live, items, slot)
                return "verified", ""
            except StateError:
                raise
            except (OSError, RuntimeError, ValueError) as error:
                if isinstance(error, _Unsettled) and journaled[item_id] == written and (
                        deadline is None or time.monotonic() < deadline and _transit_possible(name)):
                    # Refused before any receipt: observe once more, and again
                    # while another workspace's window may be passing through.
                    deadline = deadline or time.monotonic() + SETTLE_SECONDS
                    last.pop(_group(key) if concurrent else None, None)
                    time.sleep(SETTLE_PAUSE)
                    continue
                errors.append(error)
                # An earlier receipt of an item refused before journaling is unchanged.
                return states.get(item_id, "refused"), f": {error}"

    def restore_group(rows: list, errors: list) -> None:
        try:
            for item, key, _ in rows:
                queued = time.monotonic()
                with _lane(key), _chrome if key[0] == "chrome" else nullcontext():
                    if fatal:
                        return
                    started = time.monotonic()
                    result = attempt(item, key, errors)
                if result is None:
                    break
                outcome, reason = result
                queue = f" (queued {started - queued:.1f}s)" if started - queued >= .1 else ""
                # One write keeps concurrently restored lines whole.
                sys.stderr.write(f"wsctl: restore {name} {key[0]} {item['_lifecycle_id']} {outcome} "
                                 f"{time.monotonic() - started:.1f}s{queue}{reason}\n")
                sys.stderr.flush()
        except BaseException as error:
            fatal.append(error)  # No group starts another item.
            raise

    lanes: dict[tuple, list] = {}
    for target in targets:
        lanes.setdefault(_group(target[1]), []).append(target)
    failures: dict[str, list] = {str(group): [] for group in lanes}
    for _ in completed_jobs({str(group): partial(restore_group, rows, failures[str(group)])
                             for group, rows in lanes.items()}, workers=len(lanes), nested=True):
        pass  # A stop or a defect is collected in `fatal`.
    if fatal:
        raise next((error for error in fatal if isinstance(error, RestoreAbort)), fatal[0])
    errors = [error for rows in failures.values() for error in rows]
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise CommandError("; ".join(dict.fromkeys(map(str, errors)))) from errors[0]

    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        shell, live, items = observe()
        present = {row["_native_id"] for row, key, _ in items
                   if row["_native_id"] in claimed or _group(key) in lanes and not _bootstrap_row(row, key)}
        if shell["enable_epoch"] == restored_epoch and present == claimed:
            break
        # Only an extra window can be one in transit to another workspace.
        if (shell["enable_epoch"] != restored_epoch or not claimed <= present
                or time.monotonic() >= deadline or not _transit_possible(name)):
            raise CommandError("Workspace contains unmatched or missing windows")
        time.sleep(SETTLE_PAUSE)
    for item, key, target in _targets(snapshot, name, shell):
        witness = assignments[item["_lifecycle_id"]]
        matches = _candidate(item, key, items, set(), witness["id"], redirect_proofs.get(item["_lifecycle_id"]),
                             edited=item["_lifecycle_id"] in edited_items)
        if len(matches) != 1:
            raise CommandError("A previously verified window no longer matches its recipe")
        current = matches[0]
        if (proof := redirect_proofs.get(item["_lifecycle_id"])) is not None:
            before_effect()
            if _chrome_claim(snapshot, item, token, live, redirect_proof=proof) != current["_native_id"]:
                raise CommandError("Chrome redirect proof changed before final workspace verification")
        if _window_witness(_by_id(shell, current["_native_id"])) != witness:
            raise CommandError("A verified restored window changed identity")
        _verify_item(snapshot, live, shell, item, key, target, current)
    if notice is not None:
        for row, key, _ in items:
            if row["_native_id"] not in claimed and not _bootstrap_row(row, key):
                window = switch._everything(shell)[row["_native_id"]]
                notice(f"Not part of the saved workspace; left open: {switch._describe(window)}")
