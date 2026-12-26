"""VS Code project recipes: capture for a save and open for a restore.

The local UI companion supplies project URIs, never editor contents. Short-lived
read-only identification panels bind a companion instance to a native window;
neither a shared Electron PID nor a human-readable project title is an identity.
VS Code remains the owner of editor state and Hot Exit backups.
"""
from __future__ import annotations

import copy
import errno
import json
import os
import re
import socket
import stat
import struct
import subprocess
import time
import uuid
from functools import partial
from pathlib import Path
from typing import Callable, Any
from urllib.parse import unquote, urlsplit

from .desktop import capture_shell, serialized_identification
from . import host_config, steps
from .file_manager import PLACEMENT_KEYS, _marker_directory
from .util import CommandError, atomic_json, launch_graphical_service, runtime_home
from .operations import coordinator_lock

_serialized_identification = serialized_identification()
# VS Code ends an extension host at most 5 seconds after its window closed.
CLOSING_SECONDS = 6
MAX_WINDOWS = 32
MAX_MESSAGE = 1024 * 1024
NATIVE_PAIR_FILE = "native-pairs.json"
NATIVE_PAIR_LIMIT = 128
PRODUCT_ALIASES = {
    "code": {"code", "code.desktop", "visual-studio-code", "com.visualstudio.code", "com.microsoft.vscode"},
    "codium": {"codium", "codium.desktop", "vscodium", "com.visualstudio.codeoss", "com.vscodium.codium"},
}
ALIASES = set().union(*PRODUCT_ALIASES.values())
PRODUCT_IMAGES = {"code": Path("/usr/share/code/code"), "codium": Path("/usr/share/codium/codium")}
PRODUCT_LABELS = {"code": "VS Code", "codium": "VSCodium"}


class UnsafeEditorState(CommandError):
    """A stale project recipe cannot protect live unsaved editor contents."""


class CompanionNotReady(CommandError):
    """A native Code window is not yet discoverable through its companion."""


class CompanionBusy(CompanionNotReady):
    """A companion took a request and did not answer: its host starts, works or closes."""


class _DeadlineExceeded(CommandError):
    pass


def _remaining(deadline: float | None, limit: float) -> float:
    remaining = limit if deadline is None else min(limit, deadline - time.monotonic())
    if remaining <= 0:
        raise _DeadlineExceeded("VS Code restoration deadline exceeded")
    return remaining


def runtime_root() -> Path:
    return runtime_home() / "workspace-state" / "vscode"


def _uri(value: Any, *, untitled: bool = False):
    if not isinstance(value, str) or not value or len(value) > 8192:
        raise ValueError("Invalid VS Code project URI")
    if any(ord(char) < 32 or ord(char) == 127 for char in unquote(value)):
        raise ValueError("VS Code URI contains control characters")
    parsed = urlsplit(value)
    schemes = {"file", "vscode-remote"} | ({"untitled"} if untitled else set())
    if parsed.scheme not in schemes or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Unsupported or credential-bearing VS Code project URI")
    if parsed.scheme == "file" and (parsed.netloc not in {"", "localhost"} or not parsed.path.startswith("/")):
        raise ValueError("VS Code folder must have an absolute local path")
    if parsed.scheme == "vscode-remote" and (not parsed.netloc or not parsed.path.startswith("/")):
        raise ValueError("VS Code remote URI requires an authority and absolute path")
    return parsed


def _volatile_roots() -> tuple[Path, ...]:
    roots = [Path("/tmp"), Path("/dev/shm")]
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        roots.append(Path(runtime))
    return tuple(roots)


def volatile_project(item: Any) -> bool:
    """Return True when every local project path is removed at reboot.

    A window on a tool's scratch folder in /tmp or the runtime directory cannot
    be reopened after a reboot, so it is neither saved nor kept pending.
    """
    if not isinstance(item, dict) or item.get("remote_name"):
        return False
    if item.get("kind") == "workspace":
        uris = [item.get("workspace_file")]
    elif item.get("kind") == "folder":
        uris = [folder.get("uri") for folder in item.get("folders") or [] if isinstance(folder, dict)]
    else:
        return False
    roots = _volatile_roots()
    paths = []
    for uri in uris:
        try:
            parsed = _uri(uri)
        except ValueError:
            return False
        if parsed.scheme != "file":
            return False
        paths.append(Path(os.path.normpath(unquote(parsed.path))))
    return bool(paths) and all(any(path.is_relative_to(root) for root in roots) for path in paths)


def _text(value: Any, label: str, maximum: int = 512) -> None:
    if not isinstance(value, str) or not value or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ValueError(f"Invalid VS Code {label}")


def _validate_project(item: dict) -> None:
    if not isinstance(item, dict) or item.get("kind") not in {"folder", "workspace", "untitled", "empty"}:
        raise ValueError("Invalid VS Code window kind")
    product = item.get("product", "code")
    if not isinstance(product, str) or product not in PRODUCT_IMAGES:
        raise ValueError("Invalid editor product")
    folders = item.get("folders")
    if not isinstance(folders, list) or len(folders) > 64:
        raise ValueError("Invalid VS Code folders")
    for folder in folders:
        if not isinstance(folder, dict):
            raise ValueError("Invalid VS Code folder record")
        _uri(folder.get("uri"))
        _text(folder.get("name"), "folder name")
    if len({folder["uri"] for folder in folders}) != len(folders):
        raise ValueError("Duplicate VS Code workspace folder URI")
    project = item.get("workspace_file")
    if project:
        parsed = _uri(project, untitled=True)
        expected = "untitled" if parsed.scheme == "untitled" else "workspace"
        if item["kind"] != expected:
            raise ValueError("VS Code workspace type does not match its URI")
        if expected == "workspace" and not parsed.path.endswith(".code-workspace"):
            raise ValueError("VS Code workspace must be a .code-workspace file")
    elif item["kind"] in {"workspace", "untitled"}:
        raise ValueError("Missing VS Code workspace URI")
    elif item["kind"] == "folder" and len(folders) != 1:
        raise ValueError("Single-folder VS Code window requires exactly one folder")
    elif item["kind"] == "empty" and folders:
        raise ValueError("Empty VS Code window cannot contain folders")
    profile = item.get("profile")
    if not isinstance(profile, dict):
        raise ValueError("VS Code profile could not be identified")
    _text(profile.get("id"), "profile ID")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", profile["id"]):
        raise ValueError("Invalid VS Code profile ID")
    _text(profile.get("name"), "profile name")
    directory = item.get("user_data_dir")
    _text(directory, "user data directory", 8192)
    if not Path(directory).is_absolute():
        raise ValueError("VS Code user data directory must be absolute")
    editors = item.get("editor_uris", [])
    if not isinstance(editors, list) or len(editors) > 512:
        raise ValueError("Invalid VS Code editor identity list")
    for uri in editors:
        _uri(uri, untitled=True)
    text = item.get("_text_editor_uris")
    if text is not None:
        if not isinstance(text, list) or len(text) > 512:
            raise ValueError("Invalid VS Code text editor list")
        for uri in text:
            _uri(uri)
    if type(item.get("dirty_count", 0)) is not int or not 0 <= item.get("dirty_count", 0) <= 10000:
        raise ValueError("Invalid VS Code dirty editor count")
    if item.get("remote_name") is not None:
        _text(item["remote_name"], "remote name")


def validate_vscode(record: Any) -> None:
    if (not isinstance(record, dict) or record.get("provider") != "vscode"
            or type(record.get("version", 1)) is not int or record.get("version", 1) not in (1, 2)):
        raise ValueError("Unsupported VS Code checkpoint")
    windows = record.get("windows")
    if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
        raise ValueError("Invalid VS Code window list")
    for item in windows:
        _validate_project(item)
        if item.get("product", "code") != "code" and record.get("version", 1) < 2:
            raise ValueError("VSCodium requires a version 2 editor checkpoint")
        placement = item.get("placement")
        if not isinstance(placement, dict):
            raise ValueError("Missing VS Code placement")
        _text(placement.get("workspace_name"), "GNOME workspace name")
        if type(placement.get("workspace")) is not int or placement["workspace"] < 0:
            raise ValueError("Invalid VS Code GNOME workspace index")
        identity = placement.get("monitor_intent") or placement.get("monitor_identity")
        if not isinstance(identity, dict) or not any(identity.get(key) for key in ("edid_hash", "serial", "connector")):
            raise ValueError("VS Code window has no physical display identity")
        if placement.get("state") not in {"normal", "minimized", "maximized", "fullscreen"}:
            raise ValueError("Invalid VS Code window state")
        for key in ("geometry", "geometry_relative"):
            geometry = placement.get(key)
            if not isinstance(geometry, dict) or any(type(geometry.get(field)) is not int for field in ("x", "y", "width", "height")) or geometry["width"] <= 0 or geometry["height"] <= 0:
                raise ValueError("Invalid VS Code geometry")


def needs_storage(record: dict | None) -> bool:
    """Pure classification: no stat()/resolve() on a possibly blocked mount."""
    for item in (record or {}).get("windows", []):
        uris = [folder["uri"] for folder in item.get("folders", [])]
        if item.get("workspace_file"):
            uris.append(item["workspace_file"])
        for uri in uris:
            parsed = _uri(uri, untitled=True)
            if parsed.scheme == "file" and host_config.is_storage_path(Path(os.path.normpath(unquote(parsed.path)))):
                return True
    return False


def _window_aliases(window: dict) -> set[str]:
    values = set(str(item).lower() for item in window.get("app_ids", []))
    values.update(str(window.get(key) or "").lower() for key in ("app_id", "wm_class", "wm_class_instance"))
    return values


def matching_windows(shell: dict) -> list[dict]:
    return [window for window in shell.get("windows", []) if _window_aliases(window) & ALIASES]


def _trusted_executable(path: Path) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_uid == 0
            and not info.st_mode & 0o022 and bool(info.st_mode & 0o111))


def _verify_native_image(window: dict, product: str) -> None:
    """An app class and a same-user companion alone cannot select a binary."""
    pid = window.get("pid")
    expected = PRODUCT_IMAGES[product]
    if type(pid) is int and pid > 0 and _trusted_executable(expected):
        try:
            if Path(f"/proc/{pid}/exe").samefile(expected):
                return
        except OSError:
            pass
    raise CommandError("The native editor executable could not be verified")


def _bound_project_state(state: dict, window: dict, *, require_proof: bool = False) -> dict:
    """Bind a companion's project to the exact identified native editor product."""
    products = {name for name, aliases in PRODUCT_ALIASES.items() if _window_aliases(window) & aliases}
    if len(products) != 1:
        raise CommandError("The native editor product is ambiguous")
    product = products.pop()
    advertised = state.get("product")
    if advertised is not None and advertised != product:
        raise CommandError("The editor companion and native product disagree")
    # An old Code companion keeps the original Code-only behavior. Codium and
    # lifecycle close always require an observed executable, even for old companions.
    if product == "codium" or advertised is not None or require_proof:
        _verify_native_image(window, product)
        return {**state, "product": product}
    return state


def _check_private(path: Path, *, directory: bool = False) -> None:
    entry = path.lstat()
    expected = stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISSOCK(entry.st_mode)
    if not expected or entry.st_uid != os.getuid() or stat.S_IMODE(entry.st_mode) & 0o077:
        raise CommandError("Unsafe VS Code companion endpoint permissions")


def _read_native_pairs(epoch: str) -> dict[str, tuple[int, int, int]]:
    """Remember only marker-proven (host PID, native ID, native PID) pairs."""
    try:
        root = runtime_root()
        _check_private(root.parent, directory=True)
        _check_private(root, directory=True)
        fd = os.open(root / NATIVE_PAIR_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > MAX_MESSAGE):
                return {}
            document = json.load(stream)
    except (OSError, ValueError, RuntimeError):
        return {}
    if (not isinstance(document, dict) or document.get("epoch") != epoch
            or not isinstance(document.get("pairs"), dict)):
        return {}
    return {instance: tuple(pair) for instance, pair in document["pairs"].items()
            if re.fullmatch(r"[a-f0-9]{32}", instance) and isinstance(pair, list)
            and len(pair) == 3 and all(type(value) is int and value > 0 for value in pair)}


def _remember_native_pair(epoch: str, instance: str, pair: tuple[int, int, int]) -> None:
    """Bound the session-local cache and merge concurrent discoveries atomically."""
    try:
        root = runtime_root()
        _check_private(root.parent, directory=True)
        _check_private(root, directory=True)
        with coordinator_lock(root / (NATIVE_PAIR_FILE + ".lock")):
            pairs = _read_native_pairs(epoch)
            # The same native window may acquire a new companion after reload.
            pairs = {key: value for key, value in pairs.items() if key != instance and value[1] != pair[1]}
            pairs[instance] = pair
            atomic_json(root / NATIVE_PAIR_FILE, {"epoch": epoch, "pairs": dict(list(pairs.items())[-NATIVE_PAIR_LIMIT:])})
    except (OSError, ValueError, RuntimeError):
        pass  # Identification remains available if the optional cache cannot be written.


def _request(endpoint: Path, method: str, token: str | None = None, *, timeout: float = 1.0, payload: dict | None = None) -> dict:
    try:
        return _request_once(endpoint, method, token, timeout=timeout, **({"payload": payload} if payload else {}))
    except TimeoutError as error:
        # A listening extension host can still be busy activating other
        # extensions. Its short RPC budget must not bypass the longer startup
        # readiness deadline, or make an unknown native window look absent.
        raise CompanionBusy("VS Code companion is busy or still starting") from error
    except (ConnectionResetError, BrokenPipeError) as error:
        # A closing window takes requests until its extension host exits, and
        # then drops them. This alone proves neither a live nor a closed window.
        raise CompanionBusy("VS Code companion disconnected before acknowledging") from error


def _request_once(endpoint: Path, method: str, token: str | None = None, *, timeout: float = 1.0, payload: dict | None = None) -> dict:
    end = time.monotonic() + timeout

    def remaining() -> float:
        value = end - time.monotonic()
        if value <= 0:
            raise TimeoutError("VS Code companion request timed out")
        return value

    root = runtime_root()
    if endpoint.parent != root or not re.fullmatch(r"[a-f0-9]{32}\.sock", endpoint.name):
        raise CommandError("Invalid VS Code companion endpoint")
    _check_private(root.parent, directory=True)
    _check_private(root, directory=True)
    _check_private(endpoint)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(remaining())
        connection.connect(str(endpoint))
        peer_pid, peer_uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        if peer_uid != os.getuid():
            raise CommandError("VS Code companion belongs to a different user")
        request = {**(payload or {}), "version": 1, "method": method}
        if token:
            request["token"] = token
        connection.sendall((json.dumps(request) + "\n").encode())
        data = bytearray()
        while b"\n" not in data:
            connection.settimeout(remaining())
            chunk = connection.recv(8192)
            if not chunk:
                raise ConnectionResetError("VS Code companion disconnected before acknowledging")
            data.extend(chunk)
            if len(data) > MAX_MESSAGE:
                raise CommandError("Oversized VS Code companion response")
        try:
            reply = json.loads(data.split(b"\n", 1)[0])
        except (ValueError, UnicodeError) as error:
            raise CommandError("Invalid VS Code companion response") from error
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            raise CommandError(str(reply.get("error", "VS Code companion failed"))[:1000] if isinstance(reply, dict) else "Invalid VS Code companion response")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise CommandError("VS Code companion returned no result")
        if method in {"state", "restore-editors", "drop-launch-marker"} and (
                result.get("pid") != peer_pid or result.get("instance") != endpoint.stem
                or (method == "state" and result.get("version") != 1)):
            raise CommandError("VS Code companion identity changed")
        return result


def _states(deadline: float, *, busy: list[CompanionBusy] | None = None, tolerant: bool = False) -> list[dict]:
    root = runtime_root()
    if not root.exists():
        return []
    _check_private(root, directory=True)
    endpoints = sorted(root.glob("*.sock"))
    if len(endpoints) > 128:
        raise CommandError("Too many VS Code companion endpoints; check stale instances")
    results = []
    for endpoint in endpoints:
        if time.monotonic() >= deadline:
            raise CommandError("VS Code companion discovery timed out")
        try:
            state = _request(endpoint, "state", timeout=min(.5, deadline - time.monotonic()))
        except CompanionBusy as error:
            if busy is None:
                raise
            busy.append(error)
            continue
        except CommandError:
            if tolerant:
                continue  # one window's companion never hides the others
            raise
        except OSError as error:
            if tolerant or error.errno in {errno.ENOENT, errno.ECONNREFUSED}:
                continue  # dead processes are never evidence of live windows
            raise CommandError("VS Code companion did not respond") from error
        state["endpoint"] = endpoint
        results.append(state)
    if len(results) > MAX_WINDOWS:
        raise CommandError("Too many VS Code windows")
    return results


def companions_ready(timeout: float) -> bool:
    """Whether every open VS Code companion answers before the timeout."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            _states(deadline)
            return True
        except CompanionBusy:
            pass
        except CommandError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(.5, max(0, deadline - time.monotonic())))


BLOCKER_KINDS = {"unsaved", "untitled", "terminal"}


def switch_blockers(state: dict) -> list[dict] | None:
    """Return what keeps a window from being closed for a workspace switch.

    None means the companion predates the switch policy; the caller then keeps
    the older rule (any unsaved edit or non-text editor blocks). A malformed
    reply blocks conservatively instead of failing an ordinary capture.
    """
    if "switch_policy" not in state.get("capabilities", ()):
        return None
    items = state.get("switch_blockers")
    result = []
    if isinstance(items, list) and len(items) <= 64:
        for item in items:
            if (not isinstance(item, dict) or item.get("kind") not in BLOCKER_KINDS
                    or not isinstance(item.get("label"), str) or not isinstance(item.get("reason", ""), str)):
                break
            result.append({"kind": item["kind"], "label": item["label"][:60], "reason": item.get("reason", "")[:40]})
        else:
            return result
    return [{"kind": "unverified", "label": "", "reason": "the companion returned an invalid reply"}]


def _project(state: dict) -> dict:
    workspace = state.get("workspace_file")
    folders = copy.deepcopy(state.get("folders", []))
    kind = ("untitled" if str(workspace).startswith("untitled:") else "workspace") if workspace else "folder" if folders else "empty"
    item = {key: copy.deepcopy(state.get(key)) for key in (
        "profile", "user_data_dir", "remote_name", "window_key", "hot_exit",
    )}
    item.update(kind=kind, workspace_file=workspace, folders=folders,
                editor_uris=state.get("editor_uris", []), dirty_count=state.get("dirty_count", 0))
    if state.get("product") is not None:
        item["product"] = state["product"]
    if isinstance(state.get("text_editor_uris"), list):
        item["_text_editor_uris"] = list(state["text_editor_uris"])
    _validate_project(item)
    return item


def _identity(item: dict, *, wide: bool = False) -> tuple:
    profile = item.get("profile") or {}
    identity = (item["user_data_dir"], profile.get("id"), item.get("remote_name"), item["kind"], item.get("workspace_file"),
                tuple(folder["uri"] for folder in item["folders"]))
    # Empty editor windows have no project URI. Match native recovery metadata;
    # never copy buffer contents or guess that an arbitrary blank window is it.
    if item["kind"] == "empty":
        # `wide` also counts diffs and previews, as the pending keys always have.
        editors = item.get("editor_uris", []) if wide else saved_text_editors(item)
        identity += (tuple(sorted(editors)), item.get("dirty_count", 0))
    # Preserve the existing Code pending keys. A Codium window cannot satisfy
    # a legacy Code recipe, even with the same user data and project URI.
    if item.get("product", "code") != "code":
        identity += (("product", item["product"]),)
    return identity


def _profile_registry(user_data_dir: str) -> list[dict]:
    root = Path(user_data_dir)
    result = []
    for filename in (root / "User/globalStorage/storage.json", root / "storage.json"):
        try:
            if filename.stat().st_size > MAX_MESSAGE * 8:
                raise CommandError("VS Code profile registry is unexpectedly large")
            document = json.loads(filename.read_text())
        except (FileNotFoundError, ValueError):
            continue
        profiles = document.get("userDataProfiles", [])
        if not isinstance(profiles, list):
            continue
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            location = profile.get("location")
            location = location.get("path", "") if isinstance(location, dict) else location
            if isinstance(location, str):
                identifier = Path(unquote(urlsplit(location).path)).name
                result.append({"id": profile.get("id") or identifier, "name": profile.get("name")})
    return result


def _verify_profile(item: dict) -> None:
    profile = item["profile"]
    root = Path(item["user_data_dir"])
    if item.get("product") is not None:
        product = item["product"]
        expected = PRODUCT_IMAGES[product]
        launcher = Path("/usr/bin") / product
        if (not _trusted_executable(expected) or not _trusted_executable(launcher)
                or launcher.resolve() != expected.parent / "bin" / product):
            raise CommandError("the editor is not installed")
    if not root.is_dir():
        raise CommandError("its user data directory is missing")
    if profile["id"] == "default":
        return
    matches = [entry for entry in _profile_registry(str(root)) if entry == profile]
    if len(matches) != 1 or not (root / "User/profiles" / profile["id"]).is_dir():
        raise CommandError("its profile is missing or renamed")


def _check_product_scope(item: dict, current: list[dict]) -> None:
    """Electron may forward a launch to another product sharing its data dir."""
    scope = Path(item["user_data_dir"])
    for window in current:
        if window.get("product", "code") == item.get("product", "code"):
            continue
        other = Path(window["user_data_dir"])
        try:
            shared = scope == other or scope.samefile(other)
        except FileNotFoundError:
            # The profile verification still refuses to create a missing root.
            shared = False
        except OSError as error:
            raise CommandError("another editor may be using its user data directory") from error
        if shared:
            raise CommandError("another editor is using its user data directory")


_JSONC_STRING = r'"(?:[^"\\]|\\.)*"'
_JSONC_COMMENTS = re.compile(_JSONC_STRING + r'|//[^\r\n]*|/\*[\s\S]*?\*/')
_JSONC_TRAILING = re.compile(_JSONC_STRING + r'|,(?=\s*[}\]])')


def _settings_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate VS Code settings key")
        result[key] = value
    return result


def _read_user_settings(path: Path) -> dict:
    # Also allow a symlink to a regular settings file. Nonblocking open avoids
    # hanging the desktop operation if a settings path is an unexpected FIFO.
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8-sig") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MESSAGE:
            raise ValueError("Unexpected VS Code settings file")
        raw = stream.read(MAX_MESSAGE + 1)
    if len(raw) > MAX_MESSAGE:
        raise ValueError("VS Code settings are too large")
    # Preserve quoted keys/values, including URLs and literal comment markers.
    text = _JSONC_COMMENTS.sub(lambda match: match[0] if match[0].startswith('"') else ' ', raw)

    def trailing(match: re.Match) -> str:
        if match[0] != ",":
            return match[0]
        before = match.start() - 1
        while before >= 0 and text[before].isspace():
            before -= 1
        return "" if before >= 0 and text[before] not in "{[,:" else ","

    settings = json.loads(_JSONC_TRAILING.sub(trailing, text), object_pairs_hook=_settings_object)
    if not isinstance(settings, dict):
        raise ValueError("VS Code settings must be an object")
    return settings


def _verify_scoped_cold_start(scope: str) -> None:
    """A parked window stays closed only if a cold start reopens no earlier window."""
    # Application-scoped settings remain in the default profile even when
    # this particular window opens under a different editor profile.
    required = "Lifecycle cold launch requires verified window.restoreWindows='none'"
    try:
        settings = _read_user_settings(Path(scope) / "User" / "settings.json")
    except (OSError, ValueError, RecursionError) as error:
        raise CommandError(required) from error
    values = [settings["window.restoreWindows"]] if "window.restoreWindows" in settings else []
    window = settings.get("window")
    if isinstance(window, dict) and "restoreWindows" in window:
        values.append(window["restoreWindows"])
    if not values or any(value != "none" for value in values):
        raise CommandError(required)


class _LiveWindows:
    def __init__(self):
        self.ids: dict[str, int] = {}
        self.epoch: str | None = None
        self.pairs: dict[str, tuple[int, int, int]] = {}

    def get(self, deadline: float, *, strict: bool = True, skip_busy: bool = False,
            native_window_ids: frozenset[int] | None = None, expected_epoch: str | None = None,
            accept: Callable[[dict], bool] | None = None) -> list[dict]:
        """Read the live windows.

        With `skip_busy`, a non-strict read omits windows whose companion is
        busy or broken. A restore uses it, so one extension host cannot hide the
        other windows. `accept` leaves out companions before their window is
        identified.
        """
        if skip_busy and (strict or native_window_ids is not None):
            raise ValueError("Only a non-strict global read can skip busy VS Code companions")
        shell = capture_shell()
        if not shell.get("available"):
            raise CommandError("GNOME window state is unavailable for VS Code")
        if expected_epoch is not None and shell.get("enable_epoch") != expected_epoch:
            raise CommandError("VS Code native window identity changed while capturing; checkpoint not replaced")
        epoch = shell.get("enable_epoch")
        if epoch != self.epoch:
            self.ids.clear()
            self.pairs.clear()
            self.epoch = epoch
        if epoch:
            self.pairs.update(_read_native_pairs(epoch))
        windows = matching_windows(shell)
        # Only an explicit native-window capture, or the wait for a launched
        # window, can tolerate an unrelated busy companion. Global discovery
        # and restoration still fail closed.
        busy = [] if native_window_ids is not None or skip_busy else None
        states = _states(deadline, **({} if busy is None else {"busy": busy}),
                         **({"tolerant": True} if skip_busy else {}))
        if accept is not None:
            states = [state for state in states if accept(state)]
        result = []
        identified_ids = set()
        for state in states:
            instance = state["instance"]
            if epoch:
                pair = self.pairs.get(instance)
                native = next((window for window in windows
                               if pair == (state.get("pid"), window["id"], window.get("pid"))), None)
            else:
                wid = self.ids.get(instance)
                native = next((window for window in windows if window["id"] == wid), None)
            if native is None:
                try:
                    native = self._identify(state, deadline)
                except (FileNotFoundError, ConnectionRefusedError):
                    continue  # closed after it reported its state
                except CompanionBusy as error:
                    if busy is not None:
                        busy.append(error)
                        continue
                    if strict:
                        raise
                    continue
                except CommandError as error:
                    if strict or (native_window_ids is not None and not isinstance(error, CompanionNotReady)):
                        raise
                    continue
                if epoch:
                    pair = (state.get("pid"), native["id"], native.get("pid"))
                    if all(type(value) is int and value > 0 for value in pair):
                        self.pairs[instance] = pair
                        _remember_native_pair(epoch, instance, pair)
                else:
                    self.ids[instance] = native["id"]
            if native_window_ids is not None:
                if native["id"] in identified_ids:
                    raise CommandError("Several VS Code companions identified the same native window")
                identified_ids.add(native["id"])
                if native["id"] not in native_window_ids:
                    continue
            try:
                item = _project(_bound_project_state(state, native))
            except CommandError:
                if strict or native_window_ids is not None:
                    raise
                continue
            result.append({**item, "instance": instance, "endpoint": state["endpoint"], "shell": native,
                           "unsupported_editors": state.get("unsupported_editors"),
                           "switch_blockers": switch_blockers(state),
                           "text_editor_uris": state.get("text_editor_uris"),
                           "capabilities": state.get("capabilities", []),
                           "terminal_count": state.get("terminal_count"),
                           "lifecycle_close_problem": _strict_close_problem(state),
                           "workspace_launch_markers": state.get("workspace_launch_markers", [])})
        if len({item["shell"]["id"] for item in result}) != len(result):
            raise CommandError("Several VS Code companions identified the same native window")
        if native_window_ids is not None:
            if {item["shell"]["id"] for item in result} != native_window_ids and busy:
                raise busy[0]
            latest = capture_shell()
            before = {window["id"]: (window.get("pid"), window.get("workspace")) for window in windows
                      if window["id"] in native_window_ids}
            after = {window["id"]: (window.get("pid"), window.get("workspace")) for window in matching_windows(latest)
                     if window["id"] in native_window_ids}
            observed = {item["shell"]["id"]: (item["shell"].get("pid"), item["shell"].get("workspace")) for item in result}
            if (not latest.get("available") or latest.get("enable_epoch") != shell.get("enable_epoch")
                    or set(before) != native_window_ids or before != after or before != observed):
                raise CommandError("VS Code native windows changed while capturing; checkpoint not replaced")
        elif strict:
            # Identification yields to the compositor. Native recovery may
            # create another window meanwhile, before its extension activates.
            latest = capture_shell()
            if not latest.get("available"):
                raise CommandError("GNOME window state is unavailable for VS Code")
            if latest.get("enable_epoch") != epoch:
                raise CommandError("VS Code native window identity changed while capturing")
            if {item["shell"]["id"]: item["shell"].get("pid") for item in result} != {
                    window["id"]: window.get("pid") for window in matching_windows(latest)}:
                raise CompanionNotReady("VS Code companion is not ready for every open window; if this persists, install/enable it in each profile")
        return result

    @_serialized_identification
    def _identify(self, state: dict, deadline: float) -> dict:
        token = uuid.uuid4().hex
        endpoint = state["endpoint"]
        try:
            response = _request(endpoint, "identify", token, timeout=_remaining(deadline, 1))
            if response.get("token") != token:
                raise CommandError("VS Code identification was not acknowledged")
            end = min(deadline, time.monotonic() + 2)
            last_id, samples = None, 0
            while time.monotonic() < end:
                shell = capture_shell()
                if self.epoch is not None and shell.get("enable_epoch") != self.epoch:
                    raise CommandError("VS Code native window identity changed while identifying")
                windows = [window for window in matching_windows(shell) if f"wsctl-identify-{token}" in str(window.get("title", ""))]
                if len(windows) == 1:
                    wid = windows[0]["id"]
                    samples = samples + 1 if wid == last_id else 1
                    last_id = wid
                    if samples >= 2:
                        return windows[0]
                else:
                    last_id, samples = None, 0
                time.sleep(.05)
            raise CompanionNotReady("VS Code window could not be identified; check companion activation and window.title includes the active editor")
        finally:
            try:
                _request(endpoint, "release", token)
                until = min(deadline, time.monotonic() + .7)
                marker = f"wsctl-identify-{token}"
                while (remaining := until - time.monotonic()) > 0:
                    shell = capture_shell(timeout=remaining)
                    if not any(marker in str(window.get("title", "")) for window in matching_windows(shell)):
                        break
                    time.sleep(min(.05, max(0, until - time.monotonic())))
            except (OSError, CommandError):
                pass  # companion additionally expires the panel after 3 seconds


def _settled_windows(live: _LiveWindows, deadline: float, *, strict: bool = True,
                     native_window_ids: frozenset[int] | None = None, expected_epoch: str | None = None) -> list[dict]:
    """Read the live windows, waiting for one that is just closing to be gone."""
    until = min(deadline, time.monotonic() + CLOSING_SECONDS)
    while True:
        try:
            return live.get(deadline, strict=strict, **({"native_window_ids": native_window_ids,
                                                        "expected_epoch": expected_epoch}
                                                       if native_window_ids is not None else {}))
        except CompanionBusy:
            if time.monotonic() >= until:
                raise
        time.sleep(.1)


def capture_vscode(shell: dict | None = None, *, include_native_ids: bool = False,
                   native_window_ids: frozenset[int] | None = None, strict_close: bool = False) -> dict:
    """Capture projects. Strict close additionally proves there is no unrecorded work."""
    shell = shell if shell is not None else capture_shell()
    if not shell.get("available"):
        raise CommandError("Cannot capture VS Code without GNOME window state")
    record = {"provider": "vscode", "version": 1, "windows": []}
    before = matching_windows(shell)
    if native_window_ids is not None:
        before = [item for item in before if item["id"] in native_window_ids]
    if not before:
        return record
    deadline = time.monotonic() + 15
    live = _LiveWindows()
    if native_window_ids is None:
        captured = _settled_windows(live, deadline)
    else:
        requested = frozenset(window["id"] for window in before)
        captured = _settled_windows(live, deadline, strict=False, native_window_ids=requested,
                                    expected_epoch=shell.get("enable_epoch"))
    if {item["shell"]["id"] for item in captured} != {window["id"] for window in before}:
        raise CommandError("VS Code windows changed while capturing; checkpoint not replaced")
    workspaces = {item["index"]: item["name"] for item in shell.get("workspaces", [])}
    # Identification is temporary; original placement/title precedes any panel.
    originals = {window["id"]: window for window in before}
    for live in captured:
        window = originals[live["shell"]["id"]]
        if native_window_ids is not None and any(live["shell"].get(key) != window.get(key) for key in ("pid", "workspace")):
            raise CommandError("VS Code native window identity changed while capturing; checkpoint not replaced")
        if strict_close:
            problem = live.get("lifecycle_close_problem") or _strict_close_problem(live)
            if problem:
                raise UnsafeEditorState(problem)
            # Recheck the native image even when using an older Code companion.
            live = _bound_project_state(live, window, require_proof=True)
        item = _project(live)
        if strict_close:
            if item["kind"] not in {"folder", "workspace"}:
                raise UnsafeEditorState("Save this editor as a folder or workspace before parking it")
            _verify_scoped_cold_start(item["user_data_dir"])
        item["placement"] = {key: copy.deepcopy(window[key]) for key in PLACEMENT_KEYS if key in window}
        item["placement"]["workspace_name"] = workspaces.get(window.get("workspace"), "")
        if item["dirty_count"] and item.get("hot_exit") not in {"onExit", "onExitAndWindowClose"}:
            raise UnsafeEditorState("VS Code has unsaved edits without verified Hot Exit recovery; save them or enable native recovery before shutdown")
        if volatile_project(item):
            if strict_close:
                raise UnsafeEditorState("A volatile editor project has no recoverable lifecycle recipe")
            continue
        if item.get("product", "code") != "code":
            record["version"] = 2
        if include_native_ids:
            item["_native_id"] = window["id"]
            blockers = live.get("switch_blockers")
            item["_unsupported_editors"] = None if blockers is not None else live.get("unsupported_editors")
            item["_switch_blockers"] = blockers
            item["_supports_workspace_switch"] = "workspace_switch" in live.get("capabilities", ())
            item["_vscode_instance"] = live["instance"]
        record["windows"].append(item)
    validate_vscode(record)
    return record


def saved_text_editors(item: dict) -> list[str]:
    """Plain text files a saved window can reopen by URI.

    `editor_uris` keeps its original, wider meaning. A record captured by a
    companion that reports no separate list can only hold text files, because
    that companion refused to close a window with any other editor.
    """
    value = item.get("_text_editor_uris")
    return list(item.get("editor_uris", [])) if value is None else list(value)


def _live_text_editors(state: dict) -> set[str]:
    return set(state.get("text_editor_uris", state.get("editor_uris", [])))


def _strict_close_problem(state: dict) -> str | None:
    """Lifecycle never assumes a clean preview, webview or terminal is recoverable."""
    capabilities = state.get("capabilities")
    if not isinstance(capabilities, (tuple, list)) or "lifecycle_close" not in capabilities:
        return "Editor lifecycle close requires an updated companion"
    counts = (state.get("dirty_count"), state.get("unsupported_editors"), state.get("terminal_count"))
    if any(type(value) is not int or value < 0 for value in counts):
        return "Editor lifecycle close state could not be verified"
    dirty, unsupported, terminals = counts
    blockers = switch_blockers(state)
    if dirty or blockers != []:
        return "The editor has unsaved edits, active tasks or unverified state"
    if unsupported:
        return "The editor has tabs whose state cannot be restored"
    # No integrated terminal is recreated by the editor recipe. Even a tmux
    # client may destroy a session when it is the last attachment.
    if terminals:
        return "Detach or close integrated terminals before parking this editor"
    return None


def verify_switch_close(saved: dict, *, strict: bool = False) -> None:
    endpoint = runtime_root() / (saved["_vscode_instance"] + ".sock")
    state = _request(endpoint, "state")
    if strict or state.get("product") is not None or saved.get("product") is not None:
        shell = capture_shell()
        matches = [window for window in matching_windows(shell) if window.get("id") == saved.get("_native_id")]
        if not shell.get("available") or len(matches) != 1:
            raise CommandError("The native editor window could no longer be verified")
        state = _bound_project_state(state, matches[0], require_proof=strict or saved.get("product") is not None)
    if strict and (problem := _strict_close_problem(state)):
        raise UnsafeEditorState(problem)
    if strict:
        if saved.get("kind") not in {"folder", "workspace"}:
            raise UnsafeEditorState("Save this editor as a folder or workspace before parking it")
        _verify_scoped_cold_start(saved["user_data_dir"])
    blockers = switch_blockers(state)
    blocked = (state.get("dirty_count") != 0 or state.get("unsupported_editors") != 0) if blockers is None else bool(blockers)
    if (_identity(_project(state)) != _identity(saved) or blocked
            or _live_text_editors(state) != set(saved_text_editors(saved))):
        raise CommandError("VS Code editors changed; the window was left open")


def _check_resource(uri: str, *, folder: bool, deadline: float | None = None) -> None:
    parsed = _uri(uri)
    if parsed.scheme != "file":
        return  # the companion acknowledges the remote project after launch
    local = Path(os.path.normpath(unquote(parsed.path)))
    if host_config.is_storage_path(local):
        mounts = [(mount, unit) for mount, unit in host_config.mounts().items() if local.is_relative_to(mount)]
        if not mounts:
            raise CommandError("VS Code project is under an unmanaged drive")
        mount, unit = max(mounts, key=lambda pair: len(pair[0].parts))
        for argv in (["/usr/bin/systemctl", "--user", "is-active", "--quiet", unit],
                     ["/usr/bin/findmnt", "--mountpoint", str(mount), "--noheadings"]):
            try:
                if subprocess.run(argv, capture_output=True, timeout=_remaining(deadline, 2)).returncode:
                    raise CommandError(f"VS Code is waiting for mounted storage: {unit}")
            except subprocess.TimeoutExpired as error:
                raise CommandError(f"VS Code storage check timed out: {unit}") from error
    try:
        result = subprocess.run(["/usr/bin/gio", "info", "--attributes=standard::type", "--", uri],
                                capture_output=True, text=True, timeout=_remaining(deadline, 3), env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired as error:
        raise CommandError("VS Code project availability check timed out") from error
    expected = f"standard::type: {2 if folder else 1}"
    if result.returncode or not any(line.strip() == expected for line in result.stdout.splitlines()):
        raise CommandError("Saved VS Code folder/workspace is missing or has the wrong type")


def _command(item: dict, *, native: bool = False) -> list[str]:
    product = item.get("product", "code")
    if not isinstance(product, str) or product not in PRODUCT_IMAGES:
        raise CommandError("Unknown editor product; no command was launched")
    argv = [f"/usr/bin/{product}", "--user-data-dir", item["user_data_dir"]]
    profile = item["profile"]
    if profile["id"] != "default":
        argv += ["--profile", profile["name"]]
    # Supplying a regular project at the first start avoids creating an unwanted
    # blank window when native window.restoreWindows is set to none. With no
    # --new-window Code retains its own native session/Hot Exit recovery policy.
    if not native:
        argv += ["--new-window"]
    if item["kind"] == "folder":
        argv += ["--folder-uri", item["folders"][0]["uri"]]
    elif item["kind"] == "workspace":
        argv += ["--file-uri", item["workspace_file"]]
    return argv


def _project_request(state: dict, instance: str) -> dict:
    project = json.dumps([state["user_data_dir"], state["profile"]["id"], state.get("remote_name"),
                          state.get("workspace_file"), [folder["uri"] for folder in state["folders"]]],
                         ensure_ascii=False, separators=(",", ":"))
    return {"instance": instance, "project": project}


SETTLE_SECONDS = 1.0  # no further window and companion for this long: the editor has started
NATIVE_EDITOR_SETTLE = 2.0  # seconds the editor list must stay unchanged before the companion reopens text files
# Markers of the launches in progress: their windows belong to the row that launched them.
_launching: set[str] = set()


def _new_marker() -> tuple[str, Path]:
    """An empty window has no project; a tab on a fresh empty file tells the new one apart."""
    token = uuid.uuid4().hex
    file = _marker_directory() / f"vscode-{token}.txt"
    file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    file.parent.chmod(0o700)
    os.close(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600))
    _launching.add(token)
    return token, file


def _could_be(state: dict, item: dict, marker: str | None) -> bool:
    """Whether a companion's window can be the saved one, before it is identified."""
    markers = state.get("workspace_launch_markers") or []
    if marker:
        return marker in markers
    try:
        return (not _launching.intersection(markers)
                and _identity({**_project(state), "product": "code"}) == _identity({**item, "product": "code"}))
    except (CommandError, ValueError, TypeError, KeyError):
        return False


def _look(desk: steps.Desktop, live: _LiveWindows, item: dict, marker: str | None = None) -> dict[int, dict]:
    """The open windows that are this saved one, by GNOME window number."""
    with desk.turn("vscode.live"):
        desk.shell()
        windows = live.get(time.monotonic() + 10, strict=False, skip_busy=True,
                           accept=lambda state: _could_be(state, item, marker))
    return {window["shell"]["id"]: window for window in windows if marker or _identity(window) == _identity(item)}


def _take(desk: steps.Desktop, live: _LiveWindows, item: dict, marker: str | None = None) -> dict | None:
    found = _look(desk, live, item, marker)
    return found.get(desk.take(lambda window: window["id"] in found))


def _start_editor(desk: steps.Desktop, item: dict, saved: list[dict]) -> dict | None:
    """Start the editor if it has no window, and wait until it has brought back its own.

    Returns the saved window that the start was given, if it started the editor.
    """
    product, scope = item.get("product", "code"), item["user_data_dir"]

    def shown() -> frozenset[int]:
        return frozenset(window["id"] for window in matching_windows(desk.shell())
                         if _window_aliases(window) & PRODUCT_ALIASES[product])

    first = None
    if not shown():
        first = item
        # Untitled and folderless windows come back only when the start names no project.
        for other in saved:
            if (other["user_data_dir"] == scope and other.get("product", "code") == product
                    and other["kind"] in {"empty", "untitled"}):
                try:
                    _verify_profile(other)
                except (CommandError, OSError):
                    continue
                first = other
                break
        desk.check()
        launch_graphical_service(_command(first, native=True), "vscode-native-recovery")
    last, since = None, 0.0

    def settled() -> bool | None:
        nonlocal last, since
        states = _states(time.monotonic() + 5, busy=[], tolerant=True)
        windows = shown()
        seen = windows, frozenset(state["instance"] for state in states)
        if seen != last:
            last, since = seen, time.monotonic()
        return True if windows and len(states) >= len(windows) and time.monotonic() - since >= SETTLE_SECONDS else None

    if desk.wait(settled, steps.COMPANION_SECONDS) is None and not shown():
        raise steps.NotDone(f"{PRODUCT_LABELS[product]} did not open")
    return first


def _reopen_editors(desk: steps.Desktop, window: dict, item: dict) -> None:
    """Ask the companion once for the saved text files that the editor did not reopen itself."""
    saved = saved_text_editors(item)
    if not saved or "workspace_switch" not in window.get("capabilities", ()):
        return
    last, since = None, 0.0

    def settled() -> tuple[dict, list[str]] | None:
        nonlocal last, since
        try:
            state = _request(window["endpoint"], "state")
        except (CommandError, OSError):
            return None
        shown = _live_text_editors(state)
        missing = [uri for uri in saved if uri not in shown]
        if shown != last:
            last, since = shown, time.monotonic()
        return (state, missing) if not missing or time.monotonic() - since >= NATIVE_EDITOR_SETTLE else None

    answer = desk.wait(settled, steps.COMPANION_SECONDS)
    if answer and answer[1]:
        desk.check()
        try:
            _request(window["endpoint"], "restore-editors", timeout=8,
                     payload={**_project_request(answer[0], window["instance"]), "editors": answer[1]})
        except (CommandError, OSError):
            pass  # the window is open; it is moved all the same


def _drop_marker(window: dict, marker: str, file: Path) -> None:
    try:
        state = _request(window["endpoint"], "state")
        _request(window["endpoint"], "drop-launch-marker", marker,
                 payload=_project_request(state, window["instance"]))
        file.unlink()
    except (CommandError, OSError, KeyError):
        pass  # a leftover tab on an empty file does no harm


def _label(item: dict) -> str:
    if item["kind"] == "folder":
        name = item["folders"][0]["name"]
    elif item["kind"] == "workspace":
        name = Path(unquote(urlsplit(item["workspace_file"]).path)).stem
    else:
        name = "untitled workspace" if item["kind"] == "untitled" else "empty window"
    return f"{PRODUCT_LABELS[item.get('product', 'code')]} {name}"


def _open(item: dict, saved: list[dict], label: str, desk: steps.Desktop) -> int:
    live = desk.once("vscode.live", _LiveWindows)
    if window := _take(desk, live, item):
        return window["shell"]["id"]
    _verify_profile(item)
    for folder in item["folders"]:
        _check_resource(folder["uri"], folder=True)
    if item["kind"] == "workspace":
        _check_resource(item["workspace_file"], folder=False)
    _check_product_scope(item, [{"product": state.get("product") or "code", "user_data_dir": state["user_data_dir"]}
                                for state in _states(time.monotonic() + 5, busy=[], tolerant=True)
                                if isinstance(state.get("user_data_dir"), str)])
    started = desk.once(("vscode", item.get("product", "code"), item["user_data_dir"]),
                        lambda: _start_editor(desk, item, saved))
    marker = file = None
    window = _take(desk, live, item)
    if window is None and started is not None and item["kind"] == "empty":
        # Its identity is its editors, which the just started editor may still be reopening.
        window = desk.wait(lambda: _take(desk, live, item), NATIVE_EDITOR_SETTLE)
    if window is None:
        if item["kind"] == "untitled" or (item["kind"] == "empty" and item.get("dirty_count")):
            raise steps.NotDone(f"{label} did not open: the editor did not bring back its unsaved content")
        # The editor shows a folder or workspace in one window only and would focus that one.
        if item["kind"] != "empty":
            ids = _look(desk, live, item)
            if other := desk.elsewhere(lambda native: native["id"] in ids):
                raise steps.NotDone(f"{label} is already open on {other}")
        if started is not item or item["kind"] == "empty":
            argv = _command(item)
            if item["kind"] == "empty":
                marker, file = _new_marker()
                argv += ["--file-uri", file.as_uri()]
            desk.check()
            launch_graphical_service(argv, "vscode-project")

        def appeared() -> int | None:
            nonlocal window
            window = _take(desk, live, item, marker)
            return window["shell"]["id"] if window else None

        desk.wait_window(appeared, label)
    _reopen_editors(desk, window, item)
    if marker:
        _drop_marker(window, marker, file)
    return window["shell"]["id"]


def rows(record: dict | None, *, workspace: str | None = None) -> list[steps.Row]:
    """The saved editor windows, each opened through its own row."""
    if record is None:
        return []
    validate_vscode(record)
    saved = record["windows"]
    result = []
    for index, item in enumerate(saved, 1):
        if workspace and item["placement"]["workspace_name"] != workspace:
            continue
        label = _label(item)
        result.append(steps.Row(f"vscode:{index}", label,
                                tuple(sorted(PRODUCT_ALIASES[item.get("product", "code")])), item["placement"],
                                partial(_open, item, saved, label)))
    return result
