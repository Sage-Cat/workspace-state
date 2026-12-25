"""Workspace lifecycle coordinator and CLI.

All desktop effects go through the scoped session and runtime adapters. The
shared desktop transaction lock prevents duplicate provider mutations; each
workspace publishes its own intent, checkpoint and receipts independently.
"""
from __future__ import annotations

import argparse
import ast
import copy
from contextlib import contextmanager, nullcontext, redirect_stdout
from contextvars import ContextVar
from collections import Counter
from collections.abc import Callable
from functools import partial
from pathlib import Path
import json
import os
import subprocess
import sys
import threading
import time
import uuid

from . import browser, checkpoint, desktop, lifecycle_hud, operations, storage, workspace_switch
from . import lifecycle_store as state_store
from . import lifecycle_runtime as runtime
from . import lifecycle_slots, lifecycle_force_park, lifecycle_external
from .concurrency import completed_jobs
from .lifecycle_store import Configuration, StateError, Store, Workspace, STATES
from .util import CommandError

MISSING_CHECKPOINT_WINDOWS = (
    "previous windows are missing; last-good recipe retained (checkpoint --accept-closed requires explicit intent)"
)
COMPANION_WAIT_SECONDS = 90
COMPANION_HINT = ("Reload the Workspace State companion in chrome://extensions, then run: "
                  "systemctl --user restart wsctl-lifecycle-restore.service")


# Of the final save's budget (logind's delay less a reserve, at most 20 s),
# the part spent waiting for a running transaction to stop.
FINAL_LOCK_SECONDS = 12.0


@contextmanager
def operation_lock(*, final: bool = False):
    # Same acquisition order as the legacy switch. Never acquire a state lock
    # and then wait for a capture or another desktop transaction. The final
    # save waits, within its budget, for a running transaction or login
    # restore: both stop at their next effect once the session is ending.
    from . import cli
    deadline = time.monotonic() + FINAL_LOCK_SECONDS

    def wait() -> float | None:
        return max(0.0, deadline - time.monotonic()) if final else None

    with (workspace_switch._switch_lock(timeout=wait()), storage.capture_lock(timeout=wait() if final else 3),
          cli._startup_restore_idle(timeout=wait()), storage.state_lock(wait=False)):
        yield


def _ending() -> str | None:
    from . import cli
    return cli._graphical_session_ending()


def _session_ending() -> str | None:
    from .session_ending import marker_active
    return "the graphical session is ending" if marker_active() else _ending()


def _check_effects() -> None:
    if reason := _session_ending():
        raise StateError(reason)


def _check_session() -> None:
    """Stop restoration, without failing a workspace, once the session is ending."""
    try:
        _check_effects()
    except StateError as error:
        from .lifecycle_session import RestoreAbort
        raise RestoreAbort(str(error)) from error


def _check_slot(workspace: Workspace, shell: dict) -> None:
    slots = workspace_switch._slots(shell)
    slot = slots.get(workspace.name.casefold())
    if slot is None or slot.get("name") != workspace.name:
        raise StateError(f"persistent slot for {workspace.id} is missing or ambiguous")


def _read_command(argv: list[str]) -> str:
    try:
        result = subprocess.run(argv, text=True, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise StateError(f"restoration owner could not be checked: {argv[0]}") from error
    if result.returncode:
        raise StateError(f"restoration owner could not be checked: {argv[0]}")
    return result.stdout


COMPETING_UNITS = ("wsctl-gnome-session.service", "wsctl-checkpoint.timer", "wsctl-checkpoint.service",
                   "wsctl-login-finalize.service", "wsctl-shutdown-save.service", "wsctl-tmux-shutdown.service",
                   "kitty-restore-prepare.service", "kitty-restore-place.service")


def _activity_workspaces_managed() -> bool:
    """Only a running overview in managed mode may share compact slots."""
    try:
        reply = _read_command(["/usr/bin/gdbus", "call", "--session", "--dest", "org.gnome.Shell",
                               "--object-path", "/org/sagecat/ActivityWorkspaces",
                               "--method", "org.sagecat.ActivityWorkspaces1.GetState"])
        response = ast.literal_eval(reply.strip())
        if not isinstance(response, tuple) or len(response) != 1 or not isinstance(response[0], str):
            return False
        state = json.loads(response[0])
    except (StateError, TypeError, ValueError, SyntaxError):
        return False
    return isinstance(state, dict) and type(state.get("version")) is int and \
        state["version"] == 1 and state.get("managed_mode") is True


def owner_conflicts(*, compact_workspaces: bool = False) -> list[str]:
    """Detect explicit competing login owners without changing the desktop."""
    conflicts = []
    for unit in COMPETING_UNITS:
        try:
            text = _read_command(["/usr/bin/systemctl", "--user", "show", "-p", "LoadState", "-p", "ActiveState",
                                  "-p", "UnitFileState", "-p", "Job", unit])
            values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            if (not values.get("LoadState") or values.get("ActiveState") not in {"inactive", "failed"}
                    or values.get("UnitFileState") in {"enabled", "enabled-runtime"} or values.get("Job")):
                conflicts.append(f"competing restoration unit {unit}")
        except StateError as error:
            conflicts.append(str(error))
    # A GNOME extension's generic launch mechanism cannot see the parked
    # fence. A previous-session XDG autostart is also a competing owner.
    from .util import environment_path
    config = environment_path("XDG_CONFIG_HOME", Path.home() / ".config")
    data = environment_path("XDG_DATA_HOME", Path.home() / ".local/share")
    for file in (config / "autostart").glob("*awsm*.desktop"):
        try:
            if not any(line.strip() == "Hidden=true" for line in file.read_text().splitlines()):
                conflicts.append(f"competing AWSM autostart {file.name}")
        except OSError:
            conflicts.append(f"unreadable AWSM autostart {file.name}")
    try:
        enabled = _read_command(["/usr/bin/gnome-extensions", "list", "--enabled"]).splitlines()
        if "another-window-session-manager@gmail.com" in enabled:
            conflicts.append("AWSM is enabled; its restore owner must be disabled before lifecycle operations")
        if (compact_workspaces and "activity-workspaces@sagecat.local" in enabled
                and not _activity_workspaces_managed()):
            conflicts.append("Activity Workspaces owns the GNOME slot layout; enable its managed mode or disable it before compact lifecycle operations")
    except StateError as error:
        conflicts.append(str(error))
    # A manual browser launch must not resurrect the last parked profile.
    for file in (data / "applications").glob("*chrome*.desktop"):
        try:
            if any(line.startswith("Exec=") and "--restore-last-session" in line for line in file.read_text().splitlines()):
                conflicts.append(f"unscoped native browser restoration in {file.name}")
        except OSError:
            conflicts.append(f"unreadable browser launcher {file.name}")
    # Probe the current standard tmux server without starting it. An absent
    # server is expected during login; the migration procedure validates its
    # config separately before activation.
    try:
        tmux = subprocess.run(["tmux", "show-options", "-gqv", "@continuum-restore"],
                              text=True, capture_output=True, timeout=3)
        if tmux.returncode == 0 and tmux.stdout.strip().lower() == "on":
            conflicts.append("tmux Continuum automatic restoration is enabled")
    except (OSError, subprocess.TimeoutExpired):
        conflicts.append("tmux restoration owner could not be checked")
    return list(dict.fromkeys(conflicts))


def _require_owner(config: Configuration) -> None:
    if not config.enabled:
        raise StateError("workspace lifecycle is disabled in lifecycle.toml")
    if conflicts := (owner_conflicts(compact_workspaces=True) if config.compact_workspaces else owner_conflicts()):
        raise StateError("restoration ownership is not exclusive: " + ", ".join(conflicts))


OWNER_PROBE_SECONDS = 20


def _require_owner_at_login(config: Configuration) -> None:
    """At login the Shell can place windows seconds before it lists its extensions."""
    deadline = time.monotonic() + OWNER_PROBE_SECONDS
    while True:
        try:
            return _require_owner(config)
        except StateError as error:
            # Only an unanswered probe is waited for; a competing owner refuses at once.
            if not config.enabled or "could not be checked" not in str(error) or time.monotonic() >= deadline:
                raise
        time.sleep(1)


def _known_boot_id(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _current_boot_id() -> str:
    boot_id = operations.boot_id()
    if not _known_boot_id(boot_id):
        raise StateError("current boot identity is unavailable; lifecycle effects cannot be authorized")
    return boot_id


def _observed(shell: dict) -> dict:
    return {"boot_id": _current_boot_id(), "epoch": shell.get("enable_epoch")}


def _same_observation(state: dict, shell: dict) -> bool:
    return state.get("observation") == _observed(shell)


def _legacy_checkpoint_drift(state: dict, shell: dict) -> bool:
    """Previous releases stored this specific capture warning as lifecycle partial."""
    return (state["phase"] == "idle" and state["desired"] in {"active", "background"}
            and state["observed"] == "partial" and not state.get("migration_blocked")
            and state["attention"] == [MISSING_CHECKPOINT_WINDOWS] and _same_observation(state, shell))


def _records(snapshot: dict) -> list:
    return list(workspace_switch._window_recipes(snapshot))


def _record_app_ids(item: dict, key: tuple, apps: dict) -> set[str]:
    """Application IDs of the window that restoring one recipe record opens."""
    from . import file_manager, lifecycle_kitty, vscode
    if key[0] == "chrome":
        return {str(item.get("app_id") or "google-chrome")}
    if key[0] == "desktop app":
        return {*apps[key[1]].aliases, *apps[key[1]].desktop_ids} if key[1] in apps else set()
    providers = {"kitty-dashboard": lifecycle_kitty.ALIASES, "nemo": file_manager.ALIASES,
                 "vscode": vscode.ALIASES, "terminal": {"alacritty"}}
    return set(providers.get(key[0], ()))


def _restored_app_ids(snapshot: dict) -> set[str]:
    """Application IDs whose new windows a restore of this snapshot opens."""
    from . import social_apps
    ids: set[str] = set()
    try:
        apps = {app.id: app for app in social_apps.configured_apps()}
        for item, key, _ in _records(snapshot):
            ids |= _record_app_ids(item, key, apps)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass  # Only some restored windows may then show notifications.
    return ids


def _may_be_launch(window: dict, providers: set) -> bool:
    """False only for a window positively identified as another application.

    `providers` are the groups of the unresolved launches, None when unknown.
    An unidentified window stays possible: it may be a launch's own splash.
    """
    from . import file_manager, lifecycle_kitty, social_apps, vscode
    if None in providers:
        return True
    target = {"windows": [window]}
    apps = social_apps.configured_apps()
    matches = {("vscode",): lambda: bool(vscode.matching_windows(target)),
               ("nemo",): lambda: bool(file_manager.matching_windows(target)),
               ("chrome",): lambda: bool(browser._chrome_shell_windows([], target)),
               ("terminal",): lambda: "alacritty" in workspace_switch._identity_ids(window),
               ("kitty-dashboard",): lambda: lifecycle_kitty.matches(window),
               **{("desktop app", app.id): partial(social_apps.matching_windows, app, target) for app in apps}}
    for group in providers:
        match = matches.get(group[:1] if group[0] == "chrome" else group)
        if match is None or match():
            return True
    return not (workspace_switch._provider_identity(window, lifecycle=True)
                or any(social_apps.matching_windows(app, target) for app in apps))


def _checkpoint_witnesses(snapshot: dict, shell: dict) -> dict:
    ids = {item.get("_native_id") for item, _, _ in _records(snapshot)}
    return {str(window["id"]): {"pid": window["pid"], "workspace": window["workspace"]}
            for window in shell["windows"] if window.get("id") in ids}


def _unmanaged(workspace: Workspace, shell: dict) -> frozenset[int]:
    from .lifecycle_session import unmanaged_window_ids
    return unmanaged_window_ids(shell, workspace.name, workspace.external_app_ids)


def _not_saved(shell: dict, ids: frozenset[int]) -> list[str]:
    """Name the windows of `ids` that GNOME still has; one may have closed since its capture."""
    native = workspace_switch._everything(shell)
    names = ", ".join(sorted(workspace_switch._describe(native[wid]) for wid in ids if wid in native))
    return [f"Not saved (no recovery provider): {names}"] if names else []


def _unsaved(recipe: dict, state: dict, shell: dict) -> frozenset[int]:
    """The new windows a capture left out because no provider captured them.

    A window that the previous recipe saved must be captured again, or the
    recipe would lose it. Without witnesses of this session no window can be
    told new.
    """
    unsaved = frozenset(recipe.pop("_unsaved_windows", ()))
    witnesses = state.get("checkpoint_windows")
    current = state.get("checkpoint_observation") == _observed(shell) and isinstance(witnesses, dict)
    lost = unsaved if not current else unsaved & {int(key) for key in witnesses}
    if lost:
        native = workspace_switch._everything(shell)
        names = ", ".join(sorted(workspace_switch._describe(native[wid]) for wid in lost if wid in native))
        raise StateError(f"{names or 'a saved window'} could not be captured; previous checkpoint retained")
    return unsaved


def _check_captured_inventory(snapshot: dict, workspace: Workspace, shell: dict,
                              unmanaged: frozenset[int] = frozenset()) -> None:
    slot = workspace_switch._slot(shell, workspace.name)
    captured = [item.get("_native_id") for item, _, _ in _records(snapshot)]
    managed = (set(workspace_switch._windows(shell, slot)) - unmanaged
               - state_store.external_window_ids(shell, slot, workspace.external_app_ids))
    if (any(type(wid) is not int or wid <= 0 for wid in captured)
            or len(captured) != len(set(captured))
            or set(captured) != managed
            or slot.get("blocking_windows")):
        raise StateError("Workspace windows changed after capture; previous checkpoint retained")


def _settled_opening(state: dict) -> bool:
    """An opening of this boot that stopped partial, with no launch still in flight.

    A close or stop that an earlier boot verified, such as the forced parking
    this opening followed, is finished and does not keep the opening unsettled.
    """
    if state["phase"] != "opening" or state["runtime"]:
        return False
    current, earlier = [], []
    for receipt in state["receipts"].values():
        (current if receipt.get("boot_id") == _current_boot_id() else earlier).append(receipt)
    return (all(receipt.get("state") in {"verified", "failed", "not_started"} for receipt in current)
            and (not earlier or (bool(current) and all(
                _known_boot_id(receipt.get("boot_id")) and receipt.get("action") in {"close", "stop"}
                and receipt.get("state") == "verified" for receipt in earlier))))


def _unfinished_opening(state: dict) -> bool:
    """An opening of this boot with no launch in flight, which reconcile can finish."""
    return (state["phase"] == "opening" and state["desired"] != "parked"
            and all(receipt.get("state") in {"verified", "failed", "not_started"}
                    and receipt.get("boot_id") == _current_boot_id()
                    for receipt in state["receipts"].values()))


def _item_label(item: dict, key: tuple) -> str:
    if key[0] == "vscode":
        uris = [item.get("workspace_file"), *(folder.get("uri") for folder in item.get("folders") or [])]
        name = next((uri.rstrip("/").rsplit("/", 1)[-1] for uri in uris if uri), "editor window")
        return f"VS Code {name}"
    if key[0] == "chrome":
        title = next((tab.get("title") for tab in item["tabs"] if tab.get("active")), None)
        return f"Chrome window {title or item.get('id')}"
    if key[0] == "nemo":
        return f"Files {item['locations'][item['active_tab']].rstrip('/').rsplit('/', 1)[-1]}"
    if key[0] == "terminal":
        return f"terminal {key[1]}"
    if key[0] == "kitty-dashboard":
        return f"Kitty dashboard {key[1]}/{key[2]}"
    return f"{key[1]} window"


def _missing_windows(previous: dict, new: dict, *, state: dict, shell: dict,
                     moved: dict[str, str] | None = None, final: bool = False,
                     ending: frozenset[int] | None = None, prepare: bool = False,
                     uncaptured: frozenset[str] = frozenset()) -> int:
    """Saved windows that are neither captured again nor known to be closed.

    Within one compositor epoch exact native IDs allow edited content to be
    checkpointed, and a saved window that GNOME no longer has was closed in
    this session, so it is not missing. During the final save applications
    quit around it; there a window was closed only if it was already gone
    when the save started (`ending` holds the windows open then) and its
    process still runs. A migration refresh never takes a window as closed,
    nor one whose application has a window open that no provider captured
    (`uncaptured` holds their application IDs): that may be its replacement
    after a crash or restart. After restart match the full provider content
    identity. A missing item
    preserves the previous generation until explicit acceptance. `moved` maps
    witnessed windows that left for another workspace, which has saved them
    since, to their provider keys. They are not missing.
    """
    moved = moved or {}
    old_rows, new_rows = _records(previous), _records(new)
    witnesses = state.get("checkpoint_windows")
    if (state.get("checkpoint_observation") == _observed(shell) and isinstance(witnesses, dict)
            and len(witnesses) == len(old_rows)):
        now = _checkpoint_witnesses(new, shell)
        native = workspace_switch._everything(shell)
        session = not prepare and _same_observation(state, shell)
        replaced = set()
        if uncaptured:
            from . import social_apps
            apps = {app.id: app for app in social_apps.configured_apps()}
            replaced = {str(item.get("_native_id")) for item, key, _ in old_rows
                        if _record_app_ids(item, key, apps) & uncaptured}

        def closed(identifier: str, witness: dict) -> bool:
            return (session and int(identifier) not in native and identifier not in replaced and (not final or (
                ending is not None and int(identifier) not in ending and _running(witness.get("pid")))))

        # Both captures are scoped to the same unique named workspace. GNOME
        # renumbers its slots when an earlier empty workspace is removed.
        slot = workspace_switch._slot(shell, state["name"])
        return sum(now.get(identifier) != {"pid": witness["pid"], "workspace": slot["index"]}
                   for identifier, witness in witnesses.items()
                   if identifier not in moved and not closed(identifier, witness))
    # Provider keys are tuples. Using repr makes a nested list/hashable value
    # comparison explicit without storing private application state in logs.
    return sum((Counter(repr(key) for _, key, _ in old_rows)
                - Counter(repr(key) for _, key, _ in new_rows) - Counter(moved.values())).values())


def _running(pid: object, proc_root: Path = Path("/proc")) -> bool:
    """Whether this user's process `pid` still runs."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        return (proc_root / str(pid)).stat().st_uid == os.getuid()
    except OSError:
        return False


def _record_ids(snapshot: dict) -> set[str]:
    return {str(item.get("_native_id")) for item, _, _ in _records(snapshot)}


def _message(error: Exception) -> str:
    return str(error)[:1000]


def _complete_native_inventory(shell: dict) -> dict:
    """Prove native window absence across both regular and other windows."""
    if (shell.get("available") is not True or not isinstance(shell.get("windows"), list)
            or not isinstance(shell.get("other_windows"), list)):
        raise StateError("full native inventory is unavailable; restore window absence cannot be verified")
    windows = [*shell["windows"], *shell["other_windows"]]
    if any(not isinstance(window, dict) or type(window.get("id")) is not int or window["id"] <= 0
           for window in windows):
        raise StateError("full native inventory is invalid; restore window absence cannot be verified")
    native = workspace_switch._everything(shell)
    if len(native) != len(windows):
        raise StateError("full native inventory is ambiguous; restore window absence cannot be verified")
    return native


def _missing_slot_checkpoint_ids(state: dict, snapshot: dict, shell: dict) -> frozenset[int]:
    if not _same_observation(state, shell) or state.get("checkpoint_observation") != _observed(shell):
        raise StateError("missing workspace slot has no current-session idle checkpoint; review recovery before reconciliation")
    if state.get("checkpoint_attention") or _legacy_checkpoint_drift(state, shell):
        raise StateError("missing workspace slot has unresolved checkpoint attention; review recovery before reconciliation")
    witnesses = state.get("checkpoint_windows")
    if not isinstance(witnesses, dict) or len(witnesses) != len(_records(snapshot)):
        raise StateError("missing workspace slot has incomplete native checkpoint witnesses")
    ids = frozenset(int(wid) for wid in witnesses)
    if len(ids) != len(witnesses) or any(wid <= 0 for wid in ids):
        raise StateError("missing workspace slot has invalid native checkpoint witnesses")
    if ids.intersection(_complete_native_inventory(shell)):
        raise StateError("a checkpoint window is still present elsewhere; review its location before reconciliation")
    return ids


def _missing_slot_checkpoint_boot(state: dict) -> str:
    observation = state.get("checkpoint_observation")
    boot_id = observation.get("boot_id") if isinstance(observation, dict) else None
    if not _known_boot_id(boot_id):
        raise StateError("missing-slot reconciliation has no verified original boot")
    return boot_id


class Controller:
    def __init__(self, config: Configuration, store: Store):
        self.config = config
        self.store = store
        # A viewer accidentally moved to a different slot remains external.
        # Capture exclusions are local, but parking must protect its identity everywhere.
        self.external_app_ids = tuple(sorted({alias for workspace in config.workspaces.values()
                                              for alias in workspace.external_app_ids}))
        self._profile_plan = None
        # Concurrently restored workspaces each name themselves in progress.
        self._workspace_context: ContextVar[str | None] = ContextVar("wsctl-profile-workspace", default=None)
        self._progress_lock = threading.RLock()
        self._profile_started = 0.0
        self._login = None  # (report, blocked provider groups, abort check) during login.
        self._login_retry = False  # A failed workspace of this login pass runs again.
        self._login_targets: dict[str, str] = {}  # Parked workspaces this login opens for a resumed profile.
        self._saved_singletons: dict[tuple[str, str], tuple[str, frozenset[str]]] = {}

    @property
    def _profile_workspace(self) -> str | None:
        return self._workspace_context.get()

    @_profile_workspace.setter
    def _profile_workspace(self, identifier: str | None) -> None:
        self._workspace_context.set(identifier)

    def _report_phase(self, phase: str, *, current: int | None = None, count: int | None = None,
                      required: bool = False) -> None:
        """Publish observation-only progress without changing transition authority."""
        with self._progress_lock:
            self._publish_phase(phase, current=current, count=count, required=required)

    def _publish_phase(self, phase: str, *, current: int | None, count: int | None, required: bool) -> None:
        plan = self._profile_plan
        if plan is None:
            return
        progress = plan["progress"]
        update = {"version": 1, "request_id": progress["request_id"],
                  "workspace": self._profile_workspace, "phase": phase,
                  "completed": len(plan["outcomes"]), "total": len(plan["targets"]),
                  "current": current, "count": count}
        if not required and all(progress.get(key) == value for key, value in update.items()):
            return
        plan["progress"] = {**update, "elapsed_seconds": int(time.monotonic() - self._profile_started)}
        # Progress is optional telemetry. The existing durable intent and
        # outcome writes remain mandatory even if a progress publication fails.
        try:
            self.store.write_profile(plan)
        except (OSError, ValueError, RuntimeError):
            if required:
                raise

    def _session(self):
        from . import lifecycle_session
        return lifecycle_session

    def _slot(self, workspace: Workspace, shell: dict) -> dict | None:
        if self.config.compact_workspaces:
            return lifecycle_slots.slot(shell, workspace.name)
        _check_slot(workspace, shell)
        return workspace_switch._slot(shell, workspace.name)

    def _check_external_parking(self, workspace: Workspace, shell: dict) -> None:
        if self.external_app_ids and state_store.external_window_ids(shell, self._slot(workspace, shell), self.external_app_ids):
            raise StateError("external application windows remain in this workspace; move or close them manually before parking")

    def _singleton_location(self, windows: list[dict], shell: dict) -> str | None:
        """The configured workspace that holds every window of a shared singleton."""
        names = {slot["index"]: slot["name"] for slot in workspace_switch._slots(shell).values()}
        ids = {workspace.name: workspace.id for workspace in self.config.workspaces.values()}
        places = {None if window.get("sticky") else ids.get(names.get(window.get("workspace"))) for window in windows}
        return next(iter(places)) if len(places) == 1 else None

    def _singleton_windows(self, app: str, shell: dict) -> list[dict]:
        from .social_apps import APP_BY_ID, matching_windows
        return matching_windows(APP_BY_ID[app], {"windows": list(_complete_native_inventory(shell).values())})

    def _saved_singleton_owner(self, app: str) -> str:
        """The workspace whose newest current recipe saved the singleton's window."""
        newest = None
        for workspace in self.config.workspaces.values():
            try:
                state = self.store.read(workspace)
                if not state["checkpoint"]:
                    continue
                key = workspace.id, state["checkpoint"]
                if key not in self._saved_singletons:
                    recipe = self.store.recipe(workspace, state)
                    apps = recipe.get("social_apps") or {}
                    self._saved_singletons[key] = (str(recipe.get("created_at", "")), frozenset(
                        name for name in self.config.singleton_owners if apps.get(name, {}).get("windows")))
                created, saved = self._saved_singletons[key]
            except (OSError, ValueError, RuntimeError):
                continue  # An unreadable recipe stays fenced by its own operations.
            if app in saved and (newest is None or created > newest[0]):
                newest = created, workspace.id
        return newest[1] if newest is not None else self.config.singleton_owners[app]

    def _singleton_owner(self, app: str, shell: dict | None = None) -> str:
        """Like any window, a shared singleton belongs to the workspace it is on.

        Without its window there, the newest current recipe that saved it owns
        it, and before any recipe did, its configured first owner.
        """
        if shell is not None and (location := self._singleton_location(self._singleton_windows(app, shell), shell)):
            return location
        return self._saved_singleton_owner(app)

    def _singleton_holders(self, shell: dict) -> set[str]:
        """Workspaces that hold a shared singleton's window now."""
        try:
            return {self._singleton_location(self._singleton_windows(app, shell), shell)
                    for app in self.config.singleton_owners} - {None}
        except (OSError, ValueError, RuntimeError):
            return set()  # Each workspace's own check reports the inventory.

    def _owned_recipe(self, workspace: Workspace, snapshot: dict, shell: dict | None = None) -> dict:
        """The recipe without the shared singletons that another workspace owns now."""
        apps = snapshot.get("social_apps") or {}
        foreign = [app for app in self.config.singleton_owners
                   if apps.get(app, {}).get("windows") and self._singleton_owner(app, shell) != workspace.id]
        if not foreign:
            return snapshot
        return {**snapshot, "social_apps": {**apps, **{app: {"running": False, "mode": "stopped", "windows": []}
                                                        for app in foreign}}}

    def _missing(self, workspace: Workspace, state: dict, previous: dict, new: dict, shell: dict, *,
                 final: bool = False, ending: frozenset[int] | None = None, prepare: bool = False,
                 uncaptured: frozenset[str] = frozenset()) -> int:
        """Saved windows now absent. A window that another workspace has saved since only moved there."""
        owned = self._owned_recipe(workspace, previous)
        witnesses = state.get("checkpoint_windows")
        if owned is not previous and isinstance(witnesses, dict) and set(witnesses) == _record_ids(previous):
            # This recipe's own witnesses also name the shared singleton that
            # another workspace owns now. Restored windows have new IDs, and a
            # singleton that another workspace owned was not restored here.
            kept = _record_ids(owned)
            state = {**state, "checkpoint_windows": {key: value for key, value in witnesses.items() if key in kept}}
        return _missing_windows(owned, new, state=state, shell=shell, moved=self._moved_away(workspace, state, shell),
                                final=final, ending=ending, prepare=prepare, uncaptured=uncaptured)

    def _moved_away(self, workspace: Workspace, state: dict, shell: dict) -> dict[str, str]:
        """Witnessed windows that another workspace holds now and has saved since, with their provider keys.

        A native ID names a window only within one desktop session, so both
        workspaces' witnesses must be from the current one. The other
        workspace's witnesses must be its own recipe's, so a window it has not
        saved yet stays missing here.
        """
        observed = _observed(shell)
        witnesses = state.get("checkpoint_windows")
        if state.get("checkpoint_observation") != observed or not isinstance(witnesses, dict):
            return {}
        live = {str(window.get("id")): window for window in shell.get("windows") or []}
        slots = {slot["name"]: slot["index"] for slot in workspace_switch._slots(shell).values()}
        moved: dict[str, str] = {}
        for other in self.config.workspaces.values():
            index = slots.get(other.name)
            if other.id == workspace.id or index is None:
                continue
            here = {key for key, witness in witnesses.items()
                    if (window := live.get(key)) is not None and window.get("workspace") == index
                    and not window.get("sticky") and window.get("pid") == witness.get("pid")}
            if not here:
                continue
            try:
                theirs = self.store.read(other)
                saved = theirs.get("checkpoint_windows")
                if (not theirs["checkpoint"] or theirs.get("checkpoint_observation") != observed
                        or not isinstance(saved, dict)):
                    continue
                keys = {str(item.get("_native_id")): repr(key) for item, key, _ in _records(self.store.recipe(other, theirs))}
            except (OSError, ValueError, RuntimeError):
                continue  # Its own operations report an unreadable workspace.
            if set(saved) == set(keys):  # A restore's witnesses have new IDs; its next checkpoint saves them.
                moved.update({key: keys[key] for key in here if saved.get(key, {}).get("pid") == witnesses[key]["pid"]})
        return moved

    def _checkpoint_order(self, states: dict, shell: dict) -> list[str]:
        """A workspace that a window moved into saves before the one it left, so the move completes in one pass.

        A shared singleton's holder saves first. Workspaces that swapped
        windows save in configuration order.
        """
        observed = _observed(shell)
        names = {slot["index"]: slot["name"] for slot in workspace_switch._slots(shell).values()}
        ids = {self.config.workspace(identifier).name: identifier for identifier in states}
        waits: dict[str, set[str]] = {identifier: set() for identifier in states}
        for window in shell.get("windows") or []:
            holder = ids.get(names.get(window.get("workspace")))
            if holder is None or window.get("sticky"):
                continue
            for identifier, state in states.items():
                witnesses = state.get("checkpoint_windows")
                witness = witnesses.get(str(window.get("id"))) if isinstance(witnesses, dict) else None
                if (identifier != holder and state.get("checkpoint_observation") == observed
                        and isinstance(witness, dict) and witness.get("pid") == window.get("pid")):
                    waits[identifier].add(holder)
        holders = self._singleton_holders(shell)
        pending = sorted(states, key=lambda identifier: identifier not in holders)
        order: list[str] = []
        while pending:
            ready = next((identifier for identifier in pending if waits[identifier] <= set(order)), pending[0])
            order.append(ready)
            pending.remove(ready)
        return order

    def _check_singleton_windows(self, workspace: Workspace, shell: dict) -> None:
        if not self.config.singleton_owners:
            return
        from .social_apps import APP_BY_ID
        slots = {slot["name"]: slot["index"] for slot in workspace_switch._slots(shell).values()}
        local = slots.get(workspace.name)
        for app in self.config.singleton_owners:
            windows = self._singleton_windows(app, shell)
            if not windows or self._singleton_location(windows, shell) is not None:
                continue  # Its owner follows the window, as for any other window.
            owner = self._saved_singleton_owner(app)
            owner_name = self.config.workspace(owner).name
            owner_slot = slots.get(owner_name)
            for window in windows:
                position = window.get("workspace")
                if position == owner_slot and owner_slot is not None and not window.get("sticky"):
                    continue
                if workspace.id == owner or (local is not None and position == local):
                    raise StateError(f"{APP_BY_ID[app].label}: move the shared window to {owner_name} before retrying; "
                                     "the existing application window was preserved")

    def _check_external_stop_receipts(self, workspace: Workspace, state: dict, shell: dict) -> None:
        receipts = state.get("external_stop_receipts", {})
        recovery_boot = state.get("external_stop_recovery_boot")
        if not receipts and recovery_boot is None:
            return
        observation = _observed(shell)
        if recovery_boot == observation["boot_id"]:
            raise StateError("damaged external stop intent remains unverified in this boot; review its owner before recovery")
        for alias, receipt in receipts.items():
            if receipt["boot_id"] != observation["boot_id"] or receipt["state"] == "verified":
                continue
            if receipt["state"] == "requested":
                raise StateError("an external stop request is unresolved in this boot; verify its owner and resource state before recovery")
            # A helper which returned a failure may be explicitly tried again
            # only for the exact original viewer. Its disappearance cannot
            # establish that the underlying independently owned VM stopped.
            slot = self._slot(workspace, shell)
            targets = lifecycle_external.plan(workspace, shell, slot, self.external_app_ids)
            if not any(target.alias == alias and target.receipt(observation["boot_id"], observation["epoch"], "failed") == receipt
                       for target in targets):
                raise StateError("external stop failed and its original viewer is no longer verified; underlying resource state is unverified")

    def _stop_external_for_parking(self, workspace: Workspace, state: dict, shell: dict) -> tuple[dict, dict]:
        slot = self._slot(workspace, shell)
        targets = lifecycle_external.plan(workspace, shell, slot, self.external_app_ids)
        if not targets:
            return state, shell
        if (state["phase"] != "idle" or state["desired"] not in {"active", "background"}
                or state["observed"] != state["desired"] or state.get("migration_blocked") or not _same_observation(state, shell)):
            raise StateError("external stop requires a verified workspace in this session")
        self.store.recipe(workspace, state)
        observation = _observed(shell)
        boot, epoch = observation["boot_id"], observation["epoch"]

        def current(remaining):
            _require_owner(self.config)
            self._before_effect(workspace, state, external_stop=True)
            fresh = desktop.capture_shell()
            fresh_slot = self._slot(workspace, fresh)
            if (_observed(fresh) != observation or fresh_slot is None or fresh_slot["index"] != slot["index"]
                    or lifecycle_external.plan(workspace, fresh, fresh_slot, self.external_app_ids) != remaining):
                raise StateError("external application inventory changed before stop; no further helper was authorized")
            self._check_parking_opening(workspace, state, fresh)
            return fresh

        for index, target in enumerate(targets):
            self._report_phase("stopping-external", current=index, count=len(targets))
            current(targets[index:])
            receipt = target.receipt(boot, epoch, "requested")
            state.setdefault("external_stop_receipts", {})[target.alias] = receipt
            state = self.store.write(workspace, state)
            try:
                current(targets[index:])
                lifecycle_external.invoke(target, workspace, boot, epoch)
            except lifecycle_external.ExternalStopUncertain:
                # Preserve the durable requested receipt. A timeout can
                # outlive its helper group through an owner-specific job.
                raise
            except (OSError, RuntimeError, ValueError):
                state["external_stop_receipts"][target.alias] = target.receipt(boot, epoch, "failed")
                self.store.write(workspace, state)
                raise
            # The owner may have completed its effect. A subsequent failed
            # observation cannot authorize a second stop in the same boot.
            try:
                shell = current(targets[index + 1:])
                if target.window_id in _complete_native_inventory(shell):
                    raise StateError("external stop helper did not remove the exact native window")
            except (OSError, RuntimeError, ValueError) as error:
                raise lifecycle_external.ExternalStopUncertain("external stop completed but its native result is unverified") from error
            receipt = target.receipt(boot, epoch, "verified")
            state["external_stop_receipts"][target.alias] = receipt
            state = self.store.write(workspace, state)
        self._check_external_parking(workspace, shell)
        return state, shell

    def _finish_park(self, workspace: Workspace, state: dict, *, accept_live_departure: bool = False,
                     external_stop: bool = False) -> dict:
        state = self._park(workspace, state, accept_live_departure=accept_live_departure, external_stop=external_stop)
        if not self.config.compact_workspaces:
            return state
        # The durable parked intent and recipe must precede the slot removal.
        # An interrupted edit can therefore be retried without closing windows.
        try:
            self._report_phase("removing-slot")
            self._before_effect(workspace, state)
            shell = desktop.capture_shell()
            self._check_external_parking(workspace, shell)
            self._check_singleton_windows(workspace, shell)
            after = lifecycle_slots.remove(shell, workspace.name)
            self._check_singleton_windows(workspace, after)
            return state
        except (OSError, ValueError, RuntimeError) as error:
            self._retry_error(workspace, state, error)
            raise

    def _application(self, identifier: str, workspace: Workspace):
        app = self.config.applications.get(identifier)
        if app is None or app.workspace != workspace.id:
            raise StateError(f"managed application {identifier} no longer has a matching configuration")
        return app

    def _runtime_rows(self, workspace: Workspace, state: dict):
        return [(self._application(identifier, workspace), receipt) for identifier, receipt in state["runtime"].items()]

    def _verify_retained(self, workspace: Workspace, state: dict, shell: dict, slot: dict | None) -> None:
        """Verify a retained workspace without capturing, restoring or changing its priority."""
        self.store.recipe(workspace, state)
        self._check_singleton_windows(workspace, shell)
        if state["desired"] == "parked":
            self._check_external_stop_receipts(workspace, state, shell)
        if state["desired"] == "parked" and slot is not None:
            if not workspace_switch._empty(shell, slot):
                raise StateError("unexpected windows are present in the parked workspace; leave them unchanged")
        expected = "stopped" if state["desired"] == "parked" else "running"
        for app, receipt in self._runtime_rows(workspace, state):
            current = runtime.verify_headless(workspace, app, receipt, shell)
            if current["state"] != expected:
                raise StateError(f"owned application {app.id} is not {expected}")

    def _before_effect(self, workspace: Workspace, state: dict, *, external_stop: bool = False) -> None:
        _check_session()
        if state_store.load_config() != self.config:
            raise StateError("lifecycle configuration changed during the operation")
        latest = self.store.read(workspace)
        if latest["revision"] != state["revision"]:
            raise StateError("lifecycle intent changed during the operation")
        if state["desired"] == "parked" and (self.config.singleton_owners or (self.external_app_ids and not external_stop)):
            shell = desktop.capture_shell()
            self._check_singleton_windows(workspace, shell)
            if self.external_app_ids and not external_stop:
                self._check_external_parking(workspace, shell)

    def _retry_error(self, workspace: Workspace, state: dict, error: Exception) -> dict:
        state.update(observed="partial", attention=[_message(error)])
        return self.store.write(workspace, state)

    def _listing_stamp(self) -> tuple[dict[str, int | None], dict | None, dict | None]:
        # Store.write increments each workspace revision. Bracket the native
        # observation and row reads with this stamp instead of holding the
        # effect lock during potentially slow systemd/Wayland observations.
        revisions = {}
        for key, workspace in self.config.workspaces.items():
            try:
                revisions[key] = self.store.read(workspace)["revision"]
            except (OSError, ValueError, RuntimeError):
                revisions[key] = None
        try:
            receipt = self.store.read_profile()
        except (OSError, ValueError, RuntimeError):
            receipt = None
        try:
            verified = self.store.read_verified_profile()
        except (OSError, ValueError, RuntimeError):
            verified = None
        return revisions, receipt, verified

    @staticmethod
    def _receipt_profile(receipt: dict | None, *, verified: bool = False) -> str | None:
        if not isinstance(receipt, dict):
            return None
        name, token, targets = receipt.get("id"), receipt.get("token"), receipt.get("targets")
        if (type(receipt.get("version")) is not int or receipt["version"] != 1
                or not isinstance(name, str) or not state_store.ID.fullmatch(name)
                or not isinstance(token, str) or not isinstance(targets, dict) or not targets
                or any(not isinstance(key, str) or not state_store.ID.fullmatch(key)
                       or not isinstance(value, str) or value not in STATES for key, value in targets.items())):
            return None
        try:
            if uuid.UUID(token).hex != token:
                return None
        except ValueError:
            return None
        if verified and (receipt.keys() != {"version", "id", "token", "targets", "outcomes"}
                         or receipt.get("outcomes") != {key: {"state": "verified", "desired": target}
                                                        for key, target in targets.items()}):
            return None
        return name

    def _remember_verified_profile(self, receipt: dict | None) -> None:
        if self._receipt_profile(receipt, verified=True) is None:
            return
        # Historical display information is advisory. A write failure must
        # not stop a transition or invalidate an already verified receipt.
        try:
            self.store.write_verified_profile(receipt)
        except (OSError, ValueError, RuntimeError):
            pass

    def _current_profile(self, rows: list[dict], *, busy: bool, receipt: dict | None,
                         last_verified: dict | None = None) -> str | None:
        if (busy or not self.config.enabled or
                any(row["desired"] not in STATES or row["observed"] != row["desired"]
                    or row["phase"] != "idle" for row in rows)):
            return None
        states = {row["id"]: row["desired"] for row in rows}
        matches = [name for name, targets in self.config.profiles.items() if targets == states]
        if len(matches) <= 1:
            return matches[0] if matches else None

        # Identical profile configurations need a completed application receipt
        # to disambiguate their names. The observed states remain authoritative.
        identifier = self._receipt_profile(receipt, verified=True)
        if identifier in matches and receipt["targets"] == states:
            return identifier
        # A complete, unsuccessful request does not erase the previous
        # successful identity when the fresh states still match that profile.
        requested = self._receipt_profile(receipt)
        if requested in self.config.profiles and receipt.get("targets") == self.config.profiles[requested]:
            outcomes = receipt.get("outcomes")
            if (isinstance(outcomes, dict) and outcomes.keys() == receipt["targets"].keys()
                    and all(isinstance(value, dict) and value.get("desired") == receipt["targets"][key]
                            and isinstance(value.get("state"), str)
                            and (value.get("state") == "verified" or
                                 value.get("state") in {"failed", "blocked"} and isinstance(value.get("detail"), str))
                            for key, value in outcomes.items())
                    and any(value.get("state") in {"failed", "blocked"} for value in outcomes.values())):
                identifier = self._receipt_profile(last_verified, verified=True)
                if identifier in matches and last_verified["targets"] == states:
                    return identifier
        return None

    def list(self) -> dict:
        busy = workspace_switch._busy()
        stamp = self._listing_stamp() if not busy else None
        shell = desktop.capture_shell()
        rows = []
        for workspace in self.config.workspaces.values():
            try:
                state = self.store.read(workspace)
                slot = self._slot(workspace, shell)
                observed = state["observed"]
                detail = [*state["attention"], *state.get("checkpoint_attention", [])]
                if any(receipt["boot_id"] == _current_boot_id() and receipt["state"] != "verified"
                       for receipt in state.get("external_stop_receipts", {}).values()):
                    detail.append("external stop outcome is unverified; review before parking")
                    if state["desired"] == "parked":
                        observed = "partial"
                if not _same_observation(state, shell):
                    observed = "unknown" if state["phase"] == "idle" else "partial"
                windows = workspace_switch._windows(shell, slot) if slot is not None else {}
                external = state_store.external_window_ids(shell, slot, workspace.external_app_ids)
                unmanaged = frozenset()
                if windows:
                    try:
                        unmanaged = _unmanaged(workspace, shell)
                    except (OSError, ValueError, RuntimeError):
                        pass  # Count every window; the checkpoint reports the refusal.
                managed_count = len(set(windows) - external - unmanaged)
                legacy_drift = slot is not None and _legacy_checkpoint_drift(state, shell)
                if legacy_drift:
                    observed = state["desired"]
                if state.get("migration_blocked"):
                    observed = "partial"
                try:
                    self._check_singleton_windows(workspace, shell)
                except StateError as error:
                    observed = "partial"
                    detail.append(_message(error))
                if slot is None and (state["desired"] != "parked" or state["phase"] != "idle"):
                    observed = "partial"
                    detail.append("workspace slot is missing")
                if slot is not None and state["desired"] == "parked" and (windows or external or slot.get("blocking_windows")):
                    observed = "partial"
                    detail.append("windows are present in the parked workspace; none were closed")
                elif slot is not None and state["desired"] == "parked" and self.config.compact_workspaces:
                    observed = "partial"
                    detail.append("parked workspace slot is still visible")
                unit_states = []
                for identifier, receipt in state["runtime"].items():
                    try:
                        app = self._application(identifier, workspace)
                        current = (runtime.verify_headless(workspace, app, receipt, shell)
                                   if legacy_drift else runtime.observe(workspace, app, receipt))
                        unit_states.append({"id": identifier, "state": current["state"], "measured": current["measured"]})
                        if state["desired"] == "parked" and current["state"] != "stopped":
                            observed = "partial"
                            detail.append(f"owned unit {identifier} is still populated")
                        elif state["desired"] != "parked" and current["state"] != "running":
                            observed = "partial"
                            detail.append(f"owned unit {identifier} stopped; explicit reconciliation is needed")
                    except (OSError, ValueError, RuntimeError) as error:
                        unit_states.append({"id": identifier, "state": "unknown", "detail": _message(error)})
                        observed = "partial"
                if state["checkpoint"]:
                    try:
                        recipe = self._owned_recipe(workspace, self.store.recipe(workspace, state), shell)
                        if (state["phase"] == "idle" and state["desired"] != "parked"
                                and len(_records(recipe)) != managed_count):
                            detail.append("live windows differ from the saved checkpoint")
                    except (OSError, ValueError, RuntimeError) as error:
                        observed = "unknown"
                        detail.append(_message(error))
                elif observed in STATES:
                    observed = "unknown"
                    detail.append("no verified checkpoint is available")
                if state.get("recovery_checkpoints"):
                    detail.append("earlier session checkpoint retained for manual recovery")
                rows.append({"id": workspace.id, "name": workspace.name, "desired": state["desired"],
                             "observed": observed, "phase": state["phase"], "detail": "; ".join(detail),
                             "windows": managed_count, "external_windows": len(external), "runtime": unit_states, "checkpoint": bool(state["checkpoint"]),
                             "priority": state.get("priority"), "resource_release": state.get("resource_release")})
            except (OSError, ValueError, RuntimeError) as error:
                rows.append({"id": workspace.id, "name": workspace.name, "desired": "unknown", "observed": "unknown",
                             "phase": "idle", "detail": _message(error), "runtime": [], "checkpoint": False})
        # A completed writer may have released the lock before the final
        # busy check. Changed revisions (or profile receipt alone) make an
        # apparently settled report inconclusive. Mark it busy for the
        # existing bounded refresh path, and never claim a torn profile.
        busy = busy or stamp != self._listing_stamp() or workspace_switch._busy()
        requested = stamp[1] if stamp and not busy else None
        verified = stamp[2] if stamp and not busy else None
        return {"version": 1, "workspaces": rows, "profiles": list(self.config.profiles),
                "profile_workspaces": {
                    name: [identifier for identifier in self.config.workspaces if targets[identifier] != "parked"]
                    for name, targets in self.config.profiles.items()},
                "current_profile": self._current_profile(rows, busy=busy, receipt=requested, last_verified=verified),
                "last_requested_profile": self._receipt_profile(requested),
                "last_verified_profile": self._receipt_profile(requested, verified=True) or self._receipt_profile(verified, verified=True),
                "profile_progress": 1,
                "enabled": self.config.enabled, "busy": busy,
                "compact_workspaces": self.config.compact_workspaces}

    def _foreign_opening_fences(self, shell: dict) -> tuple[dict[str, str], dict[str, str], dict[str, set]]:
        """Keep incomplete restore effects out of another workspace's archive.

        Returns the workspaces that hold a known foreign window, those that may
        hold one, and for the latter the providers of the unresolved launches.
        """
        from . import lifecycle_session, vscode
        from .provider_results import NATIVE_HANDOFF_PREFIX

        observation = _observed(shell)
        names = {slot["index"]: slot["name"] for slot in shell["workspaces"]}
        fences = {}
        uncertain = {}
        providers: dict[str, set] = {}
        for workspace in self.config.workspaces.values():
            if not self.store.exists(workspace):
                continue
            try:
                state = self.store.read(workspace)
            except (OSError, ValueError, RuntimeError):
                continue  # Its own checkpoint remains independently fenced.
            if state["phase"] != "opening":
                continue
            for item_id, receipt in state["receipts"].items():
                # A refusal before any effect launched nothing and owns nothing.
                if receipt.get("action") != "restore" or receipt.get("state") in {"not_started", "refused"}:
                    continue
                boot = receipt.get("boot_id")
                if _known_boot_id(boot) and boot != observation["boot_id"]:
                    continue
                reason = f"Unresolved restoration of {workspace.name} may own a window in this workspace"
                witness = None
                saved, group = None, None
                try:
                    recipe = lifecycle_session._identify(copy.deepcopy(self.store.recipe(workspace, state)))
                    saved, group = next(((item, lifecycle_session._group(key))
                                         for item, key, _ in workspace_switch._window_recipes(recipe)
                                         if item.get("_lifecycle_id") == item_id), (None, None))
                except (OSError, ValueError, RuntimeError, KeyError):
                    pass  # An unreadable recipe leaves the provider unknown.
                why = "it was recorded in an earlier compositor session"
                if boot == observation["boot_id"] and receipt.get("epoch") == observation["epoch"]:
                    why = "no handoff or launch record identifies its window"

                    native = _complete_native_inventory(shell)
                    candidate = receipt.get("witness")
                    if isinstance(candidate, dict) and type(candidate.get("id")) is int and type(candidate.get("pid")) is int:
                        witness = candidate
                    if witness is None:
                        evidence_rows = (evidence for field in ("resume_evidence", "evidence")
                                         if isinstance(receipt.get(field), list) for evidence in receipt[field])
                        for evidence in evidence_rows:
                            placement = evidence.get("placement") if isinstance(evidence, dict) else None
                            request = placement.get("request_id") if isinstance(placement, dict) else None
                            if not isinstance(request, str) or not request.startswith(NATIVE_HANDOFF_PREFIX):
                                continue
                            token = request.removeprefix(NATIVE_HANDOFF_PREFIX)
                            try:
                                handoff = desktop._winctl(["expectation", token], timeout=1)
                            except (OSError, ValueError, RuntimeError):
                                continue
                            if isinstance(handoff, dict) and handoff.get("token") == token and handoff.get("handoff_owned") is True:
                                candidate = handoff.get("window")
                                if isinstance(candidate, dict) and type(candidate.get("id")) is int and type(candidate.get("pid")) is int:
                                    witness = candidate
                                    break
                    if witness is None:
                        try:
                            if saved is not None and group == ("vscode",):
                                token = state["transition"]["token"]
                                record = vscode._read_launch_record(vscode._launch_record(token, saved["_native_id"]))
                                if record is not None:
                                    window = native.get(record[0])
                                    if window is not None and any(row["id"] == window["id"] for row in vscode.matching_windows(shell)):
                                        witness = window
                        except (OSError, ValueError, RuntimeError, KeyError):
                            pass
                    if witness is not None:
                        window = native.get(witness["id"])
                        if window is None and receipt.get("state") == "verified":
                            continue
                        if window is not None and window.get("pid") == witness["pid"] and window.get("workspace") in names:
                            name = names[window["workspace"]]
                            if name != workspace.name:
                                fences[name] = reason
                            continue
                        why = "its recorded window is gone or changed"
                # Unknown effect ownership cannot authorize another workspace
                # to archive or close a potentially foreign launch.
                for name in names.values():
                    if name != workspace.name:
                        uncertain[name] = (f"{reason} ({why}; to finish it run: "
                                           f"wsctl lifecycle reconcile {workspace.id})")
                        providers.setdefault(name, set()).add(group)
        return fences, uncertain, providers

    def _check_parking_opening(self, workspace: Workspace, state: dict, shell: dict) -> None:
        fences, uncertain, providers = self._foreign_opening_fences(shell)
        if reason := fences.get(workspace.name):
            raise StateError(reason)
        if workspace.name not in uncertain:
            return
        slot = self._slot(workspace, shell)
        if slot is None or workspace_switch._empty(shell, slot):
            return
        observation = _observed(shell)
        witnesses = {}
        if state.get("checkpoint_observation") == observation:
            witnesses.update(state.get("checkpoint_windows", {}))
        transition = state.get("transition") or {}
        if state["phase"] == "parking" and all(transition.get(key) == value for key, value in observation.items()):
            witnesses.update(transition.get("originals", {}))
        targets = workspace_switch._windows(shell, slot)
        blockers = slot.get("blockers", [])
        native = _complete_native_inventory(shell)
        if (not isinstance(blockers, list) or len(blockers) != slot["blocking_windows"]
                or any(type(wid) is not int or wid not in native for wid in blockers)
                or len(set(blockers)) != len(blockers)):
            raise StateError(uncertain[workspace.name])
        targets.update((wid, native[wid]) for wid in blockers)
        if any(window.get("workspace") != slot["index"]
               or type(window.get("pid")) is not int or window["pid"] <= 0
               or witnesses.get(str(wid), {}).get("pid") != window.get("pid")
               and _may_be_launch(window, providers[workspace.name])
               for wid, window in targets.items()):
            raise StateError(uncertain[workspace.name] + "; an unaccounted native window prevents parking")

    def _prepare_forced_parking(self, workspace: Workspace, state: dict, token: str) -> dict:
        if self.external_app_ids:
            self._check_external_parking(workspace, desktop.capture_shell())
        entry = lifecycle_force_park.prepare(workspace.name, token)
        shell = desktop.capture_shell()
        self._check_external_parking(workspace, shell)
        self._check_singleton_windows(workspace, shell)
        # Validate against the earlier checkpoint/journal, before the new
        # forced entry can itself authorize a newly arrived window.
        self._check_parking_opening(workspace, state, shell)
        _, windows, _ = lifecycle_force_park._inventory(shell, workspace.name)
        if (any(entry.get(key) != value for key, value in _observed(shell).items())
                or entry["originals"] != workspace_switch._witness(windows)):
            raise StateError("Workspace windows changed during forced parking preparation")
        return entry

    def checkpoint(self, *, initialize: bool = False, prepare: bool = False, final: bool = False, accept_closed: bool = False,
                   workspace_id: str | None = None, passive_browser: bool = False,
                   ending: frozenset[int] | None = None) -> dict:
        """`ending` holds the native windows open when a final save started, before it waited for locks."""
        if accept_closed and final:
            raise StateError("a final checkpoint cannot accept closed windows")
        if initialize and (final or accept_closed):
            raise StateError("initialization cannot accept closed windows or run during shutdown")
        if prepare and (self.config.enabled or initialize or final):
            raise StateError("migration checkpoint preparation requires disabled mode and an explicit refresh")
        if final:
            if reason := _ending():
                raise StateError(reason)
        else:
            _check_effects()
        shell = desktop.capture_shell()
        known, uncertain, _ = self._foreign_opening_fences(shell)
        foreign_fences = {**uncertain, **known}
        selected = [self.config.workspace(workspace_id)] if workspace_id else list(self.config.workspaces.values())
        states = {}
        results = {}
        for workspace in selected:
            try:
                if not self.store.exists(workspace) and initialize:
                    state = state_store.initial_state(workspace)
                else:
                    if initialize:
                        results[workspace.id] = {"state": "skipped", "detail": "workspace is already initialized"}
                        continue
                    state = self.store.read(workspace)
                if prepare and not state["checkpoint"]:
                    raise StateError("initialize the workspace before preparing its migration checkpoint")
                settling = accept_closed and workspace_id is not None and not prepare and _settled_opening(state)
                if (state["desired"] == "parked" or (state["phase"] != "idle" and not settling)
                        or state.get("migration_blocked")):
                    results[workspace.id] = {"state": "skipped", "detail": "workspace is parked, transitioning or migration-fenced"}
                    continue
                if workspace.name in foreign_fences:
                    results[workspace.id] = {"state": "skipped", "detail": foreign_fences[workspace.name]}
                    continue
                _check_slot(workspace, shell)
                self._check_singleton_windows(workspace, shell)
                if final and not state["checkpoint"]:
                    results[workspace.id] = {"state": "skipped", "detail": "no prior verified checkpoint during session ending"}
                    continue
                states[workspace.id] = state
            except (OSError, ValueError, RuntimeError) as error:
                results[workspace.id] = {"state": "failed", "detail": _message(error)}
        if not states:
            return results
        selected_workspaces = [self.config.workspace(key) for key in states]
        external_apps = {workspace.name: workspace.external_app_ids for workspace in selected_workspaces
                         if workspace.external_app_ids}
        recipes, errors = self._session().capture_workspaces([workspace.name for workspace in selected_workspaces],
                            **({"external_apps": external_apps} if external_apps else {}),
                            **({"passive_browser": True} if passive_browser or final else {}))
        current = desktop.capture_shell()
        if _observed(shell) != _observed(current):
            raise StateError("compositor epoch changed during checkpoint; no recipes were published")
        known, uncertain, _ = self._foreign_opening_fences(current)
        foreign_fences.update({**uncertain, **known})
        if final:
            if reason := _ending():
                raise StateError(reason)
        else:
            _check_effects()
        for identifier in self._checkpoint_order(states, current):
            state = states[identifier]
            workspace = self.config.workspace(identifier)
            if workspace.name in foreign_fences:
                results[identifier] = {"state": "skipped", "detail": foreign_fences[workspace.name]}
                continue
            runtime_checked = False
            stopped = []
            try:
                if state_store.load_config() != self.config:
                    raise StateError("lifecycle configuration changed during checkpoint")
                _check_slot(workspace, current)
                for app, receipt in self._runtime_rows(workspace, state):
                    if runtime.verify_headless(workspace, app, receipt, current)["state"] != "running":
                        stopped.append(app.id)
                runtime_checked = True
                if workspace.name in errors or workspace.name not in recipes:
                    raise StateError(errors.get(workspace.name, "no complete workspace capture"))
                recipe = recipes[workspace.name]
                unsaved = _unsaved(recipe, state, current)
                unmanaged = _unmanaged(workspace, current) | unsaved
                _check_captured_inventory(recipe, workspace, current, unmanaged)
                self._check_singleton_windows(workspace, current)
                recovery_attention = list(state.get("recovery_attention", [])) if prepare or not accept_closed else []
                if state["checkpoint"] and (prepare or not accept_closed):
                    previous = self.store.recipe(workspace, state)
                    native = workspace_switch._everything(current)
                    uncaptured = frozenset().union(*(workspace_switch._identity_ids(native[wid])
                                                     for wid in unsaved if wid in native)) - {""}
                    if missing := self._missing(workspace, state, previous, recipe, current, final=final, ending=ending,
                                                prepare=prepare, uncaptured=uncaptured):
                        if not accept_closed:
                            raise StateError(
                                f"{missing} saved window(s) are missing; last-good recipe retained. If closed on "
                                f"purpose, run: wsctl lifecycle checkpoint {'--prepare ' if prepare else ''}"
                                f"--accept-closed --workspace {identifier}")
                        # An explicitly accepted migration refresh keeps the
                        # prior complete recipe available for manual recovery.
                        pins = state.setdefault("recovery_checkpoints", [])
                        if state["checkpoint"] not in pins:
                            pins.append(state["checkpoint"])
                        recovery_attention = list(dict.fromkeys([*recovery_attention,
                            "Earlier migration checkpoint retained because previous windows are missing"]))
                # The reviewed live inventory replaces the recipe an opening could not finish.
                settled = {"phase": "idle", "transition": None, "receipts": {}} if state["phase"] == "opening" else {}
                next_state = dict(state, **settled, observation=_observed(current), observed="partial" if stopped else state["desired"],
                                  attention=[*(f"managed application {name} stopped; explicit reconciliation is needed"
                                               for name in stopped), *_not_saved(current, unmanaged)],
                                  checkpoint_attention=recovery_attention, recovery_attention=recovery_attention,
                                  checkpoint_observation=_observed(current),
                                  checkpoint_windows=_checkpoint_witnesses(recipe, current))
                self.store.publish(workspace, next_state, recipe)
                results[identifier] = {"state": "verified"}
            except (OSError, ValueError, RuntimeError) as error:
                results[identifier] = {"state": "failed", "detail": _message(error)}
                if self.store.exists(workspace):
                    if runtime_checked:
                        # A failed capture must retain the previous recipe, but
                        # does not by itself mean that a live workspace failed.
                        state["checkpoint_attention"] = [*state.get("recovery_attention", []), _message(error)]
                        if stopped:
                            state.update(observed="partial", attention=[
                                f"managed application {name} stopped; explicit reconciliation is needed" for name in stopped])
                        elif _legacy_checkpoint_drift(state, current):
                            state.update(observed=state["desired"], attention=[])
                    else:
                        state.update(observed="partial", attention=[_message(error)])
                    try:
                        self.store.write(workspace, state)
                    except (OSError, ValueError, RuntimeError):
                        # An invalid/stale record remains fenced. Never replace it.
                        pass
        return results

    def _parking_from_previous_boot(self, state: dict) -> bool:
        if state["phase"] != "parking":
            return False
        saved_boot = state["transition"].get("boot_id")
        return _known_boot_id(saved_boot) and saved_boot != _current_boot_id()

    def _finish_opening(self, workspace: Workspace, state: dict) -> dict:
        """Restore what a partial opening still lacks, as `reconcile` does, before parking."""
        self._report_phase("recovering")
        from . import lifecycle_session
        try:
            return self._activate(workspace, state, state["desired"])
        except StateError:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            current = self.store.read(workspace)
            done = {key for key, receipt in current["receipts"].items()
                    if receipt.get("action") == "restore" and receipt.get("state") == "verified"}
            missing = [workspace_switch._text(_item_label(item, key))
                       for item, key, _ in _records(lifecycle_session._identify(
                           copy.deepcopy(self.store.recipe(workspace, current))))
                       if item["_lifecycle_id"] not in done]
            raise StateError(
                "an interrupted opening still has windows and could not be finished, so nothing was closed. "
                f"Fix the cause and run: wsctl lifecycle reconcile {workspace.id}; or park without the unrestored "
                f"items after: wsctl lifecycle checkpoint --workspace {workspace.id} --accept-closed. "
                f"Not restored: {', '.join(missing) or 'none, but the final verification failed'}. "
                f"Cause: {error}") from error

    def _rollback_opening(self, workspace: Workspace, state: dict, *, prior_boot_parking: bool = False) -> dict:
        """Settle an empty interrupted operation without repeating uncertain effects."""
        snapshot = self.store.recipe(workspace, state)
        for app, receipt in self._runtime_rows(workspace, state):
            if runtime.observe(workspace, app, receipt)["state"] != "stopped":
                raise StateError(f"owned application {app.id} remains running")
        shell = desktop.capture_shell()
        self._check_external_parking(workspace, shell)
        self._check_singleton_windows(workspace, shell)
        slot = self._slot(workspace, shell)
        if slot is not None and not workspace_switch._empty(shell, slot):
            raise StateError("an interrupted opening still has windows; finish it "
                             f"(wsctl lifecycle reconcile {workspace.id}) or close them safely before rolling back")
        receipts = state["receipts"]
        observation = _observed(shell)
        if prior_boot_parking:
            transition = state["transition"]
            if (not self._parking_from_previous_boot(state) or state["desired"] != "parked"
                    or state.get("migration_blocked")
                    or not _known_boot_id(transition.get("epoch"))
                    or not _known_boot_id(observation["epoch"])
                    or transition["epoch"] == observation["epoch"]):
                raise StateError("interrupted parking has no verified later desktop session")
            # A reboot retires old native IDs and PIDs, never a live window in
            # the new session. Verify the complete current inventory including
            # secondary windows, even when compact topology omits this slot.
            native = _complete_native_inventory(shell)
            if any(type(window.get("workspace")) is not int for window in native.values()):
                raise StateError("interrupted parking cannot verify every native window workspace")
            if slot is not None and any(window.get("workspace") == slot["index"] for window in native.values()):
                raise StateError("interrupted parking still has native windows in the new session")
            self._check_external_stop_receipts(workspace, state, shell)
            self._check_parking_opening(workspace, state, shell)
            from . import lifecycle_force
            for receipt in receipts.values():
                if (receipt.get("action") not in {"close", "stop"}
                        or receipt.get("boot_id") != transition["boot_id"]
                        or receipt.get("epoch") != transition["epoch"]):
                    raise StateError("interrupted parking has receipts without verified prior-session identity")
                scope = lifecycle_force.receipt_scope(receipt)
                if scope is not None and scope["boot_id"] != transition["boot_id"]:
                    raise StateError("interrupted parking has a scope receipt from another boot")
        old_effects = {key for key, receipt in receipts.items()
                       if _known_boot_id(receipt.get("boot_id"))
                       and receipt["boot_id"] != observation["boot_id"]}
        not_started = {key for key, receipt in receipts.items()
                       if receipt.get("action") == "restore" and receipt.get("state") == "not_started"}
        if any(receipt.get("action") not in {"close", "restore", "stop"}
               or (key not in not_started and receipt.get("state") not in {"requested", "failed", "verified"})
               or (receipt.get("state") != "verified" and key not in old_effects and key not in not_started)
               for key, receipt in receipts.items()):
            raise StateError("opening has unresolved effect receipts; retry the existing activation attempt or review the recovery instructions before parking")

        # An empty slot alone does not prove that a previously restored window
        # disappeared. In the same epoch it might have moved to another slot.
        # A verified restore receipt can be retired only with native absence
        # across the complete inventory. Requested/failed receipts stay fenced
        # unless they are explicitly identified with an earlier boot.
        completed = {key: receipt for key, receipt in receipts.items()
                     if receipt["action"] == "restore" and key not in old_effects and key not in not_started}
        transition = state["transition"]
        if transition.get("missing_slot_reconcile") and _missing_slot_checkpoint_boot(state) == observation["boot_id"]:
            _missing_slot_checkpoint_ids(state, snapshot, shell)
        originals = transition.get("originals", {})
        if originals:
            if not _known_boot_id(transition.get("boot_id")):
                raise StateError("original window witnesses have no verified boot; review recovery before parking")
            if transition["boot_id"] != observation["boot_id"]:
                originals = {}
            elif transition.get("epoch") != observation["epoch"]:
                raise StateError("original window witnesses are from a different compositor epoch in this boot; review recovery before parking")
        if originals or completed or old_effects:
            native = _complete_native_inventory(shell)
            if any(str(wid) in originals for wid in native):
                raise StateError("an original window is still present; review its location before rolling back")
            for receipt in completed.values():
                witness = receipt.get("witness")
                if (receipt.get("boot_id") != observation["boot_id"] or receipt.get("epoch") != observation["epoch"]
                        or not isinstance(witness, dict) or type(witness.get("id")) is not int or witness["id"] <= 0
                        or type(witness.get("pid")) is not int or witness["pid"] <= 0):
                    raise StateError("restore receipt cannot prove native window absence in this session; review recovery before parking")
                if witness["id"] in native:
                    raise StateError("a restored window is still present; review its location before rolling back")

        retired = old_effects | completed.keys() | not_started
        if any(receipts[key]["action"] == "restore" for key in retired - not_started):
            # Completed provider claims may have consumed the old recovery
            # marker. Use a new token for the next explicit activation, and
            # retain verified tmux identities for any still-running sessions.
            trusted = state.setdefault("trusted_tmux", {})
            for receipt in completed.values():
                if isinstance(receipt.get("tmux_session"), str) and isinstance(receipt.get("tmux_identity"), dict):
                    trusted[receipt["tmux_session"]] = receipt["tmux_identity"]
            state["transition"] = {**transition, "token": uuid.uuid4().hex}
        if retired:
            state["receipts"] = {key: receipt for key, receipt in receipts.items() if key not in retired}
        # The verified parked state supersedes the missing-slot observation.
        # Its native witnesses are no longer needed for a later activation.
        state["transition"].pop("missing_slot_reconcile", None)
        if "originals" in state["transition"]:
            # The full absence proof (or a definitive later boot) also
            # supersedes originals from the interrupted parking transaction.
            state["transition"]["originals"] = {}
        self._before_effect(workspace, state)
        if self.config.singleton_owners and state["desired"] != "parked":
            self._check_singleton_windows(workspace, desktop.capture_shell())
        state.update(desired="parked", observed="parked", phase="idle", attention=[], observation=observation,
                     priority={"managed_units": 0, "cpu": "no-managed-units", "io": "no-managed-units"},
                     resource_release={"verified_owned_units": len(state["runtime"]),
                                       "unmanaged_resources": "not attributed or stopped"})
        return self.store.write(workspace, state)

    def _park(self, workspace: Workspace, state: dict, *, accept_live_departure: bool = False,
              external_stop: bool = False) -> dict:
        self._report_phase("preparing-workspace")
        shell = desktop.capture_shell()
        self._check_singleton_windows(workspace, shell)
        self._check_external_stop_receipts(workspace, state, shell)
        if _unfinished_opening(state):
            slot = self._slot(workspace, shell)
            if slot is not None and not workspace_switch._empty(shell, slot):
                state = self._finish_opening(workspace, state)
                shell = desktop.capture_shell()
        self._check_parking_opening(workspace, state, shell)
        if external_stop and workspace.external_stop_argv:
            state, shell = self._stop_external_for_parking(workspace, state, shell)
        self._check_external_parking(workspace, shell)
        if state["phase"] == "opening":
            self._report_phase("recovering")
            return self._rollback_opening(workspace, state)
        if state["phase"] == "idle" and state["desired"] == "parked":
            self.store.recipe(workspace, state)
            shell = desktop.capture_shell()
            self._check_external_parking(workspace, shell)
            self._check_singleton_windows(workspace, shell)
            slot = self._slot(workspace, shell)
            if slot is not None and (workspace_switch._windows(shell, slot) or slot.get("blocking_windows")):
                raise StateError("unexpected windows are present in the parked workspace; leave them unchanged")
            for app, receipt in self._runtime_rows(workspace, state):
                if runtime.observe(workspace, app, receipt)["state"] != "stopped":
                    raise StateError(f"owned application {app.id} remains running")
            state.update(observed="parked", observation=_observed(shell), attention=[])
            return self.store.write(workspace, state)
        if state["phase"] not in {"idle", "parking", "prioritizing"}:
            raise StateError("workspace has an unsupported incomplete operation")
        if state["phase"] != "parking":
            self._report_phase("checkpoint")
            # Check headless ownership before any GUI effect. Parking may stop
            # a proven owned invocation even when it cannot be replayed safely.
            for app, receipt in self._runtime_rows(workspace, state):
                runtime.verify_headless(workspace, app, receipt, desktop.capture_shell())
            token = uuid.uuid4().hex
            try:
                entry = self._session().prepare_park(workspace.name, token, close_safe_apps=workspace.close_safe_apps)
                snapshot = entry.pop("snapshot")
                capture_attention = []
            except (CommandError, OSError, ValueError) as error:
                if isinstance(error, StateError):
                    raise
                # Explicit parking prioritizes closing the workspace. Prefer a
                # complete read-only capture if the safe-close check refused it.
                try:
                    snapshot = self._session().capture_workspace(workspace.name)
                except StateError:
                    raise
                except (CommandError, OSError, ValueError):
                    snapshot = None
                entry = self._prepare_forced_parking(workspace, state, token)
                capture_attention = [f"Recovery may be incomplete after forced parking: {_message(error)}"]
            shell = desktop.capture_shell()
            self._check_external_parking(workspace, shell)
            self._check_singleton_windows(workspace, shell)
            self._check_parking_opening(workspace, state, shell)
            if snapshot is not None:
                _check_captured_inventory(snapshot, workspace, shell)
            if snapshot is not None and state["checkpoint"] and self._missing(
                    workspace, state, self.store.recipe(workspace, state), snapshot, shell):
                if not (accept_live_departure and _same_observation(state, shell)
                        and state.get("checkpoint_observation") == _observed(shell)
                        and entry["epoch"] == shell["enable_epoch"] and entry["boot_id"] == _current_boot_id()):
                    entry = self._prepare_forced_parking(workspace, state, token)
                    snapshot = None
                    capture_attention.append("Previous checkpoint retained because earlier windows are missing")
                else:
                    # Preserve the prior recipe alongside the verified live
                    # capture so earlier windows remain recoverable.
                    pins = state.setdefault("recovery_checkpoints", [])
                    if state["checkpoint"] not in pins:
                        pins.append(state["checkpoint"])
            recovery_attention = list(dict.fromkeys([*state.get("recovery_attention", []), *capture_attention]))
            state.update(desired="parked", observed="partial", phase="parking", transition=entry,
                         receipts={}, attention=[], checkpoint_attention=recovery_attention, recovery_attention=recovery_attention,
                         observation=_observed(shell))
            if snapshot is not None:
                state.update(checkpoint_observation=_observed(shell), checkpoint_windows=_checkpoint_witnesses(snapshot, shell))
                state = self.store.publish(workspace, state, snapshot)
            elif state["checkpoint"]:
                # Preserve and validate the previous recipe before closing
                # windows that could not be captured.
                self.store.recipe(workspace, state)
                state = self.store.write(workspace, state)
            else:
                snapshot = self._session()._empty_recipe(shell)
                state = self.store.publish(workspace, state, snapshot)
        def record(key: str, value: dict) -> None:
            nonlocal state
            state["receipts"][key] = value
            state = self.store.write(workspace, state)
            if self._profile_plan is not None and value.get("action") == "close":
                originals = state["transition"].get("originals", {})
                closed = {str((receipt.get("witness") or {}).get("id", record_ids.get(receipt_id)))
                          for receipt_id, receipt in state["receipts"].items()
                          if receipt.get("action") == "close" and receipt.get("state") == "verified"}
                self._report_phase("closing-windows", current=len(closed & originals.keys()), count=len(originals))
        def before() -> None:
            self._before_effect(workspace, state)
        try:
            entry = {**state["transition"], "snapshot": self.store.recipe(workspace, state)}
            record_ids = {item.get("_lifecycle_id", f"window-{index}"): item.get("_native_id")
                          for index, (item, _, _) in enumerate(_records(entry["snapshot"]), 1)}
            self._report_phase("closing-windows", current=0, count=len(entry.get("originals", {})))
            if not entry.get("forced"):
                try:
                    self._session().close_workspace(entry, before_effect=before, record=record,
                                                    close_safe_apps=workspace.close_safe_apps, receipts=state["receipts"])
                except (CommandError, OSError, ValueError) as error:
                    if isinstance(error, StateError):
                        raise
                    before()
                    forced = self._prepare_forced_parking(workspace, state, entry["token"])
                    if (forced["boot_id"] != entry["boot_id"] or forced["epoch"] != entry["epoch"]):
                        raise StateError("workspace session changed during parking") from error
                    state["transition"] = forced
                    recovery_attention = list(dict.fromkeys([*state.get("recovery_attention", []),
                        f"Recovery may be incomplete after forced parking: {_message(error)}"]))
                    state.update(checkpoint_attention=recovery_attention, recovery_attention=recovery_attention)
                    state = self.store.write(workspace, state)
                    entry = forced
            if entry.get("forced"):
                lifecycle_force_park.close(entry, before_effect=before, record=record, receipts=state["receipts"])
            owned = self._runtime_rows(workspace, state)
            self._report_phase("stopping-processes", current=0, count=len(owned))
            for index, (app, receipt) in enumerate(owned):
                current = runtime.observe(workspace, app, receipt)
                observation = _observed(desktop.capture_shell())
                if current["state"] == "running":
                    record(f"runtime:{app.id}", {"action": "stop", "state": "requested", **observation})
                    current = runtime.stop(workspace, app, receipt, shell_supplier=desktop.capture_shell,
                                           before_effect=before, allow_nonstateless=True)
                state["runtime"][app.id] = current
                record(f"runtime:{app.id}", {"action": "stop", "state": "verified", "measured": current["measured"],
                                             **observation})
                self._report_phase("stopping-processes", current=index + 1, count=len(owned))
            self._report_phase("verifying-workspace")
            shell = desktop.capture_shell()
            self._check_external_parking(workspace, shell)
            self._check_singleton_windows(workspace, shell)
            slot = workspace_switch._slot(shell, workspace.name)
            if workspace_switch._windows(shell, slot) or slot.get("blocking_windows"):
                raise StateError("new windows appeared during parking; archived recipe preserved")
            if entry.get("forced"):
                # These native witnesses may describe uncaptured windows.
                # Once parking is verified, no original remains to adopt.
                state["transition"]["originals"] = {}
            from . import lifecycle_force
            scoped_closes = [(lifecycle_force.receipt_scope(receipt), receipt)
                             for receipt in state["receipts"].values()
                             if receipt.get("action") == "close" and receipt.get("state") == "verified"]
            retained_scopes = {scope["group"] for scope, receipt in scoped_closes
                               if scope is not None and receipt.get("scope_outcome") == "shared-retained"}
            released_scopes = {scope["group"] for scope, receipt in scoped_closes if scope is not None} - retained_scopes
            state.update(observed="parked", phase="idle", observation=_observed(shell), attention=[],
                         priority={"managed_units": 0, "cpu": "no-managed-units", "io": "no-managed-units"},
                         resource_release={"verified_owned_units": len(state["runtime"]),
                                           "verified_native_scopes_released": len(released_scopes),
                                           "shared_native_scopes_retained": len(retained_scopes),
                                           "unmanaged_resources": "not attributed or stopped"})
            # Keep the original transition token for native recently-closed recovery.
            return self.store.write(workspace, state)
        except (OSError, ValueError, RuntimeError) as error:
            self._retry_error(workspace, state, error)
            raise

    def _activate(self, workspace: Workspace, state: dict, desired: str, *,
                  missing_slot_witnesses: frozenset[int] | None = None, slot_only: bool = False) -> dict:
        if state.get("migration_blocked"):
            raise StateError("migration has unresolved data for this workspace; inspect the private migration manifest")
        current_boot = _current_boot_id()
        snapshot = self.store.recipe(workspace, state)
        if self.config.singleton_owners:
            shell = desktop.capture_shell()
            self._check_singleton_windows(workspace, shell)
            # A shared singleton that another workspace owns now is not reopened here.
            snapshot = self._owned_recipe(workspace, snapshot, shell)
        if state["phase"] == "parking" and (state.get("transition") or {}).get("forced"):
            self._report_phase("recovering")
            transition = state["transition"]
            if state.get("checkpoint_observation") != {"boot_id": transition["boot_id"], "epoch": transition["epoch"]}:
                raise StateError("interrupted parking checkpoint belongs to another desktop session")
            originals, normalized = lifecycle_force_park.recovery_receipts(transition, state["receipts"], snapshot)
            checkpoint_windows = state.get("checkpoint_windows", {})
            if (checkpoint_windows.keys() != originals.keys() or
                    any(checkpoint_windows[wid]["pid"] != witness["pid"] for wid, witness in originals.items())):
                raise StateError("interrupted parking checkpoint does not prove the original window identities")
            state["transition"]["originals"] = originals
            state["receipts"] = normalized
        if any(receipt.get("method") in {"scope-close", "scope-sigkill", "viber-sigkill"}
               or "force_scope" in receipt or "viber_scope" in receipt
               for receipt in state["receipts"].values()):
            self._session().verify_force_activation(workspace.name, state["receipts"])
        previous = state.get("transition") or {}
        recovery_attention = state.get("recovery_attention", [])
        if previous.get("forced"):
            recovery_attention = list(dict.fromkeys([*recovery_attention, *state.get("checkpoint_attention", [])]))
        if state["phase"] != "opening" and state["desired"] != "parked" and state["phase"] != "parking":
            # A normal active checkpoint has no original closing transaction.
            previous = {"token": uuid.uuid4().hex}
            state["receipts"] = {}
        elif not previous.get("token"):
            previous = {"token": uuid.uuid4().hex}
        if missing_slot_witnesses is not None:
            previous = {**previous, "missing_slot_reconcile": True}
        elif previous.get("missing_slot_reconcile"):
            # A failed reinsertion or restore must retain the same absence
            # proof for a later retry; an empty replacement slot alone is
            # not authority to duplicate windows moved to other workspaces.
            if _missing_slot_checkpoint_boot(state) == current_boot:
                missing_slot_witnesses = _missing_slot_checkpoint_ids(state, snapshot, desktop.capture_shell())
            else:
                previous = {key: value for key, value in previous.items() if key != "missing_slot_reconcile"}
        state.update(desired=desired, observed="partial", phase="opening", transition=previous, attention=[])
        state = self.store.write(workspace, state)
        def restore_progress(phase: str) -> None:
            restored = sum(receipt.get("action") == "restore" and receipt.get("state") == "verified"
                           for receipt in state["receipts"].values())
            if self._login is not None:
                self._login[0].workspace(workspace.id, "running", "Restoring", current=restored)
            if self._profile_plan is not None:
                self._report_phase(phase, current=restored, count=len(_records(snapshot)))
        def record(key: str, value: dict) -> None:
            nonlocal state
            state["receipts"][key] = value
            state = self.store.write(workspace, state)
            if value.get("action") == "restore":
                restore_progress("restoring-applications")
        def before() -> None:
            self._before_effect(workspace, state)
            if missing_slot_witnesses is not None:
                current = desktop.capture_shell()
                if not _same_observation(state, current):
                    raise StateError("compositor changed during missing-slot reconciliation")
                if missing_slot_witnesses.intersection(_complete_native_inventory(current)):
                    raise StateError("a checkpoint window reappeared during missing-slot reconciliation; no further restore effects were requested")
        unaccounted: list[str] = []
        try:
            if self.config.compact_workspaces:
                shell = desktop.capture_shell()
                if self._slot(workspace, shell) is None:
                    self._report_phase("inserting-slot")
                    before()
                    lifecycle_slots.insert(shell, workspace.name,
                                           [item.name for item in self.config.workspaces.values()])
            if slot_only:
                return state  # The durable opening continues once every slot exists.
            restore_progress("restoring-applications")
            quiet = desktop.quiet_restore(_restored_app_ids(snapshot), label=workspace.id) if self._login is None else nullcontext()
            with quiet:
                self._session().restore_workspace(workspace.name, snapshot, previous["token"],
                                                  originals=previous.get("originals"), epoch=previous.get("epoch"),
                                                  original_boot_id=previous.get("boot_id"),
                                                  receipts=state["receipts"], trusted_tmux=state.get("trusted_tmux", {}),
                                                  before_effect=before, record=record, notice=unaccounted.append,
                                                  **({"progress": restore_progress} if self._profile_plan is not None else {}),
                                                  **({"blocked": self._login[1], "abort_check": self._login[2]}
                                                     if self._login is not None else {}),
                                                  **({"external_app_ids": workspace.external_app_ids} if workspace.external_app_ids else {}))
            # Only explicitly opted-in stateless applications previously launched
            # by the manager can be recreated. No saved arbitrary command replay.
            for app, receipt in self._runtime_rows(workspace, state):
                current = runtime.verify_headless(workspace, app, receipt, desktop.capture_shell())
                if current["state"] == "stopped":
                    if not app.stateless:
                        raise StateError(f"application {app.id} needs an explicit safe launch")
                    planned = runtime.prepare_launch(workspace, app)
                    state["runtime"][app.id] = planned
                    state = self.store.write(workspace, state)
                    current = runtime.launch(workspace, app, planned, before_effect=before)
                state["runtime"][app.id] = current
                state = self.store.write(workspace, state)
                observed = runtime.verify_headless(workspace, app, current, desktop.capture_shell())
                if observed["state"] != "running":
                    state["runtime"][app.id] = observed
                    state = self.store.write(workspace, state)
                    raise StateError(f"managed application {app.id} stopped during activation")
            self._report_phase("verifying-workspace")
            priority = runtime.priorities(workspace, self._runtime_rows(workspace, state), desired, before_effect=before)
            shell = desktop.capture_shell()
            self._check_singleton_windows(workspace, shell)
            witnesses = {str(receipt["witness"]["id"]): {"pid": receipt["witness"]["pid"],
                         "workspace": receipt["witness"]["workspace"]}
                         for receipt in state["receipts"].values()
                         if receipt.get("action") == "restore" and receipt.get("state") == "verified"
                         and isinstance(receipt.get("witness"), dict) and all(k in receipt["witness"] for k in ("id", "pid", "workspace"))}
            tmux = {receipt["tmux_session"]: receipt["tmux_identity"] for receipt in state["receipts"].values()
                    if receipt.get("action") == "restore" and receipt.get("state") == "verified"
                    and isinstance(receipt.get("tmux_session"), str) and isinstance(receipt.get("tmux_identity"), dict)}
            # Every window is verified now, so an earlier manual dashboard close request is stale.
            recovery_attention = [item for item in recovery_attention
                                  if "Close the archived Kitty dashboard" not in item]
            if any(isinstance(receipt.get("evidence"), dict) and receipt["evidence"].get("chrome_redirects")
                   for receipt in state["receipts"].values()):
                pins = state.setdefault("recovery_checkpoints", [])
                if state["checkpoint"] not in pins:
                    pins.append(state["checkpoint"])
                recovery_attention = list(dict.fromkeys([*recovery_attention,
                    "Chrome redirected a saved tab to its site root; original checkpoint retained"]))
            state.update(priority=priority, observed=desired, phase="idle", transition=None, receipts={}, trusted_tmux=tmux,
                         observation=_observed(shell), attention=unaccounted, checkpoint_attention=recovery_attention,
                         recovery_attention=recovery_attention, checkpoint_observation=_observed(shell),
                         checkpoint_windows=witnesses)
            return self.store.write(workspace, state)
        except (OSError, ValueError, RuntimeError) as error:
            self._retry_error(workspace, state, error)
            raise

    def _priority_transition(self, workspace: Workspace, state: dict, desired: str) -> dict:
        """Changing priority alone must not launch, close or relocate a window."""
        self._report_phase("prioritizing")
        state.update(desired=desired, observed="partial", phase="prioritizing",
                     transition={"token": uuid.uuid4().hex}, attention=[])
        state = self.store.write(workspace, state)
        try:
            shell = desktop.capture_shell()
            self._check_singleton_windows(workspace, shell)
            for app, receipt in self._runtime_rows(workspace, state):
                if runtime.verify_headless(workspace, app, receipt, shell)["state"] != "running":
                    raise StateError(f"managed application {app.id} stopped; reconcile or launch it explicitly")
            priority = runtime.priorities(workspace, self._runtime_rows(workspace, state), desired,
                                          before_effect=lambda: self._before_effect(workspace, state))
            shell = desktop.capture_shell()
            self._check_singleton_windows(workspace, shell)
            state.update(observed=desired, phase="idle", transition=None, priority=priority,
                         observation=_observed(shell))
            return self.store.write(workspace, state)
        except (OSError, ValueError, RuntimeError) as error:
            self._retry_error(workspace, state, error)
            raise

    def set(self, workspace_id: str, desired: str, *, profile_switch: bool = False,
            slot_only: bool = False) -> dict:
        if desired not in STATES:
            raise StateError("invalid workspace state")
        workspace = self.config.workspace(workspace_id)
        _check_effects()
        shell = desktop.capture_shell()
        state = self.store.read(workspace)
        self._check_singleton_windows(workspace, shell)
        if self._parking_from_previous_boot(state):
            self._report_phase("recovering")
            state = self._rollback_opening(workspace, state, prior_boot_parking=True)
            shell = desktop.capture_shell()
        slot = self._slot(workspace, shell)
        if slot is not None and _legacy_checkpoint_drift(state, shell):
            self._verify_retained(workspace, state, shell, slot)
            self._before_effect(workspace, state)
            state.update(observed=state["desired"], checkpoint_attention=state["attention"], attention=[])
            state = self.store.write(workspace, state)
        visible_required = desired != "parked" or not self.config.compact_workspaces
        if (profile_switch and not state.get("migration_blocked") and state["desired"] == desired == state["observed"]
                and state["phase"] == "idle" and _same_observation(state, shell)
                and (slot is not None) == visible_required):
            self._report_phase("verifying-retained")
            self._verify_retained(workspace, state, shell, slot)
            self._before_effect(workspace, state)
            return state
        if desired == "parked":
            if state.get("migration_blocked"):
                raise StateError("workspace is migration-fenced; no windows were closed")
            if self.config.compact_workspaces:
                if slot is not None and len(shell["workspaces"]) <= 1:
                    raise StateError("cannot park the last GNOME workspace")
                if slot is None and not (state["phase"] == "opening"
                                         or state["desired"] == "parked" and state["phase"] == "idle"):
                    raise StateError("workspace slot is missing before parking")
            accept_departure = (state["desired"] in {"active", "background"}
                                and state["observed"] == state["desired"] and state["phase"] == "idle"
                                and _same_observation(state, shell))
            return self._finish_park(workspace, state, accept_live_departure=accept_departure, external_stop=True)
        if slot is None and state["desired"] != "parked" and state["phase"] != "opening" and _same_observation(state, shell):
            raise StateError("active workspace slot unexpectedly disappeared; explicitly reconcile it")
        if (not state.get("migration_blocked") and state["desired"] in {"active", "background"}
                and state["phase"] == "idle" and state["observed"] == "partial" and _same_observation(state, shell)):
            raise StateError("workspace is partial in this session; explicitly reconcile or checkpoint reviewed live state")
        if (slot is not None and not state.get("migration_blocked") and state["desired"] in {"active", "background"}
                and _same_observation(state, shell)
                and ((state["phase"] == "idle" and state["observed"] in {"active", "background"}
                      and state["desired"] != desired) or state["phase"] == "prioritizing")):
            return self._priority_transition(workspace, state, desired)
        if (slot is not None and not state.get("migration_blocked") and state["desired"] == desired == state["observed"]
                and state["phase"] == "idle" and _same_observation(state, shell)):
            self.store.recipe(workspace, state)
            if state["runtime"]:
                return self._priority_transition(workspace, state, desired)
            return state  # A repeated profile must not replay deliberately closed windows.
        return self._activate(workspace, state, desired, **({"slot_only": True} if slot_only else {}))

    def _resume_interrupted_profile(self) -> dict[str, str]:
        """Take over the targets of a profile switch that the end of an earlier session stopped.

        Workspaces that the switch had not reached get the requested state,
        so this login finishes the switch instead of restoring the mix it
        left. Ones it left parking or opening settle as they always do. A
        parked workspace keeps its state until it opens, like any opening;
        the returned map names the ones this login opens.
        """
        try:
            plan = self.store.read_profile()
        except (OSError, ValueError, RuntimeError):
            return {}
        boot_id, targets = plan.get("boot_id"), plan.get("targets")
        if (not _known_boot_id(boot_id) or boot_id == operations.boot_id()
                or plan.get("id") not in self.config.profiles or self.config.profiles[plan["id"]] != targets):
            return {}
        opening = {}
        for key, desired in targets.items():
            try:
                workspace = self.config.workspace(key)
                state = self.store.read(workspace)
                if state["phase"] != "idle" or state.get("migration_blocked") or state["desired"] == desired:
                    continue
                if state["desired"] == "parked":
                    opening[key] = desired
                else:
                    self.store.write(workspace, {**state, "desired": desired})
            except (OSError, ValueError, RuntimeError):
                continue  # The login loop reports the invalid state.
        plan.pop("boot_id")
        plan.pop("progress", None)
        self.store.write_profile(plan)
        return opening

    def _login_desired(self, state: dict) -> str:
        return self._login_targets.get(state["id"], state["desired"])

    def login(self) -> dict:
        """Reconcile allowed workspaces without repeating interrupted close effects."""
        outcomes = {}
        self._login_targets = self._resume_interrupted_profile()
        try:
            return self._login_all(outcomes)
        finally:
            self._login_targets = {}

    def _login_all(self, outcomes: dict) -> dict:
        from .lifecycle_session import RestoreAbort
        workspaces = list(self.config.workspaces.values())
        if self.config.compact_workspaces:
            # Restore visible targets before pruning any left-over parked slots:
            # the last physical GNOME slot cannot be removed.
            def parked(workspace: Workspace) -> bool:
                try:
                    return self._login_desired(self.store.read(workspace)) == "parked"
                except (OSError, ValueError, RuntimeError):
                    return False  # the normal loop will report the invalid state
            workspaces.sort(key=parked)
        stages = []
        app_ids: set[str] = set()
        for workspace in workspaces:
            total = 0
            try:
                state = self.store.read(workspace)
                if self._login_desired(state) == "parked":
                    continue
                snapshot = self._owned_recipe(workspace, self.store.recipe(workspace, state))
                total = len(_records(snapshot))
                app_ids |= _restored_app_ids(snapshot)
            except (OSError, ValueError, RuntimeError):
                pass  # The restore loop reports the invalid state.
            stages.append((workspace.id, workspace.name, total))
        report = lifecycle_hud.LoginReport(stages)

        def abort_check() -> None:
            if report.aborted():
                raise RestoreAbort("Startup restoration was stopped by the user")
            _check_session()

        self._login = report, {}, abort_check
        self._login_retry = True
        hint = None
        try:
            # One lease spans every workspace, so notifications stay silenced
            # across and between the workspace restores.
            with desktop.quiet_restore(app_ids, label="login"):
                abort_check()
                for workspace in self._login_concurrently(workspaces, outcomes):
                    abort_check()
                    self._login_workspace(workspace, outcomes)
                hint = self._retry_failed(workspaces, outcomes)
        except RestoreAbort:
            pass  # Unfinished workspaces are reported as stopped, not failed.
        finally:
            self._login = None
            self._login_retry = False
        report.finish(outcomes, hint=hint)
        return outcomes

    def _login_workspace(self, workspace: Workspace, outcomes: dict) -> None:
        from .lifecycle_session import RestoreAbort
        report = self._login[0]
        try:
            state = self.store.read(workspace)
            if not state.get("migration_blocked") and self._parking_from_previous_boot(state):
                state = self._rollback_opening(workspace, state, prior_boot_parking=True)
            if state.get("migration_blocked") or state["phase"] == "parking":
                outcomes[workspace.id] = {"state": "skipped", "detail": "parked or unresolved migration/parking"}
                report.workspace(workspace.id, "degraded", outcomes[workspace.id]["detail"])
                return
            if self._login_desired(state) == "parked":
                self._finish_park(workspace, state)  # verify only; compact mode also removes an empty slot
                outcomes[workspace.id] = {"state": "skipped", "detail": "verified parked workspace"}
                return
            report.workspace(workspace.id, "running", "Restoring")
            self.set(workspace.id, self._login_desired(state))
            outcomes[workspace.id] = {"state": "verified"}
        except RestoreAbort:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            outcomes[workspace.id] = {"state": "failed", "detail": _message(error)}
            try:
                current = self.store.read(workspace)
                if current["desired"] == "parked" and current["phase"] == "idle":
                    self._retry_error(workspace, current, error)
            except (OSError, ValueError, RuntimeError):
                pass
        try:
            shell = desktop.capture_shell()
            unsaved = _not_saved(shell, _unmanaged(workspace, shell))
        except (OSError, ValueError, RuntimeError):
            unsaved = []
        outcome = outcomes[workspace.id]
        if outcome["state"] == "failed":
            outcome["detail"] = "; ".join([outcome["detail"], *unsaved])
            if self._login_retry:
                # The second pass decides; until then this is not a failure.
                report.workspace(workspace.id, "waiting", f"Will retry: {outcome['detail']}")
                return
        report.workspace(workspace.id, "ready" if outcome["state"] == "verified" else "failed",
                         outcome.get("detail") or "; ".join(["Restored", *unsaved]))

    def _login_concurrently(self, workspaces: list[Workspace], outcomes: dict) -> list[Workspace]:
        """Restore the unparked workspaces together; return the rest."""
        return self._restore_together(workspaces, lambda workspace: self._login_workspace(workspace, outcomes),
                                      lambda state: self._login_desired(state) != "parked")

    def _restore_together(self, workspaces: list[Workspace], restore: Callable[[Workspace], None],
                          wanted: Callable[[dict], bool]) -> list[Workspace]:
        """Restore the workspaces that only reopen their own slots together; return the rest.

        Inserting or removing a GNOME slot renumbers the others, so a missing
        slot, parking and recovery are left to the caller, which runs them
        alone. New windows appear on the active workspace until GNOME moves
        them, so that workspace restores alone first. The session's provider
        lanes keep same-provider launches one at a time.
        """
        from .lifecycle_session import RestoreAbort

        def slot_index(workspace: Workspace, shell: dict) -> int | None:
            try:
                return (self._slot(workspace, shell) or {}).get("index")
            except (OSError, ValueError, RuntimeError):
                return None

        together, done = [], set()

        def run(workspace: Workspace) -> None:
            done.add(workspace.id)
            restore(workspace)

        try:
            shell = desktop.capture_shell()
            for workspace in workspaces:
                try:
                    state = self.store.read(workspace)
                except (OSError, ValueError, RuntimeError):
                    continue  # The serial loop reports it.
                if (wanted(state) and state["phase"] in {"idle", "opening"}
                        and not state.get("migration_blocked") and slot_index(workspace, shell) is not None):
                    together.append(workspace)
            if len(together) < 2:
                return workspaces
            rest = list(together)
            while rest:
                shell = desktop.capture_shell()
                first = next((workspace for workspace in rest
                              if slot_index(workspace, shell) == shell.get("active_workspace")), None)
                if first is None:
                    break
                run(first)
                rest.remove(first)
        except (OSError, ValueError, RuntimeError) as error:
            if isinstance(error, RestoreAbort):
                raise
            # Without a desktop observation the rest restore one at a time.
            return [workspace for workspace in workspaces if workspace.id not in done]
        failures = [error for _, _, error in completed_jobs(
            {workspace.id: partial(run, workspace) for workspace in rest},
            workers=len(rest)) if error is not None]
        if failures:  # Each workspace reports its own failure; only a stop or a defect reaches here.
            raise next((error for error in failures if isinstance(error, RestoreAbort)), failures[0])
        return [workspace for workspace in workspaces if workspace not in together]

    def _retry_failed(self, workspaces: list[Workspace], outcomes: dict) -> str | None:
        """Retry failed workspaces once, after a blocked Chrome profile's companion connects
        and every VS Code companion answers.

        Receipts fence every unresolved launch, so only refused and not-started
        items run again. Return the manual step when a companion never connected.
        """
        report, blocked, abort_check = self._login
        failed = [workspace for workspace in workspaces
                  if outcomes.get(workspace.id, {}).get("state") == "failed"]
        if not failed:
            return None
        waiting = {key[1] for key in blocked if key[0] == "chrome"}
        connected = set()
        if waiting:
            report.note("Waiting for the Chrome companion")
            for workspace in failed:
                report.workspace(workspace.id, "waiting", "Waiting for the Chrome companion")
            deadline = time.monotonic() + COMPANION_WAIT_SECONDS
            while True:
                abort_check()
                connected = waiting.intersection(browser.connected_profiles())
                if connected == waiting or time.monotonic() >= deadline:
                    break
                time.sleep(2)
            for profile in connected:
                del blocked["chrome", profile]
        if ("vscode",) in blocked:
            # A VS Code refusal is often one extension host that was busy at
            # login. Retry its refused windows once every companion answers;
            # receipts still fence a launch whose window was never verified.
            from . import vscode
            report.note("Waiting for VS Code to respond")
            deadline = time.monotonic() + COMPANION_WAIT_SECONDS
            while True:
                abort_check()
                if vscode.companions_ready(min(5, max(0, deadline - time.monotonic()))):
                    del blocked["vscode",]
                    break
                if time.monotonic() >= deadline:
                    break
        report.note("Restoring workspaces again")
        self._login_retry = False
        for workspace in failed:
            abort_check()
            self._login_workspace(workspace, outcomes)
        return COMPANION_HINT if connected != waiting else None

    def reconcile(self, workspace_id: str) -> dict:
        """Explicitly recover missing applications in an unparked workspace."""
        workspace = self.config.workspace(workspace_id)
        _check_effects()
        state = self.store.read(workspace)
        if state["desired"] == "parked" or state["phase"] == "parking":
            raise StateError("activate the parked workspace explicitly before reconciliation")
        shell = desktop.capture_shell()
        if self._slot(workspace, shell) is None:
            if state["phase"] == "opening" and state["transition"].get("missing_slot_reconcile"):
                # Retry the same journal and its original absence proof after
                # an interrupted insertion. _activate revalidates that proof.
                return self._activate(workspace, state, state["desired"])
            # Mutter can move the vanished slot's windows onto a neighboring
            # slot. Only a reviewed same-session checkpoint whose complete
            # native witnesses are all absent authorizes explicit reinsertion.
            if state["phase"] != "idle":
                raise StateError("missing workspace slot has no current-session idle checkpoint; review recovery before reconciliation")
            snapshot = self.store.recipe(workspace, state)
            ids = _missing_slot_checkpoint_ids(state, snapshot, shell)
            return self._activate(workspace, state, state["desired"], missing_slot_witnesses=ids)
        return self._activate(workspace, state, state["desired"])

    def _profile_replacement_ready(self, workspace_id: str, shell: dict) -> bool:
        workspace = self.config.workspace(workspace_id)
        try:
            slot = self._slot(workspace, shell)
            if slot is None:
                return False
            state = self.store.read(workspace)
            if (state["desired"] not in {"active", "background"} or state["observed"] != state["desired"]
                    or state["phase"] != "idle" or state.get("migration_blocked") or not _same_observation(state, shell)):
                return False
            self._verify_retained(workspace, state, shell, slot)
            return True
        except (OSError, ValueError, RuntimeError):
            return False  # set() will report the actual per-workspace failure.

    def _verify_profile_targets(self, targets: dict, outcomes: dict) -> None:
        """Recheck all successful effects against a single final native topology."""
        shell = desktop.capture_shell()
        self._profile_workspace = None
        self._report_phase("verifying-profile", current=0, count=len(targets))
        for index, (key, desired) in enumerate(targets.items()):
            self._profile_workspace = key
            if outcomes[key]["state"] == "verified":
                try:
                    workspace = self.config.workspace(key)
                    state = self.store.read(workspace)
                    slot = self._slot(workspace, shell)
                    visible = desired != "parked" or not self.config.compact_workspaces
                    if (state["desired"] != desired or state["observed"] != desired or state["phase"] != "idle"
                            or state.get("migration_blocked") or not _same_observation(state, shell)
                            or (slot is not None) != visible):
                        raise StateError("workspace changed before final profile verification")
                    self._verify_retained(workspace, state, shell, slot)
                except (OSError, ValueError, RuntimeError) as error:
                    outcomes[key] = {"state": "failed", "desired": desired, "detail": _message(error)}
            self._report_phase("verifying-profile", current=index + 1, count=len(targets))
        self._profile_workspace = None

    def profile(self, identifier: str, *, request_id: str | None = None) -> dict:
        if identifier not in self.config.profiles:
            raise StateError(f"unknown lifecycle profile {identifier!r}")
        if request_id is not None:
            try:
                valid_request = type(request_id) is str and uuid.UUID(request_id).hex == request_id
            except ValueError:
                valid_request = False
            if not valid_request:
                raise StateError("invalid profile progress request ID")
        targets = self.config.profiles[identifier]
        # The boot ID stays only on a switch that the end of the session
        # stopped; the next login finishes that switch.
        plan = {"version": 1, "id": identifier, "token": uuid.uuid4().hex, "targets": targets, "outcomes": {},
                "boot_id": operations.boot_id()}
        if request_id is not None:
            self._profile_plan = plan
            self._profile_started = time.monotonic()
            plan["progress"] = {"version": 1, "request_id": request_id, "workspace": None,
                                "phase": "planning", "completed": 0, "total": len(targets),
                                "current": None, "count": None, "elapsed_seconds": 0}
        try:
            # Preserve the most recent successful historical receipt (including
            # older deployments) before replacing the last requested profile.
            try:
                previous = self.store.read_profile()
            except (OSError, ValueError, RuntimeError):
                previous = None
            self._remember_verified_profile(previous)
            self.store.write_profile(plan)
            # The single transaction decides compact replacement order.
            park_first = True
            incoming = [key for key, target in targets.items() if target != "parked"]
            if self.config.compact_workspaces:
                shell = desktop.capture_shell()
                park_first = any(self._profile_replacement_ready(key, shell) for key in incoming)
            # Within a group, unfinished openings go first: finishing one
            # resolves the launches that would fence its neighbours' parking.
            unfinished = set()
            for key in targets:
                try:
                    if self.store.read(self.config.workspace(key))["phase"] == "opening":
                        unfinished.add(key)
                except (OSError, ValueError, RuntimeError):
                    pass  # set() reports the invalid state.
            order = [key for key, _ in sorted(targets.items(), key=lambda item: (
                (item[1] == "parked") != park_first, item[0] not in unfinished))]

            def publish(key: str, outcome: dict) -> None:
                # Publish each outcome atomically, including the matching count.
                with self._progress_lock:
                    plan["outcomes"][key] = outcome
                    if request_id is not None:
                        self._profile_workspace = None
                        self._report_phase("planning", required=len(plan["outcomes"]) < len(targets))
                    elif len(plan["outcomes"]) < len(targets):
                        self.store.write_profile(plan)

            def apply(key: str) -> None:
                state = targets[key]
                self._profile_workspace = key
                self._report_phase("preparing-workspace")
                try:
                    if self.config.compact_workspaces and state == "parked":
                        shell = desktop.capture_shell()
                        if not any(self._profile_replacement_ready(replacement, shell) for replacement in incoming):
                            raise StateError("no incoming profile workspace is verified and visible; existing workspaces were left open")
                    observed = self.set(key, state, profile_switch=True)
                    if observed["desired"] != state or observed["observed"] != state or observed["phase"] != "idle":
                        raise StateError("requested lifecycle state was not verified")
                    if not park_first and state != "parked":
                        shell = desktop.capture_shell()
                        if not _same_observation(observed, shell) or self._slot(self.config.workspace(key), shell) is None:
                            raise StateError("incoming profile workspace is no longer verified and visible")
                    outcome = {"state": "verified", "desired": state}
                except lifecycle_external.ExternalStopBlocked as error:
                    outcome = {"state": "blocked", "desired": state, "detail": _message(error)}
                except (OSError, ValueError, RuntimeError) as error:
                    outcome = {"state": "failed", "desired": state, "detail": _message(error)}
                publish(key, outcome)

            def open_together(keys: list[str]) -> None:
                # Every missing slot is inserted before any window opens,
                # because an insertion renumbers the other slots.
                pending = []
                for key in keys:
                    try:
                        workspace = self.config.workspace(key)
                        if (self.config.compact_workspaces
                                and self._slot(workspace, desktop.capture_shell()) is None):
                            self._profile_workspace = key
                            self._report_phase("preparing-workspace")
                            self.set(key, targets[key], profile_switch=True, slot_only=True)
                    except (OSError, ValueError, RuntimeError) as error:
                        publish(key, {"state": "failed", "desired": targets[key], "detail": _message(error)})
                        continue
                    pending.append(workspace)
                for workspace in self._restore_together(pending, lambda workspace: apply(workspace.id),
                                                        lambda _: True):
                    apply(workspace.id)

            parking = [key for key in order if targets[key] == "parked"]
            opening = [key for key in order if targets[key] != "parked"]
            if park_first:
                for key in parking:
                    apply(key)
                open_together(opening)
            else:
                open_together(opening)
                for key in parking:
                    apply(key)
            self._profile_workspace = None
            self._verify_profile_targets(targets, plan["outcomes"])
            plan.pop("progress", None)
            if not (_session_ending() and any(row["state"] != "verified" for row in plan["outcomes"].values())):
                plan.pop("boot_id")
            self.store.write_profile(plan)
            self._remember_verified_profile(plan)
            return plan["outcomes"]
        except BaseException:
            if not _session_ending():
                plan.pop("boot_id", None)
                plan.pop("progress", None)
                try:
                    self.store.write_profile(plan)
                except (OSError, ValueError, RuntimeError):
                    pass  # The receipt then stays resumable; the original error matters.
            raise
        finally:
            self._profile_plan = None
            self._profile_workspace = None

    def launch(self, workspace_id: str, app_id: str) -> dict:
        workspace = self.config.workspace(workspace_id)
        _check_slot(workspace, desktop.capture_shell())
        state = self.store.read(workspace)
        if state["desired"] == "parked" or state["phase"] not in {"idle", "opening", "prioritizing"} or state.get("migration_blocked"):
            raise StateError("cannot launch into a parked, parking or migration-fenced workspace")
        app = self._application(app_id, workspace)
        previous = state["runtime"].get(app_id)
        if previous:
            current = runtime.verify_headless(workspace, app, previous, desktop.capture_shell())
            if current["state"] == "running":
                state["priority"] = runtime.priorities(workspace, self._runtime_rows(workspace, state), state["desired"],
                                                        before_effect=lambda: self._before_effect(workspace, state))
                self.store.write(workspace, state)
                return current
        plan = runtime.prepare_launch(workspace, app)
        state["runtime"][app_id] = plan
        state = self.store.write(workspace, state)
        def before() -> None:
            self._before_effect(workspace, state)
        receipt = runtime.launch(workspace, app, plan, before_effect=before)
        state["runtime"][app_id] = receipt
        state = self.store.write(workspace, state)
        observed = runtime.verify_headless(workspace, app, receipt, desktop.capture_shell())
        if observed["state"] != "running":
            state["runtime"][app_id] = observed
            self._retry_error(workspace, state, StateError(f"managed application {app_id} stopped during launch"))
            raise StateError(f"managed application {app_id} stopped during launch")
        state["priority"] = runtime.priorities(workspace, self._runtime_rows(workspace, state), state["desired"], before_effect=before)
        self.store.write(workspace, state)
        return receipt

    def retire_runtime(self, workspace_id: str, app_id: str) -> dict:
        workspace = self.config.workspace(workspace_id)
        state = self.store.read(workspace)
        if app_id not in state["runtime"]:
            raise StateError("no runtime receipt exists for this application")
        receipt = state["runtime"][app_id]
        runtime.verify_absent(workspace, app_id, receipt)
        state.setdefault("retired_runtime", []).append(receipt)
        del state["runtime"][app_id]
        self.store.write(workspace, state)
        return {"workspace": workspace_id, "application": app_id, "state": "retired-absent"}

    def migrate(self, *, source: Path, apply: bool) -> dict:
        from .lifecycle_migration import plan_migration
        manifest = plan_migration(source, {identifier: item.name for identifier, item in self.config.workspaces.items()})
        conflicts = []
        for identifier, entry in manifest["workspaces"].items():
            workspace = self.config.workspace(identifier)
            if self.store.exists(workspace):
                try:
                    existing = self.store.read(workspace)
                    expected = state_store.recipe_digest(checkpoint.migrate(entry["snapshot"])) if entry.get("snapshot") is not None else None
                    blocked = bool(entry.get("transition") or entry.get("attention") or entry.get("snapshot") is None)
                    if (existing.get("migration") is not True or existing["revision"] != 1
                            or existing["checkpoint"] != expected or existing["desired"] != entry["desired"]
                            or existing.get("migration_blocked") != blocked or existing["attention"] != entry.get("attention", [])):
                        conflicts.append(identifier)
                    elif expected is not None:
                        self.store.recipe(workspace, existing)
                except (OSError, ValueError, RuntimeError):
                    conflicts.append(identifier)
        if apply:
            if self.config.enabled:
                raise StateError("disable lifecycle mode before importing legacy state")
            if conflicts:
                raise StateError("destination already has independent or invalid state: " + ", ".join(conflicts))
            if state_store.load_config() != self.config:
                raise StateError("lifecycle configuration changed during migration")
            if plan_migration(source, {identifier: item.name for identifier, item in self.config.workspaces.items()}) != manifest:
                raise StateError("legacy sources changed during migration; no state was published")
            self.store.write_migration(manifest)
            for identifier, entry in manifest["workspaces"].items():
                workspace = self.config.workspace(identifier)
                if self.store.exists(workspace):
                    existing = self.store.read(workspace)
                    if existing.get("migration") is not True or existing["revision"] != 1:
                        raise StateError(f"workspace {identifier} already has independent state")
                    continue
                state = state_store.initial_state(workspace, desired=entry["desired"])
                state.update(migration=True, attention=list(entry.get("attention", [])),
                             migration_blocked=bool(entry.get("transition") or entry.get("attention") or entry.get("snapshot") is None))
                if entry.get("snapshot") is not None:
                    self.store.publish(workspace, state, entry["snapshot"])
                else:
                    self.store.write(workspace, state)
        # The full manifest may include private recipes and must not be printed.
        return {"workspace_count": len(manifest["workspaces"]), "unassigned": len(manifest["unassigned"]),
                "warnings": len(manifest["warnings"]), "applied": apply, "destination_conflicts": conflicts,
                "workspaces": [{"id": key, "desired": value["desired"], "recipe": value.get("snapshot") is not None,
                                "attention_count": len(value.get("attention", []))}
                               for key, value in manifest["workspaces"].items()]}

    def adopt(self, workspace_id: str) -> dict:
        """Explicitly adopt a complete live workspace after reviewing migration data."""
        workspace = self.config.workspace(workspace_id)
        _check_effects()
        state = self.store.read(workspace)
        if state["phase"] != "idle" or state["runtime"]:
            raise StateError("resolve the existing transition and owned applications before adopting live state")
        shell = desktop.capture_shell()
        _check_slot(workspace, shell)
        self._check_singleton_windows(workspace, shell)
        result = self._session().capture_workspace(workspace.name, shell=shell,
                    **({"external_app_ids": workspace.external_app_ids} if workspace.external_app_ids else {}))
        current = desktop.capture_shell()
        if _observed(shell) != _observed(current):
            raise StateError("compositor epoch changed during capture")
        _check_captured_inventory(result, workspace, current)
        self._check_singleton_windows(workspace, current)
        state.update(desired="active", observed="active", observation=_observed(current),
                     migration_blocked=False, attention=[], checkpoint_attention=[], recovery_attention=[], receipts={}, transition=None,
                     checkpoint_observation=_observed(current), checkpoint_windows=_checkpoint_witnesses(result, current))
        self.store.publish(workspace, state, result)
        return {"id": workspace_id, "observed": "active", "migration_manifest_retained": True}


def _print(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _outcomes(value: dict) -> int:
    _print(value)
    return 3 if any(item.get("state") in {"failed", "blocked"} for item in value.values()) else 0


def _operation(function, *args, **kwargs):
    # Reused legacy providers print human-readable progress. Preserve it on
    # stderr while the lifecycle CLI's stdout remains a single JSON document.
    with redirect_stdout(sys.stderr):
        return function(*args, **kwargs)


def cmd_lifecycle(args: argparse.Namespace) -> int:
    path = state_store.config_path()
    if args.lifecycle_command == "list" and not path.exists() and not path.is_symlink():
        state_store.configured()  # A missing config with retained intent must remain fenced.
        _print({"version": 1, "workspaces": [], "profiles": [], "profile_workspaces": {}, "current_profile": None,
                "enabled": False, "busy": False,
                "compact_workspaces": False})
        return 0
    command = args.lifecycle_command
    try:
        config = state_store.load_config()
        if command == "login":
            if config.enabled:
                # The shell's monitor identities and optional navigation extension
                # can still be loading when the graphical target starts.
                from .cli import _wait_for_shell
                _wait_for_shell(60, set(desktop.DESKTOP_REQUIRED_CAPABILITIES))
            _require_owner_at_login(config)
    except (OSError, ValueError, RuntimeError) as error:
        if command == "login":  # A refusal before the operation lock must still be visible.
            lifecycle_hud.LoginReport([]).fail(_message(error))
        raise
    controller = Controller(config, Store())
    if command == "list":
        _print(_operation(controller.list))
        return 0
    if command == "doctor":
        conflicts = owner_conflicts(compact_workspaces=True) if config.compact_workspaces else owner_conflicts()
        _print({"enabled": config.enabled, "conflicts": conflicts, "workspaces": list(config.workspaces)})
        return 0
    if command == "history":
        _print({"workspace": args.workspace, "generations": controller.store.history(config.workspace(args.workspace))})
        return 0
    if command == "migrate" and not args.apply:
        _print(controller.migrate(source=args.source or state_store.data_home(), apply=False))
        return 0
    if command == "checkpoint" and args.initialize and (args.auto or args.final or args.accept_closed):
        raise StateError("initialization is an explicit operation and cannot be combined with auto/final/accept-closed")
    if command == "checkpoint" and args.auto and args.accept_closed:
        raise StateError("automatic checkpoints cannot accept closed windows")
    if command == "checkpoint" and args.prepare and (config.enabled or args.auto or args.final or args.initialize):
        raise StateError("migration checkpoint preparation requires disabled mode and cannot run automatically, during shutdown or initialization")
    if command == "checkpoint" and args.final:
        if not config.enabled:
            raise StateError("lifecycle mode is disabled")
        # Only a verified capture is attempted; the graphical owner's D-Bus
        # interface may be shutting down. No restore or process effect occurs.
    elif command not in {"login", "migrate", "recover", "retire-runtime"}:
        if not (command == "checkpoint" and (args.initialize or args.prepare) and not config.enabled):
            _require_owner(config)
    ending = None
    if command == "checkpoint" and args.final:
        # Before waiting for a running transaction: applications may start
        # closing windows meanwhile, and only those gone now were closed.
        if (shell := desktop.capture_shell(timeout=2))["available"]:
            ending = frozenset(workspace_switch._everything(shell))
    try:
        with operation_lock(final=getattr(args, "final", False)):
            if command == "migrate":
                _print(controller.migrate(source=args.source or state_store.data_home(), apply=True))
                return 0
            if command == "checkpoint":
                return _outcomes(_operation(controller.checkpoint, initialize=args.initialize, prepare=args.prepare, final=args.final,
                                            accept_closed=args.accept_closed, workspace_id=args.workspace,
                                            **({"passive_browser": True} if args.auto else {}),
                                            **({"ending": ending} if args.final else {})))
            if command == "login":
                return _outcomes(_operation(controller.login))
            if command == "profile":
                return _outcomes(_operation(controller.profile, args.profile, request_id=getattr(args, "request_id", None)))
            if command == "set":
                state = _operation(controller.set, args.workspace, args.state)
                _print({"id": state["id"], "desired": state["desired"], "observed": state["observed"],
                        "phase": state["phase"], "attention": state["attention"]})
                return 0
            if command == "reconcile":
                state = _operation(controller.reconcile, args.workspace)
                _print({"id": state["id"], "desired": state["desired"], "observed": state["observed"]})
                return 0
            if command == "launch":
                receipt = _operation(controller.launch, args.workspace, args.application)
                _print({"application": args.application, "state": receipt["state"], "measured": receipt.get("measured")})
                return 0
            if command == "recover":
                state = controller.store.recover(config.workspace(args.workspace), args.digest)
                _print({"id": state["id"], "desired": state["desired"], "observed": state["observed"], "attention": state["attention"]})
                return 0
            if command == "adopt":
                _print(_operation(controller.adopt, args.workspace))
                return 0
            if command == "retire-runtime":
                _print(controller.retire_runtime(args.workspace, args.application))
                return 0
    except storage.StateBusy:
        if command == "checkpoint" and args.auto:
            print("workspace lifecycle checkpoint skipped: another transaction is running")
            return 3 if args.final else 0
        raise
    raise StateError("unknown lifecycle command")


def add_parser(sub) -> None:
    parser = sub.add_parser("lifecycle", help="manage persistent workspace lifecycle")
    commands = parser.add_subparsers(dest="lifecycle_command", required=True)
    listing = commands.add_parser("list", help="show desired and observed workspace states")
    listing.add_argument("--json", action="store_true", help="structured output (default)")
    commands.add_parser("doctor", help="check restoration owner conflicts")
    change = commands.add_parser("set", help="activate, background or park one workspace")
    change.add_argument("workspace")
    change.add_argument("state", choices=sorted(STATES))
    reconcile = commands.add_parser("reconcile", help="explicitly recover missing unparked applications")
    reconcile.add_argument("workspace")
    profile = commands.add_parser("profile", help="apply a persistent desktop profile")
    profile.add_argument("profile")
    profile.add_argument("--request-id", help="correlate optional profile progress with this client request")
    capture = commands.add_parser("checkpoint", help="save verified independent workspace recipes")
    capture.add_argument("--workspace")
    capture.add_argument("--initialize", action="store_true", help="initialize missing independent records")
    capture.add_argument("--prepare", action="store_true", help="refresh existing migration checkpoints while lifecycle mode is disabled")
    capture.add_argument("--accept-closed", action="store_true", help="explicitly replace recipes for deliberately closed windows")
    capture.add_argument("--auto", action="store_true")
    capture.add_argument("--final", action="store_true")
    commands.add_parser("login", help="reconcile only enabled, unparked workspace recipes")
    migrate = commands.add_parser("migrate", help="inspect legacy state; apply only on explicit request")
    migrate.add_argument("--source", type=Path)
    migrate.add_argument("--apply", action="store_true")
    history = commands.add_parser("history", help="list independently verified checkpoint generations")
    history.add_argument("workspace")
    recovery = commands.add_parser("recover", help="explicitly recover a generation with a parked intent")
    recovery.add_argument("workspace")
    recovery.add_argument("digest")
    adopt = commands.add_parser("adopt", help="explicitly adopt a complete live workspace after migration review")
    adopt.add_argument("workspace")
    launch_parser = commands.add_parser("launch", help="launch one explicitly configured workspace-owned application")
    launch_parser.add_argument("workspace")
    launch_parser.add_argument("application")
    retire = commands.add_parser("retire-runtime", help="retire an explicitly reviewed absent managed unit")
    retire.add_argument("workspace")
    retire.add_argument("application")
    parser.set_defaults(func=cmd_lifecycle)
