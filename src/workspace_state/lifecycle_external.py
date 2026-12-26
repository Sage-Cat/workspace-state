"""Stop an application that has its own way to shut down, such as the viewer of a virtual machine."""
from __future__ import annotations

import json
import os
import signal
import subprocess

from . import graphical_stop, operations
from .lifecycle_store import Workspace
from .steps import NotDone

HELPER_SECONDS = 120


def helper(workspace: Workspace, window: dict) -> tuple[str, tuple[str, ...]] | None:
    """The configured application ID and command for this window."""
    names = {str(window.get(key) or "").casefold() for key in ("app_id", "wm_class")}
    return next(((alias, argv) for alias, argv in workspace.external_stop_argv if alias in names), None)


def stop(workspace: Workspace, window: dict, epoch: str, label: str) -> None:
    """Run the helper once. It gets the identity of the window and answers with one line of JSON."""
    alias, argv = helper(workspace, window)
    identity = graphical_stop.process(window["pid"])
    if identity is None:
        return  # It has just ended.
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True, env={
        **{key: value for key, value in os.environ.items() if not key.startswith("WSCTL_EXTERNAL_")},
        "WSCTL_EXTERNAL_WINDOW_ID": str(window["id"]), "WSCTL_EXTERNAL_WINDOW_PID": str(window["pid"]),
        "WSCTL_EXTERNAL_START_TICKS": str(identity.started), "WSCTL_EXTERNAL_CGROUP": identity.group,
        "WSCTL_EXTERNAL_BOOT_ID": operations.boot_id(), "WSCTL_EXTERNAL_EPOCH": epoch,
        "WSCTL_EXTERNAL_APP_ID": alias, "WSCTL_EXTERNAL_WORKSPACE_ID": workspace.id,
        "WSCTL_EXTERNAL_WORKSPACE_NAME": workspace.name,
        "WSCTL_EXTERNAL_EXECUTABLE_DEVICE": str(identity.executable[0]),
        "WSCTL_EXTERNAL_EXECUTABLE_INODE": str(identity.executable[1]), "WSCTL_EXTERNAL_RESULT_VERSION": "1"})
    try:
        output, _ = process.communicate(timeout=HELPER_SECONDS)
    except subprocess.TimeoutExpired as error:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise NotDone(f"{label} did not stop in time") from error
    try:
        answer = json.loads(output.splitlines()[-1])
    except (IndexError, ValueError):
        answer = {}
    if isinstance(answer, dict) and answer.get("outcome") == "blocked":
        raise NotDone(f"{label} is still in use and stays open" if answer.get("reason") == "busy"
                      else f"{label} refused to stop and stays open")
    if process.returncode:
        raise NotDone(f"{label} could not be stopped")
