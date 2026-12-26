"""Synthetic, operation-scoped reporting; no host services are probed."""
import os
import subprocess
from contextlib import ExitStack
import unittest
from unittest.mock import patch

from workspace_state import alerts, login_finalize


class StartupFailureReportingTests(unittest.TestCase):
    def test_finalizer_with_attention_stages_is_a_successful_result(self):
        updates = []
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"INVOCATION_ID": "a" * 32}))
            for name in ("_check_operation", "finish", "set_overall", "fail_active"):
                stack.enter_context(patch.object(login_finalize, name))
            stack.enter_context(patch.object(
                login_finalize, "update_stage", side_effect=lambda *args, **kwargs: updates.append(args)))
            for name in ("finish_deferred_file_manager", "finish_deferred_vscode", "finish_deferred_codex",
                         "_warm_cloud_metadata"):
                stack.enter_context(patch.object(login_finalize, name, return_value=True))
            stack.enter_context(patch.object(login_finalize, "_start_drives", return_value={}))
            stack.enter_context(patch.object(login_finalize, "_attention_startup_stages",
                                             return_value=["browsers", "workspace"]))
            self.assertEqual(login_finalize._finalize(), 0)
            self.assertFalse(login_finalize.fail_active.called)
            self.assertFalse(login_finalize.set_overall.call_args_list and
                             login_finalize.set_overall.call_args_list[-1].args[0] == "failed")
        self.assertEqual(updates[-1][:2], ("login-finalization", "ready"))
        self.assertEqual(updates[-1][2],
                         "Login finalization completed; items need attention: browsers, workspace")

    def test_finalizer_failure_probe_is_a_warning(self):
        props = dict(Result="exit-code", ExecMainStatus="1", InvocationID="a" * 32,
                     LoadState="loaded", ActiveState="failed", UnitFileState="enabled")
        replies = [subprocess.CompletedProcess([], 0, "\n".join(f"{k}={v}" for k, v in props.items()), ""),
                   subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 0, "", "")]
        with patch.object(alerts, "command", side_effect=replies):
            outcome = alerts.probe({"host": "local", "scope": "user", "unit": "wsctl-login-finalize.service",
                                    "kind": "systemd", "expected": "on-demand"}, None)
        self.assertEqual(outcome["health"], "blocked")
        self.assertEqual(outcome["issues"][0][0], "service-failed")
        self.assertEqual(outcome["severities"], {"service-failed": "warning"})
        self.assertNotIn("startup-incomplete", outcome["issues"][0][1])


if __name__ == "__main__":
    unittest.main()
