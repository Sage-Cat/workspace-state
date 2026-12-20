"""The VM suite must validate its target and stop after a failing stage."""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "integration"))
import run_vm_lifecycle_suite as suite  # noqa: E402


class SuiteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.qmp = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.qmp.close)
        self.qmp.bind(str(self.root / "socket"))
        (self.root / "ssh").touch()
        (self.root / "manifest").touch()
        self.config = {
            "ssh_config": "ssh", "guest": "test", "expect_hostname": "test",
            "expect_user": "tester", "expected_inventory": "manifest",
            "expected_release": "r-" + "0" * 24, "qmp_socket": "socket", "qmp_name": "test-vm",
        }
        self.path = self.root / "config.json"

    def load(self):
        self.path.write_text(json.dumps(self.config))
        return suite.read_config(self.path)

    def test_resolves_connection_files_and_rejects_wrong_socket(self):
        config = self.load()
        self.assertEqual(config["ssh_config"], str(self.root / "ssh"))
        self.config["qmp_socket"] = "manifest"
        with self.assertRaisesRegex(ValueError, "Unix socket"):
            self.load()

    def test_stops_on_first_failed_stage_and_records_evidence(self):
        output = self.root / "evidence"
        with patch.object(suite.subprocess, "run", return_value=subprocess.CompletedProcess([], 2)) as run:
            self.assertEqual(suite.run_suite(self.load(), output, "all"), 1)
        self.assertEqual(run.call_count, 1)
        summary = json.loads((output / "results.json").read_text())
        self.assertEqual(summary["status"], "fail")
        self.assertEqual(summary["stages"][0]["id"], "preflight")
        self.assertEqual(summary["stages"][0]["exit_code"], 2)

    def test_success_exit_without_receipt_cannot_pass(self):
        output = self.root / "evidence"
        with patch.object(suite.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(suite.run_suite(self.load(), output, "all"), 1)
        self.assertEqual(run.call_count, 1)
        summary = json.loads((output / "results.json").read_text())
        self.assertEqual(summary["stages"][0]["status"], "fail")

    def test_full_plan_opts_in_to_extended_state_drift_and_login_cases(self):
        self.config.update(all_direct_workspaces=True, relogin=True, autologin=True,
                           drift={"workspace": "common", "fixture_directory": "synthetic/nemo",
                                  "target_profile": "other"})
        plan = dict(suite.commands(self.load(), self.root / "evidence", "all"))
        self.assertEqual(list(plan), ["preflight", "gui", "matrix", "drift", "relogin"])
        self.assertIn("--all-direct-workspaces", plan["matrix"])
        self.assertIn("--fixture-directory", plan["drift"])
        self.assertIn("--autologin", plan["relogin"])

    def test_autologin_and_drift_require_explicit_fixture_configuration(self):
        self.config.update(autologin=True)
        with self.assertRaisesRegex(ValueError, "Autologin requires"):
            self.load()
        self.config.pop("autologin")
        self.config["drift"] = {"workspace": "common"}
        with self.assertRaisesRegex(ValueError, "Drift configuration"):
            self.load()

    def test_suite_serializes_and_never_overwrites_evidence(self):
        output = self.root / "evidence"
        config = self.load()
        output.mkdir()
        with patch.object(suite.subprocess, "run") as run:
            with self.assertRaises(FileExistsError):
                suite.run_suite(config, output, "all")
            run.assert_not_called()
        import fcntl
        with (self.root / ".lifecycle-integration.lock").open("a") as lock:
            Path(lock.name).chmod(0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(suite.subprocess, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "Another integration suite"):
                    suite.run_suite(config, self.root / "blocked", "all")
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
