"""Open a verified Discord singleton through its native tray menu."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import threading
import time
from collections.abc import Callable

from .util import CommandError

_BUS = "org.freedesktop.DBus"
_BUS_PATH = "/org/freedesktop/DBus"
_PROPERTIES = "org.freedesktop.DBus.Properties"
_WATCHER = "org.kde.StatusNotifierWatcher"
_ITEM = "org.kde.StatusNotifierItem"
_ITEM_PATH = "/StatusNotifierItem"
_MENU = "com.canonical.dbusmenu"
_MENU_PATH = "/com/canonical/dbusmenu"
_NAME = re.compile(r"(?::[0-9]+\.[0-9]+|[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)+)\Z")
_UNIQUE_NAME = re.compile(r":[0-9]+\.[0-9]+\Z")
_SNAP_IMAGE = re.compile(r"/snap/discord/[0-9]+/usr/share/discord/Discord\Z")


class _Unavailable(RuntimeError):
    """A tray request could not be confirmed."""


class _SessionBus:
    def __init__(self, deadline: float):
        from gi.repository import Gio, GLib

        self.gio, self.glib, self.deadline = Gio, GLib, deadline
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Unavailable("Discord tray deadline elapsed")
        cancellable = Gio.Cancellable()
        timer = threading.Timer(remaining, cancellable.cancel)
        timer.daemon = True
        timer.start()
        try:
            self.connection = Gio.bus_get_sync(Gio.BusType.SESSION, cancellable)
        except GLib.Error as error:
            raise _Unavailable from error
        finally:
            timer.cancel()

    def call(self, destination: str, path: str, interface: str, method: str,
             signature: str, args: tuple):
        remaining = int((self.deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise _Unavailable("Discord tray deadline elapsed")
        try:
            return self.connection.call_sync(destination, path, interface, method,
                self.glib.Variant(signature, args), None, self.gio.DBusCallFlags.NONE,
                min(remaining, 1000), None).unpack()
        except self.glib.Error as error:
            raise _Unavailable from error

    def activate(self, owner: str, item: int) -> None:
        timestamp = int(self.glib.get_monotonic_time() // 1000) & 0xffffffff
        self.call(owner, _MENU_PATH, _MENU, "Event", "(isvu)",
                  (item, "clicked", self.glib.Variant("i", 0), timestamp))


def _discord_process(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    proc = Path("/proc") / str(pid)
    try:
        if proc.stat().st_uid != os.getuid():
            return False
        image = os.readlink(proc / "exe")
        info = (proc / "exe").stat()
        return ((image == "/usr/share/discord/Discord" or _SNAP_IMAGE.fullmatch(image) is not None) and
                stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    except OSError:
        return False


def _one(result):
    if not isinstance(result, tuple) or len(result) != 1:
        raise ValueError("unexpected D-Bus response")
    return result[0]


def _dbus_owner(bus, name: str) -> str:
    return _one(bus.call(_BUS, _BUS_PATH, _BUS, "GetNameOwner", "(s)", (name,)))


def _dbus_pid(bus, owner: str) -> int:
    return _one(bus.call(_BUS, _BUS_PATH, _BUS, "GetConnectionUnixProcessID", "(s)", (owner,)))


def _owner_is_discord(bus, owner: str, pid: int) -> bool:
    return (_dbus_pid(bus, owner) == pid and
            _one(bus.call(_BUS, _BUS_PATH, _BUS, "GetConnectionUnixUser", "(s)", (owner,))) == os.getuid() and
            _discord_process(pid))


def _find_owner(bus) -> tuple[str, int] | None:
    items = _one(bus.call(_WATCHER, "/StatusNotifierWatcher", _PROPERTIES, "Get", "(ss)",
                          (_WATCHER, "RegisteredStatusNotifierItems")))
    if not isinstance(items, list) or len(items) > 128:
        return None
    candidates = []
    for entry in items:
        if not isinstance(entry, str):
            return None
        service, separator, path = entry.partition("@")
        if not separator:
            service, separator, suffix = entry.partition("/")
            path = "/" + suffix if separator else _ITEM_PATH
        if path != _ITEM_PATH or not _NAME.fullmatch(service):
            continue
        try:
            owner = _dbus_owner(bus, service)
            if not isinstance(owner, str) or not _UNIQUE_NAME.fullmatch(owner):
                continue
            pid = _dbus_pid(bus, owner)
        except _Unavailable:
            # An unresolved icon is not evidence that the tray is unambiguous.
            return None
        if _discord_process(pid) and _owner_is_discord(bus, owner, pid):
            candidates.append((owner, pid))
    return candidates[0] if len(candidates) == 1 else None


def _open_item(bus, owner: str) -> tuple[int, int] | None:
    for property_name, expected in (("Id", "discord_status_icon_1"), ("Menu", _MENU_PATH)):
        actual = _one(bus.call(owner, _ITEM_PATH, _PROPERTIES, "Get", "(ss)", (_ITEM, property_name)))
        if actual != expected:
            return None
    revision, tree = bus.call(owner, _MENU_PATH, _MENU, "GetLayout", "(iias)",
                              (0, -1, ["label", "enabled", "visible", "type", "children-display"]))
    if type(revision) is not int:
        return None
    stack = [tree]
    seen = set()
    matches = []
    while stack:
        item_id, properties, children = stack.pop()
        if (type(item_id) is not int or item_id in seen or len(seen) >= 256 or
                not isinstance(properties, dict) or not isinstance(children, list)):
            return None
        seen.add(item_id)
        if len(seen) + len(stack) + len(children) > 256:
            return None
        if properties.get("label") == "Open Discord":
            if (item_id <= 0 or children or properties.get("enabled", True) is not True or
                    properties.get("visible", True) is not True or
                    properties.get("type", "standard") != "standard" or
                    properties.get("children-display") == "submenu"):
                return None
            matches.append(item_id)
        stack.extend(children)
    return (revision, matches[0]) if len(matches) == 1 else None


def show_window(*, deadline: float, before_effect: Callable[[int], bool]) -> bool:
    """Try one exact native Open Discord action, without launching or stopping an app.

    The caller must authorize the selected PID against its launch policy and
    fresh native window inventory. False means no activation was submitted.
    An uncertain submission raises so callers cannot issue another action.
    """
    deadline = min(deadline, time.monotonic() + 5)
    if time.monotonic() >= deadline:
        return False
    try:
        bus = _SessionBus(deadline)
        candidate = _find_owner(bus)
        if candidate is None:
            return False
        owner, pid = candidate
        item = _open_item(bus, owner)
        if item is None:
            return False
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, KeyError):
        return False

    try:
        # Item IDs can change when the menu changes. Verify the exact menu
        # revision and unique bus owner before the caller's native guard.
        if (_find_owner(bus) != candidate or not _owner_is_discord(bus, owner, pid) or _open_item(bus, owner) != item
                or time.monotonic() >= deadline):
            return False
    except (OSError, RuntimeError, TypeError, ValueError, KeyError):
        return False
    if before_effect(pid) is not True or time.monotonic() >= deadline:
        return False
    try:
        bus.activate(owner, item[1])
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
        raise CommandError("Discord tray activation outcome could not be confirmed") from error
    return True
