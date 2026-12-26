"""systemd units of the workspaces: their own background services, and the CPU weight of every app."""
from __future__ import annotations

from collections.abc import Collection, Iterable
import hashlib
import os
from pathlib import Path
import re

from .lifecycle_store import Application, Workspace
from .steps import NotDone
from .util import CommandError, run

SYSTEMCTL = "/usr/bin/systemctl"
CGROUP_ROOT = Path("/sys/fs/cgroup")
UNIT = re.compile(r"[A-Za-z0-9:_.\\@-]+\.(?:service|scope)\Z")


def slice_name(workspace: Workspace) -> str:
    return f"wsctllifecycle{hashlib.sha256(workspace.id.encode()).hexdigest()[:20]}.slice"


def _unit(workspace: Workspace, app: Application) -> str:
    return f"{slice_name(workspace).removesuffix('.slice')}-{app.id}.service"


def states(workspace: Workspace, apps: Collection[Application]) -> dict[str, str]:
    """running, stopped or unknown for each configured service."""
    if not apps:
        return {}
    try:
        lines = run([SYSTEMCTL, "--user", "show", "--property=ActiveState", "--value",
                     *(_unit(workspace, app) for app in apps)], timeout=5).split()
    except (CommandError, OSError):
        lines = []
    if len(lines) != len(apps):
        return {app.id: "unknown" for app in apps}
    return {app.id: "running" if line == "active" else "stopped" for app, line in zip(apps, lines)}


def start(workspace: Workspace, app: Application) -> None:
    """Start one configured service in the slice of its workspace; a running one stays as it is."""
    unit = _unit(workspace, app)
    try:
        if states(workspace, [app])[app.id] == "running":
            return
        run(["/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--expand-environment=no", f"--unit={unit}",
             f"--slice={slice_name(workspace)}", "--property=Type=exec", "--property=ExitType=cgroup",
             "--property=TimeoutStopSec=8s", "--", *app.argv], timeout=15)
    except (CommandError, OSError) as error:
        raise NotDone(f"{app.id} did not start") from error


def stop_all(workspace: Workspace) -> None:
    """End every service of a parked workspace with its slice."""
    try:
        run([SYSTEMCTL, "--user", "stop", slice_name(workspace)], timeout=12)
    except (CommandError, OSError) as error:
        raise NotDone("its services did not stop") from error


def cgroup(pid: object) -> str | None:
    try:
        return next((line[3:].strip() for line in (Path("/proc") / str(pid) / "cgroup").read_text().splitlines()
                     if line.startswith("0::")), None)
    except OSError:
        return None


def app_unit(group: str | None) -> str | None:
    """The unit of one desktop app under the user manager; never the session, GNOME Shell or a bus."""
    parts = (group or "").strip("/").split("/")
    if f"user@{os.getuid()}.service" not in parts or not any(
            re.fullmatch(r"app(-.+)?\.slice", part) for part in parts[:-1]):
        return None
    return next((part for part in parts if UNIT.fullmatch(part) and not part.startswith("user@")), None)


def _set_weights(unit: str, group: Path, cpu: int, io: int | None) -> None:
    properties = []
    for name, weight, current in (("CPUWeight", cpu, "cpu.weight"), ("IOWeight", io, "io.weight")):
        try:
            if weight is not None and (group / current).read_text().split()[-1:] != [str(weight)]:
                properties.append(f"{name}={weight}")
        except OSError:
            pass  # The controller is not enabled here.
    if properties:
        try:
            run([SYSTEMCTL, "--user", "set-property", "--runtime", unit, *properties], timeout=5)
        except (CommandError, OSError):
            pass  # The app has just ended.


def set_weights(windows: Iterable[tuple[object, int]], slices: Iterable[tuple[Workspace, str]]) -> None:
    """Give each app the highest weight of its windows, listed as (pid, weight), and each slice its own."""
    apps: dict[str, tuple[str, int]] = {}
    for pid, weight in windows:
        group = cgroup(pid)
        if (unit := app_unit(group)) is not None:
            path = group[:group.index(unit) + len(unit)]
            apps[path] = (unit, max(weight, apps.get(path, (unit, 0))[1]))
    for path, (unit, weight) in apps.items():
        _set_weights(unit, CGROUP_ROOT / path.lstrip("/"), weight, None)
    base = CGROUP_ROOT / f"user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service"
    for workspace, state in slices:
        _set_weights(slice_name(workspace), base / slice_name(workspace),
                     workspace.cpu_weight(state), workspace.io_weight(state))
