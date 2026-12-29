"""Pending items of the checkpoints that the older commands wrote.

Synthetic data only.
"""
from __future__ import annotations

import unittest

from workspace_state import pending, storage

NOW = "2026-11-05T10:00:00+00:00"
CODEX = "11111111-1111-4111-8111-111111111111"
CLAUDE = "22222222-2222-4222-8222-222222222222"
SERVER = {"boot_id": "boot", "server_pid": "100", "server_start_tick": "5", "session_id": "$1"}


def pane(index, *, codex=None, claude=None, pane_id=None, pid=None, confidence=None):
    value = {"index": index, "id": pane_id or f"%{index}", "cwd": "/synthetic", "command": "bash",
             "codex": None}
    if codex is not None:
        value["codex"] = {"session_id": codex, "confidence": confidence or "open-rollout",
                          "pid": pid or 10 + index, "start_ticks": "7"}
    if claude is not None:
        value["conversation"] = {"provider": "claude", "session_id": claude, "persisted": True,
                                 "confidence": confidence or "session-start-hook",
                                 "pid": pid or 20 + index, "start_ticks": "8"}
    return value


def window(index, *panes, name="w", active=False):
    return {"index": index, "name": name, "layout": "even-horizontal", "active": active,
            "panes": list(panes)}


def session(name, *windows):
    return {"name": name, "tmux_identity": dict(SERVER), "windows": list(windows)}


def snapshot(*sessions, created_at=NOW, **extra):
    return {"version": 6, "created_at": created_at, "sessions": list(sessions), "terminals": [],
            "desktop": {}, **extra}


class PendingItemTests(unittest.TestCase):
    def test_waiting_launcher_is_not_live_evidence(self):
        current = snapshot(session("main", window(0, pane(0, codex=CODEX, confidence="restore-wrapper"))))
        self.assertEqual(pending.live_keys(current, {"terminals"}), {"session:main"})

    def test_claimed_claude_client_is_not_seen_before_its_hook(self):
        current = snapshot(session("main", window(0, pane(0, claude=CLAUDE, confidence="resume-claim"))))
        self.assertEqual(pending.live_keys(current, {"terminals"}), {"session:main"})

    def test_an_entry_must_name_data_that_the_checkpoint_holds(self):
        value = snapshot(session("main", window(0, pane(0)), window(2, pane(0, codex=CODEX))),
                         session("work", window(1, pane(0, claude=CLAUDE))))
        value["pending"] = {
            "session:work": {"category": "terminals", "since": NOW},
            f"claude:{CLAUDE}": {"category": "terminals", "since": NOW, "session": "work", "window": 1},
            f"codex:{CODEX}": {"category": "terminals", "since": NOW, "session": "main", "window": 2}}
        storage.validate(value)
        for broken in ({"session:gone": {"category": "terminals", "since": NOW}},
                       {"session:main": {"category": "vscode", "since": NOW}},
                       {"session:main": {"category": "terminals"}},
                       {f"codex:{CODEX}": {"category": "terminals", "since": NOW, "session": "main", "window": 9}},
                       {"bogus": {"category": "terminals", "since": NOW}}, []):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                pending.validate({**value, "pending": broken})


if __name__ == "__main__":
    unittest.main()
