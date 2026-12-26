#!/usr/bin/python3
"""Synthetic wsctl used exclusively in the disposable native HUD integration.

The driver gates `apply` so the Shell must remain responsive while an actual
Gio.Subprocess runs. No desktop or process lifecycle effects occur.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time


def wait_gate(runtime: Path, name: str) -> bool:
    deadline = time.monotonic() + 15
    while not (runtime / name).is_file():
        if time.monotonic() >= deadline:
            print(f"synthetic {name} gate timed out", file=sys.stderr)
            return False
        time.sleep(0.05)
    return True


def publish(path: Path, value: dict) -> None:
    """A private atomic replacement models the backend's status file."""
    fd, filename = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream)
    os.replace(filename, path)


def main() -> int:
    root = Path(os.environ.get("XDG_RUNTIME_DIR", "")).parent
    runtime = root / "runtime"
    if (root.parent != Path("/tmp") or not root.name.startswith("wsctl-hud-headless-")
            or Path.home() != root / "home" or str(runtime) not in os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")):
        raise RuntimeError("Refusing outside the private HUD session")
    argv = sys.argv[1:]
    ledger = runtime / "lifecycle-requests.jsonl"
    fd = os.open(ledger, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as stream:
        stream.write(json.dumps(argv) + "\n")
    path = runtime / "lifecycle-state.json"
    state = json.loads(path.read_text())
    mode_file = runtime / "lifecycle-mode"
    mode = mode_file.read_text() if mode_file.exists() else ""
    if argv == ["lifecycle", "list", "--json"]:
        if mode == "list-failure":
            print("wsctl: synthetic lifecycle report unavailable", file=sys.stderr)
            return 1
        print(json.dumps(state))
        return 0
    if argv[:2] != ["lifecycle", "apply"] or len(argv) < 3:
        print("Unexpected command in the private HUD fixture", file=sys.stderr)
        return 2
    return apply(runtime, path, state, argv[2:], mode)


def apply(runtime: Path, path: Path, state: dict, choices: list[str], mode: str) -> int:
    rows = {row["id"]: row for row in state["workspaces"]}
    profile = choices[1] if choices[0] == "--profile" else None
    if profile:
        members = state["profile_workspaces"][profile]
        targets = {id_: "active" if id_ in members else "parked" for id_ in rows}
    else:
        targets = dict(choice.split("=", 1) for choice in choices)
    for id_, target in targets.items():
        rows[id_].update(desired=target, open=target != "parked")
    state["current_profile"] = profile
    publish(path, state)

    status = runtime / "workspace-state/switch-status.json"
    status.parent.mkdir(mode=0o700, exist_ok=True)

    def document(overall: str, message: str, results: dict, started: datetime) -> dict:
        return {"version": 1, "state": overall, "message": message, "profile": profile,
                "started_at": started.isoformat(timespec="seconds"),
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "rows": [{"id": id_, "label": rows[id_]["name"], "current": None, "total": None,
                          "message": "", "notes": [], **results.get(id_, {"state": "skipped"})} for id_ in rows]}

    started = datetime.now(timezone.utc)
    # What an earlier switch left behind must not show as this run.
    publish(status, document("degraded", "An earlier switch", {"alpha": {"state": "degraded",
            "notes": ["An earlier note"]}}, started - timedelta(minutes=5)))
    if not wait_gate(runtime, "apply-progress"):
        return 2
    publish(status, document("running", "Switching workspaces",
            {id_: {"state": "running", "current": 1, "total": 4, "message": "1 of 4 windows"}
             for id_ in targets}, started))
    if not wait_gate(runtime, "apply-release"):
        return 2
    (runtime / "apply-progress").unlink()
    (runtime / "apply-release").unlink()
    results = {id_: {"state": "ready"} for id_ in targets}
    overall, message, code = "ready", "", 0
    if mode == "degraded":
        overall, code = "degraded", 3
        for id_ in targets:
            results[id_] = {"state": "degraded", "notes": [
                f"Window {number} of the notes application did not open because it did not show a window in time"
                for number in range(1, 11)]}
    elif mode == "failed":
        overall, message, code = "failed", "GNOME Shell does not respond", 1
        results = {id_: {"state": "failed", "message": message} for id_ in targets}
    result = document(overall, message, results, started)
    publish(status, result)
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
