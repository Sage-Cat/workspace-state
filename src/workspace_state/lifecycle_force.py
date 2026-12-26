"""End an app that does not close its window: only a user's own app, and only if none of its windows is needed."""
from __future__ import annotations

from collections.abc import Collection
import os
from pathlib import Path
import select
import signal
import time

from . import graphical_stop
from .lifecycle_runtime import CGROUP_ROOT, app_unit, cgroup

TERM_SECONDS = 5  # An app that is asked to end may still write its files.
# Closing a window never ends the desktop, a terminal or a session that runs in one.
PROTECTED = frozenset({
    "gnome-shell", "gnome-session", "gnome-session-binary", "xwayland", "xorg", "systemd", "dbus-daemon",
    "dbus-broker", "dbus-broker-launch", "gdm", "gdm-wayland-session", "gnome-keyring-daemon", "ssh-agent", "sshd",
    "gpg-agent", "pipewire", "pipewire-pulse", "wireplumber", "pulseaudio", "xdg-desktop-portal",
    "at-spi-bus-launcher", "at-spi2-registryd", "tmux", "kitty", "agent-deck"})


def _processes(group: str, unit: str) -> dict[int, graphical_stop.Process]:
    """Every process of the app's unit."""
    found = {}
    for root, _, _ in os.walk(CGROUP_ROOT / group[:group.index(unit) + len(unit)].lstrip("/")):
        try:
            pids = (Path(root) / "cgroup.procs").read_text().split()
        except OSError:
            continue
        for pid in map(int, pids):
            if (process := graphical_stop.process(pid)) is not None:
                found[pid] = process
    return found


def _tree(pid: int, processes: dict[int, graphical_stop.Process]) -> set[int]:
    tree = {pid}
    while children := {item.pid for item in processes.values() if item.parent in tree} - tree:
        tree |= children
    return tree


def _protected(pid: int) -> bool:
    try:
        return Path(os.readlink(f"/proc/{pid}/exe")).name.removesuffix(" (deleted)").lower() in PROTECTED
    except OSError:
        return True  # Not provably an app of this user.


def _members(window: dict, windows: Collection[dict], closing: Collection[int]) -> set[int]:
    """What to end: the whole unit, or only the window's own processes if it shares the unit with another app."""
    group = cgroup(window["pid"])
    if (unit := app_unit(group)) is None:
        return set()
    processes = _processes(group, unit)
    needed = {item["pid"] for item in windows if item["id"] not in closing}
    for members in (set(processes), _tree(window["pid"], processes)):
        if (window["pid"] in processes and not members & needed
                and all(processes[pid].uid == os.getuid() and not _protected(pid) for pid in members)):
            return members
    return set()


def _wait_exit(descriptors: list[int], seconds: float) -> None:
    poller = select.poll()
    for descriptor in descriptors:
        poller.register(descriptor, select.POLLIN)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and len(poller.poll(0)) < len(descriptors):
        time.sleep(.05)


def end_app(window: dict, windows: Collection[dict], closing: Collection[int]) -> bool:
    """Ask the app of a window to end, then kill what is left. False if it may not be ended."""
    descriptors = []
    try:
        for pid in _members(window, windows, closing):
            try:
                descriptors.append(os.pidfd_open(pid))
            except ProcessLookupError:
                pass
        for number, seconds in ((signal.SIGTERM, TERM_SECONDS), (signal.SIGKILL, 1)):
            for descriptor in descriptors:
                try:
                    signal.pidfd_send_signal(descriptor, number)
                except ProcessLookupError:
                    pass
            _wait_exit(descriptors, seconds)
        return bool(descriptors)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
