#!/usr/bin/python3
"""Synthetic wsctl used exclusively in the disposable native HUD integration.

The driver gates profile completion so the Shell must remain responsive while
an actual Gio.Subprocess runs. No desktop or process lifecycle effects occur.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid


def wait_gate(runtime: Path, name: str) -> bool:
    deadline = time.monotonic() + 15
    while not (runtime / name).is_file():
        if time.monotonic() >= deadline:
            print(f"synthetic {name} gate timed out", file=sys.stderr)
            return False
        time.sleep(0.05)
    return True


def publish(path: Path, value: dict) -> None:
    """A private atomic replacement models the backend's actual receipt."""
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
    mode = runtime / "lifecycle-mode"
    failure = mode.read_text() if mode.exists() else ""
    if argv == ["lifecycle", "list", "--json"]:
        if failure == "list-failure":
            print("wsctl: synthetic lifecycle report unavailable", file=sys.stderr)
            return 2
        if (runtime / "profile-completed").is_file() and not wait_gate(runtime, "verification-release"):
            return 2
        print(json.dumps(state))
        return 0
    if argv == ["workspace", "list", "--json"]:
        # A lifecycle failure must not silently expose these legacy controls.
        print(json.dumps({"workspaces": [{"name": "Wrong fallback", "state": "on"}], "busy": False}))
        return 0
    if argv[:3] == ["lifecycle", "profile", "gaming"] and len(argv) == 5:
        if argv[3] != "--request-id" or not re.fullmatch(r"[a-f0-9]{32}", argv[4]):
            print("Missing or invalid profile progress request ID", file=sys.stderr)
            return 2
        targets = {"alpha": "parked", "bravo": "background", "charlie": "active"}
        plan = {"version": 1, "id": "gaming", "token": uuid.uuid4().hex, "targets": targets, "outcomes": {}}
        receipt = root / "data/workspace-state/lifecycle/profile.json"
        began = time.monotonic()
        plan["progress"] = {"version": 1, "request_id": argv[4], "workspace": "alpha", "phase": "checkpoint",
                            "completed": 0, "total": len(targets), "current": None, "count": None,
                            "elapsed_seconds": 0}
        publish(receipt, plan)
        if not wait_gate(runtime, "profile-next"):
            return 2
        plan["outcomes"]["alpha"] = {"state": "verified", "desired": "parked"}
        plan["progress"].update(workspace="charlie", phase="restoring-applications", completed=1,
                                current=1, count=3, elapsed_seconds=int(time.monotonic() - began))
        publish(receipt, plan)
        if not wait_gate(runtime, "profile-release"):
            return 2
        for row in state["workspaces"]:
            target = targets[row["id"]]
            row.update(desired=target, observed=target, phase="idle", detail="", runtime=[], windows=0)
        state["current_profile"] = "gaming"
        publish(path, state)
        plan.pop("progress")
        plan["outcomes"] = {id_: {"state": "verified", "desired": target} for id_, target in targets.items()}
        publish(receipt, plan)
        (runtime / "profile-completed").touch()
        print(json.dumps({id_: {"state": "verified", "desired": target} for id_, target in targets.items()}))
        return 0
    if argv == ["lifecycle", "profile", "professional"]:
        if not wait_gate(runtime, "professional-release"):
            return 2
        print(json.dumps({id_: {"state": "failed", "desired": target, "detail": "Synthetic profile failure"}
                          for id_, target in {"alpha": "active", "bravo": "parked", "charlie": "parked"}.items()}))
        return 3
    if argv == ["lifecycle", "set", "alpha", "active"]:
        # Return a real partial status and a still-valid lifecycle list. The
        # Shell must keep the lifecycle panel open and never call Off/On.
        row = next(row for row in state["workspaces"] if row["id"] == "alpha")
        row.update(desired="active", observed="partial", phase="opening", detail="Synthetic partial restoration")
        state["current_profile"] = None
        # Model a backend with no optional progress capability after the
        # initial detailed-profile test, preserving the older CLI contract.
        state.pop("profile_progress", None)
        path.write_text(json.dumps(state))
        print("Synthetic partial restoration", file=sys.stderr)
        return 3
    print("Unexpected command in the private HUD fixture", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
