from __future__ import annotations

import fcntl
import hashlib
import itertools
import json
import os
import re
import shutil
import socket
import time
import uuid
from copy import deepcopy
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from . import steps
from .browser_reconciliation import pair_windows
from .desktop import serialized_identification, capture_shell, desktop_topology_signature, workspace_names
from .util import atomic_json, launch_graphical_service, runtime_home


_serialized_identification = serialized_identification()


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
    "identify_window",
    "release_window_identification",
    "exact_capture_identity",
    "native_mutation_status",
}
CHROME_APP_IDS = ("google-chrome", "google-chrome.desktop")
COMPANION_ID = "gnccboicpdhhhpdcogeleiegokieocmn"
BROWSER_SETTLE_SECONDS = 2.0
NATIVE_WINDOW_TIMEOUT = 5.0
ACTIVE_TITLE_TIMEOUT = 1.5


def runtime_dir() -> Path:
    return runtime_home() / "workspace-state"


NATIVE_PAIR_LIMIT = 256
NATIVE_PAIR_FILE = "chrome-native-pairs.json"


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


def _remembered_native_pairs(*, epoch: str | None = None) -> dict[tuple[str, int], int]:
    """Chrome windows whose GNOME window was proven earlier in this login.

    With `epoch`, only the pairs proven in that GNOME Shell session.
    """
    scope = _login_scope()
    if scope is None:
        return {}
    return {(item["profile"], item["window"]): item["native"] for item in _read_native_pairs(scope)
            if epoch is None or item.get("epoch") == epoch}


def _remember_native_pairs(pairs: list[tuple[str, int, int]], *, epoch: str | None = None) -> None:
    """Record proven (profile, Chrome window id, native window id) pairs; best effort.

    A native ID is never reused within a shell session, so a pair stays true until
    the window closes. A newer pair replaces any older one naming the same Chrome
    or native window; the oldest entries beyond the limit are dropped. `epoch`
    names the GNOME Shell session that proved the pairs, when it is known.
    """
    scope = _login_scope()
    if scope is None or not pairs:
        return
    try:
        directory = runtime_dir()
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(directory / (NATIVE_PAIR_FILE + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            for attempt in range(20):
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if attempt == 19:
                        return
                    time.sleep(0.05)
            kept = _read_native_pairs(scope)
            for profile, window, native in pairs:
                kept = [item for item in kept if (item["profile"], item["window"]) != (profile, window)
                        and item["native"] != native]
                kept.append({"profile": profile, "window": window, "native": native,
                             **({"epoch": epoch} if isinstance(epoch, str) and epoch else {})})
            atomic_json(directory / NATIVE_PAIR_FILE, {"version": 1, **scope, "pairs": kept[-NATIVE_PAIR_LIMIT:]})
        finally:
            os.close(descriptor)
    except Exception:
        pass  # The memory is an aid; it never becomes a new failure.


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
    check_operation: bool = True,
) -> Any:
    from . import operations
    inherited = operations.current() if check_operation else None
    # Startup cancellation applies to its work/polling, not a later explicit
    # checkpoint's read-only observation and scoped identification cleanup.
    context = inherited if action in {"restore_window", "restore_status"} else None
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


def connected_profiles(*, strict_transport: bool = False) -> list[str]:
    profiles = []
    for path in _host_paths():
        try:
            result = _request_path(path, "ping", timeout=2)
            profile = str((result or {}).get("profile") or "Default")
            profiles.append(profile)
        except BrowserTransportUnavailable:
            if strict_transport:
                raise
        except BrowserUnavailable:
            continue
    return sorted(set(profiles))


def wait_for_quiescence(*, timeout: float = 10, release_expired: bool = False) -> None:
    """Observe work; the stopped-worker barrier may release expired owned markers."""
    deadline = time.monotonic() + timeout
    detail = "Chrome quiescence was not verified"
    cleanup_attempted: set[Path] = set()
    while time.monotonic() < deadline:
        paths = _host_paths()
        shell = capture_shell(timeout=min(1, max(.001, deadline - time.monotonic())))
        native_windows = _shell_browser_windows(shell, 'google-chrome')
        if not paths and shell.get('available') and not native_windows:
            return
        idle = bool(paths) and bool(shell.get('available'))
        window_count = 0
        for path in paths:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                idle = False
                break
            try:
                value = _request_path(path, 'ping', timeout=min(1, remaining))
                if not isinstance(value, dict) or 'native_mutation_status' not in value.get('capabilities', []):
                    raise BrowserUnavailable('Chrome companion lacks native mutation status; reload the companion')
                counts = [value.get(key) for key in ('active_mutations', 'active_identifications', 'window_count')]
                if any(type(count) is not int or count < 0 for count in counts):
                    raise BrowserUnavailable('Chrome companion returned invalid mutation status')
                window_count += counts[2]
                if counts[0] or counts[1]:
                    idle = False
                    detail = f"Chrome still has {counts[0]} native mutation(s) and {counts[1]} identification lease(s)"
                expired = value.get('expired_identifications')
                if (release_expired and counts[0] == 0 and type(expired) is int
                        and 0 < expired <= counts[1] and path not in cleanup_attempted
                        and 'identification_lease_lifecycle' in value.get('capabilities', [])):
                    # Cleanup validates ownership, expiry and the exact temporary
                    # URL in the companion. Never close a live or unknown marker,
                    # and never treat a cleanup response as placement/capture proof.
                    cleanup_attempted.add(path)
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        _request_path(path, 'release_expired_identifications', timeout=min(1, remaining))
            except BrowserUnavailable as error:
                idle, detail = False, str(error)
        if idle and window_count == len(native_windows):
            return
        if not shell.get('available'):
            detail = 'GNOME window state is unavailable during Chrome quiescence verification'
        elif not paths or (idle and window_count != len(native_windows)):
            detail = 'Not every native Chrome window has an observable companion'
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(.2, remaining))
    raise BrowserUnavailable(f'Chrome did not become quiescent: {detail}')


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


BOOTSTRAP_URL = re.compile(r"about:blank#wsctl-bootstrap-([0-9a-f]{32})"
                           r"|data:text/html,<title>wsctl-bootstrap-([0-9a-f]{32})</title>")


def bootstrap_url(token: str) -> str:
    """The page a restored window starts with; its title names the window at once."""
    return f"data:text/html,<title>wsctl-bootstrap-{token}</title>"


def is_bootstrap_url(url: object) -> bool:
    return isinstance(url, str) and BOOTSTRAP_URL.fullmatch(url) is not None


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


def _shell_browser_windows(shell: dict[str, Any], app_id: str) -> list[dict[str, Any]]:
    normalized = _normalized_app_id(app_id)
    return [
        window for window in shell.get("windows", [])
        if normalized in _shell_app_ids(window) or _looks_like_chrome(window)
    ]


def _release_window_identification(profile: str, identification: dict[str, Any]) -> None:
    if identification.get("strategy") == "active_title":
        return  # The title match created nothing in Chrome.
    result = request_browser(
        "release_window_identification",
        identification,
        profile=profile,
        timeout=2,
    )
    if not isinstance(result, dict) or result.get("released") is not True:
        reason = result.get("reason") if isinstance(result, dict) else None
        raise BrowserUnavailable(
            "Chrome window identification cleanup was not confirmed"
            + (f": {reason}" if reason else "")
        )


def _unique_active_title(profile: str, chrome_window_id: int, timeout: float) -> str | None:
    """Return the window's active title if no other window of its profile shows it."""
    try:
        summaries = request_browser("list_windows", profile=profile, timeout=min(2.0, timeout))
        titles = [(item.get("id"), str(item.get("active_title") or "").strip()) for item in summaries]
    except Exception:
        return None
    title = next((value for window_id, value in titles if window_id == chrome_window_id), "")
    if not title or any(window_id != chrome_window_id and value.casefold() == title.casefold()
                        for window_id, value in titles):
        return None
    return title


def _match_active_title(*, profile: str, chrome_window_id: int, app_id: str, timeout: float) -> int | None:
    """Find a normal window by its title alone; None means only a marker can tell.

    A marker tab makes Chrome activate its window, which can switch the workspace.
    """
    deadline = time.monotonic() + min(ACTIVE_TITLE_TIMEOUT, timeout)
    title = _unique_active_title(profile, chrome_window_id, timeout)
    if title is None:
        return None
    consecutive_id: int | None = None
    while time.monotonic() < deadline:
        try:
            titled = [
                (int(window["id"]), str(window.get("title") or ""))
                for window in _shell_browser_windows(capture_shell(), app_id)
            ]
        except Exception:
            return None
        matches = [native_id for native_id, shown in titled
                   if shown == title or shown.startswith(title + " - ")]
        native_id = matches[0] if len(matches) == 1 else None
        if native_id is not None and native_id == consecutive_id:
            return native_id if _unique_active_title(profile, chrome_window_id, timeout) == title else None
        consecutive_id = native_id
        time.sleep(0.05)
    return None


def _stable_window(app_id: str, matches: Callable[[list[dict]], list[dict]], timeout: float) -> int | None:
    """The GNOME window that two samples in a row name alone."""
    deadline = time.monotonic() + timeout
    consecutive_id: int | None = None
    while time.monotonic() < deadline:
        candidates = matches(_shell_browser_windows(capture_shell(), app_id))
        window_id = int(candidates[0]["id"]) if len(candidates) == 1 else None
        if window_id is not None and window_id == consecutive_id:
            return window_id
        consecutive_id = window_id
        time.sleep(0.05)
    return None


def _identify_native_window(
    *,
    profile: str,
    chrome_window_id: int,
    app_id: str,
    window_type: str = "normal",
    timeout: float = NATIVE_WINDOW_TIMEOUT,
) -> tuple[int, dict[str, Any]]:
    token = uuid.uuid4().hex
    if window_type == "popup":
        # A popup may hold a non-recoverable document, so it gets no marker tab:
        # only the focused one can be told by its title.
        summaries = request_browser("list_windows", profile=profile, timeout=2)
        summary = next((item for item in summaries if item.get("id") == chrome_window_id), None)
        if not summary or not summary.get("focused"):
            raise BrowserUnavailable("Inactive Chrome popup cannot be captured without changing desktop focus; checkpoint preserved")
        title = str(summary.get("active_title") or "").casefold()
        native_id = _stable_window(app_id, lambda windows: [
            window for window in windows
            if title and window.get("active") and title in str(window.get("title") or "").casefold()
        ], timeout)
        if native_id is None:
            raise BrowserUnavailable("focused Chrome popup did not map to one GNOME window")
        return native_id, {"window_id": chrome_window_id, "token": token, "strategy": "active_title"}

    native_id = _match_active_title(profile=profile, chrome_window_id=chrome_window_id,
                                    app_id=app_id, timeout=timeout)
    if native_id is not None:
        return native_id, {"window_id": chrome_window_id, "token": token,
                           "marker_tab_id": None, "strategy": "active_title"}

    # The caller owns this token before the RPC: Chrome may create its marker
    # even when the reply is lost. Never use an unvalidated reply for cleanup.
    identification = {"window_id": chrome_window_id, "token": token}
    matched = False
    try:
        response = request_browser("identify_window", identification, profile=profile, timeout=min(2.0, timeout))
        if (not isinstance(response, dict) or type(response.get("window_id")) is not int
                or response["window_id"] != chrome_window_id or response.get("token") != token):
            raise BrowserUnavailable("Chrome returned an invalid window identification")
        identification = response

        def marked(windows):
            found = [window for window in windows if token in str(window.get("title") or "")]
            return [window for window in found if window.get("active")] or found

        native_id = _stable_window(app_id, marked, timeout)
        if native_id is None:
            raise BrowserUnavailable("marked Chrome window did not map to one GNOME window")
        matched = True
        return native_id, identification
    finally:
        if not matched:
            try:
                _release_window_identification(profile, identification)
            except BrowserUnavailable:
                pass  # Identification still fails; the companion retains its lease.


@_serialized_identification
def _attach_desktop_placements(
    profiles: list[dict[str, Any]],
    shell: dict[str, Any],
    names: list[str],
    *, include_native_ids: bool = False,
) -> None:
    browser_windows = [
        (profile, window)
        for profile in profiles for window in profile.get("windows", [])
    ]
    configured_ids = {
        _normalized_app_id(str(profile.get("app_id") or "google-chrome"))
        for profile in profiles
    }
    shell_windows = [
        window for window in shell.get("windows", [])
        if _shell_app_ids(window).intersection(configured_ids) or _looks_like_chrome(window)
    ]
    matches: dict[int, dict[str, Any]] = {}
    proven: list[tuple[str, int, int]] = []
    used_shell: set[int] = set()
    native_by_id = {window.get("id"): window for window in shell_windows}
    for index, (profile, window) in enumerate(browser_windows):
        runtime_id = window.pop("runtime_window_id", None)
        if type(runtime_id) is not int:
            raise BrowserUnavailable("Chrome companion lacks exact capture identity; reload it before saving")
        identification = None
        try:
            native_id, identification = _identify_native_window(
                profile=str(profile.get("profile") or "Default"), chrome_window_id=runtime_id,
                app_id=str(profile.get("app_id") or "google-chrome"),
                window_type=str(window.get("type") or "normal"),
            )
            if native_id not in native_by_id or native_id in used_shell:
                raise BrowserUnavailable("Chrome capture identity changed or mapped multiple windows to one native window")
            matches[index] = native_by_id[native_id]
            if include_native_ids:
                window["_native_id"] = native_id
                window["_browser_window_id"] = runtime_id
            used_shell.add(native_id)
            proven.append((str(profile.get("profile") or "Default"), runtime_id, native_id))
        finally:
            if identification is not None:
                _release_window_identification(str(profile.get("profile") or "Default"), identification)

    if used_shell != set(native_by_id):
        raise BrowserUnavailable("Not every native Chrome window had an exact companion identity; checkpoint preserved")
    _remember_native_pairs(proven, epoch=shell.get("enable_epoch"))
    _apply_browser_placements(browser_windows, matches, names)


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
                 if isinstance(tab, dict) and tab.get("active")), "")


SIZE_TOLERANCE = 8


def _window_view(window: dict[str, Any], summary: dict[str, Any] | None = None) -> dict[str, Any]:
    """The signals a Chrome window offers without touching its tabs or focus."""
    summary = summary or {}
    bounds = summary.get("bounds") if isinstance(summary.get("bounds"), dict) else window.get("bounds")
    return {"title": _active_title(window),
            "state": summary.get("state", window.get("state")),
            "bounds": bounds if isinstance(bounds, dict) else {},
            "focused": summary.get("focused", window.get("focused"))}


def _state_agrees(view: dict[str, Any], native: dict[str, Any]) -> bool:
    return not isinstance(view["state"], str) or not native.get("state") or native["state"] == view["state"]


def _size_agrees(view: dict[str, Any], native: dict[str, Any]) -> bool:
    geometry, bounds = native.get("geometry") or {}, view["bounds"]
    values = (bounds.get("width"), bounds.get("height"), geometry.get("width"), geometry.get("height"))
    return all(type(value) in {int, float} and value > 0 for value in values) and all(
        abs(geometry[key] - bounds[key]) <= SIZE_TOLERANCE for key in ("width", "height"))


def _focus_agrees(view: dict[str, Any], native: dict[str, Any]) -> bool:
    return type(view["focused"]) is bool and bool(native.get("active")) == view["focused"]


# Cumulative signal sets, strongest first. A set decides only when every pair of
# the one complete pairing it leaves agrees with all of its signals.
SIGNAL_SETS = tuple(combination for count in (3, 2, 1) for combination in itertools.combinations(
    (_state_agrees, _size_agrees, _focus_agrees), count))


def _perfect_matching(candidates: list[list[dict[str, Any]]]) -> dict[int, Any] | None:
    """Augmenting-path pairing of every window with its own native window, or None."""
    owner: dict[Any, int] = {}

    def augment(index: int, seen: set[Any]) -> bool:
        for native in candidates[index]:
            key = native.get("id")
            if key not in seen:
                seen.add(key)
                if key not in owner or augment(owner[key], seen):
                    owner[key] = index
                    return True
        return False

    for index in range(len(candidates)):
        if not augment(index, set()):
            return None
    return {index: key for key, index in owner.items()}


def _possible_natives(candidates: list[list[dict[str, Any]]]) -> list[set[Any]] | None:
    """For each window, every native that some complete pairing gives it.

    An alternative edge belongs to a complete pairing exactly when it closes a
    cycle with the pairing found first, so strongly connected components decide
    it in polynomial time and no search limit can hide an alternative.
    """
    matching = _perfect_matching(candidates)
    if matching is None:
        return None
    holder = {key: index for index, key in matching.items()}
    graph = {index: {holder[native.get("id")] for native in natives
                     if native.get("id") != matching[index]} for index, natives in enumerate(candidates)}
    component: dict[int, int] = {}
    order: list[int] = []
    seen: set[int] = set()

    def finish(node: int) -> None:
        seen.add(node)
        for follower in graph[node]:
            if follower not in seen:
                finish(follower)
        order.append(node)

    for node in graph:
        if node not in seen:
            finish(node)
    reverse: dict[int, set[int]] = {node: set() for node in graph}
    for node, followers in graph.items():
        for follower in followers:
            reverse[follower].add(node)

    def collect(node: int, label: int) -> None:
        component[node] = label
        for before in reverse[node]:
            if before not in component:
                collect(before, label)

    for node in reversed(order):
        if node not in component:
            collect(node, node)
    return [{matching[index]} | {native.get("id") for native in natives
                                 if native.get("id") != matching[index]
                                 and component[index] == component[holder[native.get("id")]]}
            for index, natives in enumerate(candidates)]


def _placement_key(native: dict[str, Any]) -> tuple[Any, ...]:
    return (native.get("workspace"), native.get("monitor"), native.get("state"),
            json.dumps(native.get("geometry"), sort_keys=True))


class _Unresolved(set):
    """Indices of ambiguous windows; `options` names the native windows each could be."""

    def __init__(self):
        super().__init__()
        self.options: dict[int, list[dict[str, Any]]] = {}
        self.proven: dict[int, Any] = {}  # Windows only their title could pair, and with which native window.


def _title_matches(views: list[dict[str, Any]], shell_windows: list[dict[str, Any]],
                   remembered: dict[int, Any] | None = None, *,
                   exact_identity: bool = False) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """Map Chrome windows to native windows; windows that stay ambiguous are set aside.

    Chrome titles a window "<active tab title> - Google Chrome", possibly with
    a profile or media note before the suffix. The title is the hard
    constraint: a window is paired only with a native window it could be, and
    a native window can belong to one Chrome window. A window is decided when
    every complete pairing gives it the same native window (or natives with the
    same placement). Among windows that stay ambiguous, state, size and focus
    decide only when one signal set leaves a single complete pairing whose
    every pair agrees with it; a size that disagrees for everyone (for example
    by frame shadows) therefore decides nothing. The rest are returned
    unresolved, so no window receives another's placement and the others are
    still recorded. `remembered` maps a window to the native window an earlier
    exact identification proved for it; it narrows only a window the title left
    open, and only to a native window the title allows and while a complete
    pairing remains. `unresolved.proven` lists the windows the title alone pinned
    to one native window, whose identity is therefore worth remembering. A title that matches no window, or windows that cannot be
    paired one to one, fail the capture. For `exact_identity`, only a uniquely
    determined native window is accepted; placement equivalence and other
    signals cannot establish a native identity.
    """
    candidates = []
    for view in views:
        active = view["title"]
        titles = [(native, str(native.get("title") or "")) for native in shell_windows]
        exact = [native for native, title in titles if active and title == active + CHROME_TITLE_SUFFIX]
        noted = [native for native, title in titles if active and title.startswith(active + " - ")
                 and title.endswith(CHROME_TITLE_SUFFIX)]
        candidates.append(noted if exact_identity else exact or noted)
    if not all(candidates):
        raise BrowserUnavailable("Chrome window titles do not identify each window once; checkpoint preserved")
    if len(views) != len(shell_windows):
        raise BrowserUnavailable("Not every native Chrome window matched a companion window by title; checkpoint preserved")
    by_id = {native.get("id"): native for native in shell_windows}
    possible = _possible_natives(candidates)
    if possible is None:
        raise BrowserUnavailable("Not every native Chrome window matched a companion window by title; checkpoint preserved")

    def decided(options: set[Any]) -> bool:
        return len(options) == 1 or (not exact_identity and len({_placement_key(by_id[key]) for key in options}) == 1)

    proven = {index: next(iter(options)) for index, options in enumerate(possible) if len(options) == 1}
    pinned = {index: key for index, key in (remembered or {}).items()
              if index < len(possible) and not decided(possible[index])
              and any(native.get("id") == key for native in candidates[index])}
    if pinned:
        narrowed = [[native for native in natives if native.get("id") == pinned[index]] if index in pinned else natives
                    for index, natives in enumerate(candidates)]
        exact = _possible_natives(narrowed)
        if exact is not None:
            candidates, possible = narrowed, exact
    if not exact_identity and not all(decided(options) for options in possible):
        open_windows = [index for index, options in enumerate(possible) if not decided(options)]
        for signals in SIGNAL_SETS:
            narrowed = [[native for native in natives if all(agrees(views[index], native) for agrees in signals)]
                        if index in open_windows else natives for index, natives in enumerate(candidates)]
            exact = _possible_natives(narrowed) if all(narrowed) else None
            if exact is not None and all(decided(options) for options in exact):
                candidates, possible = narrowed, exact
                break
    pairing = _perfect_matching(candidates)
    matches: dict[int, dict[str, Any]] = {}
    unresolved = _Unresolved()
    unresolved.proven = proven
    for index, options in enumerate(possible):
        if decided(options):
            matches[index] = by_id[pairing[index]]
        else:
            unresolved.add(index)
            unresolved.options[index] = [by_id[key] for key in sorted(options, key=str)]
    return matches, unresolved


def _passive_inventory(profiles: list[dict[str, Any]], shell: dict[str, Any]) -> tuple:
    """Record the complete Chrome inventory without depending on focus."""
    if (not shell.get("available") or not shell.get("enable_epoch")
            or not isinstance(shell.get("windows"), list)):
        raise BrowserUnavailable("GNOME window inventory unavailable; checkpoint preserved")
    windows = _chrome_shell_windows(profiles, shell)
    identities = {window.get("id"): window for window in windows}
    if len(identities) != len(windows) or any(
            type(wid) is not int or wid <= 0 or type(window.get("pid")) is not int or window["pid"] <= 0
            for wid, window in identities.items()):
        raise BrowserUnavailable("GNOME Chrome window identities are incomplete; checkpoint preserved")
    return (shell["enable_epoch"], desktop_topology_signature(shell),
            {wid: (window["pid"], window.get("title"), _placement_fields(window, []))
             for wid, window in identities.items()})


def _attach_title_placements(profiles: list[dict[str, Any]], names: list[str], *,
                             include_native_ids: bool = False, shell: dict[str, Any] | None = None) -> None:
    """Read placement without markers, focus or tab changes.

    Two compositor samples around a fresh companion window list must give the
    same mapping, so a title that changes during the capture fails it. A window
    that identical-looking siblings make ambiguous keeps its tabs and carries
    `placement_ambiguous` instead of a guessed placement.
    """
    browser_windows = [
        (profile, window)
        for profile in profiles for window in profile.get("windows", [])
    ]
    chrome_windows = [window for _profile, window in browser_windows]
    # Both samples share one memory, so their consistency check still holds.
    names_by_index = [(str(profile.get("profile") or "Default"), window.get("runtime_window_id"))
                      for profile, window in browser_windows]
    if include_native_ids:
        profile_names = {str(profile.get("profile") or "Default") for profile in profiles}
        if (len(profile_names) != len(profiles) or len(set(names_by_index)) != len(names_by_index)
                or any(type(wid) is not int or wid <= 0 for _, wid in names_by_index)):
            raise BrowserUnavailable("Chrome companion identities are incomplete; checkpoint preserved")
    first_shell = capture_shell()
    # A lifecycle checkpoint needs native identity proven in the current
    # compositor epoch: placement signals cannot establish it, and only pairs
    # that a unique title or a marker proved in this Shell session may.
    epoch = first_shell.get("enable_epoch") if include_native_ids else None
    memory = (_remembered_native_pairs(epoch=epoch) if isinstance(epoch, str) and epoch else {}) \
        if include_native_ids else _remembered_native_pairs()
    remembered = {index: memory[key] for index, key in enumerate(names_by_index) if key in memory}
    if include_native_ids:
        inventory = _passive_inventory(profiles, first_shell)
        if shell is not None and inventory != _passive_inventory(profiles, shell):
            raise BrowserUnavailable("Chrome windows changed while matching titles; checkpoint preserved")
    first = _title_matches([_window_view(window) for window in chrome_windows],
                           _chrome_shell_windows(profiles, first_shell), remembered, exact_identity=include_native_ids)
    summaries_by_id: dict[tuple[str, Any], dict[str, Any]] = {}
    for profile in profiles:
        name = str(profile.get("profile") or "Default")
        summaries = request_browser("list_windows", {}, profile=name, timeout=2)
        current = {item.get("id"): item for item in summaries if isinstance(item, dict)} \
            if isinstance(summaries, list) else {}
        if include_native_ids and (not isinstance(summaries, list) or len(current) != len(summaries)
                or set(current) != {window["runtime_window_id"] for window in profile.get("windows", [])}):
            raise BrowserUnavailable("Chrome windows changed while matching titles; checkpoint preserved")
        if any(str((current.get(window.get("runtime_window_id")) or {}).get("active_title") or "")
               != _active_title(window) for window in profile.get("windows", [])):
            raise BrowserUnavailable("Chrome windows changed while matching titles; checkpoint preserved")
        summaries_by_id.update({(name, key): value for key, value in current.items()})
    views = [_window_view(window, summaries_by_id.get(
                (str(profile.get("profile") or "Default"), window.get("runtime_window_id"))))
             for profile, window in browser_windows]
    second_shell = capture_shell()
    if include_native_ids and inventory != _passive_inventory(profiles, second_shell):
        raise BrowserUnavailable("Chrome windows changed while matching titles; checkpoint preserved")
    second = _title_matches(views, _chrome_shell_windows(profiles, second_shell), remembered,
                            exact_identity=include_native_ids)
    if ({index: native.get("id") for index, native in first[0].items()} !=
            {index: native.get("id") for index, native in second[0].items()}
            or first[1] != second[1]):
        raise BrowserUnavailable("Chrome windows changed while matching titles; checkpoint preserved")
    _remember_native_pairs([(*names_by_index[index], native) for index, native in second[1].proven.items()
                            if type(names_by_index[index][1]) is int and type(native) is int],
                           epoch=second_shell.get("enable_epoch"))
    for index, window in enumerate(chrome_windows):
        runtime_id = window.pop("runtime_window_id", None)
        if include_native_ids and index in second[0]:
            window["_native_id"] = second[0][index]["id"]
            window["_browser_window_id"] = runtime_id
    _apply_browser_placements(browser_windows, second[0], names, second[1].options)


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


def _apply_browser_placements(browser_windows, matches: dict[int, dict[str, Any]], names: list[str],
                              options: dict[int, list[dict[str, Any]]] | None = None) -> None:
    for index, (profile, window) in enumerate(browser_windows):
        window.setdefault("app_id", profile.get("app_id") or "google-chrome")
        placement = matches.get(index)
        if placement is None:
            # Never borrow a sibling's placement for a window that cannot be told apart.
            for key in ("workspace_index", "workspace", "monitor", "monitor_intent", "geometry"):
                window.pop(key, None)
            window["placement_ambiguous"] = True
            # Transient: the native windows it could be, for the carry of a known placement.
            window["_placement_options"] = [
                {"native_id": native.get("id"), "fields": _placement_fields(native, names, window.get("state", "normal"))}
                for native in (options or {}).get(index, ())]
            continue
        window.pop("placement_ambiguous", None)
        fields = _placement_fields(placement, names, window.get("state", "normal"))
        window.pop("monitor_intent", None)
        window.update(fields)


def capture_browser(
    *,
    shell: dict[str, Any] | None = None,
    names: list[str] | None = None,
    by_title: bool = False,
    include_native_ids: bool = False,
) -> dict[str, Any]:
    """Capture Chrome windows with their desktop placement.

    `by_title` identifies windows by title only, for periodic checkpoints that
    must not touch the user's windows. With `include_native_ids`, only unique
    title pairings from an unchanged native inventory receive exact identities.
    """
    profiles: list[dict[str, Any]] = []
    errors = []
    for path in _host_paths():
        try:
            captured = _request_path(path, "capture")
            if isinstance(captured, dict):
                profiles.append(captured)
        except BrowserUnavailable as error:
            errors.append(str(error))
    if names is None:
        names = workspace_names()
    if by_title:
        _attach_title_placements(profiles, names,
                                 **({"include_native_ids": True, "shell": shell} if include_native_ids else {}))
    else:
        _attach_desktop_placements(profiles, shell if shell is not None else capture_shell(), names,
                                   **({"include_native_ids": True} if include_native_ids else {}))
    return {
        "available": bool(profiles),
        "profiles": sorted(profiles, key=lambda item: str(item.get("profile", ""))),
        "errors": errors,
    }


def _workspace_marker(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def prepare_workspace_window(profile: str, window: dict, restore_token: str) -> dict:
    result = request_browser("prepare_workspace_window", {
        "window_id": window["_browser_window_id"], "window": window,
        "marker": _workspace_marker(restore_token),
    }, profile=profile)
    if not isinstance(result, dict) or result.get("prepared") is not True:
        raise BrowserUnavailable("Chrome could not mark the exact window for native session restore")
    return result


def cancel_workspace_window(profile: str, restore_token: str) -> None:
    result = request_browser("cancel_workspace_window", {"marker": _workspace_marker(restore_token)}, profile=profile)
    if not isinstance(result, dict) or result.get("cancelled") is not True:
        raise BrowserUnavailable("Chrome could not clear the workspace marker")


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
    name = str(profile.get("profile") or "Default")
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

    def ready() -> bool | None:
        if name not in connected_profiles():
            return None
        try:
            info = request_browser("ping", profile=name, timeout=2)
        except BrowserUnavailable:
            return None
        if info.get("activation_pending"):
            return None
        if (int(info.get("protocol_version") or 0) < BROWSER_PROTOCOL_VERSION
                or not BROWSER_REQUIRED_CAPABILITIES.issubset(info.get("capabilities", ()))):
            raise steps.NotDone("the Chrome companion needs a reload")
        return True

    if desk.wait(ready, steps.COMPANION_SECONDS) is None:
        raise steps.NotDone("Chrome did not connect")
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
    """One call of `rows`: the saved windows and which of them a profile already shows."""

    def __init__(self, chrome: dict[str, Any], workspace: str | None, replay: Collection[str]):
        self.replay = frozenset(replay)
        self.windows = dict(enumerate(browser_windows(chrome), 1))
        self.selected = [
            number for number, (_profile, window) in self.windows.items()
            if workspace is None or str(window.get("workspace") or "").casefold() == workspace.casefold()
        ]

    def pairs(self, name: str, started: _Started, desk: steps.Desktop) -> dict[int, int]:
        claimed: set[int] = desk.once(("chrome-claimed", name), set)

        def pair() -> dict[int, int]:
            saved = {number: window for number, (profile, window) in self.windows.items()
                     if str(profile.get("profile") or "Default") == name}
            with desk.turn(("chrome-claimed", name)):
                found = pair_windows(saved, [item for item in started.windows if item["id"] not in claimed])
                claimed.update(found.values())
            # Every wanted window is open already: the one Chrome was started with goes.
            if started.spare and all(number in found for number in self.selected if number in saved):
                _finish_window(name, started.spare.pop())
            return found
        return desk.once(("chrome-pairs", self, name), pair)

    def open(self, number: int, desk: steps.Desktop) -> int:
        profile, window = self.windows[number]
        name = str(profile.get("profile") or "Default")
        label = _label(window)
        try:
            started = desk.once(("chrome", name), lambda: _start_profile(profile, name in self.replay, desk))
            chrome_id = self.pairs(name, started, desk).get(number)
            if chrome_id is not None and (window_id := _take_open(name, chrome_id, label, desk)) is not None:
                return window_id
            return _reopen(name, window, started, label, desk)
        except steps.NotDone as error:
            if str(error).startswith(label):
                raise
            raise steps.NotDone(f"{label} did not open: {error}") from error
        except BrowserUnavailable as error:
            raise steps.NotDone(f"{label} did not open: {error}") from error


def _take_open(profile: str, chrome_id: int, label: str, desk: steps.Desktop) -> int | None:
    """The GNOME window of an open Chrome window, by its title; None when it shows on another workspace."""
    remembered = _remembered_native_pairs().get((profile, chrome_id))

    def find() -> tuple[int | None] | None:
        if remembered is not None and desk.take(lambda item: item["id"] == remembered) is not None:
            return (remembered,)
        summaries = request_browser("list_windows", profile=profile, timeout=2)
        title = next((str(item.get("active_title") or "") for item in summaries if item.get("id") == chrome_id), "")
        if (window_id := desk.take(lambda item: _shows_title(item, title))) is not None:
            return (window_id,)
        return (None,) if desk.elsewhere(lambda item: _shows_title(item, title)) else None

    found = desk.wait(find, steps.WINDOW_SECONDS)
    if found is None:
        raise steps.NotDone(f"{label} is open but was not recognized")
    return found[0]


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
    if window.get("incognito") or kind not in _RESTORABLE_TYPES or not window.get("tabs"):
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
        _remember_native_pairs([(profile, chrome_id, window_id)])
    return window_id


def rows(browser_state: dict[str, Any] | None, *, workspace: str | None = None,
         last_session: Collection[str] = ()) -> list[steps.Row]:
    """The saved Chrome windows. `last_session` names profiles that start with Chrome's own session."""
    restore = _Restore(browser_state or {}, workspace, last_session)
    return [steps.Row(f"chrome:{number}", _label(restore.windows[number][1]), _app_ids(*restore.windows[number]),
                      browser_window_placement(restore.windows[number][1]), partial(restore.open, number))
            for number in restore.selected]
