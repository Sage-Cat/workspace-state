from __future__ import annotations

import fcntl
import hashlib
import itertools
import json
import os
import re
import shutil
import socket
import sys
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .desktop import (
    serialized_identification,
    cancel_expected_window,
    capture_shell,
    close_window,
    desktop_topology_signature,
    expect_window,
    expected_window_status,
    move_window_result,
    remap_monitor,
    remap_workspace,
    workspace_names,
    wait_for_scoped_handoff,
)
from .util import CommandError, atomic_json, environment_path, launch_graphical_service, runtime_home
from .provider_results import (EvidenceState, PhaseEvidence, ProviderItemResult, ProviderRestoreError, ADVISORY_PREFIX, placement_accepted,
                              native_handoff_token, placement_frame_matches)


_serialized_identification = serialized_identification()


class BrowserUnavailable(RuntimeError):
    pass


class BrowserProfileConnectionTimeout(BrowserUnavailable):
    """The selected profile was launched but did not connect before the deadline."""


class BrowserTransportUnavailable(BrowserUnavailable):
    """A native-host transport failed without an authoritative response."""


class BrowserHostStalled(BrowserTransportUnavailable):
    """The native host spent the whole request deadline or closed without answering.

    Unlike an instant connect error, this cost real time; a caller may stop
    asking the same host.
    """


class _DeadlineExceeded(TimeoutError):
    pass


class BrowserPlacementDeferred(BrowserUnavailable):
    """Native-host transport failed before any placement was submitted."""


class BrowserPlacementPending(BrowserUnavailable):
    """The compositor accepted placement but has not verified its outcome."""
    def __init__(self, message: str, request_id: str | None = None):
        super().__init__(message)
        self.request_id = request_id


@dataclass(frozen=True)
class BrowserRestoreResult:
    message: str
    success: bool = True
    evidence: ProviderItemResult | None = field(default=None, compare=False)


SUPPORTED_BROWSER_COMMANDS = {
    "google-chrome": "google-chrome",
}
BROWSER_PROTOCOL_VERSION = 2
BROWSER_REQUIRED_CAPABILITIES = {
    "list_windows",
    "restore_window",
    "restore_status",
    "identify_window",
    "focus_window",
    "release_window_identification",
    "scoped_creation_marker",
    "exact_url_restore",
    "exact_url_pending",
    "reuse_only_groups",
    "original_groups_required",
    "unclaimed_original_guard",
    "lazy_tab_restore",
    "exact_capture_identity",
    "native_mutation_status",
    "reconciliation_reuse_only",
    "preserve_native_fragment_navigation",
    "asynchronous_restore_verification",
    "cooperative_restore_abort",
}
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
        if action == "restore_window":
            payload = {**(payload or {}), "operation_context": context.to_dict()}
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


def ensure_browser_profiles(chrome: dict[str, Any], *, timeout: float = 15,
                            workspace_switch: bool = False,
                            unavailable: dict[str, str] | None = None) -> list[str]:
    """Start selected profiles, suppressing native session replay for a scoped switch.

    All missing profiles start together and share one deadline. With `unavailable`
    a profile that cannot start or does not connect is recorded there; the others
    still count. Without it any such profile raises.
    """
    required = {
        str(profile.get("profile") or "Default")
        for profile in chrome.get("profiles", [])
    }
    missing = required - set(connected_profiles())
    if not missing:
        return []

    def refuse(name: str, message: str) -> None:
        if unavailable is None:
            raise BrowserUnavailable(message)
        unavailable[name] = message
        missing.discard(name)

    launched: list[str] = []
    for profile in chrome.get("profiles", []):
        profile_name = str(profile.get("profile") or "Default")
        if profile_name not in missing:
            continue
        app_id = _normalized_app_id(str(profile.get("app_id") or "google-chrome"))
        command_name = SUPPORTED_BROWSER_COMMANDS.get(app_id)
        command = shutil.which(command_name) if command_name else None
        if command is None:
            refuse(profile_name, f"cannot start unsupported browser app ID: {app_id}")
            continue
        profile_directory = str(profile.get("profile_directory") or "")
        if not profile_directory:
            if profile_name != "Default":
                refuse(profile_name, f"Chrome profile {profile_name!r} has no saved profile directory; "
                       "configure it in the companion options and save again")
                continue
            profile_directory = "Default"
        try:
            launch_graphical_service(
                [
                    command,
                    f"--profile-directory={profile_directory}",
                    "--no-startup-window" if workspace_switch else "--restore-last-session",
                    # Owned startup already requests native recovery; do not
                    # wait behind a crash bubble while creating replacements.
                    "--hide-crash-restore-bubble",
                ],
                f"chrome-{profile_directory}",
            )
        except CommandError as error:
            refuse(profile_name, str(error))
            continue
        launched.append(f"{command_name} ({profile_directory})")

    deadline = time.monotonic() + timeout
    exited = False
    next_check = time.monotonic() + .5
    while missing and time.monotonic() < deadline:
        time.sleep(0.1)
        missing -= set(connected_profiles())
        if workspace_switch and launched and missing and time.monotonic() >= next_check:
            # Linux Chrome without a background app quits after --no-startup-window.
            # The launcher returns after exec, so no Chrome process means it has exited.
            next_check = time.monotonic() + .5
            try:
                exited = not _chrome_process_present()
            except BrowserUnavailable:
                pass
            if exited:
                break
    if missing:
        message = ("Chrome companion did not connect for profile(s): " + ", ".join(sorted(missing))
                   + ("; Chrome exited without a window" if exited else ""))
        if unavailable is None:
            raise BrowserProfileConnectionTimeout(message)
        for name in missing:
            unavailable[name] = f"Chrome companion did not connect for profile {name!r}"
    return launched


@dataclass(frozen=True)
class BrowserBootstrap:
    profile: str
    directory: str
    token: str
    url: str
    window_id: int
    tab_id: int
    native_id: int
    pid: int
    workspace: int
    epoch: str


def _bootstrap_inventory() -> tuple[dict, dict[int, dict]]:
    from .lifecycle import _complete_native_inventory
    shell = capture_shell(timeout=2)
    try:
        inventory = _complete_native_inventory(shell)
    except CommandError as error:
        raise BrowserUnavailable(str(error)) from error
    if not isinstance(shell.get("enable_epoch"), str) or not shell["enable_epoch"]:
        raise BrowserUnavailable("Chrome bootstrap requires the current GNOME window epoch")
    return shell, inventory


def _chrome_process_present() -> bool:
    # A visible request can be redirected into a preexisting Chrome process.
    # Refuse that path even if its windows are not currently visible or known.
    browser_names = {"chrome", "google-chrome", "google-chrome-s", "chromium", "chromium-browse"}
    try:
        for process in Path("/proc").iterdir():
            if not process.name.isdecimal():
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                name = (process / "comm").read_text().strip().casefold()
                if name in browser_names:
                    return True
                try:
                    executable = (process / "exe").readlink().name.casefold()
                except (FileNotFoundError, PermissionError):
                    continue
                if executable.removesuffix(" (deleted)") in browser_names:
                    return True
            except FileNotFoundError:
                continue  # Process exited during observation.
    except OSError as error:
        raise BrowserUnavailable("Cannot verify absence of existing Chrome processes") from error
    return False


def _bootstrap_windows(profile: str, directory: str | None) -> list[dict]:
    captured = request_browser("capture", {"runtime_identity": True}, profile=profile, timeout=2)
    if (not isinstance(captured, dict) or captured.get("profile") != profile
            or (directory is not None and captured.get("profile_directory") != directory)
            or not isinstance(captured.get("windows"), list)
            or any(not isinstance(window, dict) or type(window.get("runtime_window_id")) is not int
                   for window in captured["windows"])):
        raise BrowserUnavailable("Chrome bootstrap cannot verify the exact companion inventory")
    windows = captured["windows"]
    if len({window["runtime_window_id"] for window in windows}) != len(windows):
        raise BrowserUnavailable("Chrome bootstrap companion inventory has ambiguous window IDs")
    return windows


def _bootstrap_tab_id(window: dict, url: str) -> int | None:
    tabs, identity = window.get("tabs"), window.get("runtime_identity")
    if (window.get("type") != "normal" or window.get("incognito") is not False or window.get("groups") != []
            or not isinstance(tabs, list) or len(tabs) != 1 or not isinstance(tabs[0], dict)
            or tabs[0].get("url") != url or tabs[0].get("active") is not True
            or tabs[0].get("pinned") is not False or tabs[0].get("group") is not None
            or not isinstance(identity, dict) or identity.get("groups") != []):
        return None
    native_tabs = identity.get("tabs")
    if (not isinstance(native_tabs, list) or len(native_tabs) != 1
            or not isinstance(native_tabs[0], list) or len(native_tabs[0]) != 2
            or type(native_tabs[0][0]) is not int or native_tabs[0][0] <= 0 or native_tabs[0][1] != -1):
        return None
    return native_tabs[0][0]


# Chrome opens a command-line about:blank#fragment as chrome://newtab/, so the
# bootstrap is a data page whose title carries its launch token into the native
# window title. The about:blank form remains recognized for older windows.
BOOTSTRAP_URL = re.compile(r"about:blank#wsctl-bootstrap-([0-9a-f]{32})"
                           r"|data:text/html,<title>wsctl-bootstrap-([0-9a-f]{32})</title>")


def bootstrap_url(token: str) -> str:
    return f"data:text/html,<title>wsctl-bootstrap-{token}</title>"


def _bootstrap_token(url: object) -> str | None:
    match = BOOTSTRAP_URL.fullmatch(url) if isinstance(url, str) else None
    return match and (match.group(1) or match.group(2))


def is_bootstrap_url(url: object) -> bool:
    return _bootstrap_token(url) is not None


def _bootstrap_titled(window: dict, token: str) -> bool:
    """Whether a native window shows the random title of this bootstrap page.

    Chrome rewrites its process title over the environment block, so the
    launch token cannot be read back from the browser process.
    """
    return f"wsctl-bootstrap-{token}" in str(window.get("title") or "")


def _bootstrap_mismatch(windows: list[dict], visible: list[dict], url: str, token: str,
                        inventory: dict, current: dict) -> str | None:
    """Return why the launched bootstrap is not yet one exact owned window."""
    if len(windows) != 1:
        return f"Chrome bootstrap companion reports {len(windows)} windows instead of one"
    if len(visible) != 1:
        return f"Chrome bootstrap sees {len(visible)} native Chrome windows instead of one"
    native_window = visible[0]
    if _bootstrap_tab_id(windows[0], url) is None:
        return "Chrome bootstrap window does not hold only its neutral tab"
    if not _bootstrap_titled(native_window, token):
        return "Chrome bootstrap native window does not show its launch title"
    if (type(native_window.get("workspace")) is not int or native_window["id"] in inventory
            or not any(window["id"] == native_window["id"] for window in current["windows"])):
        return "Chrome bootstrap native window is not a new window on a workspace"
    return None


def _close_bootstrap(profile: str, blank: dict, authority_guard: Callable[[], None] | None,
                     *, epoch: str | None = None) -> None:
    """Close one unchanged bootstrap window.

    The companion removes the legacy about:blank tab. It accepts no data page,
    so GNOME closes that window. The caller has seen it as one unchanged tab,
    and only that tab's random token can title exactly one native window.
    """
    native, shell = None, None
    if not blank["url"].startswith("about:"):
        shell = capture_shell(timeout=2)
        if epoch is not None and shell.get("enable_epoch") != epoch:
            raise BrowserUnavailable("GNOME window epoch changed")
        token = _bootstrap_token(blank["url"])
        titled = [window for window in _chrome_shell_windows([], shell)
                  if f"wsctl-bootstrap-{token}" in str(window.get("title") or "")]
        if len(titled) != 1 or type(titled[0].get("workspace")) is not int:
            raise BrowserUnavailable("its native window is missing or ambiguous")
        native = titled[0]
    if authority_guard:
        authority_guard()
    if native is not None:
        close_window(native["id"], workspace=native["workspace"],
                     name=workspace_names(shell=shell)[native["workspace"]],
                     pid=native["pid"], epoch=shell["enable_epoch"])
        return
    response = request_browser("dispose_bootstrap_window", blank, profile=profile, timeout=2)
    if not isinstance(response, dict) or response.get("disposed") is not True:
        raise BrowserUnavailable("the companion did not confirm disposal")


def dispose_stale_bootstraps(profile: str, authority_guard: Callable[[], None]) -> int:
    """Close unchanged bootstrap blanks while other windows keep the profile open.

    The companion rechecks the exact tab. A refusal only leaves a blank behind.
    """
    disposed = 0
    try:
        windows = _bootstrap_windows(profile, None)
        blanks = []
        for window in windows:
            tabs = window.get("tabs")
            url = tabs[0].get("url") if isinstance(tabs, list) and len(tabs) == 1 and isinstance(tabs[0], dict) else None
            if is_bootstrap_url(url) and (tab_id := _bootstrap_tab_id(window, url)) is not None:
                blanks.append({"window_id": window["runtime_window_id"], "tab_id": tab_id, "url": url})
        if len(blanks) == len(windows):
            return 0
    except BrowserUnavailable as error:
        print(f"wsctl: Chrome bootstrap windows were not checked: {error}", file=sys.stderr, flush=True)
        return 0
    for blank in blanks:
        authority_guard()
        try:
            _close_bootstrap(profile, blank, None)
            disposed += 1
        except (BrowserUnavailable, CommandError) as error:
            print(f"wsctl: Chrome bootstrap window was kept: {error}", file=sys.stderr, flush=True)
    return disposed


def bootstrap_browser_profile(chrome: dict, *, timeout: float = 15,
                              authority_guard: Callable[[], None] | None = None) -> BrowserBootstrap | None:
    """Fallback for a cold scoped Chrome launch that exited without a companion.

    Positive preconditions precede the visible launch. Any error after it is
    an unresolved effect, even if the companion never connects.
    """
    profiles = chrome.get("profiles", [])
    if len(profiles) != 1:
        raise BrowserUnavailable("A cold visible Chrome bootstrap requires exactly one saved profile")
    profile = str(profiles[0].get("profile") or "Default")
    directory = str(profiles[0].get("profile_directory") or ("Default" if profile == "Default" else ""))
    command_name = SUPPORTED_BROWSER_COMMANDS.get(_normalized_app_id(str(profiles[0].get("app_id") or "google-chrome")))
    command = shutil.which(command_name) if command_name else None
    if not command or not directory:
        raise BrowserUnavailable("Chrome bootstrap has no supported saved profile directory")
    connected = connected_profiles(strict_transport=True)
    if profile in connected:
        return None  # The background-only launch connected after its deadline.
    shell, inventory = _bootstrap_inventory()
    if connected or any(_looks_like_chrome(window) for window in inventory.values()) or _chrome_process_present():
        raise BrowserUnavailable("Chrome is already running; open or reload the companion in the existing profile")
    token = uuid.uuid4().hex
    url = bootstrap_url(token)
    if authority_guard:
        authority_guard()
    try:
        launch_graphical_service([command, f"--profile-directory={directory}", "--new-window",
                                  "--hide-crash-restore-bubble", url], f"chrome-{directory}",
                                 workspace_launch=token)
        deadline = time.monotonic() + timeout
        detail = "Chrome companion did not connect"
        while time.monotonic() < deadline:
            if profile in connected_profiles():
                try:
                    current, native = _bootstrap_inventory()
                    if current["enable_epoch"] != shell["enable_epoch"]:
                        raise BrowserUnavailable("GNOME window epoch changed")
                    visible = [window for window in native.values()
                               if _looks_like_chrome(window) or _bootstrap_titled(window, token)]
                    windows = _bootstrap_windows(profile, directory)
                    detail = _bootstrap_mismatch(windows, visible, url, token, inventory, current)
                    if detail is None:
                        browser_window, native_window = windows[0], visible[0]
                        return BrowserBootstrap(profile, directory, token, url, browser_window["runtime_window_id"],
                                                _bootstrap_tab_id(browser_window, url), native_window["id"],
                                                native_window.get("pid"), native_window["workspace"],
                                                current["enable_epoch"])
                except BrowserUnavailable as error:
                    detail = str(error)
            time.sleep(min(.1, max(0, deadline - time.monotonic())))
        raise BrowserUnavailable(detail)
    except (RuntimeError, OSError) as error:
        raise ProviderRestoreError(f"Visible Chrome bootstrap has an unresolved effect: {error}. "
                                   "Inspect the opened Chrome windows and companion before retrying.") from error


def dispose_browser_bootstrap(bootstrap: BrowserBootstrap, window: dict, restore_token: str,
                              *, timeout: float = 5, authority_guard: Callable[[], None] | None = None) -> None:
    """Dispose only the unchanged, owned blank after a verified target restore."""
    status = workspace_resume_status(bootstrap.profile, window, restore_token)
    if status["window_id"] == bootstrap.window_id or status.get("workspace_placed") is not True:
        raise BrowserUnavailable("Chrome bootstrap replacement is not a distinct verified placed window")
    shell, native = _bootstrap_inventory()
    if shell["enable_epoch"] != bootstrap.epoch:
        raise BrowserUnavailable("Chrome bootstrap GNOME window epoch changed")
    windows = _bootstrap_windows(bootstrap.profile, bootstrap.directory)
    browser_window = next((item for item in windows if item["runtime_window_id"] == bootstrap.window_id), None)
    native_window = native.get(bootstrap.native_id)
    if browser_window is None and native_window is None:
        return  # The user already closed the disposable window.
    if (browser_window is None or native_window is None or _bootstrap_tab_id(browser_window, bootstrap.url) != bootstrap.tab_id
            or native_window.get("pid") != bootstrap.pid or native_window.get("workspace") != bootstrap.workspace
            or not _bootstrap_titled(native_window, bootstrap.token)):
        raise BrowserUnavailable("Chrome bootstrap window changed; inspect and close it manually if appropriate")
    replacement = workspace_resume_status(bootstrap.profile, window, restore_token, expected_window_id=status["window_id"])
    if replacement.get("workspace_placed") is not True:
        raise BrowserUnavailable("Chrome bootstrap replacement is no longer verified")
    try:
        _close_bootstrap(bootstrap.profile, {"window_id": bootstrap.window_id, "tab_id": bootstrap.tab_id,
                                             "url": bootstrap.url}, authority_guard, epoch=bootstrap.epoch)
    except (BrowserUnavailable, CommandError) as error:
        raise BrowserUnavailable(f"Chrome bootstrap disposal was not confirmed: {error}") from error
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current, observed = _bootstrap_inventory()
        if current["enable_epoch"] != bootstrap.epoch:
            raise BrowserUnavailable("GNOME epoch changed during Chrome bootstrap disposal")
        if bootstrap.native_id not in observed:
            # Check the replacement survives closing the last disposable window.
            settled = workspace_resume_status(bootstrap.profile, window, restore_token,
                                               expected_window_id=status["window_id"])
            if settled.get("workspace_placed") is not True:
                raise BrowserUnavailable("Chrome bootstrap replacement placement was lost during disposal")
            return
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    raise BrowserUnavailable("Chrome bootstrap window disappearance was not verified")


def _browser_session_signature(windows: Any, profile: str) -> str:
    if not isinstance(windows, list) or any(
        not isinstance(window, dict) or not isinstance(window.get("id"), int)
        for window in windows
    ):
        raise BrowserUnavailable(f"Chrome returned an invalid window list for profile {profile!r}")
    # Loading flags, titles, focus and desktop geometry can change indefinitely
    # after Chrome has restored its session. Only membership and ordered tab
    # identity matter here; exact loaded URLs are verified during restore.
    identity = [
        {
            "id": window["id"],
            "signature": window.get("full_signature", window.get("signature")),
            "tabs": window.get("tabs"),
        }
        for window in sorted(windows, key=lambda window: window["id"])
    ]
    return json.dumps(identity, sort_keys=True, separators=(",", ":"))


def wait_for_browser_settle(
    profiles: set[str],
    *,
    timeout: float = 15,
    stable_for: float = BROWSER_SETTLE_SECONDS,
) -> None:
    """Wait until Chrome's native session restoration stops changing windows."""
    if not profiles:
        return
    deadline = time.monotonic() + max(0.0, timeout)
    previous: dict[str, str] = {}
    stable_since: dict[str, float] = {}
    while True:
        now = time.monotonic()
        for profile in sorted(profiles):
            windows = request_browser("list_windows", {}, profile=profile, timeout=2)
            value = _browser_session_signature(windows, profile)
            if previous.get(profile) != value:
                previous[profile] = value
                stable_since[profile] = now
        if all(now - stable_since.get(profile, now) >= stable_for for profile in profiles):
            return
        if now >= deadline:
            unsettled = sorted(
                profile for profile in profiles
                if now - stable_since.get(profile, now) < stable_for
            )
            raise BrowserUnavailable(
                "Chrome session restoration did not settle for profile(s): "
                + ", ".join(unsettled)
            )
        time.sleep(0.1)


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
        {**identification, "focus": False},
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


def _match_active_title(
    *,
    profile: str,
    chrome_window_id: int,
    app_id: str,
    timeout: float,
    authority_guard: Callable[[], None] | None,
) -> int | None:
    """Find a normal window by its title alone; None means only a marker can tell.

    A marker tab makes Chrome activate its window, which can switch the workspace.
    Only authority_guard exceptions propagate.
    """
    deadline = time.monotonic() + min(ACTIVE_TITLE_TIMEOUT, timeout)
    title = _unique_active_title(profile, chrome_window_id, timeout)
    if authority_guard:
        authority_guard()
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
        if authority_guard:
            authority_guard()
        matches = [native_id for native_id, shown in titled
                   if shown == title or shown.startswith(title + " - ")]
        native_id = matches[0] if len(matches) == 1 else None
        if native_id is not None and native_id == consecutive_id:
            confirmed = _unique_active_title(profile, chrome_window_id, timeout)
            if authority_guard:
                authority_guard()
            return native_id if confirmed == title else None
        consecutive_id = native_id
        time.sleep(0.05)
    return None


def _identify_native_window(
    *,
    profile: str,
    chrome_window_id: int,
    app_id: str,
    window_type: str = "normal",
    timeout: float = NATIVE_WINDOW_TIMEOUT,
    preserve_focus: bool = False,
    authority_guard: Callable[[], None] | None = None,
) -> tuple[int, dict[str, Any]]:
    if authority_guard:
        authority_guard()
    token = uuid.uuid4().hex
    if window_type == "popup":
        identification = {"window_id": chrome_window_id, "marker_tab_id": None,
                          "previous_active_tab_id": None, "token": token,
                          "strategy": "focused_popup"}
        matched = False
        try:
            # Chrome may silently create a requested tab in a normal window even
            # when tabs.create receives a popup windowId. Never navigate or add a
            # marker to a popup: it may contain a non-recoverable blob/payment
            # document. Focus plus the popup's active title gives us a safe exact
            # native mapping without touching its tab contents.
            if preserve_focus:
                summaries = request_browser("list_windows", profile=profile, timeout=2)
                summary = next((item for item in summaries if item.get("id") == chrome_window_id), None)
                if not summary or not summary.get("focused"):
                    raise BrowserUnavailable("Inactive Chrome popup cannot be captured without changing desktop focus; checkpoint preserved")
            else:
                summary = request_browser("focus_window", {"window_id": chrome_window_id, "token": token}, profile=profile, timeout=2)
            if authority_guard:
                authority_guard()
            if not isinstance(summary, dict):
                raise BrowserUnavailable("Chrome returned an invalid popup summary")
            expected_title = str(summary.get("active_title") or "").casefold()
            identification = {
                "window_id": chrome_window_id,
                "marker_tab_id": None,
                "previous_active_tab_id": None,
                "token": token,
                "strategy": "focused_popup",
            }
            deadline = time.monotonic() + timeout
            consecutive_id: int | None = None
            consecutive_samples = 0
            attempt = 0
            while time.monotonic() < deadline:
                candidates = _shell_browser_windows(capture_shell(), app_id)
                if authority_guard:
                    authority_guard()
                titled = [
                    window for window in candidates
                    if expected_title and expected_title in str(window.get("title") or "").casefold()
                ]
                active = [window for window in titled if window.get("active")]
                matches = active if len(active) == 1 else []
                if len(matches) == 1:
                    window_id = int(matches[0]["id"])
                    if window_id == consecutive_id:
                        consecutive_samples += 1
                    else:
                        consecutive_id = window_id
                        consecutive_samples = 1
                    if consecutive_samples >= 2:
                        matched = True
                        return window_id, identification
                else:
                    consecutive_id = None
                    consecutive_samples = 0
                attempt += 1
                if attempt % 10 == 0 and not preserve_focus:
                    if authority_guard:
                        authority_guard()
                    request_browser(
                        "focus_window",
                        {"window_id": chrome_window_id, "token": token},
                        profile=profile,
                        timeout=2,
                    )
                    if authority_guard:
                        authority_guard()
                time.sleep(0.05)
            raise BrowserUnavailable("focused Chrome popup did not map to one GNOME window")

        finally:
            if not matched and not preserve_focus:
                try:
                    _release_window_identification(profile, identification)
                except BrowserUnavailable:
                    pass

    native_id = _match_active_title(
        profile=profile, chrome_window_id=chrome_window_id, app_id=app_id,
        timeout=timeout, authority_guard=authority_guard,
    )
    if native_id is not None:
        return native_id, {"window_id": chrome_window_id, "token": token,
                           "marker_tab_id": None, "strategy": "active_title"}

    # The caller owns this token before the RPC: Chrome may create its marker
    # even when the reply is lost. Never use an unvalidated reply for cleanup.
    identification = {"window_id": chrome_window_id, "token": token}
    matched = False
    try:
        if authority_guard:
            authority_guard()
        response = request_browser(
            "identify_window",
            {**identification, "focus": not preserve_focus},
            profile=profile,
            timeout=min(2.0, timeout),
        )
        if authority_guard:
            authority_guard()
        if (not isinstance(response, dict) or type(response.get("window_id")) is not int
                or response["window_id"] != chrome_window_id or response.get("token") != token):
            raise BrowserUnavailable("Chrome returned an invalid window identification")
        identification = response
        deadline = time.monotonic() + timeout
        consecutive_id: int | None = None
        consecutive_samples = 0
        attempt = 0
        while time.monotonic() < deadline:
            marked = [
                window for window in _shell_browser_windows(capture_shell(), app_id)
                if token in str(window.get("title") or "")
            ]
            if authority_guard:
                authority_guard()
            active = [window for window in marked if window.get("active")]
            # A private UUID also binds a window on an inactive workspace,
            # where Mutter will not make Chrome's focus request active.
            candidates = active if active else marked
            if len(candidates) == 1:
                window_id = int(candidates[0]["id"])
                if window_id == consecutive_id:
                    consecutive_samples += 1
                else:
                    consecutive_id = window_id
                    consecutive_samples = 1
                if consecutive_samples >= 2:
                    matched = True
                    return window_id, identification
            else:
                consecutive_id = None
                consecutive_samples = 0
            attempt += 1
            if attempt % 10 == 0 and not preserve_focus:
                if authority_guard:
                    authority_guard()
                request_browser(
                    "focus_window",
                    {"window_id": chrome_window_id, "token": token},
                    profile=profile,
                    timeout=2,
                )
                if authority_guard:
                    authority_guard()
            time.sleep(0.05)
        raise BrowserUnavailable("focused Chrome window did not map to one GNOME window")
    finally:
        if not matched:
            try:
                _release_window_identification(profile, identification)
            except BrowserUnavailable:
                pass  # Identification still fails; the companion retains its lease.


@_serialized_identification
def _learn_native_pair(
    *,
    profile: str,
    chrome_window_id: int,
    app_id: str,
    authority_guard: Callable[[], None] | None = None,
) -> None:
    """Identify a window the restore will not move, only to remember its native window.

    A marker, if one was needed, is released at once. Every failure is ignored: the item's evidence
    must not depend on this extra, best-effort step.
    """
    try:
        native_id, identification = _identify_native_window(
            profile=profile, chrome_window_id=chrome_window_id, app_id=app_id, preserve_focus=True,
            **({"authority_guard": authority_guard} if authority_guard else {}),
        )
    except Exception:
        return
    # A marker lease left behind would hold back the URL checks of the windows after this one.
    for attempt in range(2):
        try:
            _release_window_identification(profile, identification)
            break
        except Exception:
            if attempt:
                return
    _remember_native_pairs([(profile, chrome_window_id, native_id)])


@_serialized_identification
def _place_browser_window(
    *,
    profile: str,
    chrome_window_id: int,
    app_id: str,
    placement: dict[str, Any],
    window_type: str = "normal",
    timeout: float = NATIVE_WINDOW_TIMEOUT,
    authority_guard: Callable[[], None] | None = None,
    content_guard: Callable[[], None] | None = None,
    require_current_workspace: bool = False,
    workspace_switch: bool = False,
    observe_current_placement: bool = False,
) -> bool:
    from . import operations
    owner = operations.current()
    if owner is not None and owner.mode == "startup":
        from .startup_control import check_abort
        check_abort(owner)
    identification: dict[str, Any] | None = None
    released = False
    try:
        if authority_guard:
            authority_guard()
        try:
            native_id, identification = _identify_native_window(
                profile=profile,
                chrome_window_id=chrome_window_id,
                app_id=app_id,
                window_type=window_type,
                timeout=timeout,
                # UUID title markers bind normal windows on inactive workspaces.
                # Focusing one here would interrupt another native configure.
                preserve_focus=window_type != "popup",
                **({"authority_guard": authority_guard} if authority_guard else {}),
            )
            # The stable native ID now owns the mapping. Restore any original tab
            # before resizing, so marker cleanup cannot change the client's frame
            # after it has been handed to an inactive workspace.
            _release_window_identification(profile, identification)
            _remember_native_pairs([(profile, chrome_window_id, native_id)])
        except BrowserTransportUnavailable as error:
            raise BrowserPlacementDeferred(str(error)) from error
        released = True
        if authority_guard:
            authority_guard()
        shell_before = capture_shell()
        if authority_guard:
            authority_guard()
        if "staged_placement_handoff" not in shell_before.get("capabilities", []):
            raise BrowserUnavailable("GNOME staged placement handoff capability is unavailable")
        if content_guard:
            try:
                content_guard()  # Revalidate after any transient identification tab is gone.
            except BrowserTransportUnavailable as error:
                raise BrowserPlacementDeferred(str(error)) from error
        if workspace_switch or observe_current_placement:
            current = next((item for item in shell_before.get("windows", []) if item.get("id") == native_id), None)
            if current is None:
                raise BrowserUnavailable("The Chrome window disappeared before placement")
            if placement_frame_matches(current, placement):
                return True
            if require_current_workspace and current.get("workspace") != placement["workspace"]:
                raise BrowserUnavailable("The previously reopened Chrome window is on another workspace")
        result = move_window_result(native_id, dict(placement, stage_before_handoff=True))
        if authority_guard:
            authority_guard()
        if not placement_accepted(result):
            return False
        if result.get("status") == "verified":
            return True
        token = native_handoff_token(result)
        if not token:
            raise BrowserUnavailable("GNOME accepted placement without owning its final workspace handoff")
        if workspace_switch:
            try:
                if wait_for_scoped_handoff(token, time.monotonic() + timeout):
                    return True
            except CommandError as error:
                raise BrowserUnavailable(str(error)) from error
        raise BrowserPlacementPending("Saved placement is owned by GNOME; awaiting compositor verification after unlock", token)
    finally:
        if identification is not None and not released:
            try:
                _release_window_identification(profile, identification)
            except BrowserUnavailable:
                pass


def workspace_redirect_evidence(window: dict, status: dict) -> tuple:
    from .browser_reconciliation import claimed_redirects
    try:
        return claimed_redirects(window, status.get("url_redirects", []))
    except (ValueError, KeyError, TypeError) as error:
        raise BrowserUnavailable(str(error)) from error


def workspace_resume_status(profile: str, window: dict, restore_token: str, *,
                            expected_window_id: int | None = None) -> dict:
    """Observe a live marker-bound claim without a creation-capable request."""
    payload = {"restore_token": restore_token, "marker": _workspace_marker(restore_token),
               "window": window, "workspace_resume": True}
    if expected_window_id is not None:
        payload["expected_window_id"] = expected_window_id
    status = request_browser("restore_status", payload, profile=profile, timeout=2)
    if (not isinstance(status, dict) or status.get("workspace_resume_verified") is not True
            or status.get("exists") is not True or status.get("created") is not True
            or type(status.get("window_id")) is not int or status["window_id"] <= 0
            or (expected_window_id is not None and status["window_id"] != expected_window_id)
            or status.get("urls_restored") is not True or status.get("group_warnings") != []
            or type(status.get("workspace_placed")) is not bool):
        raise BrowserUnavailable("Previous Chrome restore has no verified exact live claim; no window was opened")
    workspace_redirect_evidence(window, status)
    return status


def resume_workspace_placement(*, profile: str, window: dict, restore_token: str, app_id: str,
                               placement: dict, expected_window_id: int,
                               authority_guard: Callable[[], None]) -> ProviderItemResult:
    """Recover only the window already claimed by an interrupted scoped restore."""
    authority_guard()
    if "workspace_resume_status" not in browser_companion_info(profile).get("capabilities", []):
        raise BrowserUnavailable("Reload the Chrome companion to verify the interrupted workspace claim")
    authority_guard()
    status = workspace_resume_status(profile, window, restore_token, expected_window_id=expected_window_id)
    window_id = status["window_id"]
    redirects = workspace_redirect_evidence(window, status)

    def content_guard():
        authority_guard()
        current = workspace_resume_status(profile, window, restore_token, expected_window_id=window_id)
        if (current["workspace_placed"] != status["workspace_placed"]
                or workspace_redirect_evidence(window, current) != redirects):
            raise BrowserUnavailable("Chrome workspace placement claim changed; retry its exact observation")
        authority_guard()

    authority_guard()
    if not _place_browser_window(
            profile=profile, chrome_window_id=window_id, app_id=app_id, placement=placement,
            window_type=str(window.get("type") or "normal"), workspace_switch=True,
            require_current_workspace=status["workspace_placed"], authority_guard=authority_guard,
            content_guard=content_guard):
        raise BrowserUnavailable("Existing Chrome workspace claim could not be placed")
    content_guard()
    verified = PhaseEvidence(EvidenceState.VERIFIED)
    return ProviderItemResult("chrome", f"{profile}/{window['id']}", verified, verified, verified,
                              created=False, reused=True,
                              attention=((ADVISORY_PREFIX + "Site redirected a saved tab; original checkpoint retained",)
                                         if redirects else ()),
                              chrome_redirects=redirects, chrome_window_id=window_id)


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
                window_type=str(window.get("type") or "normal"), preserve_focus=True,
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


def restore_browser(
    chrome: dict[str, Any],
    *,
    workspace: str | None = None,
    place: bool = True,
    dry_run: bool = False,
    restore_token_prefix: str | None = None,
    restore_catalog: dict[str, Any] | None = None,
    recreate_window: bool = False,
    observe_current_placement: bool = False,
    authority_guard: Callable[[], None] | None = None,
    workspace_switch: bool = False,
    allow_root_redirects: bool = False,
) -> list[BrowserRestoreResult]:
    selected = [
        (profile, window)
        for profile, window in browser_windows(chrome)
        if workspace is None or str(window.get("workspace") or "").casefold() == workspace.casefold()
    ]
    selected.sort(key=lambda item: bool(item[1].get("focused")))
    if not selected:
        return []

    if workspace_switch:
        if not workspace or not restore_token_prefix or not place:
            raise ValueError("Workspace switches require a named workspace, a stable token, and placement")
        if not dry_run:
            for name in {str(profile.get("profile") or "Default") for profile, _ in selected}:
                if "workspace_switch" not in browser_companion_info(name).get("capabilities", []):
                    raise BrowserUnavailable(f"Reload the Chrome companion for {name!r} before switching workspaces")
    actions: list[BrowserRestoreResult] = []
    operation_token_prefix = restore_token_prefix or uuid.uuid4().hex
    catalogs: dict[str, list[dict[str, Any]]] = {}
    for profile, window in browser_windows(restore_catalog if restore_catalog is not None else chrome):
        profile_name = str(profile.get("profile") or "Default")
        label = str(window.get("id") or "window")
        catalogs.setdefault(profile_name, []).append({
            "restore_token": f"{operation_token_prefix}:{profile_name}:{label}",
            "window": window,
        })
    place_requested = place
    for profile, window in selected:
        profile_name = str(profile.get("profile") or "Default")
        tab_count = len(window.get("tabs", []))
        label = str(window.get("id") or "window")
        if dry_run:
            actions.append(BrowserRestoreResult(
                f"restore Chrome {profile_name}/{label} ({tab_count} tabs)",
            ))
            continue

        if authority_guard:
            authority_guard()
        placement = browser_window_placement(window)
        # A window that could not be told apart from a sibling when saved has no
        # known placement: its tabs are restored where Chrome opens it.
        unplaced = place_requested and placement is None and window.get("placement_ambiguous") is True
        place = place_requested and not unplaced
        app_id = str(window.get("app_id") or profile.get("app_id") or "google-chrome")
        expectation = None
        creation_token = None
        paired = "_reconcile_window_id" in window
        if not dry_run and not (paired or workspace_switch or recreate_window):
            actions.append(BrowserRestoreResult(
                f"Chrome {profile_name}/{label} has no paired native window; nothing is created or navigated",
                False,
            ))
            continue
        if place and placement:
            placement = remap_monitor(remap_workspace(placement))
            if recreate_window:
                creation_token = uuid.uuid4().hex
                if authority_guard:
                    authority_guard()
                expectation = expect_window(
                    app_id,
                    placement,
                    title=f"wsctl-create:{creation_token} - Google Chrome",
                )
                if not expectation:
                    actions.append(BrowserRestoreResult(
                        f"Chrome {profile_name}/{label} was not restored: GNOME placement is unavailable",
                        False,
                    ))
                    continue
        elif place:
            actions.append(BrowserRestoreResult(
                f"Chrome {profile_name}/{label} was not restored: no desktop placement was saved",
                False,
            ))
            continue
        restore_token = f"{operation_token_prefix}:{profile_name}:{label}"

        try:
            if authority_guard:
                authority_guard()
            catalog = catalogs[profile_name]
            if window.get("_preserve_current_content"):
                catalog = [entry for entry in catalog if entry["window"].get("_preserve_current_content")]
            result = request_browser(
                "recreate_window" if recreate_window else "restore_window",
                {
                    "window": window,
                    "place_expected": workspace_switch or bool(expectation),
                    "restore_token": restore_token,
                    "restore_catalog": catalog,
                    "creation_token": creation_token,
                    **({"workspace_switch": True, "marker": _workspace_marker(restore_token)} if workspace_switch else {}),
                    **({"allow_root_redirects": True} if workspace_switch and allow_root_redirects else {}),
                    **({"reuse_only": True, "expected_window_id": window["_reconcile_window_id"]} if paired else {}),
                    **({"preserve_current_content": True} if window.get("_preserve_current_content") else {}),
                },
                profile=profile_name,
            )
            if authority_guard:
                authority_guard()
        except Exception:
            if expectation:
                cancel_expected_window(expectation)
            raise

        if not isinstance(result, dict) or not isinstance(result.get("window_id"), int):
            if expectation:
                cancel_expected_window(expectation)
            raise BrowserUnavailable("Chrome did not identify the restored browser window")
        urls_verified = result.get("urls_restored") is True
        redirects = workspace_redirect_evidence(window, result) if result.get("url_redirects") else ()
        if redirects and (not workspace_switch or not allow_root_redirects or not urls_verified or result.get("created") is not True):
            raise BrowserUnavailable("Chrome redirects were not tied to a created workspace window")
        content_preserved = (result.get("content_preserved") is True
                             and result.get("content_basis") == "current-native-session"
                             and result.get("created") is False and result.get("reused") is True)
        content_verified = urls_verified or content_preserved
        urls_waiting = not urls_verified and result.get("urls_pending") is True
        reused = bool((result or {}).get("reused"))
        expectation_placed = not expectation or reused
        if expectation and (reused or not content_verified):
            cancel_expected_window(expectation)
        elif expectation:
            for _ in range(50):
                status = expected_window_status(expectation)
                if status == "placed":
                    expectation_placed = True
                    break
                if status in {"expired", "cancelled", "failed", "unknown"}:
                    break
                time.sleep(0.1)
            if not expectation_placed:
                cancel_expected_window(expectation)
        placed = not place
        placement_waiting = False
        pending_request = None
        placement_error = None
        def redirect_guard():
            if authority_guard:
                authority_guard()
            status = workspace_resume_status(profile_name, window, restore_token,
                                             expected_window_id=result["window_id"])
            if workspace_redirect_evidence(window, status) != redirects:
                raise BrowserUnavailable("Chrome redirected tab evidence changed before placement")
        def preservation_guard():
            from .browser_reconciliation import verify_navigation_reconciliation, ReconciliationRequired
            if authority_guard:
                authority_guard()
            if window.get("_preserve_current_content"):
                try:
                    # Only the window about to move must still exist; content and
                    # other windows may change while pages load.
                    verify_navigation_reconciliation(
                        restore_catalog or chrome,
                        {profile_name: request_browser("capture", {"runtime_identity": True},
                                                       profile=profile_name, timeout=2)},
                        profile_name, window.get("_reconcile_window_id"))
                except ReconciliationRequired as error:
                    raise BrowserUnavailable(str(error)) from error
            status = request_browser("restore_status", {"restore_token": restore_token}, profile=profile_name, timeout=2)
            if authority_guard:
                authority_guard()
            if (not isinstance(status, dict) or status.get("exists") is not True
                    or status.get("window_id") != result["window_id"]
                    or status.get("content_preserved") is not True
                    or status.get("content_basis") != "current-native-session"):
                raise BrowserUnavailable("Current Chrome content changed; placement was not submitted")
        if place and placement and (not workspace_switch or content_verified) and (
                not paired or (content_verified and not result.get("group_warnings"))):
            try:
                placed = _place_browser_window(
                    profile=profile_name,
                    chrome_window_id=result["window_id"],
                    app_id=app_id,
                    placement=placement,
                    window_type=str(window.get("type") or "normal"),
                    **({"authority_guard": authority_guard} if authority_guard else {}),
                    **({"observe_current_placement": True} if observe_current_placement else {}),
                    **({"content_guard": preservation_guard} if content_preserved else
                       {"content_guard": redirect_guard} if redirects else {}),
                    **({"workspace_switch": True, "require_current_workspace": bool(result.get("workspace_placed"))}
                       if workspace_switch else {}),
                )
            except BrowserPlacementDeferred as error:
                placed = False
                placement_error = str(error)
            except BrowserPlacementPending as error:
                placement_waiting = True
                pending_request = error.request_id
                placed = False
            except BrowserUnavailable as error:
                placed = False
                placement_error = str(error)
        elif place and placement and paired:
            placement_error = "Native placement was not submitted because exact tab URLs or groups are unverified"
        if unplaced and content_verified and not result.get("group_warnings") and window.get("type") != "popup":
            _learn_native_pair(profile=profile_name, chrome_window_id=result["window_id"], app_id=app_id,
                               **({"authority_guard": authority_guard} if authority_guard else {}))
        if authority_guard:
            authority_guard()
        if workspace_switch and placed and content_verified and not result.get("group_warnings"):
            if redirects:
                redirect_guard()
            response = request_browser("confirm_workspace_placement", {
                "restore_token": restore_token, "marker": _workspace_marker(restore_token),
                "window_id": result["window_id"],
            }, profile=profile_name)
            if not isinstance(response, dict) or response.get("confirmed") is not True:
                raise BrowserUnavailable("Chrome could not confirm its workspace placement claim")
        group_warnings = tuple(str(item) for item in result.get("group_warnings", []))
        warning_count = len((result or {}).get("warnings", []))
        suffix = ""
        if placement_waiting:
            suffix = "; placement awaiting compositor verification"
        elif place and not placed:
            suffix = "; placement failed"
        elif expectation and not expectation_placed and placed:
            suffix = "; placed after expectation retry"
        if unplaced:
            suffix += "; placement unknown"
        if warning_count:
            suffix += f"; {warning_count} tab warning(s)"
        if redirects:
            suffix += f"; {len(redirects)} saved tab(s) redirected to their site root; original checkpoint retained"
        if group_warnings:
            suffix += "; " + "; ".join(group_warnings)
        evidence = ProviderItemResult(
            "chrome", f"{profile_name}/{label}",
            PhaseEvidence(EvidenceState.VERIFIED, f"Chrome window {result['window_id']}"),
            PhaseEvidence(EvidenceState.VERIFIED if content_verified else
                          EvidenceState.WAITING if urls_waiting else EvidenceState.FAILED,
                          "Current native tabs and groups preserved; saved tab URLs were not restored" if content_preserved else
                          "Saved tabs verified, including identity-bound site-root redirects" if redirects else
                          "Exact saved tab URLs" if urls_verified else "; ".join(result.get("url_errors") or ["Exact tab URLs are unverified"]),
                          urls_waiting,
                          json.dumps([profile_name, restore_token, result["window_id"]], separators=(",", ":"))
                          if urls_waiting else None),
            PhaseEvidence(EvidenceState.SKIPPED if not place else EvidenceState.VERIFIED if placed else
                          EvidenceState.WAITING if placement_waiting else EvidenceState.FAILED,
                          placement_error or "Native placement" + (" pending verification" if placement_waiting else ""), not placed,
                          pending_request),
            attention=group_warnings + (() if content_verified or urls_waiting else ("Inspect redirected or unavailable tabs",))
            + ((ADVISORY_PREFIX + "saved placement is unknown; the window could not be told apart from another when saved",)
               if unplaced else ())
            + ((ADVISORY_PREFIX + "Site redirected a saved tab; original checkpoint retained",) if redirects else ()),
            created=bool(result.get("created")), reused=reused,
            chrome_redirects=redirects, chrome_window_id=result["window_id"] if redirects else None,
        )
        if not content_verified:
            errors = result.get("url_errors") or []
            detail = f": {errors[0]}" if isinstance(errors, list) and errors else ""
            placement_detail = ("; window placed" if place and placed else
                                "; placement awaiting compositor verification" if placement_waiting else
                                "; placement failed" if place else "")
            actions.append(BrowserRestoreResult(
                f"Chrome {profile_name}/{label}: exact tab URLs "
                f"{'are still loading' if urls_waiting else 'could not be verified'}{detail}"
                f"{placement_detail}; window preserved for inspection",
                False,
                evidence,
            ))
            continue
        verb = "preserved current" if content_preserved else "reused open" if reused else "restored"
        actions.append(BrowserRestoreResult(
            f"{verb} Chrome {profile_name}/{label} ({tab_count} tabs{suffix})",
            (not place or placed) and not group_warnings,
            evidence,
        ))
    return actions
