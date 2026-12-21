"""Explicit shutdown requests for independently owned external applications.

Lifecycle never launches these applications or signals their processes. The
configured helper must prove its own resource ownership before stopping it.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import select
import signal
import subprocess

from . import graphical_stop, lifecycle_force
from .lifecycle_store import StateError, Workspace, external_window_ids

TIMEOUT = 120


class ExternalStopUncertain(StateError):
    """The helper may have begun stopping its resource before the timeout."""


@dataclass(frozen=True)
class Target:
    alias: str
    argv: tuple[str, ...]
    window_id: int
    workspace_index: int
    process: graphical_stop.Process

    def receipt(self, boot: str, epoch: str, state: str) -> dict:
        return {"state": state, "boot_id": boot, "epoch": epoch, "window_id": self.window_id,
                "pid": self.process.pid, "start_ticks": self.process.started,
                "cgroup": self.process.group, "executable": list(self.process.executable)}


def plan(workspace: Workspace, shell: dict, slot: dict | None, aliases: tuple[str, ...]) -> list[Target]:
    """Prove every current external window has one independent configured hook."""
    external = external_window_ids(shell, slot, aliases)
    if not external:
        return []
    if not workspace.external_stop_argv:
        raise StateError("external application windows remain in this workspace; move or close them manually before parking")
    inventory = lifecycle_force._all_windows(shell)
    hooks = dict(workspace.external_stop_argv)
    regular = {window["id"] for window in shell["windows"]}
    targets = []
    used_aliases = set()
    for window in sorted((row for row in inventory if row["id"] in external), key=lambda row: row["id"]):
        matched = {value.casefold() for key in ("app_id", "wm_class")
                   if isinstance(value := window.get(key), str) and value.casefold() in hooks}
        if len(matched) != 1:
            raise StateError("external application windows remain without exactly one configured stop helper")
        alias = next(iter(matched))
        pid = window["pid"]
        if (alias in used_aliases or window["id"] not in regular or window.get("sticky") is not False
                or sum(row["pid"] == pid for row in inventory) != 1):
            raise StateError("external application window or process identity is ambiguous; no stop helper was authorized")
        identity = graphical_stop.process(pid)
        if (identity is None or identity.pid != pid or identity.uid != os.getuid() or identity.started <= 0
                or not identity.group.startswith("/")):
            raise StateError("external application process identity or ownership could not be verified")
        used_aliases.add(alias)
        targets.append(Target(alias, hooks[alias], window["id"], slot["index"], identity))
    return targets


def _stop_worker(process: subprocess.Popen) -> None:
    # Only the helper's own private process group is terminated on interruption.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def invoke(target: Target, workspace: Workspace, boot: str, epoch: str) -> None:
    """Run a private configured helper synchronously with a bounded lifetime."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("WSCTL_EXTERNAL_")}
    env.update({"WSCTL_EXTERNAL_WINDOW_ID": str(target.window_id),
                "WSCTL_EXTERNAL_WINDOW_PID": str(target.process.pid),
                "WSCTL_EXTERNAL_START_TICKS": str(target.process.started),
                "WSCTL_EXTERNAL_CGROUP": target.process.group,
                "WSCTL_EXTERNAL_BOOT_ID": boot, "WSCTL_EXTERNAL_EPOCH": epoch,
                "WSCTL_EXTERNAL_APP_ID": target.alias,
                "WSCTL_EXTERNAL_WORKSPACE_ID": workspace.id, "WSCTL_EXTERNAL_WORKSPACE_NAME": workspace.name,
                "WSCTL_EXTERNAL_EXECUTABLE_DEVICE": str(target.process.executable[0]),
                "WSCTL_EXTERNAL_EXECUTABLE_INODE": str(target.process.executable[1])})
    try:
        descriptor = os.pidfd_open(target.process.pid)
    except OSError as error:
        raise StateError("external viewer identity could not be pinned") from error
    try:
        if graphical_stop.process(target.process.pid) != target.process:
            raise StateError("external viewer identity changed before helper invocation")
        try:
            process = subprocess.Popen(target.argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        except OSError as error:
            raise StateError("external stop helper could not be started") from error
        try:
            result = process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired as error:
            _stop_worker(process)
            raise ExternalStopUncertain("external stop helper timed out; its resource state is unverified") from error
        except BaseException:
            _stop_worker(process)
            raise
        if result:
            raise StateError(f"external stop helper exited {result}; verify the external application before retrying")
        if not select.select([descriptor], [], [], 2)[0]:
            raise StateError("external viewer process is still present after helper completion")
    finally:
        os.close(descriptor)
