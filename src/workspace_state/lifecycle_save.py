"""Save open workspaces in one pass: GNOME's window list decides, the apps add the content.

An app that does not answer, or does not report a window, never stops a save.
The window then keeps the content it had in the previous save.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
import copy
from dataclasses import dataclass, field
from typing import Any

from . import (browser, desktop, file_manager, lifecycle_kitty, restore, snapshot_view, social_apps, steps,
               vscode, workspace_switch)
from .capture import capture_terminal_state, snapshot_time
from .checkpoint import CURRENT_VERSION
from .file_manager import PLACEMENT_KEYS
from .lifecycle_store import Workspace

Key = tuple[str, str]  # the part of a snapshot that holds an app's windows, and the app
LABELS = {"terminals": "Alacritty", "browsers": "Chrome", "file_manager": "Files", "vscode": "VS Code",
          "kitty_dashboards": "Kitty"}
# What a record says about the place of its window, or about the session that it was saved in.
NOT_CONTENT = {*PLACEMENT_KEYS, "placement", "workspace_name", "workspace_index", "bounds", "id", "focused"}


@dataclass
class Saved:
    snapshot: dict[str, Any]
    windows: dict[int, int]  # GNOME's window number -> position in `records`
    notes: list[str] = field(default_factory=list)


def records(snapshot: dict[str, Any]) -> Iterator[tuple[Key, dict[str, Any]]]:
    """Every saved window with its app, in the order of their rows."""
    for window in snapshot.get("terminals", []):
        yield ("terminals", ""), window
    for _, window in browser.browser_windows(snapshot_view._browser_state(snapshot)):
        yield ("browsers", ""), window
    for category in ("file_manager", "vscode", "kitty_dashboards"):
        for window in (snapshot.get(category) or {}).get("windows", []):
            yield (category, ""), window
    for identifier, record in (snapshot.get("social_apps") or {}).items():
        for window in record["windows"]:
            yield ("social_apps", identifier), window


def rows(snapshot: dict[str, Any], together: Sequence[dict[str, Any]] = ()) -> Iterator[tuple[int, Key, steps.Row]]:
    """The rows that open a snapshot, each with the position of its record and its app.

    `together` are the snapshots of all workspaces that the same procedure opens: Chrome
    and the editor start once for all of them and may show windows of any.
    """
    state = snapshot_view._browser_state
    chrome = [saved for each in together for saved in browser.browser_windows(state(each))]
    editors = [saved for each in together for saved in (each.get("vscode") or {}).get("windows", ())]
    positions: dict[Key, list[int]] = {}
    for position, (key, _) in enumerate(records(snapshot)):
        positions.setdefault(key, []).append(position)
    for category, found in (
            ("terminals", restore.rows(snapshot)),
            ("browsers", browser.rows(state(snapshot), together=chrome)),
            ("file_manager", file_manager.rows(snapshot.get("file_manager"))),
            ("vscode", vscode.rows(snapshot.get("vscode"), together=editors)),
            ("kitty_dashboards", lifecycle_kitty.rows(snapshot.get("kitty_dashboards"))),
            ("social_apps", social_apps.rows(snapshot.get("social_apps")))):
        for row in found:
            app, _, number = row.identifier.rpartition(":")
            key = (category, app if category == "social_apps" else "")
            yield positions[key][int(number) - 1], key, row


def listed(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Every saved window once, to be read: its name on the HUD, its place and what its app gets back."""
    found = {position: row for position, _, row in rows(snapshot)}
    profiles = iter(browser.browser_windows(snapshot_view._browser_state(snapshot)))
    numbers: Counter[str] = Counter()
    result = []
    for position, (key, record) in enumerate(records(snapshot)):
        row, app = found.get(position), key[1] or key[0]
        numbers[app] += 1
        content = {name: value for name, value in record.items()
                   if name not in NOT_CONTENT and not name.startswith("_")}
        if key[0] == "browsers":
            content["profile"] = next(profiles)[0].get("profile")
        place = desktop.move_target(row.placement) if row and row.placement else {}
        place.pop("workspace", None)
        result.append({"id": f"{app}/{numbers[app]}", "app": app, "label": row.label if row else _label(key),
                       "place": place, "content": content})
    return result


def app_of(window: dict[str, Any]) -> Key | None:
    """The app of a window; an unknown one is named by its GNOME identity. None: not a window to save."""
    if lifecycle_kitty.matches(window):
        return "kitty_dashboards", ""
    names = workspace_switch._identity_ids(window)
    if "alacritty" in names:
        return "terminals", ""
    shell = {"windows": [window]}
    if browser._chrome_shell_windows([], shell):
        return "browsers", ""
    if file_manager.matching_windows(shell):
        return "file_manager", ""
    if vscode.matching_windows(shell):
        return "vscode", ""
    for app in social_apps.configured_apps():
        if social_apps.matching_windows(app, shell):
            return None if social_apps.updater(app, window) else ("social_apps", app.id)
    return "", window.get("wm_class") or window.get("title") or "An app"


def _label(key: Key) -> str:
    if key[0] == "social_apps":
        return next((app.label for app in social_apps.configured_apps() if app.id == key[1]), key[1])
    return LABELS.get(key[0], key[1])


def label(window: dict[str, Any]) -> str:
    """The app of a window as the user knows it."""
    return _label(app_of(window) or ("", window.get("wm_class") or "An app"))


def settled(shell: dict[str, Any]) -> dict[str, Any]:
    """Every window where it belongs: a move that GNOME has not finished counts as done."""
    indexes = {item["name"]: item["index"] for item in shell["workspaces"]}

    def place(window: dict[str, Any]) -> dict[str, Any]:
        target = window.get("target")
        if not target:
            return window
        window = {**window, "workspace": indexes.get(target.get("workspace"), window["workspace"])}
        if target.get("monitor"):
            window["monitor_intent"] = target["monitor"]
        if geometry := target.get("geometry"):
            origin = window.get("monitor_geometry") or {}
            window.update(geometry_relative=geometry, geometry={
                **geometry, "x": geometry["x"] + origin.get("x", 0), "y": geometry["y"] + origin.get("y", 0)})
        return {**window, "state": target.get("state") or window.get("state")}

    return {**shell, "windows": [place(window) for window in shell["windows"]]}


def _empty(shell: dict[str, Any], names: list[str]) -> dict[str, Any]:
    return {"version": CURRENT_VERSION, "name": "current", "created_at": snapshot_time(),
            "desktop": {"workspace_names": names, "shell_companion": True,
                        "monitors": copy.deepcopy(shell.get("monitors", []))},
            "sessions": [], "terminals": []}


def _read_terminals(shell: dict[str, Any], names: list[str]) -> dict[str, Any]:
    snapshot = capture_terminal_state(shell, names)
    errors = snapshot.pop("capture_errors", {}).get("tmux")
    incomplete = {session["name"] for session in snapshot["sessions"] if session.get("incomplete")}
    if errors and not incomplete:
        raise steps.Unavailable(f"tmux did not answer: {errors[0]}")
    for part, key in (("sessions", "name"), ("terminals", "session")):
        snapshot[part] = [item for item in snapshot[part] if item[key] not in incomplete]
    for terminal in snapshot["terminals"]:
        terminal["_native_id"] = (terminal.get("placement") or {}).get("id")
    return snapshot


def _read_apps(shell: dict[str, Any], names: list[str], wanted: dict[int, Key | None],
               check: Callable[[], None]) -> tuple[dict[str, Any], set[int], set[str]]:
    """Ask every app once and at the same time for its windows.

    Return what they answered, the windows that hold nothing to save, and the
    parts of the snapshot whose app did not answer in time.
    """
    ids: dict[str, set[int]] = {}
    for window_id, key in wanted.items():
        if key and key[0]:
            ids.setdefault(key[0], set()).add(window_id)

    def scoped(capture: Callable[..., dict], category: str) -> Callable[[], dict]:
        return lambda: capture(shell, frozenset(ids[category]))

    jobs = {
        "terminals": lambda: _read_terminals(shell, names),
        "browsers": lambda: browser.capture_browser(shell, names),
        "file_manager": scoped(file_manager.capture_file_manager, "file_manager"),
        "vscode": scoped(vscode.capture_vscode, "vscode"),
        "social_apps": scoped(social_apps.capture_social_apps, "social_apps"),
        "kitty_dashboards": lambda: lifecycle_kitty.capture(shell, {
            window["id"]: window for window in shell["windows"] if window["id"] in ids["kitty_dashboards"]}),
    }
    jobs = {category: job for category, job in jobs.items() if category in ids}
    snapshot, empty, silent = _empty(shell, names), set(), set(jobs)
    for category, answer, error in steps.side_by_side(jobs, check, steps.READ_SECONDS):
        if error is not None:
            print(f"wsctl: {LABELS.get(category, category)} was not read: {error}", flush=True)
            continue
        silent.discard(category)
        if category == "terminals":
            snapshot.update({key: value for key, value in answer.items() if key not in {"version", "created_at"}})
        elif category == "browsers":
            snapshot["browsers"] = {snapshot_view.BROWSER_KEY: answer}
        elif category == "kitty_dashboards":
            snapshot[category], problems = answer
            empty = ids[category] - set(problems) - {item["_native_id"] for item in snapshot[category]["windows"]}
        else:
            snapshot[category] = answer
    return snapshot, empty, silent


def _only(snapshot: dict[str, Any], window_ids: Collection[int]) -> dict[str, Any]:
    """The part of a snapshot that holds these windows."""
    part = workspace_switch._project(snapshot, lambda item, _: item.get("_native_id") in window_ids,
                                     include_detached=False)
    for record in (part.get("social_apps") or {}).values():
        if not record["windows"]:
            record.update(running=False, mode="stopped")
    for key in ("capture_context", "capture_errors", "capture_warnings", "pending", "category_provenance"):
        part.pop(key, None)
    return part


def _merge(snapshot: dict[str, Any], other: dict[str, Any]) -> None:
    """Add the windows of `other`, which has none of the windows in `snapshot`."""
    snapshot["terminals"] += other["terminals"]
    known = {session["name"] for session in snapshot["sessions"]}
    snapshot["sessions"] += [session for session in other["sessions"] if session["name"] not in known]
    if "agent_deck" in other:
        rows = snapshot.setdefault("agent_deck", {**other["agent_deck"], "sessions": []})["sessions"]
        rows += [row for row in other["agent_deck"]["sessions"] if row not in rows]
    for category in ("file_manager", "vscode", "kitty_dashboards"):
        if (more := other.get(category)) and more["windows"]:
            record = snapshot.setdefault(category, {**more, "windows": []})
            record["windows"] += more["windows"]
            if "version" in more:
                record["version"] = max(record["version"], more["version"])
    if "social_apps" in other:
        apps = snapshot.setdefault("social_apps", copy.deepcopy(other["social_apps"]))
        if apps != other["social_apps"]:
            for identifier, record in other["social_apps"].items():
                if record["windows"]:
                    app = apps.setdefault(identifier, {"windows": []})
                    app.update(running=True, mode="windowed", windows=app["windows"] + record["windows"])
    if chrome := snapshot_view._browser_state(other):
        browsers = snapshot.setdefault("browsers", {snapshot_view.BROWSER_KEY: {**chrome, "profiles": []}})
        profiles = browsers[snapshot_view.BROWSER_KEY]["profiles"]
        for profile in chrome["profiles"]:
            same = next((item for item in profiles if item.get("profile") == profile.get("profile")), None)
            if same is None:
                profiles.append(profile)
            else:
                same["windows"] += profile["windows"]


def _place(key: Key, record: dict[str, Any], window: dict[str, Any], names: list[str]) -> None:
    """The place is GNOME's to tell, also for content from the previous save."""
    if key[0] == "browsers":
        record.pop("monitor_intent", None)
        record.update(browser._placement_fields(window, names))
        return
    placement = record if key[0] == "social_apps" else record.setdefault("placement", {})
    placement.pop("monitor_intent", None)
    placement.update({item: copy.deepcopy(window[item]) for item in PLACEMENT_KEYS if window.get(item) not in (None, {})},
                     workspace_name=names[window["workspace"]])


def _sentences(count: Counter, one: str, many: str) -> Iterable[str]:
    for key, number in count.items():
        yield f"{_label(key)}: " + (one if number == 1 else many.format(number))


def save(shell: dict[str, Any], workspaces: Collection[Workspace],
         previous: dict[str, tuple[dict[str, Any], dict[int, int]]], check: Callable[[], None],
         *, final: bool = False) -> dict[str, Saved]:
    """Read these workspaces once. `previous` holds the last save of each and the windows that it describes.

    In the `final` save an app without any window has quit because the session
    is ending, so its windows are kept.
    """
    shell = settled(shell)
    names = desktop.workspace_names(shell)
    native = {window["id"]: window for window in shell["windows"]}
    apps = {window_id: app_of(window) for window_id, window in native.items()}
    places = {workspace.id: {window_id: key for window_id, key in apps.items()
                             if names[native[window_id]["workspace"]] == workspace.name
                             and not native[window_id].get("sticky")
                             and not external(workspace, native[window_id])} for workspace in workspaces}
    read, empty, silent = _read_apps(shell, names, {
        window_id: key for windows in places.values() for window_id, key in windows.items()}, check)
    result = {}
    for workspace in workspaces:
        windows = places[workspace.id]
        snapshot = _only(read, windows)
        reported = {record.get("_native_id") for _, record in records(snapshot)}
        kept, unsaved, quit_apps, keep = Counter(), Counter(), Counter(), set()
        # First its own save, then those of the workspaces that a window may have come from.
        for origin in sorted(previous, key=lambda identifier: identifier != workspace.id):
            old, positions = previous[origin]
            if origin != workspace.id and not positions.keys() & windows.keys() - reported - keep:
                continue
            old, known = copy.deepcopy(old), {position: window_id for window_id, position in positions.items()}
            taken = set()
            for position, (key, record) in enumerate(records(old)):
                window_id = known.get(position)
                record["_native_id"] = None
                if windows.get(window_id) == key and window_id not in reported | keep:
                    record["_native_id"] = window_id
                    _place(key, record, native[window_id], names)
                    kept[key] += 1
                elif (final and origin == workspace.id and window_id is not None and window_id not in native
                      and key not in apps.values()):
                    record["_native_id"] = -1 - position  # GNOME has no number for it any more.
                    quit_apps[key] += 1
                taken.add(record["_native_id"])
            taken.discard(None)
            if taken:
                _merge(snapshot, _only(old, taken))
            keep |= taken
        for window_id, key in windows.items():
            if key and window_id not in reported | keep | empty:
                unsaved[key] += 1
        for app, record in (snapshot.get("social_apps") or {}).items():
            # Tells an app with windows on several workspaces from one whose window has moved.
            record["elsewhere"] = any(key == ("social_apps", app) and window_id not in windows
                                      for window_id, key in apps.items())
        saved = {record["_native_id"]: position for position, (_, record) in enumerate(records(snapshot))}
        result[workspace.id] = Saved(snapshot, saved, [
            *_sentences(kept, "1 window keeps the content of the previous save",
                        "{} windows keep the content of the previous save"),
            *_sentences(quit_apps, "had already quit, 1 window comes from the previous save",
                        "had already quit, {} windows come from the previous save"),
            *_sentences(unsaved, "1 window was not saved", "{} windows were not saved")])
    return result


def external(workspace: Workspace, window: dict[str, Any]) -> bool:
    """An app that the configuration leaves out of saves on purpose."""
    return any(str(window.get(key) or "").casefold() in workspace.external_app_ids for key in ("app_id", "wm_class"))
