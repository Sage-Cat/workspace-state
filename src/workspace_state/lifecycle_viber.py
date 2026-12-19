"""Escalate only an archived, exclusively scoped Viber Snap after close timeout."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import os
from pathlib import Path
import re
import select
import signal
import stat

from . import graphical_stop, operations, social_apps, workspace_switch as switch
from .util import CommandError


_SNAP_SCOPE = re.compile(r"snap\.viber\.viber-[a-f0-9-]+\.scope\Z")
_SNAP_IMAGE = re.compile(r"/snap/viber/([0-9]+)/.+\Z")
_CGROUP_ROOT = Path("/sys/fs/cgroup")


def _scope_directory(group: object) -> Path:
    if not isinstance(group, str) or not group.startswith("/") or str(Path(group)) != group or ".." in Path(group).parts:
        raise CommandError("Invalid Viber scope identity")
    unit = switch._scope_unit(group)
    if not unit or not _SNAP_SCOPE.fullmatch(unit):
        raise CommandError("Viber does not belong to a verified dedicated Snap scope")
    return _CGROUP_ROOT / group.lstrip("/")


def _known_boot(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def receipt_scope(receipt: dict) -> dict | None:
    if receipt.get("method") != "viber-sigkill" and "viber_scope" not in receipt:
        return None
    scope = receipt.get("viber_scope")
    if (receipt.get("method") != "viber-sigkill" or receipt.get("action") != "close"
            or not isinstance(scope, dict) or not _known_boot(scope.get("boot_id"))):
        raise CommandError("Incomplete Viber escalation receipt; inspect recovery before retrying")
    _scope_directory(scope.get("group"))
    return scope


def require_empty(scope: dict) -> None:
    """Observe a durable earlier escalation without ever targeting its processes."""
    directory = _scope_directory(scope.get("group"))
    current = operations.boot_id()
    if not _known_boot(current) or not _known_boot(scope.get("boot_id")):
        raise CommandError("Viber scope boot identity is unverified")
    if scope["boot_id"] == current and (not _CGROUP_ROOT.is_dir() or not _empty(directory)):
        raise CommandError("Viber scope is still populated or unverified; finish closing it before retrying")


def _member(pid: int) -> tuple[graphical_stop.Process, str]:
    """Prove a same-user process is executing an immutable Viber Snap image."""
    identity = graphical_stop.process(pid)
    image = Path("/proc") / str(pid) / "exe"
    target = os.readlink(image)
    info = image.stat()
    if (identity is None or identity.uid != os.getuid() or not _SNAP_IMAGE.fullmatch(target)
            or not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or identity.executable != (info.st_dev, info.st_ino)):
        raise CommandError("Viber process executable or ownership cannot be verified")
    return identity, target


def _members(directory: Path, group: str, revision: str) -> dict[int, tuple[graphical_stop.Process, str]]:
    """Read every cgroup member; an unreadable or foreign member blocks escalation."""
    result = {}

    def walk_error(error: OSError) -> None:
        raise error

    for root, _, _ in os.walk(directory, onerror=walk_error):
        leaf = Path(root)
        relative = leaf.relative_to(directory)
        expected_group = group if relative == Path(".") else f"{group}/{relative}"
        for value in (leaf / "cgroup.procs").read_text().split():
            pid = int(value)
            if pid <= 0 or pid in result:
                raise CommandError("Viber scope membership is ambiguous")
            identity, target = _member(pid)
            if identity.group != expected_group or not target.startswith(f"/snap/viber/{revision}/"):
                raise CommandError("Viber scope contains a process outside its verified Snap revision")
            result[pid] = identity, target
    return result


def _verify_windows(shell: dict, window: dict, members: dict) -> None:
    # Include GNOME's dialogs and other non-regular windows, not just the
    # normal windows eligible for an archive. A second window blocks escalation.
    if (not shell.get("available") or not isinstance(shell.get("windows"), list)
            or not isinstance(shell.get("other_windows"), list)):
        raise CommandError("Complete GNOME inventory is required before Viber escalation")
    all_windows = [*shell["windows"], *shell["other_windows"]]
    if (any(not isinstance(other, dict) or type(other.get("id")) is not int or other["id"] <= 0
            or type(other.get("pid")) is not int or other["pid"] <= 0
            or not isinstance(other.get("app_ids", []), list)
            for other in all_windows) or len({other["id"] for other in all_windows}) != len(all_windows)):
        raise CommandError("Complete GNOME window process identities are required before Viber escalation")
    matches = social_apps.matching_windows(social_apps.APP_BY_ID["viber"], {"windows": all_windows})
    if (len(matches) != 1 or any(matches[0].get(field) != window[field]
                                for field in ("id", "pid", "workspace"))
            or matches[0].get("sticky") is not False
            or any(other.get("id") != window["id"] and other.get("pid") in members for other in all_windows)):
        raise CommandError("Viber has another window or its archived window identity changed")


def _empty(directory: Path) -> bool:
    try:
        events = dict(line.split(maxsplit=1) for line in (directory / "cgroup.events").read_text().splitlines())
    except FileNotFoundError:
        return not directory.exists()
    if events.get("populated") not in {"0", "1"}:
        raise CommandError("Viber scope population cannot be verified")
    return events["populated"] == "0"


def force_close(window: dict, *, inventory: Callable[[], dict], before_effect: Callable[[], None],
                record_scope: Callable[[dict], None]) -> None:
    """Kill only exact, pinned members of the sole archived Viber window's scope.

    A newly joined or forked process is never implicitly targeted: exit and an
    empty cgroup must both be observed before the operation can complete.
    """
    pid = window["pid"]
    owner = _member(pid)
    identity, target = owner
    group = identity.group
    directory = _scope_directory(group)
    if Path(target).name.lower() != "viber":
        raise CommandError("Viber does not belong to a verified dedicated Snap scope")
    revision = _SNAP_IMAGE.fullmatch(target)[1]
    members = _members(directory, group, revision)
    if members.get(pid) != owner:
        raise CommandError("Viber scope owner changed before escalation")
    _verify_windows(inventory(), window, members)
    with ExitStack() as stack:
        descriptors = {}
        for member in members:
            descriptors[member] = descriptor = os.pidfd_open(member)
            stack.callback(os.close, descriptor)
        boot_id = operations.boot_id()
        if not _known_boot(boot_id):
            raise CommandError("Viber scope boot identity is unverified")
        record_scope({"group": group, "boot_id": boot_id})
        before_effect()
        _verify_windows(inventory(), window, members)
        if _members(directory, group, revision) != members:
            raise CommandError("Viber scope membership changed before escalation")
        for descriptor in descriptors.values():
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            except ProcessLookupError:
                pass  # This pinned process has already exited.
        poller = select.poll()
        for descriptor in descriptors.values():
            poller.register(descriptor, select.POLLIN)
        if not switch._wait_until(lambda: len(poller.poll(0)) == len(descriptors) and _empty(directory),
                                  switch.CLOSE_WAIT_SECONDS):
            raise CommandError("Viber scope did not become empty after escalation")
