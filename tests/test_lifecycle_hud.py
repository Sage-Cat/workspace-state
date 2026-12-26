from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state import (gnome_session, lifecycle_hud, lifecycle_shutdown, lifecycle_store, login_status, operations,
                             startup)

SESSION = "a" * 16
# The fields that the HUD requires.
REQUIRED = {"schema_version", "session_id", "started_at", "updated_at", "overall_state",
            "overall_message", "stages", "error_log_path"}
PROJECT = Path(__file__).resolve().parents[1]


class ReportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory, "INVOCATION_ID": "service-run"}))
        self.enterContext(patch.object(lifecycle_hud, "session_id", return_value=SESSION))

    def login(self):
        report = lifecycle_hud.LoginReport()
        report.add("main", "Main", 2, "Opening")
        report.add("lab", "Lab", 1, "Opening")
        report.progress("Restoring workspaces")
        return report

    def document(self):
        value = json.loads(login_status.status_path().read_text())
        self.assertLessEqual(REQUIRED, set(value))
        for stage in value["stages"]:
            self.assertIn(stage["state"], {"running", "ready", "degraded", "failed"})
            self.assertTrue(stage["id"] and stage["message"])
        return value

    def states(self):
        return [stage["state"] for stage in self.document()["stages"]]

    def test_the_result_is_shown_only_when_the_procedure_has_ended(self):
        report = self.login()
        value = self.document()
        self.assertEqual(("startup", True, "running", "running"), (
            value["mode"], value["show_startup_hud"], value["operation_state"], value["overall_state"]))
        self.assertTrue(operations.OperationContext.from_dict(value["operation_context"]).matches(value))
        self.assertEqual(0o600, stat.S_IMODE(login_status.status_path().stat().st_mode))
        report.update("main", done=1)
        report.update("main", done=1, state="ready", message="Open")
        report.update("lab", done=1, note="Viber did not open", state="degraded", message="Open")
        value = self.document()
        self.assertEqual((["ready", "degraded"], "running"), (self.states(), value["overall_state"]))
        self.assertEqual([(2, 2, []), (1, 1, ["Viber did not open"])],
                         [(row["current"], row["total"], row["notes"]) for row in value["stages"]])
        report.end("Finished")
        value = self.document()
        self.assertEqual(("degraded", "completed", "Finished"), (
            value["overall_state"], value["operation_state"], value["overall_message"]))

    def test_the_worst_row_decides_and_no_rows_are_ready(self):
        for states, failed, expected in ((["ready", "ready"], False, "ready"), (["ready", "degraded"], False, "degraded"),
                                         (["failed", "degraded"], False, "failed"), (["ready", "ready"], True, "failed"),
                                         ([], False, "ready")):
            with self.subTest(states):
                report = lifecycle_hud.SwitchReport("work")
                for number, state in enumerate(states):
                    report.add(str(number), "Row")
                    report.update(str(number), state=state, message="Text")
                report.end("Finished", failed=failed)
                self.assertEqual(expected, report.document()["state"])
                self.assertEqual(report.document(), json.loads(lifecycle_hud.switch_path().read_text()))

    def test_rows_that_did_not_finish_are_red_after_a_critical_error(self):
        report = self.login()
        report.update("main", state="ready", message="Open")
        report.end("GNOME Shell does not respond", failed=True)
        value = self.document()
        self.assertEqual((["ready", "failed"], "failed", "failed"),
                         (self.states(), value["overall_state"], value["operation_state"]))
        self.assertEqual("GNOME Shell does not respond", value["stages"][1]["message"])

    def test_the_same_sentence_appears_once(self):
        report = lifecycle_hud.LoginReport()
        report.add("lab", "Lab")
        for _ in range(3):
            report.update("lab", note="Viber did not open")
        self.assertEqual(["Viber did not open"], report.rows[0]["notes"])

    def test_notes_are_short_and_few(self):
        report = self.login()
        for number in range(30):
            report.update("main", note=f"{number} " + "x" * 300)
        notes = self.document()["stages"][0]["notes"]
        self.assertEqual((20, 200, "…"), (len(notes), len(notes[0]), notes[0][-1]))
        self.assertRegex(notes[-1], r"^and \d+ more$")

    def test_the_last_save_is_a_row_of_its_own_only_if_it_has_something_to_say(self):
        report = self.login()
        for record in (None, {"at": "", "notes": [], "error": None}):
            report.last_save(record)
        self.assertEqual(2, len(report.rows))
        report.last_save({"at": "", "notes": ["Lab: Viber: 1 window was not saved"], "error": None})
        self.assertEqual(("degraded", ["Lab: Viber: 1 window was not saved"]),
                         (report.rows[-1]["state"], report.rows[-1]["notes"]))
        self.assertEqual("Last save", self.document()["stages"][-1]["label"])

    def test_a_stopped_restore_ends_as_cancelled(self):
        report = self.login()
        lifecycle_hud.atomic_json(login_status.runtime_root() / "startup-abort.json", {
            "schema_version": 1, "mode": "startup", "session_id": report.context.login_generation,
            "operation_id": report.context.operation_id, "operation_context": report.context.to_dict()})
        report.end("You stopped the restore")
        value = self.document()
        self.assertEqual(("cancelled", True, "degraded"),
                         (value["operation_state"], value["cancelled"], value["overall_state"]))
        before = login_status.status_path().read_bytes()
        self.assertEqual(0, lifecycle_hud.main(["--finalize"]))
        self.assertEqual(before, login_status.status_path().read_bytes())

    def test_a_service_that_was_killed_leaves_a_red_result(self):
        self.login()
        live = login_status.status_path().read_bytes()
        with patch.dict(os.environ, {"INVOCATION_ID": "another-run"}):
            lifecycle_hud.finalize()
        self.assertEqual(live, login_status.status_path().read_bytes())
        with patch.dict(os.environ, {"SERVICE_RESULT": "timeout"}):
            lifecycle_hud.main(["--finalize"])
        value = self.document()
        self.assertEqual(("failed", ["failed", "failed"]), (value["operation_state"], self.states()))
        self.assertIn("timeout", value["overall_message"])
        foreign = {**value, "producer": None, "operation_state": "running"}
        lifecycle_hud.atomic_json(login_status.status_path(), foreign)
        lifecycle_hud.finalize()
        self.assertEqual(foreign, json.loads(login_status.status_path().read_text()))

    def test_a_status_that_cannot_be_written_never_stops_a_procedure(self):
        with patch.object(lifecycle_hud, "atomic_json", side_effect=OSError("full")):
            report = self.login()
            report.end("Finished")
            lifecycle_hud.SwitchReport(None).end("Finished")
        self.assertFalse(login_status.status_path().exists())

    def test_terminals_are_not_held_without_a_legacy_restore(self):
        login_status.runtime_root().mkdir(mode=0o700, exist_ok=True)
        (login_status.runtime_root() / "login-generation").write_text(SESSION + "\n")
        with patch.object(startup, "_unit_may_run", return_value=False):
            self.assertFalse(startup.terminals_pending())


class ServiceTests(unittest.TestCase):
    def test_the_session_is_named_by_the_hash_of_the_session_manager_owner(self):
        with patch.object(gnome_session.Gio, "bus_get_sync") as bus:
            bus.return_value.call_sync.return_value.unpack.return_value = (":1.23",)
            self.assertEqual(hashlib.sha256(b":1.23").hexdigest()[:16], lifecycle_store.session_id())
        self.assertEqual(("org.gnome.SessionManager",), bus.return_value.call_sync.call_args.args[4].unpack())

    def test_the_restore_unit_closes_its_status(self):
        restore = (PROJECT / "systemd/wsctl-lifecycle-restore.service").read_text()
        self.assertIn("ExecStopPost=-%h/.local/bin/wsctl-python workspace_state.lifecycle_hud --finalize\n", restore)

    def test_readiness_consumes_the_notify_socket(self):
        with patch.dict(os.environ, {"NOTIFY_SOCKET": "@unused"}), \
                patch.object(lifecycle_shutdown.socket, "socket"):
            lifecycle_shutdown._notify_ready()
            self.assertNotIn("NOTIFY_SOCKET", os.environ)


if __name__ == "__main__":
    unittest.main()
