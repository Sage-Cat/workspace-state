"""Save and restore the default file manager, using Nemo's opt-in bridge.

Folder titles are not paths. The bridge exposes actual tab URIs and leases
temporary title markers solely to correlate GTK windows with GNOME window IDs.
"""
from __future__ import annotations

import ast
import json
import os
import posixpath
import subprocess
import time
import uuid
from functools import partial
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from . import host_config, steps
from .desktop import capture_shell
from .steps import Desktop, NotDone, Row
from .util import CommandError, launch_graphical_service, runtime_home

BUS_NAME = "org.sagecat.WorkspaceState.Nemo1"
OBJECT_PATH = "/org/sagecat/WorkspaceState/Nemo1"
ALIASES = {"nemo", "nemo.desktop", "org.nemo"}
MAX_WINDOWS = 32
MAX_TABS = 32
PLACEMENT_KEYS = (
    "workspace", "monitor", "monitor_identity", "monitor_intent",
    "monitor_geometry", "geometry", "geometry_relative", "state",
)
SCHEMES = {"file", "trash", "computer", "network", "recent", "smb", "sftp",
           "dav", "davs", "ftp", "afp", "mtp", "gphoto2"}


def _uri(uri: Any):
    if not isinstance(uri, str) or not uri or len(uri) > 8192:
        raise ValueError("Invalid file manager folder URI")
    if any(ord(char) < 32 or ord(char) == 127 for char in unquote(uri)):
        raise ValueError("File manager folder URI contains control characters")
    parsed = urlsplit(uri)
    if parsed.scheme not in SCHEMES or parsed.password is not None:
        raise ValueError("Unsupported or credential-bearing file manager folder URI")
    if parsed.query or parsed.fragment:
        raise ValueError("File manager folder URI must not contain a query or fragment")
    if parsed.scheme == "file" and (parsed.netloc not in {"", "localhost"} or not parsed.path.startswith("/")):
        raise ValueError("File manager local folder URI must be absolute")
    return parsed


def _local_folder(uri: str) -> Path | None:
    parsed = _uri(uri)
    return Path(posixpath.normpath(unquote(parsed.path))) if parsed.scheme == "file" else None


def needs_storage(record: dict | None) -> bool:
    """Pure classifier: never touch an unavailable FUSE mount during startup."""
    for window in (record or {}).get("windows", []):
        for uri in window.get("locations", []):
            folder = _local_folder(uri)
            if folder is None or host_config.is_storage_path(folder):
                return True
    return False


def validate_file_manager(record: Any) -> None:
    if not isinstance(record, dict) or record.get("provider") != "nemo" or record.get("desktop_id") != "nemo.desktop":
        raise ValueError("Unsupported default file manager checkpoint (expected Nemo)")
    windows = record.get("windows")
    if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
        raise ValueError("Invalid file manager window list")
    for window in windows:
        if not isinstance(window, dict):
            raise ValueError("Invalid file manager window")
        if "title" in window and (not isinstance(window["title"], str) or len(window["title"]) > 8192):
            raise ValueError("Invalid file manager window title")
        locations = window.get("locations")
        if not isinstance(locations, list) or not 1 <= len(locations) <= MAX_TABS:
            raise ValueError("Invalid file manager tab list")
        for uri in locations:
            _uri(uri)
        active = window.get("active_tab")
        if type(active) is not int or not 0 <= active < len(locations):
            raise ValueError("Invalid file manager active tab")
        placement = window.get("placement")
        if not isinstance(placement, dict) or not isinstance(placement.get("workspace_name"), str) or not placement["workspace_name"]:
            raise ValueError("File manager window has no workspace name")
        if type(placement.get("workspace")) is not int or placement["workspace"] < 0:
            raise ValueError("Invalid file manager workspace")
        identity = placement.get("monitor_intent") or placement.get("monitor_identity")
        if not isinstance(identity, dict) or not any(identity.get(key) for key in ("edid_hash", "serial", "connector")):
            raise ValueError("File manager window has no display identity")
        if placement.get("state") not in {"normal", "minimized", "maximized", "fullscreen"}:
            raise ValueError("Invalid file manager window state")
        for key in ("geometry", "geometry_relative"):
            geometry = placement.get(key)
            if not isinstance(geometry, dict) or any(type(geometry.get(field)) is not int for field in ("x", "y", "width", "height")) or geometry["width"] <= 0 or geometry["height"] <= 0:
                raise ValueError("Invalid file manager window geometry")


def matching_windows(shell: dict) -> list[dict]:
    result = []
    for window in shell.get("windows", []):
        aliases = {str(value).lower() for value in window.get("app_ids", [])}
        aliases.update(str(window.get(key) or "").lower() for key in ("app_id", "wm_class"))
        if aliases & ALIASES:
            result.append(window)
    return result


def _bridge(method: str, *args: Any) -> Any:
    try:
        result = subprocess.run(
            ["/usr/bin/gdbus", "call", "--session", "--dest", BUS_NAME,
             "--object-path", OBJECT_PATH, "--method", f"{BUS_NAME}.{method}",
             "--timeout", "2", *[str(arg) for arg in args]],
            capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CommandError("Nemo state bridge did not respond within 3 seconds") from error
    if result.returncode:
        raise CommandError("Nemo state bridge unavailable; install the Nemo integration and reopen Nemo")
    if method in {"Release", "SelectTab", "CloseWindow", "DropLaunchMarker"}:
        return result.stdout.strip() == "(true,)"
    try:
        return json.loads(ast.literal_eval(result.stdout)[0])
    except (ValueError, TypeError, SyntaxError, IndexError) as error:
        raise CommandError("Nemo state bridge returned an invalid response") from error


class _LiveWindows:
    def __init__(self):
        self.ids: dict[tuple[int, int], int] = {}

    def get(self, *, strict: bool = True) -> list[dict]:
        shell = capture_shell()
        if not shell.get("available"):
            raise CommandError("Cannot inspect Nemo: GNOME window state is unavailable")
        visible = matching_windows(shell)
        if not visible:
            return []
        state = _bridge("GetState")
        pid = state.get("pid")
        entries = state.get("windows", [])
        visible_ids = {item["id"] for item in visible}
        if any(self.ids.get((pid, item["id"])) not in visible_ids for item in entries) or not visible_ids.issubset(set(self.ids.values())):
            lease = uuid.uuid4().hex
            try:
                identified = _bridge("Identify", lease)
                if not identified.get("ok") or identified.get("pid") != pid:
                    raise CommandError("Nemo window identification is busy or its process changed; retry saving")
                deadline = time.monotonic() + 1.5
                while True:
                    visible = matching_windows(capture_shell())
                    for item in identified.get("windows", []):
                        candidates = [window for window in visible if window.get("pid") == pid and item.get("marker") and window.get("title") == item["marker"]]
                        if len(candidates) == 1:
                            self.ids[(pid, item["id"])] = candidates[0]["id"]
                    if all(window["id"] in self.ids.values() for window in visible) or time.monotonic() >= deadline:
                        break
                    time.sleep(.05)
            finally:
                # The bridge also expires the lease if this process is killed.
                _bridge("Release", lease)
            shell = capture_shell()
            visible = matching_windows(shell)
            state = _bridge("GetState")
            if state.get("pid") != pid:
                raise CommandError("Nemo restarted during window capture; retry saving")
            entries = state.get("windows", [])
        result = []
        for item in entries:
            wid = self.ids.get((pid, item["id"]))
            window = next((value for value in visible if value["id"] == wid and value.get("pid") == pid), None)
            if window and item.get("complete"):
                result.append(dict(item, pid=pid, shell=window))
        if strict and {item["shell"]["id"] for item in result} != {window["id"] for window in visible}:
            raise CommandError("Nemo cannot capture every tab/window yet (loading or split-pane view); checkpoint not replaced")
        return result


def _marker_directory() -> Path:
    return runtime_home() / "workspace-state" / "workspace-launches"


def capture_file_manager(shell: dict, *, include_native_ids: bool = False,
                         native_window_ids: frozenset[int] | None = None) -> dict:
    if not shell.get("available"):
        raise CommandError("Cannot capture default file manager: GNOME window state is unavailable")
    record = {"provider": "nemo", "desktop_id": "nemo.desktop", "windows": []}
    expected = {window["id"] for window in matching_windows(shell)}
    if native_window_ids is not None:
        expected.intersection_update(native_window_ids)
    if not expected:
        return record
    names = {item["index"]: item["name"] for item in shell.get("workspaces", [])}
    live = _LiveWindows()
    windows = (live.get() if native_window_ids is None else
               [item for item in live.get(strict=False) if item["shell"]["id"] in expected])
    if {item["shell"]["id"] for item in windows} != expected:
        raise CommandError("Nemo windows changed while saving; retry the checkpoint")
    marker_prefix = _marker_directory().as_uri() + "/nemo-"
    for item in windows:
        if any(uri.startswith(marker_prefix) for uri in item["locations"]):
            raise CommandError("A scoped Nemo restoration is still in progress")
        window = item["shell"]
        placement = {key: window.get(key) for key in PLACEMENT_KEYS}
        placement["workspace_name"] = names.get(window.get("workspace"))
        saved = {"locations": item["locations"], "active_tab": item["active_tab"],
                 "title": window.get("title", ""), "placement": placement}
        if include_native_ids:
            saved["_native_id"] = window["id"]
            saved["_nemo_native_id"] = item["id"]
            saved["_nemo_pid"] = item["pid"]
        record["windows"].append(saved)
    validate_file_manager(record)
    return record


def verify_switch_close(saved: dict) -> None:
    state = _bridge("GetState")
    current = [item for item in state.get("windows", ()) if item.get("id") == saved["_nemo_native_id"]]
    if (state.get("pid") != saved["_nemo_pid"] or len(current) != 1 or not current[0].get("complete")
            or current[0].get("locations") != saved["locations"] or current[0].get("active_tab") != saved["active_tab"]):
        raise CommandError("Nemo tabs changed; the window was left open")


def _default_is_nemo() -> bool:
    try:
        result = subprocess.run(["xdg-mime", "query", "default", "inode/directory"], capture_output=True, text=True, timeout=3)
        return result.returncode == 0 and result.stdout.strip() == "nemo.desktop"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _storage_mount(uri: str) -> tuple[Path, str] | None:
    """The mountpoint and unit of the drive that holds this folder, if one does."""
    folder = _local_folder(uri)
    if not folder or not host_config.is_storage_path(folder):
        return None
    mounts = [(mount, unit) for mount, unit in host_config.mounts().items() if folder.is_relative_to(mount)]
    if not mounts:
        raise CommandError("Saved Nemo folder is under an unmanaged/unverified drive")
    return max(mounts, key=lambda item: len(item[0].parts))


def _mounted(mount: Path, unit: str) -> bool:
    for command in (["/usr/bin/systemctl", "--user", "is-active", "--quiet", unit],
                    ["/usr/bin/findmnt", "--mountpoint", str(mount), "--noheadings"]):
        try:
            if subprocess.run(command, capture_output=True, timeout=2).returncode:
                return False
        except (OSError, subprocess.TimeoutExpired):
            return False
    return True


def _check_folder(uri: str) -> None:
    """A folder of a mounted drive, or elsewhere, that Nemo can open."""
    _storage_mount(uri)
    try:
        probe = subprocess.run(["/usr/bin/gio", "info", "--attributes=standard::type", "--", uri],
                               capture_output=True, text=True, timeout=3,
                               env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CommandError("Saved Nemo folder is unavailable (directory probe timed out)") from error
    if probe.returncode or not any(line.strip() == "standard::type: 2" for line in probe.stdout.splitlines()):
        raise CommandError("Saved Nemo folder is unavailable or no longer a directory")


def _await_folders(uris: list[str], desk: Desktop, label: str) -> None:
    """Wait once for the drives of the saved folders, before Nemo starts."""
    drives = {drive for uri in uris if (drive := _storage_mount(uri))}
    if drives and desk.wait(lambda: all(_mounted(*drive) for drive in drives) or None,
                            steps.COMPANION_SECONDS) is None:
        raise NotDone(f"{label} did not open: its drive is not mounted")
    for uri in uris:
        _check_folder(uri)


def _saved_locations(locations: list[str]) -> list[str]:
    """The folders of a window without the launch marker tab of an unfinished restore."""
    marked = locations and locations[-1].startswith(_marker_directory().as_uri() + "/nemo-")
    return locations[:-1] if marked else locations


def _finish_tabs(item: dict, saved: dict) -> None:
    """Close the launch marker tab and select the saved tab, once; a failure is not reported."""
    requests = [("SelectTab", item["id"], saved["active_tab"])]
    if item["locations"] != saved["locations"]:
        marker = Path(unquote(urlsplit(item["locations"][-1]).path))
        requests.insert(0, ("DropLaunchMarker", item["id"], marker.name.removeprefix("nemo-"),
                            json.dumps(saved["locations"])))
    for request in requests:
        try:
            dropped = _bridge(*request)
            if request[0] == "DropLaunchMarker" and dropped:
                marker.rmdir()
        except (CommandError, OSError):
            pass


def _open(saved: dict, label: str, live: _LiveWindows, desk: Desktop) -> int:
    def read() -> list[dict]:
        with desk.turn("nemo-bridge"):  # Window identification marks titles for a moment.
            return live.get(strict=False)

    def take(items: list[dict], shows: Callable[[dict], bool]) -> tuple[int, dict] | None:
        found = {item["shell"]["id"]: item for item in items if shows(item)}
        window_id = desk.take(lambda window: window["id"] in found)
        return None if window_id is None else (window_id, found[window_id])

    # Read once, before any launch: no window of this procedure is in it.
    existing = take(desk.once("nemo-windows", read),
                    lambda item: _saved_locations(item["locations"]) == saved["locations"])
    if existing:
        window_id, item = existing
    else:
        _await_folders(saved["locations"], desk, label)
        marker = _marker_directory() / f"nemo-{uuid.uuid4().hex}"
        marker.mkdir(parents=True, mode=0o700, exist_ok=True)
        marker.parent.chmod(0o700)
        locations = [*saved["locations"], marker.as_uri()]
        desk.check()
        launch_graphical_service(["/usr/bin/nemo", "--no-default-window", "--tabs", "--", *locations],
                                 "file-manager")
        launched: list[dict] = []

        def find() -> int | None:
            try:
                items = read()
            except CommandError:
                return None  # Nemo is still starting or loading.
            if opened := take(items, lambda item: item["locations"] == locations):
                launched.append(opened[1])
                return opened[0]
            return None

        window_id, item = desk.wait_window(find, label), launched[0]
    _finish_tabs(item, saved)
    return window_id


def _label(saved: dict) -> str:
    uri = saved["locations"][saved["active_tab"]]
    name = unquote(urlsplit(uri).path).rstrip("/").rsplit("/", 1)[-1]
    return f"Files {name or urlsplit(uri).scheme}"


def rows(record: dict | None, *, workspace: str | None = None) -> list[Row]:
    """The saved file manager windows with their folder tabs."""
    if record is None:
        return []
    validate_file_manager(record)
    live = _LiveWindows()
    return [Row(f"nemo:{index}", _label(saved), tuple(sorted(ALIASES)), saved["placement"],
                partial(_open, saved, _label(saved), live))
            for index, saved in enumerate(record["windows"], 1)
            if not workspace or saved["placement"]["workspace_name"] == workspace]
