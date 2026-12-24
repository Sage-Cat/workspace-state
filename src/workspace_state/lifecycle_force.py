"""End only verified application-scope processes of a departing workspace."""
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


_SNAP_VIBER_SCOPE = re.compile(r"snap\.viber\.viber-[a-f0-9-]+\.scope\Z")
_GRAPHICAL_SERVICE = re.compile(r"wsctl-app-[A-Za-z0-9_.-]{1,40}-[0-9a-f]{8}\.service\Z")
_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROTECTED_IMAGES = frozenset({
    "gnome-shell", "gnome-session", "gnome-session-binary", "xwayland", "xorg",
    "systemd", "dbus-daemon", "dbus-broker", "dbus-broker-launch", "gdm", "gdm-wayland-session",
    "gnome-keyring-daemon", "ssh-agent", "sshd", "gpg-agent", "pipewire", "pipewire-pulse",
    "wireplumber", "pulseaudio", "xdg-desktop-portal", "at-spi-bus-launcher", "at-spi2-registryd", "tmux",
    "kitty", "agent-deck",
})
_PROTECTED_PREFIXES = ("systemd-", "gnome-session-", "gnome-shell-", "dbus-", "xdg-desktop-portal-", "gdm-")


def _scope_directory(group: object) -> Path:
    if (not isinstance(group, str) or not group.startswith("/") or group.startswith("//")
            or str(Path(group)) != group or ".." in Path(group).parts):
        raise CommandError("Invalid application scope identity")
    parts = Path(group).parts
    if not (switch._scope_unit(group) or (_GRAPHICAL_SERVICE.fullmatch(parts[-1])
                                        and f"user@{os.getuid()}.service" in parts[:-1])):
        raise CommandError("Window does not belong to a verified dedicated application scope")
    return _CGROUP_ROOT / group.lstrip("/")


def _known_boot(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _protected_image(target: str) -> bool:
    name = Path(target).name.lower().removesuffix(" (deleted)")
    return name in _PROTECTED_IMAGES or name.startswith(_PROTECTED_PREFIXES)


def _valid_members(proof: dict) -> bool:
    members = proof.get("members")
    group = proof["group"]
    return isinstance(members, dict) and bool(members) and all(
        isinstance(pid, str) and pid.isdecimal() and int(pid) > 0
        and isinstance(value, dict) and type(value.get("started")) is int and value["started"] > 0
        and isinstance(value.get("executable"), list) and len(value["executable"]) == 2
        and all(type(part) is int and part >= 0 for part in value["executable"])
        and type(value.get("uid")) is int and value["uid"] == os.getuid()
        and isinstance(value.get("group"), str)
        and (value["group"] == group or value["group"].startswith(group + "/"))
        and isinstance(value.get("target"), str) and value["target"].startswith("/")
        and not _protected_image(value["target"])
        for pid, value in members.items())


def receipt_scope(receipt: dict) -> dict | None:
    """Read both the current close receipt and the legacy Viber-only receipt."""
    method = receipt.get("method")
    if method not in {"scope-close", "scope-sigkill", "viber-sigkill"} and not (
            "force_scope" in receipt or "viber_scope" in receipt):
        return None
    legacy = method == "viber-sigkill"
    scope = receipt.get("viber_scope" if legacy else "force_scope")
    if (method not in {"scope-close", "scope-sigkill", "viber-sigkill"} or receipt.get("action") != "close"
            or ("force_scope" if legacy else "viber_scope") in receipt
            or not isinstance(scope, dict) or not _known_boot(scope.get("boot_id"))):
        raise CommandError("Incomplete application scope receipt; inspect recovery before retrying")
    _scope_directory(scope.get("group"))
    if legacy:
        if not _SNAP_VIBER_SCOPE.fullmatch(Path(scope["group"]).name):
            raise CommandError("Invalid earlier Viber escalation scope")
    elif not _valid_members(scope):
        raise CommandError("Incomplete recorded application scope members")
    return scope


def require_empty(scope: dict) -> None:
    """Observe a recorded earlier scope without targeting its processes."""
    directory = _scope_directory(scope.get("group"))
    current = operations.boot_id()
    if not _known_boot(current) or not _known_boot(scope.get("boot_id")):
        raise CommandError("Application scope boot identity is unverified")
    if scope["boot_id"] == current and (not _CGROUP_ROOT.is_dir() or not _empty(directory)):
        raise CommandError("Application scope is still populated or unverified; finish closing it before retrying")


def shared_scope_retained(window: dict, scope: dict, shell: dict) -> bool:
    """Prove that an absent original's scope still serves a live native window.

    Retention is a resource outcome, not authority to signal any member. A
    positively identified surviving process from the prepared scope must own
    another window. Unknown or recycled identities cannot prove retention.
    """
    if scope.get("boot_id") != operations.boot_id() or not _valid_members(scope):
        return False
    all_windows = _all_windows(shell)
    if _original_present(all_windows, window):
        return False
    known_pids = {str(other["pid"]) for other in all_windows}.intersection(scope["members"])
    if not known_pids:
        return False
    directory = _scope_directory(scope["group"])
    if not _CGROUP_ROOT.is_dir() or _empty(directory):
        return False
    members = _members(directory, scope["group"])
    proof = _member_proof(members)
    return any(pid in proof and scope["members"][pid] == proof[pid] for pid in known_pids)


def verify_scope_retained(receipt: dict, shell: dict) -> bool:
    if (receipt.get("method") != "scope-close" or receipt.get("state") != "verified"
            or receipt.get("scope_outcome") != "shared-retained"
            or receipt.get("epoch") != shell.get("enable_epoch")
            or not isinstance(receipt.get("witness"), dict)):
        return False
    return shared_scope_retained(receipt["witness"], receipt_scope(receipt), shell)


def check_scope_history(scope: dict, receipts: dict, *, members: bool = True) -> None:
    """A later window in the same group cannot expand earlier signal authority."""
    for receipt in receipts.values():
        previous = receipt_scope(receipt)
        if previous is None or any(previous[key] != scope[key] for key in ("group", "boot_id")):
            continue
        if (receipt["method"] != "scope-close" or receipt.get("scope_outcome") == "shared-retained"
                or members and any(previous["members"].get(pid) != identity
                                   for pid, identity in scope["members"].items())):
            raise CommandError("Application scope cannot be reauthorized after an earlier close request")


def _member(pid: int) -> tuple[graphical_stop.Process, str]:
    """Prove a same-user process has an exact executable and start identity."""
    identity = graphical_stop.process(pid)
    image = Path("/proc") / str(pid) / "exe"
    target = os.readlink(image)
    info = image.stat()
    if (identity is None or identity.uid != os.getuid() or not target.startswith("/")
            or not stat.S_ISREG(info.st_mode) or identity.executable != (info.st_dev, info.st_ino)):
        raise CommandError("Application process executable or ownership cannot be verified")
    if _protected_image(target):
        raise CommandError("Application scope contains a protected system, session or terminal process")
    return identity, target


def _members(directory: Path, group: str) -> dict[int, tuple[graphical_stop.Process, str]]:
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
                raise CommandError("Application scope membership is ambiguous")
            identity, target = _member(pid)
            if identity.group != expected_group:
                raise CommandError("Application scope member moved outside its verified cgroup")
            result[pid] = identity, target
    return result


def _member_proof(members: dict[int, tuple[graphical_stop.Process, str]]) -> dict:
    # Parent PID is deliberately excluded: an unchanged process may have been
    # reparented after its application window or main process closed.
    return {str(pid): {"started": identity.started, "executable": list(identity.executable),
                       "uid": identity.uid, "group": identity.group, "target": target}
            for pid, (identity, target) in members.items()}


def _all_windows(shell: dict) -> list[dict]:
    if (not shell.get("available") or not isinstance(shell.get("windows"), list)
            or not isinstance(shell.get("other_windows"), list)):
        raise CommandError("Complete GNOME inventory is required before application escalation")
    all_windows = [*shell["windows"], *shell["other_windows"]]
    if (any(not isinstance(other, dict) or type(other.get("id")) is not int or other["id"] <= 0
            or type(other.get("pid")) is not int or other["pid"] <= 0
            for other in all_windows) or len({other["id"] for other in all_windows}) != len(all_windows)):
        raise CommandError("Complete GNOME window process identities are required before application escalation")
    return all_windows


def _original_present(all_windows: list[dict], window: dict) -> bool:
    original = next((other for other in all_windows if other["id"] == window["id"]), None)
    if original is None:
        return False
    if (original["pid"] != window["pid"] or original.get("workspace") != window["workspace"]
            or original.get("sticky") is not False):
        raise CommandError("Application window identity or workspace changed before escalation")
    return True


def _verify_windows(all_windows: list[dict], window: dict, members: dict, *, present: bool) -> None:
    if _original_present(all_windows, window) != present:
        raise CommandError("Application window presence changed before escalation")
    for other in all_windows:
        if other["pid"] not in members:
            continue
        if not present or other.get("workspace") != window["workspace"] or other.get("sticky") is not False:
            raise CommandError("Application scope has another window outside the authorized close")


def _empty(directory: Path) -> bool:
    try:
        events = dict(line.split(maxsplit=1) for line in (directory / "cgroup.events").read_text().splitlines())
    except FileNotFoundError:
        return not directory.exists()
    if events.get("populated") not in {"0", "1"}:
        raise CommandError("Application scope population cannot be verified")
    return events["populated"] == "0"


def _inspect_live(window: dict, all_windows: list[dict]) -> tuple[dict, dict]:
    pid = window["pid"]
    owner = _member(pid)
    group = owner[0].group
    directory = _scope_directory(group)
    members = _members(directory, group)
    if members.get(pid) != owner:
        raise CommandError("Application scope owner changed before escalation")
    _verify_windows(all_windows, window, members, present=True)
    current = operations.boot_id()
    if not _known_boot(current):
        raise CommandError("Application scope boot identity is unverified")
    return {"group": group, "boot_id": current, "members": _member_proof(members)}, members


def prepare_scope(window: dict, *, inventory: Callable[[], dict]) -> dict:
    """Observe an exclusive, complete application scope before a native close."""
    proof, _ = _inspect_live(window, _all_windows(inventory()))
    return proof


def _parent(pid: int) -> int:
    """The parent process, from the world-readable status of any user's process."""
    try:
        return int((Path("/proc") / str(pid) / "stat").read_text().rsplit(") ", 1)[1].split()[1])
    except FileNotFoundError:
        return 0


def prepare_process(window: dict, *, inventory: Callable[[], dict], closing: Callable[[], set[int]]) -> dict:
    """Prove one application's own process tree inside a scope it only shares.

    A desktop app started by another application lives in that application's
    scope. Only the window's process and its descendants are authorized, and
    only when the process runs a configured executable of the window's app, is
    not the scope's main process, and no window outside the closing set belongs
    to the tree.
    """
    all_windows = _all_windows(inventory())
    if not _original_present(all_windows, window):
        raise CommandError("Application window disappeared before its process was verified")
    pid = window["pid"]
    owner, target = _member(pid)
    apps = [app for app in social_apps.configured_apps() if social_apps.matching_windows(app, {"windows": [
        next(other for other in all_windows if other["id"] == window["id"])]})]
    if len(apps) != 1 or Path(target).name.lower() not in apps[0].executables:
        raise CommandError("The window process is not a configured executable of its application")
    directory = _scope_directory(owner.group)
    processes = {}
    for root, _, _ in os.walk(directory):
        for value in (Path(root) / "cgroup.procs").read_text().split():
            found = graphical_stop.process(int(value))
            if found is not None:
                processes[found.pid] = found
    if pid not in processes:
        raise CommandError("The window process left its application scope")
    # The main process: the one the scope is named after, and the oldest one.
    named = re.search(r"-([0-9]+)\.scope\Z", Path(owner.group).name)
    main = {min(processes.values(), key=lambda item: (item.started, item.pid)).pid}
    if named:
        main.add(int(named[1]))
    if pid in main:
        raise CommandError("The window process is the main process of a shared application scope")
    tree = {pid}
    while added := {child.pid for child in processes.values() if child.parent in tree} - tree:
        tree |= added
    outside = closing()
    for other in all_windows:
        if other["id"] in outside:
            continue
        current, seen = other["pid"], set()
        while current > 1 and current not in seen:
            if current in tree:
                raise CommandError("The window's process tree also owns a window outside the authorized close")
            seen.add(current)
            current = _parent(current)
    current_boot = operations.boot_id()
    if not _known_boot(current_boot):
        raise CommandError("Application process boot identity is unverified")
    return {"group": owner.group, "boot_id": current_boot,
            "members": _member_proof({member: _member(member) for member in sorted(tree)})}


def kill_process(window: dict, proof: dict, *, inventory: Callable[[], dict], closing: Callable[[], set[int]],
                 before_effect: Callable[[], None]) -> None:
    """End exactly the proven tree: SIGTERM, a bounded wait, then SIGKILL."""
    with ExitStack() as stack:
        descriptors = []
        for member in proof["members"]:
            descriptor = os.pidfd_open(int(member))
            descriptors.append(descriptor)
            stack.callback(os.close, descriptor)

        def exited() -> bool:
            poller = select.poll()
            for descriptor in descriptors:
                poller.register(descriptor, select.POLLIN)
            return len([fd for fd, event in poller.poll(0) if event & select.POLLIN]) == len(descriptors)

        for number in (signal.SIGTERM, signal.SIGKILL):
            before_effect()
            if number == signal.SIGTERM and prepare_process(window, inventory=inventory, closing=closing) != proof:
                raise CommandError("Application process tree changed before escalation")
            for descriptor in descriptors:
                try:
                    signal.pidfd_send_signal(descriptor, number)
                except ProcessLookupError:
                    pass  # This pinned process has already exited.
            if switch._wait_until(exited, switch.CLOSE_WAIT_SECONDS):
                return
        raise CommandError("Application process did not exit after escalation")


def force_close(window: dict, *, inventory: Callable[[], dict], before_effect: Callable[[], None],
                record_scope: Callable[[dict], None], prepared_scope: dict | None = None) -> None:
    """Pin exact application-scope processes, recheck exclusivity, send SIGKILL.

    An absent original window can only authorize the previously observed same
    scope and its surviving, unchanged processes. A newly joined process is
    never implicitly targeted. Success also requires an empty cgroup.
    """
    all_windows = _all_windows(inventory())
    present = _original_present(all_windows, window)
    if present:
        proof, members = _inspect_live(window, all_windows)
        if prepared_scope is not None:
            if any(prepared_scope.get(key) != proof[key] for key in ("group", "boot_id")):
                raise CommandError("Application scope changed after the native close request")
            elif "members" in prepared_scope:
                owner_pid = str(window["pid"])
                if (not _valid_members(prepared_scope)
                        or prepared_scope["members"].get(owner_pid) != proof["members"].get(owner_pid)):
                    raise CommandError("Application scope owner identity changed after the native close request")
                if any(prepared_scope["members"].get(pid) != value for pid, value in proof["members"].items()):
                    raise CommandError("Application scope contains an unverified process after its native close request")
    else:
        if not isinstance(prepared_scope, dict):
            raise CommandError("Absent application window has no previously verified scope")
        group = prepared_scope.get("group")
        directory = _scope_directory(group)
        current = operations.boot_id()
        if not _known_boot(current) or not _known_boot(prepared_scope.get("boot_id")):
            raise CommandError("Application scope boot identity is unverified")
        if prepared_scope["boot_id"] != current or (_CGROUP_ROOT.is_dir() and _empty(directory)):
            require_empty(prepared_scope)
            return
        if not _valid_members(prepared_scope) or str(window["pid"]) not in prepared_scope["members"]:
            raise CommandError("Absent application window has no exact recorded process identities")
        members = _members(directory, group)
        proof = {"group": group, "boot_id": current, "members": _member_proof(members)}
        if any(prepared_scope["members"].get(pid) != value for pid, value in proof["members"].items()):
            raise CommandError("Application scope contains an unverified process after its window closed")
        _verify_windows(all_windows, window, members, present=False)
    group = proof["group"]
    directory = _scope_directory(group)
    if not members:
        require_empty(proof)
        return
    with ExitStack() as stack:
        descriptors = []
        for member in members:
            descriptor = os.pidfd_open(member)
            descriptors.append(descriptor)
            stack.callback(os.close, descriptor)
        record_scope(proof)
        before_effect()
        _verify_windows(_all_windows(inventory()), window, members, present=present)
        if _member_proof(_members(directory, group)) != proof["members"]:
            raise CommandError("Application scope membership changed before escalation")
        for descriptor in descriptors:
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            except ProcessLookupError:
                pass  # This pinned process has already exited.
        poller = select.poll()
        for descriptor in descriptors:
            poller.register(descriptor, select.POLLIN)
        if not switch._wait_until(lambda: len([fd for fd, event in poller.poll(0) if event & select.POLLIN]) == len(descriptors)
                                  and _empty(directory), switch.CLOSE_WAIT_SECONDS):
            raise CommandError("Application scope did not become empty after escalation")
