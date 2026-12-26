from __future__ import annotations

import hashlib
import json
import shutil
import socket
import threading
import time
import uuid
from copy import deepcopy
from collections.abc import Collection
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from . import steps
from .browser_reconciliation import pair_windows
from .desktop import capture_shell, workspace_names
from .util import atomic_json, launch_graphical_service, runtime_home


class BrowserUnavailable(RuntimeError):
    pass


class BrowserTransportUnavailable(BrowserUnavailable):
    """A native-host transport failed without an authoritative response."""


class BrowserHostStalled(BrowserTransportUnavailable):
    """The native host spent the whole request deadline or closed without answering.

    Unlike an instant connect error, this cost real time; a caller may stop
    asking the same host.
    """


class _DeadlineExceeded(TimeoutError):
    pass


SUPPORTED_BROWSER_COMMANDS = {
    "google-chrome": "google-chrome",
}
BROWSER_PROTOCOL_VERSION = 3
BROWSER_REQUIRED_CAPABILITIES = {
    "list_windows",
    "restore_window",
    "finish_window",
    "exact_capture_identity",
}
CHROME_APP_IDS = ("google-chrome", "google-chrome.desktop")
COMPANION_ID = "gnccboicpdhhhpdcogeleiegokieocmn"
BROWSER_SETTLE_SECONDS = 2.0
CAPTURE_SECONDS = 6.0  # Less than a save waits for a whole app, so one silent profile hides no other.


def runtime_dir() -> Path:
    return runtime_home() / "workspace-state"


NATIVE_PAIR_FILE = "chrome-native-pairs.json"
_pairs_lock = threading.Lock()


def _login_scope() -> dict[str, str] | None:
    """The boot and login the memory of window pairs belongs to.

    A session id can repeat at the next login of the same boot while the runtime
    directory stays, and native and Chrome window IDs then start over. Only the
    published login key tells those logins apart, so without it nothing is
    remembered.
    """
    try:
        from . import cli  # Lazy: cli imports this module.
        from .startup import login_key_file
        generation, boot, key = cli._login_generation_file(), cli._boot_id(), login_key_file(runtime_dir())
    except Exception:
        return None
    if not generation or not key or boot == "current-boot":
        return None
    return {"boot_id": boot, "login_generation": generation, "login_key": key}


def _read_native_pairs(scope: dict[str, str]) -> list[dict[str, Any]]:
    try:
        document = json.loads((runtime_dir() / NATIVE_PAIR_FILE).read_text())
    except (OSError, ValueError):
        return []
    if (not isinstance(document, dict) or document.get("version") != 1
            or any(document.get(key) != value for key, value in scope.items())
            or not isinstance(document.get("pairs"), list)):
        return []
    return [item for item in document["pairs"]
            if isinstance(item, dict) and isinstance(item.get("profile"), str)
            and type(item.get("window")) is int and type(item.get("native")) is int]


def _remembered_native_pairs() -> dict[tuple[str, int], int]:
    """The GNOME window of each (profile, Chrome window) that a unique title once told in this login."""
    scope = _login_scope()
    return {} if scope is None else {
        (item["profile"], item["window"]): item["native"] for item in _read_native_pairs(scope)}


def _remember_native_pairs(told: dict[tuple[str, int], int], shown: Collection[int] | None = None) -> None:
    """Add these pairs, and forget the windows that are not among all `shown` ones.

    The memory helps with windows that look the same later, so nothing depends on writing it.
    """
    scope = _login_scope()
    if scope is None:
        return
    with _pairs_lock:
        pairs = {key: native for key, native in _remembered_native_pairs().items()
                 if native not in told.values() and (shown is None or native in shown)}
        try:
            runtime_dir().mkdir(parents=True, exist_ok=True)
            atomic_json(runtime_dir() / NATIVE_PAIR_FILE, {"version": 1, **scope, "pairs": [
                {"profile": profile, "window": window, "native": native}
                for (profile, window), native in {**pairs, **told}.items()]})
        except OSError:
            pass


def profile_socket_path(profile: str) -> Path:
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:16]
    return runtime_dir() / f"chrome-{digest}.sock"


def _host_paths() -> list[Path]:
    directory = runtime_dir()
    if not directory.is_dir():
        return []
    return sorted(directory.glob("chrome-*.sock"))


def _request_path(
    path: Path,
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 60,
) -> Any:
    from . import operations
    # Cancelling a startup stops its work, not a read or the end of a window it began.
    context = operations.current() if action == "restore_window" else None
    if context is not None and context.mode == "startup":
        from .startup_control import check_abort
        check_abort(context)
    request = json.dumps({"action": action, "payload": payload or {}}, separators=(",", ":"))
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    deadline = time.monotonic() + timeout
    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise _DeadlineExceeded("native host request deadline exceeded")
        if context is not None and context.mode == "startup":
            check_abort(context)
        connection.settimeout(min(left, 0.25))
    try:
        remaining()
        connection.connect(str(path))
        remaining()
        connection.sendall(request.encode("utf-8") + b"\n")
        chunks = bytearray()
        while b"\n" not in chunks:
            remaining()
            try:
                chunk = connection.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) > 64 * 1024 * 1024:
                raise BrowserUnavailable("native host response is too large")
    except (OSError, TimeoutError) as error:
        kind = BrowserHostStalled if isinstance(error, _DeadlineExceeded) else BrowserTransportUnavailable
        raise kind(f"Chrome native host is unavailable: {error}") from error
    finally:
        connection.close()
    if not chunks:
        raise BrowserHostStalled("Chrome native host closed without a response")
    try:
        response = json.loads(bytes(chunks).split(b"\n", 1)[0])
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BrowserUnavailable("Chrome native host returned invalid JSON") from error
    if not response.get("ok"):
        raise BrowserUnavailable(str(response.get("error") or "Chrome extension request failed"))
    return response.get("result")


def request_browser(
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    profile: str,
    timeout: float = 60,
) -> Any:
    path = profile_socket_path(profile)
    if not path.exists():
        raise BrowserUnavailable(
            f"Chrome profile {profile!r} is not connected; open Chrome with the workspace-state extension enabled"
        )
    return _request_path(path, action, payload, timeout=timeout)


def connected_profiles() -> list[str]:
    profiles = []
    for path in _host_paths():
        try:
            result = _request_path(path, "ping", timeout=2)
            profile = str((result or {}).get("profile") or "Default")
            profiles.append(profile)
        except BrowserUnavailable:
            continue
    return sorted(set(profiles))


def browser_companion_info(profile: str, *, timeout: float = 10) -> dict[str, Any]:
    """Wait through a bounded extension reload before permitting restore work."""
    deadline = time.monotonic() + timeout
    detail = "Chrome companion did not become ready"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BrowserUnavailable(detail)
        try:
            result = request_browser("ping", profile=profile, timeout=min(2, remaining))
            result = result if isinstance(result, dict) else {}
            if result.get("activation_pending") is not True:
                return result
            detail = (f"Chrome companion for profile {profile!r} has activation pending; "
                      "finish current restoration and reload the companion before browser restore")
        except BrowserUnavailable as error:
            detail = str(error)
        time.sleep(min(.1, max(0, deadline - time.monotonic())))


def _browser_session_signature(windows: Any, profile: str) -> str:
    if not isinstance(windows, list) or any(
        not isinstance(window, dict) or not isinstance(window.get("id"), int)
        for window in windows
    ):
        raise BrowserUnavailable(f"Chrome returned an invalid window list for profile {profile!r}")
    # Loading flags, titles, focus and geometry change long after the session is back.
    identity = [{"id": window["id"], "tabs": window.get("tabs")}
                for window in sorted(windows, key=lambda window: window["id"])]
    return json.dumps(identity, sort_keys=True, separators=(",", ":"))


BOOTSTRAP = "data:text/html,<title>wsctl-bootstrap-"


def bootstrap_url(token: str) -> str:
    """The page a restored window starts with; its title names the window at once."""
    return f"{BOOTSTRAP}{token}</title>"


def _normalized_app_id(value: str) -> str:
    result = value.casefold().strip()
    return result.removesuffix(".desktop")


def _shell_app_ids(window: dict[str, Any]) -> set[str]:
    result = {
        _normalized_app_id(str(window.get(key) or ""))
        for key in ("app_id", "wm_class", "wm_class_instance", "sandboxed_app_id")
        if window.get(key)
    }
    result.update(
        _normalized_app_id(str(value))
        for value in window.get("app_ids", [])
        if value
    )
    return result


def _looks_like_chrome(window: dict[str, Any]) -> bool:
    return any(
        "chrome" in value or "chromium" in value
        for value in _shell_app_ids(window)
    )


CHROME_TITLE_SUFFIX = " - Google Chrome"


def _chrome_shell_windows(profiles: list[dict[str, Any]], shell: dict[str, Any]) -> list[dict[str, Any]]:
    configured_ids = {
        _normalized_app_id(str(profile.get("app_id") or "google-chrome"))
        for profile in profiles
    }
    return [
        window for window in shell.get("windows", [])
        if _shell_app_ids(window).intersection(configured_ids) or _looks_like_chrome(window)
    ]


def _active_title(window: dict[str, Any]) -> str:
    return next((str(tab.get("title") or "") for tab in window.get("tabs", [])
                 if isinstance(tab, dict) and tab.get("active")), str(window.get("active_title") or ""))


def _native_windows(windows: dict[tuple[str, int], dict[str, Any]],
                    natives: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
    """The GNOME window of each Chrome window, found once and without touching a window.

    A title that only one window shows tells it. Windows that look the same go
    by what their titles told earlier in this login, then in the order in which
    they opened: Chrome and GNOME both number their windows that way. The rest,
    whose titles just changed, also go in order, if none is missing.
    """
    rest = dict(sorted(windows.items(), key=lambda item: item[0][1]))
    free = {native["id"]: native for native in sorted(natives, key=lambda native: native["id"])}
    pairs: dict[tuple[str, int], dict[str, Any]] = {}

    def pair(keys: list[tuple[str, int]], shown: list[int]) -> None:
        for key, native_id in zip(keys, shown):
            pairs[key] = free.pop(native_id)
            del rest[key]

    def by_title(at_most: int) -> None:
        # The longest first: "Inbox" also begins the title "Inbox - Mail".
        for title in sorted({_active_title(window) for window in rest.values()}, key=len, reverse=True):
            keys = [key for key, window in rest.items() if _active_title(window) == title]
            shown = [native_id for native_id, native in free.items() if _shows_title(native, title)]
            if len(keys) == len(shown) <= at_most:
                pair(keys, shown)

    known = _remembered_native_pairs()
    by_title(1)
    _remember_native_pairs({key: native["id"] for key, native in pairs.items()}, {native["id"] for native in natives})
    for key in [key for key in rest if known.get(key) in free]:
        pair([key], [known[key]])
    by_title(len(free))
    for popup in (False, True):
        keys = [key for key, window in rest.items() if (window.get("type") == "popup") == popup]
        shown = [native_id for native_id, native in free.items()
                 if str(native.get("title") or "").endswith(CHROME_TITLE_SUFFIX) != popup]
        if len(keys) == len(shown):
            pair(keys, shown)
    return pairs


def _placement_fields(placement: dict[str, Any], names: list[str], state: str = "normal") -> dict[str, Any]:
    """The recipe fields one native window's placement gives a Chrome window."""
    workspace_index = int(placement.get("workspace", 0))
    monitor_identity = dict(placement.get("monitor_identity") or {})
    monitor_identity.update({
        "index": int(placement.get("monitor", 0)),
        "geometry": placement.get("monitor_geometry"),
    })
    fields = {
        "workspace_index": workspace_index,
        "workspace": names[workspace_index] if 0 <= workspace_index < len(names) else str(workspace_index),
        "monitor": monitor_identity,
        "geometry": placement.get("geometry"),
        "state": placement.get("state", state),
    }
    intent = placement.get("monitor_intent")
    if isinstance(intent, dict) and intent:
        fields["monitor_intent"] = deepcopy(intent)
    return fields


def capture_browser(*, shell: dict[str, Any] | None = None, names: list[str] | None = None,
                    include_native_ids: bool = False) -> dict[str, Any]:
    """Read the windows of every connected Chrome profile once, with their place on the desktop.

    GNOME tells the place; `errors` counts the windows that it does not show. A
    marker tab that wsctl opened is left out, and so is a window without another tab.
    """
    profiles: list[dict[str, Any]] = []
    errors = []
    jobs = {path: partial(_request_path, path, "capture", timeout=CAPTURE_SECONDS) for path in _host_paths()}
    for _path, captured, error in steps.side_by_side(jobs, lambda: None):
        if isinstance(captured, dict):
            profiles.append(captured)
        elif error is not None:
            errors.append(str(error))
    profiles.sort(key=lambda profile: str(profile.get("profile", "")))
    shell = capture_shell() if shell is None else shell
    names = workspace_names() if names is None else names
    natives = _native_windows({(str(profile.get("profile") or "Default"), window["runtime_window_id"]): window
                               for profile in profiles for window in profile["windows"]},
                              _chrome_shell_windows(profiles, shell))
    unknown = 0
    for profile in profiles:
        windows = []
        for window in profile["windows"]:
            native = natives.get((str(profile.get("profile") or "Default"), window.pop("runtime_window_id")))
            window["tabs"] = [tab for tab in window["tabs"] if not str(tab.get("url") or "").startswith(BOOTSTRAP)]
            if not window["tabs"]:
                continue
            if native is None:
                unknown += 1
                continue
            window.setdefault("app_id", profile.get("app_id") or "google-chrome")
            window.update(_placement_fields(native, names, window.get("state", "normal")))
            if include_native_ids:
                window["_native_id"] = native["id"]
            windows.append(window)
        profile["windows"] = windows
    if unknown:
        errors.append(f"{unknown} window(s) could not be found on the desktop")
    return {"available": bool(profiles), "profiles": profiles, "errors": errors}


def browser_window_placement(window: dict[str, Any]) -> dict[str, Any] | None:
    if window.get("workspace_index") is None or window.get("monitor") is None:
        return None
    monitor = window["monitor"]
    identity = {
        key: monitor[key]
        for key in (
            "connector", "edid_hash", "edid_checksum", "vendor", "product", "serial",
        )
        if monitor.get(key)
    }
    placement = {
        "workspace": int(window["workspace_index"]),
        "workspace_name": window.get("workspace"),
        "monitor": int(monitor.get("index", 0)),
        "monitor_identity": identity,
        "monitor_geometry": monitor.get("geometry"),
        "geometry": window.get("geometry"),
        "state": window.get("state", "normal"),
    }
    intent = window.get("monitor_intent")
    if isinstance(intent, dict) and intent:
        placement["monitor_intent"] = deepcopy(intent)
    return placement


def browser_windows(chrome: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [
        (profile, window)
        for profile in chrome.get("profiles", [])
        for window in profile.get("windows", [])
    ]


_RESTORABLE_TYPES = {"normal", "popup"}
Saved = tuple[dict[str, Any], dict[str, Any]]  # A saved window after the profile that it belongs to.


def _name(profile: dict[str, Any]) -> str:
    return str(profile.get("profile") or "Default")


def _reopens(window: dict[str, Any]) -> bool:
    return not window.get("incognito") and (window.get("type") or "normal") in _RESTORABLE_TYPES and bool(window.get("tabs"))


def _label(window: dict[str, Any]) -> str:
    title = _active_title(window).strip()
    return f'Chrome window "{title[:60]}"' if title else "Chrome window"


def _app_ids(profile: dict[str, Any], window: dict[str, Any]) -> tuple[str, ...]:
    if window.get("type") != "popup":
        return CHROME_APP_IDS
    # A popup that the companion opens has an identity of its own, not Chrome's.
    directory = str(profile.get("profile_directory") or "Default").replace(" ", "_")
    return (*CHROME_APP_IDS, f"chrome-{COMPANION_ID}-{directory}".casefold())


def _shows_title(window: dict[str, Any], title: str) -> bool:
    shown = str(window.get("title") or "")
    # A popup's title has no suffix.
    return bool(title) and _looks_like_chrome(window) and (
        shown in (title, title + CHROME_TITLE_SUFFIX)
        or (shown.startswith(title + " - ") and shown.endswith(CHROME_TITLE_SUFFIX)))


@dataclass
class _Started:
    """A connected profile: what it had open, and the window wsctl started it with."""
    windows: list[dict[str, Any]]
    spare: list[str]  # The token of that window until a saved one takes it.


def _start_profile(profile: dict[str, Any], replay: bool, desk: steps.Desktop) -> _Started:
    name = _name(profile)
    started = None
    if name not in connected_profiles():
        app_id = _normalized_app_id(str(profile.get("app_id") or "google-chrome"))
        command_name = SUPPORTED_BROWSER_COMMANDS.get(app_id)
        command = shutil.which(command_name) if command_name else None
        if command is None:
            raise steps.NotDone("Chrome is not installed")
        directory = str(profile.get("profile_directory") or ("Default" if name == "Default" else ""))
        if not directory:
            raise steps.NotDone("the directory of its Chrome profile was not saved")
        started = uuid.uuid4().hex
        desk.check()
        # A closed Chrome without a window exits at once, so it starts with one:
        # its own session, or the marker page that the first saved window takes.
        launch_graphical_service([
            command, f"--profile-directory={directory}", "--hide-crash-restore-bubble",
            *(["--restore-last-session"] if replay else ["--new-window", bootstrap_url(started)]),
        ], f"chrome-{directory}")

    pending = False

    def ready() -> bool | None:
        nonlocal pending
        if name not in connected_profiles():
            return None
        try:
            info = request_browser("ping", profile=name, timeout=2)
        except BrowserUnavailable:
            return None
        if pending := bool(info.get("activation_pending")):
            return None
        if (int(info.get("protocol_version") or 0) < BROWSER_PROTOCOL_VERSION
                or not BROWSER_REQUIRED_CAPABILITIES.issubset(info.get("capabilities", ()))):
            raise steps.NotDone("the Chrome companion needs a reload")
        return True

    if desk.wait(ready, steps.COMPANION_SECONDS) is None:
        raise steps.NotDone("the Chrome companion needs a reload" if pending else "Chrome did not connect")
    windows: list[dict[str, Any]] = []
    signature, since = None, 0.0

    def listed() -> bool | None:
        nonlocal windows, signature, since
        windows = request_browser("list_windows", profile=name, timeout=steps.COMPANION_SECONDS)
        if started is None:
            return True
        # Chrome brings its own windows back after the companion has connected.
        current = _browser_session_signature(windows, name)
        if current != signature:
            signature, since = current, time.monotonic()
        return True if time.monotonic() - since >= BROWSER_SETTLE_SECONDS else None

    desk.wait(listed, steps.COMPANION_SECONDS)
    return _Started(windows, [] if started is None or replay else [started])


class _Restore:
    """The saved windows of a procedure and which of them a profile already shows."""

    def __init__(self, saved: Collection[Saved], wanted: Collection[Saved], replay: Collection[str]):
        self.saved, self.wanted, self.replay = saved, wanted, frozenset(replay)

    def pairs(self, name: str, started: _Started, desk: steps.Desktop) -> dict[int, int]:
        """The open Chrome window of each saved one, told once for all workspaces: the closest get each other."""
        return desk.once(("chrome-pairs", name), lambda: pair_windows(
            {id(window): window for profile, window in self.saved if _name(profile) == name}, started.windows))

    def open(self, profile: dict[str, Any], window: dict[str, Any], desk: steps.Desktop) -> int:
        name, label = _name(profile), _label(window)
        try:
            started = desk.once(("chrome", name), lambda: _start_profile(profile, name in self.replay, desk))
            pairs = self.pairs(name, started, desk)
            window_id = None
            if id(window) in pairs:
                window_id = _take_open(name, pairs[id(window)], label, desk)
            if window_id is None:
                window_id = _reopen(name, window, started, label, desk)
        except steps.NotDone as error:
            if str(error).startswith(label):
                raise
            raise steps.NotDone(f"{label} did not open: {error}") from error
        except BrowserUnavailable as error:
            raise steps.NotDone(f"{label} did not open: {error}") from error
        # The window Chrome was started with goes when no saved one is left to take it.
        if started.spare and all(id(other) in pairs for owner, other in self.wanted
                                 if _name(owner) == name and _reopens(other) and other.get("type") != "popup"):
            _finish_window(name, started.spare.pop())
        return window_id


def _shown(desk: steps.Desktop) -> dict[tuple[str, int], dict[str, Any]]:
    """The GNOME window of every open Chrome window that has one by now."""
    with desk.turn("chrome-shown"):
        windows = {}
        for name in connected_profiles():
            try:
                windows.update({(name, item["id"]): item
                                for item in request_browser("list_windows", profile=name, timeout=2)})
            except BrowserUnavailable:
                pass  # Busy; it is asked again until the limit.
        return _native_windows(windows, _chrome_shell_windows([], desk.shell()))


def _take_open(profile: str, chrome_id: int, label: str, desk: steps.Desktop) -> int | None:
    """The GNOME window of an open Chrome window; None when another workspace has it."""
    native = desk.wait(lambda: _shown(desk).get((profile, chrome_id)), steps.WINDOW_SECONDS)
    if native is None:
        raise steps.NotDone(f"{label} is open but was not recognized")
    taken = desk.elsewhere(lambda item: item["id"] == native["id"]) or not desk.claim(native["id"])
    return None if taken else native["id"]


def _finish_window(profile: str, token: str, window: dict[str, Any] | None = None) -> None:
    tabs = (window or {}).get("tabs") or []
    payload: dict[str, Any] = {"token": token, "active_index": next(
        (index for index, tab in enumerate(tabs) if tab.get("active")), 0)}
    if window and window.get("type") == "popup":
        payload["url"] = tabs[0]["url"]
    try:
        request_browser("finish_window", payload, profile=profile, timeout=steps.COMPANION_SECONDS)
    except BrowserUnavailable:
        pass  # Unknown whether the marker tab went; the window is there.


def _reopen(profile: str, window: dict[str, Any], started: _Started, label: str, desk: steps.Desktop) -> int:
    kind = window.get("type") or "normal"
    if not _reopens(window):
        raise steps.NotDone(f"{label} cannot be reopened")
    token = None
    if kind == "normal":
        try:
            token = started.spare.pop()
        except IndexError:
            pass
    token = token or uuid.uuid4().hex
    marker = f"wsctl-bootstrap-{token}"
    desk.check()
    try:
        chrome_id = None
        try:
            answer = request_browser("restore_window", {"token": token, "window": window},
                                     profile=profile, timeout=steps.COMPANION_SECONDS)
            chrome_id = answer["window_id"]
        except BrowserHostStalled:
            pass  # No answer: the window title tells whether Chrome made it.

        def find() -> int | None:
            # Wherever GNOME or the mover holds it, only this window has the token.
            return next((item["id"] for item in desk.shell()["windows"]
                         if marker in str(item.get("title") or "") and desk.claim(item["id"])), None)

        window_id = desk.wait_window(find, label)
    finally:
        _finish_window(profile, token, window)
    if chrome_id is not None:
        _remember_native_pairs({(profile, chrome_id): window_id})
    return window_id


def rows(browser_state: dict[str, Any] | None, *, workspace: str | None = None,
         last_session: Collection[str] = (), together: Collection[Saved] = ()) -> list[steps.Row]:
    """The saved Chrome windows. `last_session` names profiles that start with Chrome's own session.

    `together` are the windows of all workspaces that the same procedure opens.
    """
    saved = dict(enumerate(browser_windows(browser_state or {}), 1))
    selected = {number: item for number, item in saved.items() if workspace is None
                or str(item[1].get("workspace") or "").casefold() == workspace.casefold()}
    restore = _Restore(together or saved.values(), together or selected.values(), last_session)
    return [steps.Row(f"chrome:{number}", _label(window), _app_ids(profile, window),
                      browser_window_placement(window), partial(restore.open, profile, window))
            for number, (profile, window) in selected.items()]
