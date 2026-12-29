from __future__ import annotations

import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state import vscode
from workspace_state.util import CommandError
from test_vscode import PLACEMENT


class NativePairTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "vscode"
        self.root.mkdir(mode=0o700)
        self.native = {**PLACEMENT, "id": 10, "pid": 100, "app_id": "code", "title": "demo"}
        self.shell = {"available": True, "enable_epoch": "epoch-one", "windows": [self.native],
                      "workspaces": [{"index": 0, "name": "Work"}]}
        self.state = {"instance": "a" * 32, "pid": 200, "endpoint": self.root / ("a" * 32 + ".sock"),
                      "profile": {"id": "default", "name": "Default"}, "user_data_dir": "/home/example/.config/Code",
                      "folders": [{"uri": "file:///home/example/demo", "name": "demo"}], "workspace_file": None,
                      "editor_uris": [], "dirty_count": 0, "hot_exit": "onExit"}
        self.methods = []

        def request(endpoint, method, token, **kwargs):
            self.methods.append(method)
            if method == "identify":
                self.native["title"] = f"wsctl-identify-{token}"
                return {"token": token}
            if method == "release":
                self.native["title"] = "demo"
                return {"released": True}
            self.fail(f"unexpected RPC: {method}")

        for patcher in (patch.object(vscode, "runtime_root", return_value=self.root),
                        patch.object(vscode, "capture_shell", side_effect=lambda **kwargs: copy.deepcopy(self.shell)),
                        patch.object(vscode, "_states", side_effect=lambda *args, **kwargs: [dict(self.state)]),
                        patch.object(vscode, "_request", side_effect=request)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def capture(self):
        return vscode.capture_vscode(copy.deepcopy(self.shell), frozenset({self.native["id"]}))["windows"][0]

    def test_repeated_checkpoints_read_current_editors_without_markers(self):
        self.assertEqual(self.capture()["editor_uris"], [])
        self.assertEqual(self.methods, ["identify", "release"])
        self.state["editor_uris"] = ["file:///home/example/demo/new.txt"]
        for _ in range(3):
            self.assertEqual(self.capture()["editor_uris"], self.state["editor_uris"])
        self.assertEqual(self.methods, ["identify", "release"])
        self.assertEqual((self.root / vscode.NATIVE_PAIR_FILE).stat().st_mode & 0o777, 0o600)

    def test_changed_companion_or_native_identity_requires_a_new_marker(self):
        self.capture()
        for change in (lambda: self.state.update(pid=201),
                       lambda: self.native.update(pid=101),
                       lambda: self.native.update(id=11),
                       lambda: self.shell.update(enable_epoch="epoch-two"),
                       lambda: self.state.update(instance="b" * 32, endpoint=self.root / ("b" * 32 + ".sock"))):
            with self.subTest(change=change):
                self.methods.clear()
                change()
                self.assertEqual(self.capture()["_native_id"], self.native["id"])
                self.assertEqual(self.methods, ["identify", "release"])
                self.capture()
                self.assertEqual(self.methods, ["identify", "release"])

    def test_unresponsive_companion_never_uses_cached_editor_state(self):
        self.capture()
        self.methods.clear()
        live = vscode._LiveWindows()
        with patch.object(vscode, "_states", return_value=[]):
            with self.assertRaisesRegex(CommandError, "native windows changed"):
                live.get(time.monotonic() + 1, native_window_ids=frozenset({self.native["id"]}))
        with patch.object(vscode, "_states", side_effect=vscode.CompanionBusy("busy")):
            with self.assertRaises(vscode.CompanionBusy):
                live.get(time.monotonic() + 1)
        self.assertEqual(self.methods, [])

    def test_unsafe_cache_is_ignored(self):
        self.capture()
        (self.root / vscode.NATIVE_PAIR_FILE).chmod(0o644)
        self.methods.clear()
        self.capture()
        self.assertEqual(self.methods, ["identify", "release"])


if __name__ == "__main__":
    unittest.main()
