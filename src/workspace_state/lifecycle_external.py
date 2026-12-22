"""Explicit shutdown requests for independently owned external applications.

Lifecycle never launches these applications or signals their processes. The
configured helper must prove its own resource ownership before stopping it.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import select
import selectors
import signal
import subprocess
import time

from . import graphical_stop, lifecycle_force
from .lifecycle_store import StateError, Workspace, external_window_ids

TIMEOUT = 120
RESULT_LIMIT = 4096


class ExternalStopUncertain(StateError):
    """The helper may have begun stopping its resource without proving release."""


class ExternalStopBlocked(StateError):
    """The owner explicitly refused shutdown before starting it."""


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


def _wait_result(process: subprocess.Popen) -> tuple[int, bytes, bool]:
    """Drain both streams without retaining an unbounded diagnostic."""
    deadline = time.monotonic() + TIMEOUT
    result = bytearray()
    truncated = False
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stderr, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, TIMEOUT)
            for key, _ in selector.select(remaining):
                data = os.read(key.fd, 16384)
                if not data:
                    selector.unregister(key.fileobj)
                elif key.fileobj is process.stdout:
                    available = RESULT_LIMIT - len(result)
                    result.extend(data[:available])
                    truncated |= len(data) > available
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, TIMEOUT)
        return process.wait(timeout=remaining), bytes(result), truncated


def _owner_result(result: int, stdout: bytes, truncated: bool) -> None:
    """Recognize only versioned owner claims, never surface arbitrary output."""
    if truncated:
        raise ExternalStopUncertain("external stop helper result was oversized; its resource state is unverified")
    lines = stdout.strip().splitlines()
    if not any(line.lstrip().startswith(b"{") for line in lines):
        return

    def unique_object(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError
        return value

    try:
        if len(lines) == 2:
            started = json.loads(lines[0], object_pairs_hook=unique_object)
            if started != {"version": 1, "outcome": "started"} or type(started["version"]) is not int:
                raise ValueError
            report = json.loads(lines[1], object_pairs_hook=unique_object)
        else:
            report = json.loads(stdout, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        report = None
    if isinstance(report, dict) and type(report.get("version")) is int and report["version"] == 1:
        if report == {"version": 1, "outcome": "verified"} and result == 0:
            return
        if result > 0 and report == {"version": 1, "outcome": "blocked", "reason": "busy"}:
            raise ExternalStopBlocked("external application owner reports active user windows or work; shutdown was not started")
        if result > 0 and report == {"version": 1, "outcome": "blocked", "reason": "verification-failed"}:
            raise ExternalStopBlocked("external application owner could not verify safe shutdown; shutdown was not started")
        if result > 0 and report == {"version": 1, "outcome": "uncertain", "reason": "shutdown-unverified"}:
            raise ExternalStopUncertain("external application owner could not verify resource release")
    raise ExternalStopUncertain("external stop helper returned an invalid or inconsistent result; its resource state is unverified")


def _viewer_exited(descriptor: int, timeout: int) -> bool:
    try:
        return bool(select.select([descriptor], [], [], timeout)[0])
    except OSError as error:
        raise ExternalStopUncertain("external viewer exit could not be verified") from error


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
                "WSCTL_EXTERNAL_EXECUTABLE_INODE": str(target.process.executable[1]),
                "WSCTL_EXTERNAL_RESULT_VERSION": "1"})
    try:
        descriptor = os.pidfd_open(target.process.pid)
    except OSError as error:
        raise StateError("external viewer identity could not be pinned") from error
    try:
        if graphical_stop.process(target.process.pid) != target.process:
            raise StateError("external viewer identity changed before helper invocation")
        try:
            process = subprocess.Popen(target.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=env, start_new_session=True)
        except OSError as error:
            raise StateError("external stop helper could not be started") from error
        try:
            result, stdout, truncated = _wait_result(process)
        except subprocess.TimeoutExpired as error:
            _stop_worker(process)
            raise ExternalStopUncertain("external stop helper timed out; its resource state is unverified") from error
        except (OSError, ValueError, RuntimeError) as error:
            _stop_worker(process)
            raise ExternalStopUncertain("external stop helper result could not be read; its resource state is unverified") from error
        except BaseException:
            _stop_worker(process)
            raise
        finally:
            process.stdout.close()
            process.stderr.close()
        try:
            _owner_result(result, stdout, truncated)
        except ExternalStopBlocked as error:
            if _viewer_exited(descriptor, 0):
                raise ExternalStopUncertain("external viewer exited despite a blocked owner result; its resource state is unverified") from error
            raise
        if result:
            if result < 0 or _viewer_exited(descriptor, 0):
                raise ExternalStopUncertain(f"external stop helper exited {result}; its resource state is unverified")
            raise StateError(f"external stop helper exited {result}; verify the external application before retrying")
        if not _viewer_exited(descriptor, 2):
            raise ExternalStopUncertain("external viewer process is still present after helper completion")
    finally:
        os.close(descriptor)
