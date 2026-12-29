"""Best-effort, per-login status publication for the GNOME login HUD."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .util import runtime_home


SCHEMA_VERSION = 1
MAX_STAGE_EVENTS = 32


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def runtime_root() -> Path:
    return runtime_home() / "workspace-state"


def status_path() -> Path:
    return runtime_root() / "login-hud-status.json"


def log_path() -> Path:
    return runtime_root() / "login-hud.log"


def _record_stage_event(stage: dict[str, Any], state: str, message: str) -> None:
    events = stage.setdefault("events", [])
    if not isinstance(events, list):
        events = []
        stage["events"] = events
    event = {"at": _now(), "state": state, "message": str(message)}
    if events and isinstance(events[-1], dict) and all(
        events[-1].get(key) == event[key] for key in ("state", "message")
    ):
        return
    events.append(event)
    del events[:-MAX_STAGE_EVENTS]


def _append_log_unlocked(message: str) -> None:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    with path.open("a", encoding="utf-8") as stream:
        os.chmod(path, 0o600)
        stream.write(f"{_now()}  {message.rstrip()}\n")
