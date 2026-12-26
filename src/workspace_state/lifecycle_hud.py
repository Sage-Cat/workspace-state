"""Progress and result of one procedure, as the login HUD and the Workspaces dialog read them.

A row stands for a workspace. Rows are green, yellow with a sentence for
everything that surely did not happen, or red. The files only present: a failed
write never changes a procedure.
"""
from __future__ import annotations

import argparse
import json
import os
import threading
from typing import Any

from . import login_status, operations, startup_control
from .lifecycle_store import session_id
from .util import atomic_json

LOGIN_SECONDS = 4 * 60  # TimeoutStartSec of wsctl-lifecycle-restore.service
PRODUCER = "lifecycle"  # --finalize never closes another producer's document
WORST = ("failed", "degraded", "ready")
MAX_NOTES, MAX_NOTE = 20, 200


def switch_path():
    return login_status.runtime_root() / "switch-status.json"


def shown(notes: list[str]) -> list[str]:
    """What fits; the last line counts the rest."""
    left = len(notes) - MAX_NOTES + 1
    return notes if left < 2 else [*notes[:MAX_NOTES - 1], f"and {left} more"]


class Report:
    """The rows of one procedure. Jobs of several threads report into it."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.rows: list[dict[str, Any]] = []
        self.state = "running"
        self.message = ""
        self.started_at = login_status._now()

    def _publish(self, event: str | None = None) -> None:
        """Write the file of this kind of procedure."""

    def _rows(self) -> list[dict[str, Any]]:
        return [{**row, "notes": shown(row["notes"])} for row in self.rows]

    def add(self, identifier: str, label: str, total: int = 0, message: str = "") -> None:
        """A workspace takes part; its row starts running."""
        with self._lock:
            self.rows.append({"id": identifier, "label": label, "state": "running", "message": message,
                              "current": 0, "total": total, "notes": []})

    def update(self, identifier: str, *, state: str | None = None, message: str | None = None, done: int = 0,
               note: str | None = None, total: int | None = None) -> None:
        with self._lock:
            row = next(row for row in self.rows if row["id"] == identifier)
            row["current"] += done
            if total is not None:
                row["total"] = total
            if note:
                line = note if len(note) <= MAX_NOTE else note[:MAX_NOTE - 1] + "…"
                # Three windows of a missing app need one line, not three.
                if line not in row["notes"]:
                    row["notes"].append(line)
            row.update({key: value for key, value in (("state", state), ("message", message)) if value is not None})
            self._publish(f"{row['label']}: {note or row['message']}" if note or state else None)

    def progress(self, message: str) -> None:
        with self._lock:
            self.message = message
            self._publish(message)

    def end(self, message: str, *, failed: bool = False) -> None:
        """The procedure has ended; the worst row decides, and rows still running did not finish."""
        with self._lock:
            for row in self.rows:
                if row["state"] == "running":
                    row.update(state="failed" if failed else "degraded", message=message)
            states = {"failed"} if failed else {row["state"] for row in self.rows}
            self.state = next((state for state in WORST if state in states), "ready")
            self.message = message
            self._publish(message)


class SwitchReport(Report):
    """A profile switch or a changed workspace, for the Workspaces dialog."""

    def __init__(self, profile: str | None) -> None:
        super().__init__()
        self.profile = profile

    def document(self) -> dict[str, Any]:
        return {"version": 1, "state": self.state, "message": self.message, "profile": self.profile,
                "started_at": self.started_at, "updated_at": login_status._now(), "rows": self._rows()}

    def _publish(self, event: str | None = None) -> None:
        try:
            atomic_json(switch_path(), self.document())
        except OSError:
            pass


class LoginReport(Report):
    """The restore after login, for the startup HUD."""

    def __init__(self) -> None:
        super().__init__()
        self.context = operations.OperationContext.create(
            session_id() or "unknown", "startup", budget=LOGIN_SECONDS)
        self._document = {
            "schema_version": login_status.SCHEMA_VERSION, "mode": "startup", "producer": PRODUCER,
            "invocation_id": os.environ.get("INVOCATION_ID"),
            "session_id": self.context.login_generation, "operation_id": self.context.operation_id,
            "operation_context": self.context.to_dict(), "operation_state": "running",
            "show_startup_hud": True, "cancelled": False, "started_at": self.started_at,
            "error_log_path": str(login_status.log_path()),
        }
        self.progress("Restoring workspaces")

    def last_save(self, record: dict[str, Any] | None) -> None:
        """What the save this restore starts from could not do."""
        if record and (record["error"] or record["notes"]):
            self.add("last-save", "Last save")
            for note in record["notes"]:
                self.update("last-save", note=note)
            self.update("last-save", state="failed" if record["error"] else "degraded",
                        message=record["error"] or "Not everything was saved")

    def _publish(self, event: str | None = None) -> None:
        # The HUD keeps the details of a row as events.
        for row in self.rows:
            if row["message"]:
                login_status._record_stage_event(row, row["state"], row["message"])
        if self.state != "running" and self._document["operation_state"] == "running":
            cancelled = startup_control.abort_requested(self.context)
            operations.transition(self._document, "cancelled" if cancelled else
                                  "failed" if self.state == "failed" else "completed")
            self._document["cancelled"] = cancelled
        try:
            atomic_json(login_status.status_path(), {
                **self._document, "stages": self._rows(), "overall_state": self.state,
                "overall_message": self.message, "updated_at": login_status._now()})
            if event:
                login_status._append_log_unlocked(event)
        except OSError:
            pass


def finalize() -> None:
    """Turn a status red that its crashed, killed or timed out service left running."""
    try:
        document = json.loads(login_status.status_path().read_text())
        # ExecStopPost shares ExecStart's INVOCATION_ID; a manual run's live document does not.
        if (document.get("producer") != PRODUCER or document.get("operation_state") != "running"
                or document.get("invocation_id") != os.environ.get("INVOCATION_ID")):
            return
        message = f"The restore ended without a result: {os.environ.get('SERVICE_RESULT', 'unknown')}"
        operations.transition(document, "failed")
        for row in document["stages"]:
            if row["state"] == "running":
                row.update(state="failed", message=message)
        document.update(overall_state="failed", overall_message=message, updated_at=login_status._now())
        atomic_json(login_status.status_path(), document)
        login_status._append_log_unlocked(message)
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
