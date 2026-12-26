from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Iterable


class CommandError(RuntimeError):
    pass


WORKSPACE_LAUNCH_ENV = "WSCTL_WORKSPACE_LAUNCH"


def checked_path(value: object, label: str = "path") -> Path:
    """Accept only real path text, so a stand-in object never names a directory."""
    if not isinstance(value, (str, Path)) or not str(value) or "\0" in str(value):
        raise TypeError(f"{label} must be a non-empty str or Path, not {type(value).__name__}")
    return Path(value)


# Fixed at import: a test that clears os.environ must not turn the missing
# runtime directory into the live /run/user/<uid>.
_TEST_RUN = bool(os.environ.get("WSCTL_TEST_RUN"))


def runtime_home() -> Path:
    """The XDG runtime directory; under the test runner an unset one is an error, never the live one."""
    value = os.environ.get("XDG_RUNTIME_DIR")
    if value:
        return checked_path(value, "XDG_RUNTIME_DIR")
    if _TEST_RUN:
        raise RuntimeError("XDG_RUNTIME_DIR is unset during a test run; refusing the live /run/user directory")
    return Path(f"/run/user/{os.getuid()}")


def environment_path(name: str, default: object) -> Path:
    """An XDG directory: unset or empty means the default, as the XDG specification says."""
    value = os.environ.get(name)
    return checked_path(value if value else default, name)


def checked_component(value: object, label: str = "path component") -> str:
    """One directory-name part: text without separators, never an object's repr."""
    if not isinstance(value, str) or not value or "/" in value or "\0" in value or value in {".", ".."}:
        raise TypeError(f"{label} must be a plain non-empty str, not {type(value).__name__}")
    return value


# The CPU weight of the workspace that the running step opens a window for.
LAUNCH_CPU_WEIGHT: ContextVar[int | None] = ContextVar("launch_cpu_weight", default=None)


def launch_graphical_service(
    args: Iterable[str], purpose: str, *, workspace_launch: str | None = None,
    environment: dict[str, str] | None = None, graceful: bool = False,
) -> str:
    """Launch one GUI process tree outside the finite restore-worker cgroup.

    ExitType=cgroup is essential for Chromium: GNOME may move the browser's
    main process into its application scope after it starts, while renderer
    children remain in the original unit. The transient unit must stay alive
    until that remaining cgroup is empty instead of killing those children
    when the original main PID moves away.
    """
    from . import operations
    context = operations.current()
    if context is not None and context.mode == "startup":
        from .startup_control import check_abort
        check_abort(context)
    command = list(args)
    # Derive the helper from the same immutable package as this launcher; a
    # next-login release switch must not replace a running unit's stop logic.
    helper = str(Path(__file__).resolve().with_name("graphical_stop.py"))
    helper = helper.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
    component = re.sub(r"[^A-Za-z0-9_.-]+", "-", purpose).strip("-.")[:40] or "gui"
    unit = f"wsctl-app-{component}-{uuid.uuid4().hex[:8]}.service"
    invocation = [
        "/usr/bin/systemd-run", "--user", "--quiet", "--collect",
        "--service-type=exec", f"--unit={unit}",
        "--property=ExitType=cgroup",
        "--property=PartOf=graphical-session.target",
        "--property=After=graphical-session.target org.gnome.Shell@wayland.service",
        # Transient D-Bus ExecStop arguments do not expand unit-file %n.
        f'--property=ExecStop=/usr/bin/python3 -I "{helper}" {unit}',
        # A launcher that detaches leaves no main PID, and KillMode=mixed then
        # kills the rest at once; a graceful launch sends SIGTERM to the whole
        # group and SIGKILL only after the timeout.
        f"--property=TimeoutStopSec={'30s' if graceful else '10s'}",
        f"--property=KillMode={'control-group' if graceful else 'mixed'}",
        *([f"--property=CPUWeight={weight}"] if (weight := LAUNCH_CPU_WEIGHT.get()) else []),
        *([f"--setenv={WORKSPACE_LAUNCH_ENV}={workspace_launch}"] if workspace_launch else []),
        *(f"--setenv={key}={value}" for key, value in (environment or {}).items()),
        "--", *command,
    ]
    try:
        result = subprocess.run(
            invocation, text=True, capture_output=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CommandError(f"could not launch {purpose} as a graphical service: {error}") from error
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise CommandError(f"could not launch {purpose} as a graphical service: {detail}")
    return unit


def _launch_environment(pid: object) -> list[bytes] | None:
    """The environment of one of the user's own processes, else None."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        with (Path("/proc") / str(pid) / "environ").open("rb") as stream:
            if os.fstat(stream.fileno()).st_uid != os.getuid():
                return None
            return stream.read(1024 * 1024).split(b"\0")
    except OSError:
        return None


def workspace_launch_matches(pid: int, token: str) -> bool:
    """Only a process spawned by this launch can carry its random receipt."""
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        return False
    values = _launch_environment(pid)
    return values is not None and f"{WORKSPACE_LAUNCH_ENV}={token}".encode() in values


def workspace_launch_unmarked(pid: int) -> bool:
    """True when a readable process of the user shows no launch receipt at all.

    The main process of snap Slack and Discord reads as an empty environment,
    so the receipt it inherited cannot be seen.
    """
    values = _launch_environment(pid)
    prefix = f"{WORKSPACE_LAUNCH_ENV}=".encode()
    return values is not None and not any(value.startswith(prefix) for value in values)


def run(args: Iterable[str], *, check: bool = True, timeout: float = 10,
        env: dict[str, str] | None = None) -> str:
    command = list(args)
    from . import operations
    context = operations.current()
    # Read-only capture and cleanup remain available to a later shutdown,
    # even when a long-lived tmux environment retains startup authority.
    executable = Path(command[0]).name if command else ""
    verb_index = 3 if executable == "tmux" and command[1:3] == ["-L", "default"] else 1
    verb = command[verb_index] if len(command) > verb_index else ""
    restores = ((executable == "gnome-winctl" and verb in {"place", "expect"}) or
                (executable == "tmux" and verb in {"new-session", "new-window", "split-window",
                    "respawn-pane", "respawn-window", "send-keys", "select-layout"}))
    if context is not None and context.mode == "startup" and restores:
        from .startup_control import check_abort
        check_abort(context)
    try:
        result = subprocess.run(command, text=True, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as error:
        raise CommandError(f"{' '.join(command)}: timed out after {timeout:g} seconds") from error
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        error = CommandError(f"{' '.join(command)}: {detail}")
        error.stdout = result.stdout
        raise error
    return result.stdout


def data_home() -> Path:
    return environment_path("XDG_DATA_HOME", Path.home() / ".local/share") / "workspace-state"


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        path.chmod(0o600)
        # Persist the directory entry as well as the JSON contents. Shutdown
        # authorization files must survive an immediate power transition once
        # their atomic rename becomes visible.
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
