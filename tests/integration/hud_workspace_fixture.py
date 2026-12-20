#!/usr/bin/python3
"""Synthetic wsctl used exclusively in the disposable native HUD integration.

The driver gates profile completion so the Shell must remain responsive while
an actual Gio.Subprocess runs. No desktop or process lifecycle effects occur.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time


def wait_gate(runtime: Path, name: str) -> bool:
    deadline = time.monotonic() + 15
    while not (runtime / name).is_file():
        if time.monotonic() >= deadline:
            print(f"synthetic {name} gate timed out", file=sys.stderr)
            return False
        time.sleep(0.05)
    return True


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
    if argv == ["lifecycle", "profile", "gaming"]:
        if not wait_gate(runtime, "profile-release"):
            return 2
        targets = {"alpha": "parked", "bravo": "background", "charlie": "active"}
        for row in state["workspaces"]:
            target = targets[row["id"]]
            row.update(desired=target, observed=target, phase="idle", detail="", runtime=[], windows=0)
        state["current_profile"] = "gaming"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state))
        os.replace(temporary, path)
        (runtime / "profile-completed").touch()
        print(json.dumps({id_: {"state": "verified", "desired": target} for id_, target in targets.items()}))
        return 0
    if argv == ["lifecycle", "profile", "professional"]:
        print(json.dumps({id_: {"state": "failed", "desired": target, "detail": "Synthetic profile failure"}
                          for id_, target in {"alpha": "active", "bravo": "parked", "charlie": "parked"}.items()}))
        return 3
    if argv == ["lifecycle", "set", "alpha", "active"]:
        # Return a real partial status and a still-valid lifecycle list. The
        # Shell must keep the lifecycle panel open and never call Off/On.
        row = next(row for row in state["workspaces"] if row["id"] == "alpha")
        row.update(desired="active", observed="partial", phase="opening", detail="Synthetic partial restoration")
        state["current_profile"] = None
        path.write_text(json.dumps(state))
        print("Synthetic partial restoration", file=sys.stderr)
        return 3
    print("Unexpected command in the private HUD fixture", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
