"""Restore explicitly visible social-app windows, never background processes."""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from . import discord_tray
from .steps import Desktop, NotDone, Row
from .util import CommandError, launch_graphical_service, run


@dataclass(frozen=True)
class App:
    id: str
    label: str
    aliases: tuple[str, ...]
    desktop_ids: tuple[str, ...]
    executables: tuple[str, ...]
    # Every window may belong to a process of its own (Trilium Desktop), so
    # one saved window is restored by one launch of its own.
    independent_windows: bool = False


TELEGRAM_SNAP_LAUNCHER = "telegram-desktop_telegram-desktop"
SNAP_REFRESH_WAIT = 15
SNAP_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
SNAP_DESKTOP_ROOT = Path("/var/lib/snapd/desktop")
STEAM_UPDATE_UI = b"-child-update-ui"


APPS = (
    App("slack", "Slack", ("slack", "slack_slack", "com.slack.slack"),
        ("slack_slack", "slack", "com.slack.Slack"), ("slack",)),
    App("discord", "Discord", ("discord", "discord_discord", "com.discordapp.discord"),
        ("discord_discord", "discord", "com.discordapp.Discord"), ("discord",)),
    App("telegram", "Telegram", ("telegramdesktop", "telegram-desktop", "telegram-desktop_telegram-desktop", "org.telegram.desktop"),
        (TELEGRAM_SNAP_LAUNCHER, "org.telegram.desktop", "telegramdesktop", "telegram-desktop"),
        ("telegram-desktop", "telegram")),
    App("viber", "Viber", ("viber", "viber_viber", "com.viber.viber"),
        ("viber_viber", "viber", "com.viber.Viber"), ("viber",)),
)
# Known by default and restored like a configured app, but absent from older
# recipes, which stay valid: only the APPS records are required.
TRILIUM = App("trilium", "Trilium Desktop", ("trilium",), ("trilium",), ("trilium",), independent_windows=True)
DEFAULT_APPS = (TRILIUM,)
APP_BY_ID = {app.id: app for app in APPS}
MAX_WINDOWS = 16
APP_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
DESKTOP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}")


def configured_apps() -> tuple[App, ...]:
    """Read local desktop identities without putting launch commands in recipes."""
    path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "workspace-state/desktop-apps.toml"
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return (*APPS, *DEFAULT_APPS)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise CommandError(f"Cannot read desktop app configuration {path}: {error}") from error
    if set(raw) != {"apps"} or not isinstance(raw["apps"], list):
        raise CommandError(f"Invalid desktop app configuration {path}: expected [[apps]] entries")
    apps = [*APPS, *DEFAULT_APPS]
    fields = {"id", "label", "aliases", "desktop_ids", "executables"}
    identities = {value.lower() for app in apps for value in (*app.aliases, *app.desktop_ids)}
    executables = {value.lower() for app in apps for value in app.executables}
    for index, value in enumerate(raw["apps"], 1):
        prefix = f"Invalid desktop app configuration {path}, entry {index}"
        if not isinstance(value, dict) or set(value) != fields:
            raise CommandError(f"{prefix}: expected {', '.join(sorted(fields))}")
        identifier, label = value["id"], value["label"]
        if not isinstance(identifier, str) or APP_ID.fullmatch(identifier) is None:
            raise CommandError(f"{prefix}: id must be a stable lowercase app identifier")
        if identifier in {app.id for app in apps}:
            raise CommandError(f"{prefix}: duplicate app id {identifier!r}")
        if not isinstance(label, str) or not label.strip() or len(label) > 80 or not label.isprintable():
            raise CommandError(f"{prefix}: label must be a nonempty printable string of at most 80 characters")
        lists = {}
        for name in ("aliases", "desktop_ids", "executables"):
            values = value[name]
            if not isinstance(values, list) or not values or any(
                not isinstance(item, str) or not item or item != item.strip()
                or len(item) > 128 or not item.isprintable() for item in values
            ):
                raise CommandError(f"{prefix}: {name} must be a nonempty list of nonempty strings")
            if name in {"desktop_ids", "executables"} and any(DESKTOP_ID.fullmatch(item) is None for item in values):
                raise CommandError(f"{prefix}: {name} must contain identifiers, not paths or commands")
            if name == "desktop_ids" and any(item.endswith(".desktop") for item in values):
                raise CommandError(f"{prefix}: desktop_ids must omit the .desktop suffix")
            normalized = [item.lower() for item in values]
            if len(normalized) != len(set(normalized)):
                raise CommandError(f"{prefix}: duplicate {name}")
            lists[name] = tuple(normalized if name != "desktop_ids" else values)
        app = App(identifier, label.strip(), **lists)
        app_identities = {item.lower() for item in (*app.aliases, *app.desktop_ids)}
        if identities & app_identities or executables.intersection(app.executables):
            raise CommandError(f"{prefix}: app identity overlaps another configured or built-in app")
        identities.update(app_identities)
        executables.update(app.executables)
        apps.append(app)
    return tuple(apps)



def matching_windows(app: App, shell: dict[str, Any]) -> list[dict[str, Any]]:
    matches = []
    for window in shell.get("windows", []):
        aliases = {str(value).lower() for value in window.get("app_ids", [])}
        aliases.update(str(window.get(key) or "").lower() for key in ("app_id", "wm_class"))
        if aliases.intersection(app.aliases) and not (app.id == "steam" and _steam_game(app, window)):
            matches.append(window)
    return sorted(matches, key=lambda window: int(window.get("id", 0)))


def _steam_game(app: App, window: dict[str, Any], proc_root: Path = Path("/proc")) -> bool:
    """Whether a game, not the Steam client, draws this window.

    GNOME gives a game that Steam started Steam's application identity, but
    only Steam's own executables draw its windows. A game is not a Steam
    window that a restore could reopen.
    """
    pid = window.get("pid")
    if type(pid) is not int or pid <= 0 or not app.executables:
        return False
    process = proc_root / str(pid)
    try:
        if process.stat().st_uid != os.getuid():
            return False
        return (process / "exe").resolve(strict=True).name.lower() not in app.executables
    except OSError:
        return False


def running_apps(proc_root: Path = Path("/proc"), *, apps: tuple[App, ...] | None = None) -> set[str]:
    """Inspect exact executable names for this user, not arbitrary argv text."""
    apps = configured_apps() if apps is None else apps
    result = set()
    for entry in proc_root.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            executable = (entry / "exe").resolve(strict=True).name.lower()
        except OSError:
            continue
        result.update(app.id for app in apps if executable in app.executables)
    return result


def capture_social_apps(shell: dict[str, Any], *, include_native_ids: bool = False,
                        native_window_ids: frozenset[int] | None = None) -> dict[str, Any]:
    if not shell.get("available"):
        raise CommandError("Cannot capture social apps: GNOME window state is unavailable")
    apps = configured_apps()
    names = {item["index"]: item["name"] for item in shell.get("workspaces", [])}
    running = running_apps(apps=apps)
    result = {}
    for app in apps:
        windows = matching_windows(app, shell)
        scoped = (windows if native_window_ids is None else
                  [window for window in windows if window["id"] in native_window_ids])
        if native_window_ids is not None:
            # An updater's window is not the app's; a save keeps the app's previous windows.
            scoped = [window for window in scoped if not updater(app, window)]
        placements = []
        for window in scoped:
            if native_window_ids is None and window.get("state") == "minimized":
                continue  # The older commands save it as an app without a window.
            placement = {key: window.get(key) for key in (
                "workspace", "monitor", "monitor_identity", "monitor_intent",
                "monitor_geometry", "geometry", "geometry_relative", "state",
            )}
            placement["workspace_name"] = names.get(window.get("workspace"))
            if app.id == "steam":
                if window.get("title") == "Steam":
                    placement["steam_main"] = True
                if isinstance(window.get("title"), str) and window["title"]:
                    # Steam's windows share one app id; the title tells a chat
                    # or friends window from any other window of the same frame.
                    placement["steam_title"] = window["title"]
            if app.independent_windows and (notebook := trilium_notebook(window.get("pid"))):
                placement["trilium_dir"] = notebook
            if include_native_ids:
                placement["_native_id"] = window["id"]
            placements.append(placement)
        active = bool(scoped) or (not windows and app.id in running)
        result[app.id] = {"running": active,
                          "mode": "windowed" if placements else "background" if active else "stopped",
                          "windows": placements}
        if include_native_ids:
            # The close verifier still needs the full app-wide native count.
            result[app.id]["_native_window_count"] = len(windows)
    validate_social_apps(result)
    return result


TRILIUM_NOTEBOOK = "/.trilium/data"
TRILIUM_NEW_WINDOW_FLAGS = "--ozone-platform=wayland --new-window"


def trilium_wrapper() -> Path:
    """The launcher that starts Trilium on the notebook of one directory."""
    return Path.home() / ".local/bin/trilium-repo"


TRILIUM_DATABASE = TRILIUM_NOTEBOOK + "/document.db"
MAX_DESCRIPTORS = 4096


def trilium_notebook(pid: Any, proc_root: Path = Path("/proc")) -> str | None:
    """The directory whose `.trilium/data` this Trilium process works on.

    The database the process holds open names it. Chromium overwrites the
    browser process's environment area with its process title, so
    `TRILIUM_DATA_DIR` in the environment is only a fallback; of it nothing
    else is read or kept. A process with databases of several notebooks open
    names none.
    """
    process = proc_root / str(pid)
    found = set()
    try:
        if process.stat().st_uid != os.getuid():
            return None
        for index, descriptor in enumerate((process / "fd").iterdir()):
            if index >= MAX_DESCRIPTORS:
                break
            try:
                target = os.readlink(descriptor)
            except OSError:
                continue
            if target.startswith("/") and target.endswith(TRILIUM_DATABASE) and "\n" not in target:
                found.add(target[:-len(TRILIUM_DATABASE)])
    except (OSError, ValueError):
        pass
    if len(found) > 1:
        return None
    if found:
        return found.pop() or None
    try:
        with (process / "environ").open("rb") as stream:
            if os.fstat(stream.fileno()).st_uid != os.getuid():
                return None
            values = stream.read(1024 * 1024).split(b"\0")
    except (OSError, ValueError):
        return None
    prefix = b"TRILIUM_DATA_DIR="
    for value in values:
        if value.startswith(prefix):
            try:
                text = value[len(prefix):].decode()
            except UnicodeError:
                return None
            if text.endswith(TRILIUM_NOTEBOOK) and text.startswith("/") and "\n" not in text:
                return text[:-len(TRILIUM_NOTEBOOK)] or None
    return None


def _valid_geometry(geometry: Any) -> bool:
    return (isinstance(geometry, dict)
            and all(type(geometry.get(field)) is int for field in ("x", "y", "width", "height"))
            and geometry["width"] > 0 and geometry["height"] > 0)


def _window_frame_ready(window: dict[str, Any]) -> bool:
    return all(_valid_geometry(window.get(key)) for key in ("geometry", "geometry_relative"))


def validate_social_apps(records: Any) -> None:
    if not isinstance(records, dict) or not set(APP_BY_ID).issubset(records) or any(
        not isinstance(identifier, str) or APP_ID.fullmatch(identifier) is None for identifier in records
    ):
        raise ValueError("App state must contain the built-in app records and valid extra app identifiers")
    for app_id, record in records.items():
        if not isinstance(record, dict) or not isinstance(record.get("running"), bool):
            raise ValueError(f"Invalid social app state: {app_id}")
        mode, windows = record.get("mode"), record.get("windows")
        if mode not in {"windowed", "background", "stopped"} or not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
            raise ValueError(f"Invalid social app mode/windows: {app_id}")
        if (mode == "windowed") != bool(windows) or record["running"] != (mode != "stopped"):
            raise ValueError(f"Inconsistent social app visibility: {app_id}")
        for placement in windows:
            if not isinstance(placement, dict) or not isinstance(placement.get("workspace_name"), str) or not placement["workspace_name"]:
                raise ValueError(f"Social app window lacks a workspace name: {app_id}")
            if not isinstance(placement.get("workspace"), int) or placement["workspace"] < 0:
                raise ValueError(f"Invalid social app workspace: {app_id}")
            identity = placement.get("monitor_intent") or placement.get("monitor_identity")
            if not isinstance(identity, dict) or not any(identity.get(key) for key in ("edid_hash", "serial", "connector")):
                raise ValueError(f"Social app window lacks a display identity: {app_id}")
            if placement.get("state") not in {"normal", "minimized", "maximized", "fullscreen"}:
                raise ValueError(f"Invalid displayed social app window state: {app_id}")
            notebook = placement.get("trilium_dir")
            if notebook is not None and (not isinstance(notebook, str) or not notebook.startswith("/") or "\0" in notebook):
                raise ValueError(f"Invalid saved notebook directory: {app_id}")
            if not _window_frame_ready(placement):
                raise ValueError(f"Invalid social app window geometry: {app_id}")


def _desktop_source(identifier: str) -> Path | None:
    directories = [Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))]
    directories += [Path(value) for value in os.environ.get(
        "XDG_DATA_DIRS", f"/usr/local/share:/usr/share:{SNAP_DESKTOP_ROOT}").split(":") if value]
    candidates = (directory / "applications" / f"{identifier}.desktop" for directory in directories)
    return next((entry for entry in candidates if entry.is_file()), None)


def desktop_id(app: App) -> str:
    for identifier in app.desktop_ids:
        if _desktop_source(identifier) is not None:
            return identifier
    raise CommandError(f"no launcher of {app.label} is installed")


def _snap_name(identifier: str) -> str | None:
    """The snap that owns a launcher installed by snapd, else None.

    snapd exports `<snap>_<app>.desktop` under its own desktop root only; a
    local or distribution launcher of the same name is not a snap launch.
    """
    name, separator, _app = identifier.partition("_")
    if (not separator or SNAP_NAME.fullmatch(name) is None
            or _desktop_source(identifier) != SNAP_DESKTOP_ROOT / "applications" / f"{identifier}.desktop"):
        return None
    return name


def _snap_refresh_active(snap: str, timeout: float) -> bool | None:
    """True while snapd has an unfinished change for this snap; None when unknown."""
    try:
        response = json.loads(run(
            ["/usr/bin/snap", "debug", "api", "--disable-auth", "--fail",
             f"/v2/changes?select=in-progress&for={snap}"], timeout=timeout,
        ))
    except (CommandError, OSError, ValueError):
        return None
    if (not isinstance(response, dict) or response.get("type") != "sync"
            or type(response.get("status-code")) is not int or response["status-code"] != 200):
        return None
    changes = response.get("result")
    if not isinstance(changes, list) or any(
        not isinstance(change, dict) or not isinstance(change.get("kind"), str)
        or type(change.get("ready")) is not bool for change in changes
    ):
        return None
    return any(not change["ready"] and change["kind"] in {"auto-refresh", "refresh-snap", "multi-update"}
               for change in changes)


def _steam_updater(window: dict[str, Any], proc_root: Path = Path("/proc")) -> bool:
    """Whether Steam's update process, not the client, draws this window.

    Steam installs a pending update in a window of its own, also titled Steam,
    then closes it and starts the client, which draws the main window.
    """
    pid = window.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    process = proc_root / str(pid)
    try:
        if process.stat().st_uid != os.getuid():
            return False
        return STEAM_UPDATE_UI in (process / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False


def updater(app: App, window: dict[str, Any]) -> bool:
    """An app that updates itself shows a normal window first, which is not the app's own."""
    return (app.id == "discord" and window.get("title") == "Discord Updater"
            or app.id == "steam" and _steam_updater(window))


def _saved_window(app: App, target: dict[str, Any], window: dict[str, Any]) -> bool:
    """Whether this is the saved window: by its app, title or notebook, never by its size."""
    if not matching_windows(app, {"windows": [window]}) or updater(app, window):
        return False
    if app.id == "steam":
        title = target.get("steam_title") or ("Steam" if target.get("steam_main") else None)
        return title in {None, window.get("title")}
    return not app.independent_windows or trilium_notebook(window.get("pid")) == target.get("trilium_dir")


def _launch(app: App, desk: Desktop) -> None:
    """Start an installed app once. snapd refuses to start a snap that it is refreshing."""
    launcher = desktop_id(app)
    snap = _snap_name(launcher)
    if snap and desk.wait(lambda: None if _snap_refresh_active(snap, 1) else True, SNAP_REFRESH_WAIT) is None:
        raise NotDone(f"{app.label} did not open: snap is still updating it")
    desk.check()
    launch_graphical_service(["/usr/bin/gtk-launch", launcher], f"social-{app.id}")


def _open_notebook(app: App, notebook: str, desk: Desktop) -> None:
    """Trilium runs once per notebook; a running one opens a further window only when asked to."""
    running = any(trilium_notebook(window.get("pid")) == notebook for window in matching_windows(app, desk.shell()))
    launch_graphical_service([str(trilium_wrapper()), notebook], f"social-{app.id}", graceful=True,
                             environment={"TRILIUM_ELECTRON_FLAGS": TRILIUM_NEW_WINDOW_FLAGS} if running else None)


def _label(app: App, target: dict[str, Any]) -> str:
    title = target.get("steam_title")
    return f'{app.label} "{title}"' if title and title != app.label else app.label


def _open(app: App, target: dict[str, Any], desk: Desktop) -> int:
    matches = partial(_saved_window, app, target)
    notebook = target.get("trilium_dir") if app.independent_windows else None
    with desk.turn((app.id, notebook)) if notebook else nullcontext():
        if (window_id := desk.take(matches)) is not None:
            return window_id
        if notebook:
            desk.check()
            _open_notebook(app, notebook, desk)
        elif other := desk.elsewhere(matches if app.independent_windows else
                                     lambda window: bool(matching_windows(app, {"windows": [window]}))):
            raise NotDone(f"{app.label} is already open on {other}")
        else:
            desk.once(app.id, lambda: _launch(app, desk))
        return desk.wait_window(_discord_window(app, matches, desk) if app.id == "discord"
                                else lambda: desk.take(matches), _label(app, target))


def _discord_window(app: App, matches: Callable[[dict[str, Any]], bool], desk: Desktop) -> Callable[[], int | None]:
    """Discord can start in the tray; its menu then opens the window."""
    asked = False

    def find() -> int | None:
        nonlocal asked
        if (window_id := desk.take(matches)) is not None:
            return window_id
        if not asked and not matching_windows(app, desk.shell()):
            asked = discord_tray.show_window()
        return None
    return find


def rows(records: dict[str, Any] | None, *, workspace: str | None = None) -> list[Row]:
    """The saved windows of the desktop apps; apps without a visible window are never started."""
    if records is None:
        return []
    validate_social_apps(records)
    apps = {app.id: app for app in configured_apps()}
    result = []
    for identifier, record in records.items():
        for index, target in enumerate(record["windows"], 1):
            if workspace and target["workspace_name"] != workspace:
                continue
            app = apps.get(identifier)
            result.append(Row(
                f"{identifier}:{index}", _label(app, target) if app else identifier,
                (*app.aliases, *map(str.lower, app.desktop_ids)) if app else (), target,
                partial(_open, app, target) if app else partial(_not_configured, identifier)))
    return result


def _not_configured(identifier: str, _desk: Desktop) -> int:
    raise NotDone(f"{identifier} did not open: it is missing from desktop-apps.toml")
