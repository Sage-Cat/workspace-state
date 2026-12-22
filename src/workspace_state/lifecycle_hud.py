"""Startup status of a lifecycle login, as a document for the existing login HUD.

The coordinator that holds the operation lock is the only writer; its
concurrently restored workspaces report through one lock. The document is
presentation only: a failed write never changes restoration.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading

from . import login_status, operations, startup_control
from .util import atomic_json

BUDGET = 26 * 60  # TimeoutStartSec of wsctl-lifecycle-restore.service
PRODUCER = "lifecycle"  # --finalize never closes another producer's document
STOPPED = "Stopped by user; partial restored state preserved"
OUTCOME_STATES = {"verified": "ready", "failed": "failed"}  # A skipped stage was not restored.


def _session_id() -> str:
    """The hash of the session manager's bus name, computed as the HUD does."""
    from . import gnome_session as session
    bus = session.Gio.bus_get_sync(session.Gio.BusType.SESSION, None)
    owner = bus.call_sync(
        session.DBUS_BUS_NAME, session.DBUS_OBJECT, session.DBUS_INTERFACE, "GetNameOwner",
        session.GLib.Variant("(s)", (session.SESSION_BUS_NAME,)),
        session.GLib.VariantType.new("(s)"), session.Gio.DBusCallFlags.NONE, 2000, None,
    ).unpack()[0]
    return hashlib.sha256(str(owner).encode()).hexdigest()[:16]


def _set_stage(stage: dict, state: str, message: str) -> None:
    stage.update(state=state, message=message)
    login_status._record_stage_event(stage, state, message)


def _stage(identifier: str, name: str, total: int) -> dict:
    return {"id": identifier, "label": name, "state": "pending", "message": "Pending",
            "current": 0, "total": total, "events": []}


def _publish(document: dict, event: str | None = None) -> None:
    document["updated_at"] = login_status._now()
    try:
        atomic_json(login_status.status_path(), document)
        if event:
            login_status._append_log_unlocked(event)
    except OSError:
        pass


def _fail(document: dict, message: str) -> None:
    operations.transition(document, "failed")
    for stage in document["stages"]:
        if stage["state"] not in login_status.TERMINAL_STATES:
            _set_stage(stage, "failed", message)
    document.update(overall_state="failed", overall_message=message)
    _publish(document, message)


class LoginReport:
    """Progress of one `lifecycle login`: one stage per restored workspace."""

    def __init__(self, workspaces: list[tuple[str, str, int]]) -> None:
        self.context = None
        self._document = None
        self._lock = threading.RLock()
        try:
            self.context = operations.OperationContext.create(_session_id(), "startup", budget=BUDGET)
        except (ImportError, OSError, RuntimeError, ValueError):
            return  # Without a session identity the HUD would ignore the document.
        now = login_status._now()
        self._document = {
            "schema_version": login_status.SCHEMA_VERSION, "mode": "startup", "producer": PRODUCER,
            "invocation_id": os.environ.get("INVOCATION_ID"),
            "session_id": self.context.login_generation, "operation_id": self.context.operation_id,
            "operation_context": self.context.to_dict(), "operation_state": "running",
            "show_startup_hud": True, "cancelled": False, "started_at": now,
            "overall_state": "running", "overall_message": "Restoring workspaces",
            "error_log_path": str(login_status.log_path()),
            "stages": [_stage(*workspace) for workspace in workspaces],
        }
        _publish(self._document, "Restoring workspaces")

    def _running(self) -> bool:
        return self._document is not None and self._document["operation_state"] == "running"

    def workspace(self, identifier: str, state: str, message: str, current: int | None = None) -> None:
        with self._lock:
            if not self._running() or state not in login_status.VALID_STATES:
                return
            for stage in self._document["stages"]:
                if stage["id"] == identifier:
                    if current is not None or state == "ready":
                        stage["current"] = stage["total"] if current is None else current
                    _set_stage(stage, state, message)
                    login_status._recompute(self._document)
                    # Other workspaces and a retry may still run; finish() decides the verdict.
                    self._document["overall_state"] = "running"
                    _publish(self._document, f"{stage['label']}: {state}: {message}")

    def note(self, message: str) -> None:
        with self._lock:
            if self._running():
                self._document["overall_message"] = message
                _publish(self._document, message)

    def aborted(self) -> bool:
        return self.context is not None and startup_control.abort_requested(self.context)

    def finish(self, outcomes: dict, hint: str | None = None) -> None:
        with self._lock:
            self._finish(outcomes, hint)

    def _finish(self, outcomes: dict, hint: str | None) -> None:
        if not self._running():
            return
        stopped = self.aborted()
        # A parked workspace gets a stage only when its verification failed.
        staged = {stage["id"] for stage in self._document["stages"]}
        self._document["stages"] += [_stage(identifier, identifier, 0) for identifier, outcome in outcomes.items()
                                     if outcome.get("state") == "failed" and identifier not in staged]
        for stage in self._document["stages"]:
            outcome = outcomes.get(stage["id"], {})
            state = OUTCOME_STATES.get(outcome.get("state"), "degraded")
            # After Abort an unreached workspace is stopped, not skipped or failed to be retried.
            if outcome and (not stopped or state in {"ready", "failed"}):
                if state == "ready":
                    stage["current"] = stage["total"]
                _set_stage(stage, state, outcome.get("detail") or
                           (stage["message"] if stage["state"] == state else state.capitalize()))
            if stage["state"] not in login_status.TERMINAL_STATES:
                _set_stage(stage, "degraded", STOPPED if stopped else "Not restored")
        if stopped:
            operations.transition(self._document, "cancelling")
            operations.transition(self._document, "cancelled")
            self._document["cancelled"] = True
        login_status._recompute(self._document)
        if self._document["overall_state"] == "running":  # no workspace to restore
            self._document["overall_state"] = "ready"
        state = self._document["overall_state"]
        if stopped:
            message = "Startup restoration stopped; restored applications are preserved"
        else:
            operations.transition(self._document, "failed" if state == "failed" else "completed")
            message = "Workspaces restored" if state == "ready" else "Workspace restoration needs attention"
        self._document["overall_message"] = f"{message}. {hint}" if hint else message
        _publish(self._document, self._document["overall_message"])

    def fail(self, message: str) -> None:
        with self._lock:
            if self._running():
                _fail(self._document, message)


def finalize() -> None:
    """Close a status that its ended (killed or timed out) service left running."""
    try:
        document = json.loads(login_status.status_path().read_text())
        # ExecStopPost shares ExecStart's INVOCATION_ID; a manual run's live document does not.
        if (document.get("producer") != PRODUCER or document.get("operation_state") != "running"
                or document.get("invocation_id") != os.environ.get("INVOCATION_ID")):
            return
        result = os.environ.get("SERVICE_RESULT", "unknown")
        _fail(document, f"Workspace restoration ended without completion: {result}")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass  # ExecStopPost must never fail.


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--finalize", action="store_true", required=True,
                        help="close an unfinished startup status")
    parser.parse_args(argv)
    finalize()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
