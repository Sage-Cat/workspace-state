"""A window that is closing must not fail the capture of the windows that stay."""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state import vscode
from workspace_state.util import CommandError

STAYS, CLOSES = "a" * 32, "0" * 32  # the closing window is asked first


class _Companion:
    """A real companion socket whose behavior a test can switch or end."""

    def __init__(self, root: Path, name: str, behavior: str, gone_after: int | None = None):
        self.path = root / f"{name}.sock"
        self.behavior, self.gone_after = behavior, gone_after
        self.requests = 0
        self.held = []
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(self.path))
        self.path.chmod(0o600)
        self.server.listen(8)
        self.worker = threading.Thread(target=self._serve, daemon=True)
        self.worker.start()

    def _serve(self):
        while True:
            try:
                connection = self.server.accept()[0]
            except OSError:
                return
            self.requests += 1
            if self.gone_after == self.requests:
                # The process ends with this request unanswered. A killed host
                # leaves its socket file behind, so later clients are refused.
                self.server.close()
                connection.close()
                return
            if self.behavior == "silent":
                self.held.append(connection)
                continue
            with connection:
                if self.behavior == "unread":
                    time.sleep(.02)
                    continue
                connection.recv(8192)
                if self.behavior == "answers":
                    connection.sendall((json.dumps({"ok": True, "result": {
                        "instance": self.path.stem, "pid": os.getpid(), "version": 1,
                    }}) + "\n").encode())

    def stop(self):
        try:
            self.server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.server.close()
        for connection in self.held:
            connection.close()
        self.worker.join(2)


class VscodeClosingWindowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "vscode"
        self.root.mkdir(mode=0o700)
        self.shell = {"available": True, "workspaces": [{"index": 0, "name": "Work"}], "windows": [
            {"id": 1, "app_id": "code", "workspace": 0}]}
        project = {"dirty_count": 0}
        for patcher in (
            patch.object(vscode, "runtime_root", return_value=self.root),
            patch.object(vscode, "capture_shell", side_effect=lambda *args, **kwargs: self.shell),
            patch.object(vscode, "_project", side_effect=lambda state: dict(project)),
            patch.object(vscode, "volatile_project", return_value=False),
            patch.object(vscode, "validate_vscode"),
            patch.object(vscode, "CLOSING_SECONDS", 1.5),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def companion(self, *args, **kwargs):
        companion = _Companion(self.root, *args, **kwargs)
        self.addCleanup(companion.stop)
        return companion

    def capture(self, **kwargs):
        def identify(live, state, deadline):
            if state["instance"] == STAYS:
                return self.shell["windows"][0]
            raise vscode.CompanionNotReady("its native window is already gone")
        with patch.object(vscode._LiveWindows, "_identify", identify):
            return vscode.capture_vscode(self.shell, include_native_ids=True, **kwargs)["windows"]

    def test_scoped_capture_does_not_wait_for_an_unrelated_closing_window(self):
        for behavior in ("drops", "unread", "silent"):
            with self.subTest(behavior=behavior):
                stays = self.companion(STAYS, "answers")
                closes = self.companion(CLOSES, behavior, gone_after=2)
                try:
                    windows = self.capture(native_window_ids=frozenset({1}))
                    self.assertEqual([window["_native_id"] for window in windows], [1])
                    self.assertEqual(closes.requests, 1)
                finally:
                    for companion in (stays, closes):
                        companion.stop()
                        companion.path.unlink()

    def test_request_waiting_for_a_host_that_exits_is_retried(self):
        self.companion(STAYS, "answers")
        path = self.root / f"{CLOSES}.sock"
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(path))
        path.chmod(0o600)
        server.listen(8)  # the kernel connects the client; nobody accepts it
        timer = threading.Timer(.1, server.close)
        timer.start()
        self.addCleanup(timer.join)
        windows = self.capture(native_window_ids=frozenset({1}))
        self.assertEqual([window["_native_id"] for window in windows], [1])

    def test_full_checkpoint_also_waits_for_the_closing_window(self):
        self.companion(STAYS, "answers")
        self.companion(CLOSES, "drops", gone_after=2)
        self.assertEqual([window["_native_id"] for window in self.capture()], [1])

    def test_scoped_capture_isolates_an_unrelated_live_busy_companion(self):
        self.shell["windows"].append({"id": 2, "app_id": "code", "workspace": 1})
        self.companion(STAYS, "answers")
        busy = self.companion(CLOSES, "silent")
        windows = self.capture(native_window_ids=frozenset({1}))
        self.assertEqual([window["_native_id"] for window in windows], [1])
        self.assertEqual(busy.requests, 1)

    def test_scoped_capture_with_a_live_busy_target_refuses_incomplete_recipe(self):
        self.shell["windows"].append({"id": 2, "app_id": "code", "workspace": 1})
        self.companion(STAYS, "answers")
        busy = self.companion(CLOSES, "silent")
        with self.assertRaises(vscode.CompanionBusy):
            self.capture(native_window_ids=frozenset({2}))
        self.assertGreater(busy.requests, 1)

    def test_nonstrict_global_discovery_still_refuses_busy_companion(self):
        self.companion(STAYS, "answers")
        self.companion(CLOSES, "silent")
        with self.assertRaises(vscode.CompanionBusy):
            vscode._LiveWindows().get(time.monotonic() + 2, strict=False)

    def test_launch_wait_skips_an_unrelated_busy_companion(self):
        # One extension host pegged by another extension must not hide the
        # newly launched window until the restore deadline.
        self.companion(STAYS, "answers")
        busy = self.companion(CLOSES, "silent")
        with patch.object(vscode._LiveWindows, "_identify", lambda live, state, deadline: self.shell["windows"][0]):
            windows = vscode._LiveWindows().get(time.monotonic() + 2, strict=False, skip_busy=True)
        self.assertEqual([window["instance"] for window in windows], [STAYS])
        self.assertEqual(busy.requests, 1)
        for options in ({"strict": True}, {"strict": False, "native_window_ids": frozenset({1})}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                vscode._LiveWindows().get(time.monotonic() + 2, skip_busy=True, **options)

    def test_companions_ready_needs_every_companion_to_answer(self):
        self.companion(STAYS, "answers")
        self.assertTrue(vscode.companions_ready(1))
        busy = self.companion(CLOSES, "silent")
        started = time.monotonic()
        self.assertFalse(vscode.companions_ready(1.2))
        self.assertLess(time.monotonic() - started, 3)
        self.assertGreater(busy.requests, 1)

    def test_scoped_capture_does_not_ignore_unsafe_endpoint(self):
        self.companion(STAYS, "answers")
        unsafe = self.companion(CLOSES, "answers")
        unsafe.path.chmod(0o644)
        with self.assertRaisesRegex(CommandError, "Unsafe VS Code companion endpoint permissions"):
            self.capture(native_window_ids=frozenset({1}))

    def test_scoped_capture_rejects_reused_native_id(self):
        self.shell["windows"][0]["pid"] = 100
        self.companion(STAYS, "answers")

        def identify(live, state, deadline):
            return {**self.shell["windows"][0], "pid": 200}

        with patch.object(vscode._LiveWindows, "_identify", identify):
            with self.assertRaisesRegex(CommandError, "native windows changed"):
                vscode.capture_vscode(self.shell, native_window_ids=frozenset({1}))

    def test_scoped_capture_rejects_changed_epoch(self):
        self.shell["enable_epoch"] = "new"
        self.companion(STAYS, "answers")
        with self.assertRaisesRegex(CommandError, "native window identity changed"):
            vscode.capture_vscode({**self.shell, "enable_epoch": "prior"}, native_window_ids=frozenset({1}))

    def test_window_that_never_answers_still_fails_the_capture(self):
        self.companion(CLOSES, "answers")
        for behavior in ("drops", "silent"):
            with self.subTest(behavior=behavior):
                stays = self.companion(STAYS, behavior)
                try:
                    started = time.monotonic()
                    with self.assertRaises(vscode.CompanionBusy):
                        self.capture(native_window_ids=frozenset({1}))
                    self.assertLess(time.monotonic() - started, 4)
                    self.assertGreater(stays.requests, 1)
                finally:
                    stays.stop()
                    stays.path.unlink()

    def test_window_gone_between_discovery_and_identification_is_skipped(self):
        native = self.shell["windows"][0]
        states = [{"instance": name, "endpoint": self.root / f"{name}.sock"} for name in (CLOSES, STAYS)]
        for error in (FileNotFoundError(2, "gone"), ConnectionRefusedError(111, "refused")):
            for strict in (True, False):
                with self.subTest(error=error, strict=strict):
                    live = vscode._LiveWindows()
                    live.ids[STAYS] = 1
                    with patch.object(vscode, "_states", return_value=states), patch.object(
                            vscode, "_request", side_effect=error):
                        result = live.get(time.monotonic() + 5, strict=strict)
                    self.assertEqual([item["shell"] for item in result], [native])

    def test_native_window_without_its_companion_is_not_taken_as_closed(self):
        self.shell["windows"].append({"id": 2, "app_id": "code", "workspace": 0})
        states = [{"instance": name, "endpoint": self.root / f"{name}.sock"} for name in (CLOSES, STAYS)]
        live = vscode._LiveWindows()
        live.ids[STAYS] = 1
        with patch.object(vscode, "_states", return_value=states), patch.object(
                vscode, "_request", side_effect=FileNotFoundError(2, "gone")):
            with self.assertRaises(vscode.CompanionNotReady):
                live.get(time.monotonic() + 5)

    def test_missing_companion_and_fatal_errors_are_not_waited_for(self):
        for error in (vscode.CompanionNotReady("not ready for every open window"),
                      CommandError("VS Code companion identity changed")):
            with self.subTest(error=error), patch.object(
                    vscode._LiveWindows, "get", side_effect=error) as get:
                with self.assertRaises(CommandError) as raised:
                    vscode.capture_vscode(self.shell)
                self.assertIs(raised.exception, error)
                get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
