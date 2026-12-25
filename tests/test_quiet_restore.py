"""Quiet-restore leases: best effort, renewed while a restore runs, always ended."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from workspace_state import desktop, file_manager, lifecycle, lifecycle_kitty, social_apps, vscode
from workspace_state.util import CommandError


class QuietRestoreLeaseTests(unittest.TestCase):
    def setUp(self):
        bus = tempfile.NamedTemporaryFile(prefix="bus-")
        self.addCleanup(bus.close)
        environment = patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus.name}"})
        environment.start()
        self.addCleanup(environment.stop)

    def test_without_a_session_bus_nothing_is_asked(self):
        with patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/bus"}), \
                patch.object(desktop, "_winctl") as winctl:
            with desktop.quiet_restore({"kitty"}):
                pass
        winctl.assert_not_called()

    def test_lease_spans_the_block_and_ends_after_a_failure(self):
        calls = []
        with patch.object(desktop, "_winctl", side_effect=lambda arguments, **_: calls.append(arguments)):
            with self.assertRaisesRegex(RuntimeError, "restore failed"):
                with desktop.quiet_restore(["kitty", "google-chrome", "kitty", ""], label="main"):
                    raise RuntimeError("restore failed")
        token = calls[0][2]
        self.assertTrue(token.startswith("main-"))
        self.assertEqual(calls[0], ["quiet", "--token", token, "--seconds", "60",
                                    "--app-id", "google-chrome", "--app-id", "kitty"])
        self.assertEqual(calls[-1][:5], ["quiet", "--token", token, "--seconds", "0"])

    def test_lease_is_renewed_while_the_restore_runs(self):
        calls = []
        renewed = threading.Event()

        def winctl(arguments, **_):
            calls.append(arguments)
            if len(calls) == 2:
                renewed.set()

        with patch.object(desktop, "QUIET_RENEW_SECONDS", 0.01), patch.object(desktop, "_winctl", side_effect=winctl):
            with desktop.quiet_restore(["kitty"]):
                self.assertTrue(renewed.wait(5))
        self.assertEqual([call[4] for call in calls[:2]], ["60", "60"])
        self.assertEqual(calls[-1][4], "0")

    def test_a_refused_lease_restores_as_before(self):
        stderr = io.StringIO()
        ran = False
        with patch.object(desktop, "_winctl", side_effect=CommandError("unknown command quiet")) as winctl, \
                contextlib.redirect_stderr(stderr):
            with desktop.quiet_restore(["kitty"]):
                ran = True
        self.assertTrue(ran)
        self.assertEqual(winctl.call_count, 1)
        self.assertIn("quiet restoration is unavailable", stderr.getvalue())


class ScopedHandoffTests(unittest.TestCase):
    def test_a_failed_placement_names_winctls_reason(self):
        results = {"one": {"status": "failed", "message": "window did not settle within the budget"},
                   "two": {"status": "expired"}}
        for token, suffix in (("one", ": window did not settle within the budget"), ("two", "")):
            with self.subTest(token=token), \
                    patch.object(desktop, "_winctl", side_effect=lambda arguments, **_: results[arguments[1]]):
                with self.assertRaises(CommandError) as raised:
                    desktop.wait_for_scoped_handoff(f"native-handoff:{token}", float("inf"))
                self.assertEqual(str(raised.exception),
                                 f"GNOME scoped placement {results[token]['status']}{suffix}")


class RestoredAppIdTests(unittest.TestCase):
    def test_every_provider_names_the_windows_it_opens(self):
        records = [
            ({"app_id": "com.google.Chrome"}, ("chrome", "Default", "signature", (0,)), {}),
            ({}, ("chrome", "Work", "signature", (0,)), {}),
            ({}, ("kitty-dashboard", "profile", "group"), {}),
            ({}, ("nemo", ("/tmp",), 0), {}),
            ({}, ("vscode", "identity", (), 0), {}),
            ({}, ("desktop app", "telegram"), {}),
            ({}, ("desktop app", "unconfigured"), {}),
            ({}, ("terminal", "session"), {}),
        ]
        with patch.object(lifecycle, "_records", return_value=records):
            ids = lifecycle._restored_app_ids({})
        telegram = next(app for app in social_apps.configured_apps() if app.id == "telegram")
        expected = {"com.google.Chrome", "google-chrome", "alacritty", *lifecycle_kitty.ALIASES,
                    *file_manager.ALIASES, *vscode.ALIASES, *telegram.aliases, *telegram.desktop_ids}
        self.assertEqual(ids, expected)

    def test_an_unreadable_recipe_silences_nothing_new(self):
        with patch.object(lifecycle, "_records", side_effect=KeyError("windows")):
            self.assertEqual(lifecycle._restored_app_ids({}), set())


if __name__ == "__main__":
    unittest.main()
