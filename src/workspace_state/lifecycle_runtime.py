"""Explicit runtime ownership for workspace-managed systemd user services.

A window or process name never establishes ownership. A unique launch plan is
recorded before starting a service; a successfully observed invocation is the
only authority for a later stop. Commands are from the user's typed config,
never saved process command lines. Unconfirmed launches and shared processes
are left running and reported for attention.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import hashlib
import json
import re
import subprocess
import uuid

from .lifecycle_store import Application, Workspace, StateError
from .operations import boot_id

SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
CGROUP_ROOT = Path("/sys/fs/cgroup")
PROPERTIES = ("LoadState", "ActiveState", "InvocationID", "ControlGroup", "Slice", "Transient",
              "MainPID", "SendSIGKILL", "KillMode", "Restart", "Type", "ExitType", "Job")
UNIT_SUFFIX = re.compile(r"[a-f0-9]{32}\.service\Z")


def _command(args: list[str], *, check: bool = True, timeout: float = 15) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise StateError(f"systemd runtime request failed: {error.__class__.__name__}") from error
    if result.returncode and check:
        raise StateError(f"systemd runtime request failed (exit {result.returncode})")
    return result.stdout


def _workspace_hash(identifier: str) -> str:
    return hashlib.sha256(identifier.encode()).hexdigest()[:20]


def slice_name(workspace: Workspace) -> str:
    return f"wsctllifecycle{_workspace_hash(workspace.id)}.slice"


def _unit_prefix(workspace: Workspace) -> str:
    return f"wsctllifecycle-{_workspace_hash(workspace.id)}-"


def _argv_digest(app: Application) -> str:
    policy = {"argv": app.argv, "stateless": app.stateless, "restart_on_failure": app.restart_on_failure,
              "headless": app.headless}
    return hashlib.sha256(json.dumps(policy, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def prepare_launch(workspace: Workspace, app: Application) -> dict:
    if app.workspace != workspace.id:
        raise StateError("application does not belong to this workspace")
    if not app.headless or app.restart_on_failure:
        raise StateError("managed applications must be headless and cannot automatically restart an unverified invocation")
    return {"version": 1, "workspace": workspace.id, "application": app.id,
            "boot_id": boot_id(), "unit": _unit_prefix(workspace) + uuid.uuid4().hex + ".service",
            "slice": slice_name(workspace), "argv_digest": _argv_digest(app), "state": "planned"}


def _validate_plan(workspace: Workspace, app: Application, receipt: dict) -> None:
    unit = receipt.get("unit")
    prefix = _unit_prefix(workspace)
    if (receipt.get("version") != 1 or receipt.get("workspace") != workspace.id
            or receipt.get("application") != app.id or app.workspace != workspace.id
            or receipt.get("slice") != slice_name(workspace) or receipt.get("argv_digest") != _argv_digest(app)
            or not isinstance(unit, str) or not unit.startswith(prefix)
            or not UNIT_SUFFIX.fullmatch(unit[len(prefix):])):
        raise StateError("runtime receipt does not match the approved workspace application")


def _show(unit: str) -> dict[str, str]:
    result = _command([SYSTEMCTL, "--user", "show", *(f"--property={name}" for name in PROPERTIES), unit])
    rows = dict(line.split("=", 1) for line in result.splitlines() if "=" in line)
    if not rows.get("LoadState"):
        raise StateError("systemd did not report the unit state")
    return rows


def _cgroup_path(control_group: str) -> Path:
    if (not isinstance(control_group, str) or not control_group.startswith("/")
            or ".." in Path(control_group).parts or control_group == "/"):
        raise StateError("invalid owned cgroup path")
    root = CGROUP_ROOT.resolve()
    path = (root / control_group.lstrip("/")).resolve()
    if path == root or not path.is_relative_to(root):
        raise StateError("owned cgroup escaped the cgroup root")
    return path


def _matches(receipt: dict, properties: dict[str, str]) -> bool:
    invocation = receipt.get("invocation_id")
    group = receipt.get("control_group")
    return bool(receipt.get("boot_id") == boot_id() and isinstance(invocation, str)
                and re.fullmatch(r"[a-f0-9]{32}", invocation)
                and properties.get("InvocationID") == invocation
                and isinstance(group, str) and group.endswith(f"/{receipt['slice']}/{receipt['unit']}")
                and properties.get("ControlGroup") == group
                and properties.get("Slice") == receipt["slice"]
                and properties.get("Transient") == "yes"
                and properties.get("SendSIGKILL") == "no" and properties.get("KillMode") == "control-group"
                and properties.get("Restart") == "no" and properties.get("Type") == "exec"
                and properties.get("ExitType") == "cgroup")


def _read_counter(directory: Path, filename: str) -> str | None:
    try:
        return (directory / filename).read_text().strip()
    except OSError:
        return None


def measure(control_group: str) -> dict:
    directory = _cgroup_path(control_group)
    if not directory.exists():
        return {"cgroup_present": False, "populated": False}
    events = _read_counter(directory, "cgroup.events")
    if events is None:
        raise StateError("owned cgroup population cannot be verified")
    populated = dict(line.split(maxsplit=1) for line in events.splitlines()).get("populated")
    if populated not in {"0", "1"}:
        raise StateError("owned cgroup population cannot be verified")
    result = {"cgroup_present": True, "populated": populated == "1"}
    for field, filename in (("memory_bytes", "memory.current"), ("cpu_weight", "cpu.weight"),
                            ("io_weight", "io.weight")):
        value = _read_counter(directory, filename)
        if value is not None and value.isdecimal():
            result[field] = int(value)
    for field, filename in (("cpu_stat", "cpu.stat"), ("io_stat", "io.stat")):
        value = _read_counter(directory, filename)
        if value is not None:
            result[field] = value
    return result


def launch(workspace: Workspace, app: Application, planned: dict, *, before_effect: Callable[[], None]) -> dict:
    _validate_plan(workspace, app, planned)
    if planned.get("state") != "planned" or planned.get("boot_id") != boot_id():
        raise StateError("a fresh launch plan for this boot is required")
    existing = _show(planned["unit"])
    if existing.get("LoadState") != "not-found":
        raise StateError("unconfirmed workspace launch already exists; inspect it before retrying")
    before_effect()
    argv = [SYSTEMD_RUN, "--user", "--quiet", "--expand-environment=no", f"--unit={planned['unit']}", f"--slice={planned['slice']}",
            "--property=Type=exec", "--property=ExitType=cgroup", "--property=CollectMode=inactive-or-failed",
            "--property=KillMode=control-group", "--property=SendSIGKILL=no", "--property=TimeoutStopSec=8s",
            "--property=Restart=on-failure" if app.restart_on_failure else "--property=Restart=no",
            "--property=StartLimitBurst=3", "--property=StartLimitIntervalSec=60s", "--", *app.argv]
    _command(argv)
    properties = _show(planned["unit"])
    receipt = {**planned, "invocation_id": properties.get("InvocationID"),
               "control_group": properties.get("ControlGroup"), "state": "running"}
    if not _matches(receipt, properties) or properties.get("ActiveState") != "active":
        raise StateError("the started unit could not be confirmed; it was left unchanged")
    receipt["measured"] = measure(receipt["control_group"])
    if not receipt["measured"]["populated"] or not _matches(receipt, _show(receipt["unit"])):
        raise StateError("the started unit ended before its invocation and population could be confirmed")
    return receipt


def observe(workspace: Workspace, app: Application, receipt: dict) -> dict:
    _validate_plan(workspace, app, receipt)
    invocation = receipt.get("invocation_id")
    group = receipt.get("control_group")
    if receipt.get("state") == "planned" or receipt.get("absence_after_boot"):
        if receipt.get("boot_id") != boot_id() and _show(receipt["unit"]).get("LoadState") == "not-found":
            return {**receipt, "state": "stopped", "absence_after_boot": True,
                    "measured": {"cgroup_present": False, "populated": False}}
        raise StateError("workspace launch has no confirmed invocation; inspect before retrying")
    if (not isinstance(invocation, str) or not re.fullmatch(r"[a-f0-9]{32}", invocation)
            or not isinstance(group, str) or not group.endswith(f"/{receipt['slice']}/{receipt['unit']}")):
        raise StateError("workspace launch has no confirmed invocation; inspect it before retrying")
    properties = _show(receipt["unit"])
    if properties.get("LoadState") == "not-found":
        # A different boot does not authorize a signal to a current PID/unit.
        if receipt.get("boot_id") == boot_id() and group:
            observed = measure(group)
            if observed["populated"]:
                raise StateError("the unit disappeared but its cgroup is still populated")
        else:
            observed = {"cgroup_present": False, "populated": False}
        return {**receipt, "state": "stopped", "measured": observed}
    if not _matches(receipt, properties):
        raise StateError("runtime ownership no longer matches its recorded invocation")
    observed = measure(receipt["control_group"])
    if not observed["populated"] and (properties.get("ActiveState") not in {"inactive", "failed"} or properties.get("Job")):
        raise StateError("owned unit is empty but has not reached an inactive terminal state")
    return {**receipt, "state": "running" if observed["populated"] else "stopped", "measured": observed}


def _window_in_group(shell: dict, group: str) -> bool:
    if (not shell.get("available") or shell.get("screen_unavailable") is not False
            or "other_windows" not in shell or not isinstance(shell["other_windows"], list)):
        raise StateError("full compositor window inventory is unavailable")
    for window in [*shell.get("windows", []), *shell["other_windows"]]:
        pid = window.get("pid")
        if type(pid) is not int or pid <= 0:
            # An unidentifiable window cannot safely establish that an owned
            # process has no GUI. A missing native PID is not proof of absence.
            raise StateError("a compositor window has no verifiable process identity")
        try:
            lines = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
        except FileNotFoundError:
            raise StateError("window process changed during resource verification") from None
        except OSError as error:
            raise StateError("window process cgroup could not be verified") from error
        paths = [line.removeprefix("0::") for line in lines if line.startswith("0::")]
        if len(paths) != 1:
            raise StateError("window process cgroup could not be verified")
        if paths[0] == group or paths[0].startswith(group + "/"):
            return True
    return False


def verify_headless(workspace: Workspace, app: Application, receipt: dict, shell: dict) -> dict:
    observed = observe(workspace, app, receipt)
    if observed["state"] == "running" and _window_in_group(shell, receipt["control_group"]):
        raise StateError(f"managed application {app.id} owns a GUI window; release/restore cannot be proved safe")
    return observed


def verify_absent(workspace: Workspace, app_id: str, receipt: dict) -> None:
    # Explicit retirement does not execute a command or signal a process. It
    # can resolve a receipt even after the approved application was removed.
    prefix = _unit_prefix(workspace)
    unit = receipt.get("unit")
    if (receipt.get("version") != 1 or receipt.get("workspace") != workspace.id
            or receipt.get("application") != app_id or receipt.get("slice") != slice_name(workspace)
            or not isinstance(unit, str) or not unit.startswith(prefix)
            or not UNIT_SUFFIX.fullmatch(unit[len(prefix):])
            or _show(unit).get("LoadState") != "not-found"):
        raise StateError("only a verified absent workspace unit can be explicitly retired")
    group = receipt.get("control_group")
    if group is not None and (not isinstance(group, str) or not group.endswith(f"/{receipt['slice']}/{unit}")):
        raise StateError("invalid recorded cgroup for retirement")
    if group and measure(group)["populated"]:
        raise StateError("the recorded cgroup is still populated")
    parent = _show(receipt["slice"]).get("ControlGroup")
    if parent:
        if not parent.endswith("/" + receipt["slice"]):
            raise StateError("workspace slice cgroup cannot be verified")
        if measure(parent + "/" + unit)["populated"]:
            raise StateError("the absent unit still has a populated cgroup")


def _authorize_stop(receipt: dict, shell_supplier: Callable[[], dict], before_effect: Callable[[], None]) -> None:
    if _window_in_group(shell_supplier(), receipt["control_group"]):
        raise StateError("owned service still has a window; leave it running")
    # Recheck ownership after the inventory; unit names are never reused.
    before_effect()
    if not _matches(receipt, _show(receipt["unit"])):
        raise StateError("runtime ownership changed before stop")


def stop(workspace: Workspace, app: Application, receipt: dict, *, shell_supplier: Callable[[], dict],
         before_effect: Callable[[], None], allow_nonstateless: bool = False) -> dict:
    if not app.headless or app.restart_on_failure:
        raise StateError(f"application {app.id} is not an approved headless service")
    if not app.stateless and not allow_nonstateless:
        raise StateError(f"application {app.id} is not declared safe to stop")
    before = observe(workspace, app, receipt)
    if before["state"] == "stopped":
        return before
    _authorize_stop(receipt, shell_supplier, before_effect)
    stop_command = [SYSTEMCTL, "--user", "stop", receipt["unit"]]
    try:
        _command(stop_command, timeout=12)
    except StateError:
        if not allow_nonstateless:
            raise
    after = observe(workspace, app, receipt)
    if allow_nonstateless and after["state"] == "running":
        # Managed units disable systemd's automatic SIGKILL during normal
        # operation. Parking uniquely authorizes this explicit escalation.
        _authorize_stop(receipt, shell_supplier, before_effect)
        try:
            _command([SYSTEMCTL, "--user", "kill", "--kill-whom=all", "--signal=SIGKILL", receipt["unit"]], timeout=5)
        except StateError:
            if _show(receipt["unit"]).get("LoadState") != "not-found":
                raise
        # A synchronous stop lets the manager finish collecting the invocation
        # after its processes have received the signal.
        if _show(receipt["unit"]).get("LoadState") != "not-found":
            _authorize_stop(receipt, shell_supplier, before_effect)
            _command(stop_command, timeout=12)
        after = observe(workspace, app, receipt)
    if after["state"] != "stopped" or after["measured"].get("populated") is not False:
        raise StateError("owned service remains populated after stop")
    return {**after, "before_stop": before["measured"]}


def priorities(workspace: Workspace, receipts: list[tuple[Application, dict]], desired: str,
               *, before_effect: Callable[[], None]) -> dict:
    """Set weights only on a proven workspace-owned slice, verify kernel files."""
    live = []
    for app, receipt in receipts:
        state = observe(workspace, app, receipt)
        if state["state"] == "running":
            live.append(state)
    if not live:
        return {"managed_units": 0, "cpu": "no-managed-units", "io": "no-managed-units"}
    # A slice is safe to adjust only if its live direct units are all our
    # recorded invocations. Unknown children could be other user tasks.
    parents = {str(Path(item["control_group"]).parent) for item in live}
    if len(parents) != 1:
        raise StateError("owned units do not share the expected workspace slice")
    parent = parents.pop()
    directory = _cgroup_path(parent)
    children = {item.name for item in directory.iterdir() if item.is_dir()}
    if children != {item["unit"] for item in live}:
        raise StateError("workspace slice contains an unowned unit; weights were left unchanged")
    cpu = workspace.background_cpu_weight if desired == "background" else workspace.active_cpu_weight
    io = workspace.background_io_weight if desired == "background" else workspace.active_io_weight
    result = {"managed_units": len(live), "cpu": "unsupported", "io": "unsupported"}
    settings = []
    if (directory / "cpu.weight").is_file():
        settings.append(f"CPUWeight={cpu}")
    if io is not None and (directory / "io.weight").is_file():
        settings.append(f"IOWeight={io}")
    if settings:
        before_effect()
        if ({item.name for item in directory.iterdir() if item.is_dir()} != children
                or any(not _matches(item, _show(item["unit"])) for item in live)):
            raise StateError("workspace slice ownership changed before the priority update")
        _command([SYSTEMCTL, "--user", "set-property", "--runtime", slice_name(workspace), *settings])
        if {item.name for item in directory.iterdir() if item.is_dir()} != children:
            raise StateError("workspace slice membership changed during the priority update")
        if f"CPUWeight={cpu}" in settings:
            result["cpu"] = "verified" if _read_counter(directory, "cpu.weight") == str(cpu) else "unverified"
        if io is not None and f"IOWeight={io}" in settings:
            # io.weight may use the 'default N' format in cgroup v2.
            actual = _read_counter(directory, "io.weight") or ""
            result["io"] = "verified" if actual in {str(io), f"default {io}"} else "unverified"
    if "unverified" in result.values():
        raise StateError("systemd reported priority change but kernel weight did not match")
    return result
