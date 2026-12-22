from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state import lifecycle_hud, lifecycle_shutdown, login_status, operations, startup

SESSION = "a" * 16
# The fields and states login-hud's normaliseStatus requires.
REQUIRED = {"schema_version", "session_id", "started_at", "updated_at", "overall_state",
            "overall_message", "stages", "error_log_path"}
PROJECT = Path(__file__).resolve().parents[1]


class LoginReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory.name}))
        self.session = self.enterContext(patch.object(lifecycle_hud, "_session_id", return_value=SESSION))
        self.enterContext(patch.dict(os.environ, {"INVOCATION_ID": "service-run"}))
        self.report = lifecycle_hud.LoginReport([("main", "Main", 2), ("lab", "Lab", 1)])

    def document(self):
        value = json.loads(login_status.status_path().read_text())
        self.assertLessEqual(REQUIRED, set(value))
        self.assertIn(value["overall_state"], login_status.VALID_STATES)
        for stage in value["stages"]:
            self.assertIn(stage["state"], login_status.VALID_STATES)
            self.assertTrue(stage["id"] and stage["message"])
        return value

    def states(self):
        return [stage["state"] for stage in self.document()["stages"]]

    def abort(self, context):
        lifecycle_hud.atomic_json(login_status.runtime_root() / "startup-abort.json", {
            "schema_version": 1, "mode": "startup", "session_id": context.login_generation,
            "operation_id": context.operation_id, "operation_context": context.to_dict()})

    def test_document_progress_and_completion(self):
        value = self.document()
        self.assertEqual((value["mode"], value["show_startup_hud"], value["operation_state"]),
                         ("startup", True, "running"))
        self.assertTrue(operations.OperationContext.from_dict(value["operation_context"]).matches(value))
        self.assertEqual(stat.S_IMODE(login_status.status_path().stat().st_mode), 0o600)
        self.report.workspace("main", "running", "Restoring", current=1)
        self.report.workspace("main", "verified", "not a HUD state")
        self.assertEqual(self.states(), ["running", "pending"])
        self.report.finish({"main": {"state": "verified"}, "lab": {"state": "failed", "detail": "no window"}},
                           hint="Retry later")
        value = self.document()
        self.assertEqual(self.states(), ["ready", "failed"])
        self.assertEqual((value["operation_state"], value["overall_state"]), ("failed", "failed"))
        self.assertEqual((value["stages"][0]["current"], value["stages"][1]["message"]), (2, "no window"))
        self.assertIn("Retry later", value["overall_message"])
        skipped = lifecycle_hud.LoginReport([("lab", "Lab", 1)])
        skipped.finish({"lab": {"state": "skipped"}})
        self.assertEqual((self.states(), self.document()["overall_state"]), (["degraded"], "degraded"))

    def test_abort_of_this_operation_only_ends_as_cancelled(self):
        self.abort(operations.OperationContext.create(SESSION, "startup"))
        self.assertFalse(self.report.aborted())
        self.abort(self.report.context)
        self.assertTrue(self.report.aborted())
        self.report.workspace("main", "running", "Restoring")
        self.report.finish({"lab": {"state": "skipped"}})
        value = self.document()
        self.assertEqual((value["operation_state"], value["cancelled"], value["overall_state"]),
                         ("cancelled", True, "degraded"))
        self.assertEqual([(stage["state"], stage["message"]) for stage in value["stages"]],
                         [("degraded", lifecycle_hud.STOPPED)] * 2)
        before = login_status.status_path().read_bytes()
        self.assertEqual(lifecycle_hud.main(["--finalize"]), 0)
        self.assertEqual(login_status.status_path().read_bytes(), before)

    def test_finalize_fails_only_an_unfinished_lifecycle_status(self):
        live = login_status.status_path().read_bytes()
        with patch.dict(os.environ, {"INVOCATION_ID": "refused-service-run"}):
            lifecycle_hud.finalize()  # Its own start was refused while another run holds the lock.
        self.assertEqual(login_status.status_path().read_bytes(), live)
        with patch.dict(os.environ, {"SERVICE_RESULT": "timeout"}):
            lifecycle_hud.main(["--finalize"])
        value = self.document()
        self.assertEqual((value["operation_state"], self.states()), ("failed", ["failed", "failed"]))
        self.assertIn("timeout", value["overall_message"])
        foreign = {**value, "producer": None, "operation_state": "running"}
        lifecycle_hud.atomic_json(login_status.status_path(), foreign)
        lifecycle_hud.finalize()
        self.assertEqual(json.loads(login_status.status_path().read_text()), foreign)

    def test_success_is_not_shown_before_finish(self):
        self.report.workspace("main", "ready", "Restored")
        self.report.workspace("lab", "degraded", "Not restored")
        value = self.document()
        self.assertEqual((value["operation_state"], value["overall_state"]), ("running", "running"))
        self.report.workspace("lab", "ready", "Restored")
        self.report.finish({"main": {"state": "verified"}, "lab": {"state": "verified"}})
        self.assertEqual(self.document()["overall_state"], "ready")

    def test_status_failures_never_reach_restoration(self):
        with patch.object(lifecycle_hud, "atomic_json", side_effect=OSError("full")):
            self.report.workspace("main", "ready", "Done")
            self.report.note("Waiting")
            self.report.finish({})
        self.session.side_effect = RuntimeError("no session bus")
        login_status.status_path().unlink()
        report = lifecycle_hud.LoginReport([])
        report.fail("refused")
        self.assertFalse(report.aborted())
        self.assertIsNone(report.context)
        self.assertFalse(login_status.status_path().exists())

    def test_terminals_are_not_held_without_a_legacy_restore(self):
        (login_status.runtime_root() / "login-generation").write_text(SESSION + "\n")
        with patch.object(startup, "_unit_may_run", return_value=False):
            self.assertFalse(startup.terminals_pending())


class SessionIdentityTests(unittest.TestCase):
    def test_session_id_is_the_hud_hash_of_the_session_manager_owner(self):
        from workspace_state import gnome_session
        with patch.object(gnome_session.Gio, "bus_get_sync") as bus:
            bus.return_value.call_sync.return_value.unpack.return_value = (":1.23",)
            self.assertEqual(lifecycle_hud._session_id(), hashlib.sha256(b":1.23").hexdigest()[:16])
        self.assertEqual(bus.return_value.call_sync.call_args.args[4].unpack(), ("org.gnome.SessionManager",))


class ServiceTests(unittest.TestCase):
    def test_units_close_the_status_and_accept_a_partial_checkpoint(self):
        restore = (PROJECT / "systemd/wsctl-lifecycle-restore.service").read_text()
        self.assertIn("ExecStopPost=-%h/.local/bin/wsctl-python workspace_state.lifecycle_hud --finalize\n",
                      restore)
        checkpoint = (PROJECT / "systemd/wsctl-lifecycle-checkpoint.service").read_text()
        self.assertIn("SuccessExitStatus=3\n", checkpoint)

    def test_readiness_consumes_the_notify_socket(self):
        with patch.dict(os.environ, {"NOTIFY_SOCKET": "@unused"}), \
                patch.object(lifecycle_shutdown.socket, "socket"):
            lifecycle_shutdown._notify_ready()
            self.assertNotIn("NOTIFY_SOCKET", os.environ)


if __name__ == "__main__":
    unittest.main()
