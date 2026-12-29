"""Tests for the one-client-per-conversation guard and its callers."""
from __future__ import annotations

from functools import partial
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

from workspace_state import capture, claude_resume, codex_resume, conversation_guard as guard
from workspace_state.util import CommandError

SRC = str(Path(__file__).resolve().parent.parent / "src")
UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
UUID_C = "33333333-3333-4333-8333-333333333333"


class RuntimeDirectoryCase(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.runtime = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.runtime}))

    def record_path(self, provider="codex", session_id=UUID_A):
        return guard.claim_path(provider, session_id)

    def write_record(self, value, provider="codex", session_id=UUID_A):
        path = self.record_path(provider, session_id)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def read_record(self, provider="codex", session_id=UUID_A):
        text = self.record_path(provider, session_id).read_text()
        return json.loads(text) if text else None


class ClaimTests(RuntimeDirectoryCase):
    def test_first_claim_succeeds_and_records_this_process(self):
        self.assertTrue(guard.claim("codex", UUID_A))
        record = self.read_record()
        self.assertEqual(record["pid"], os.getpid())
        self.assertEqual(record["start_ticks"], guard._start_ticks(os.getpid()))
        self.assertEqual(record["boot_id"], guard._boot_id())

    def test_claim_file_name_is_lowercase_and_provider_qualified(self):
        self.assertTrue(guard.claim("claude", UUID_A.upper()))
        self.assertEqual(self.record_path("claude", UUID_A).name, f"claude-{UUID_A}.json")
        self.assertTrue(self.record_path("claude", UUID_A).is_file())

    def test_same_process_can_claim_again(self):
        self.assertTrue(guard.claim("codex", UUID_A))
        self.assertTrue(guard.claim("codex", UUID_A))

    def test_release_clears_own_record(self):
        guard.claim("codex", UUID_A)
        guard.release("codex", UUID_A)
        self.assertIsNone(self.read_record())
        self.assertTrue(guard.claim("codex", UUID_A))

    def test_release_keeps_record_of_another_live_process(self):
        parent = os.getppid()
        other = {"pid": parent, "start_ticks": guard._start_ticks(parent), "boot_id": guard._boot_id()}
        self.write_record(other)
        guard.release("codex", UUID_A)
        self.assertEqual(self.read_record(), other)

    def test_claim_is_refused_while_another_live_process_holds_it(self):
        parent = os.getppid()
        other = {"pid": parent, "start_ticks": guard._start_ticks(parent), "boot_id": guard._boot_id()}
        self.write_record(other)
        self.assertFalse(guard.claim("codex", UUID_A))
        self.assertEqual(self.read_record(), other)

    def test_stale_records_are_replaced(self):
        parent = os.getppid()
        ticks = guard._start_ticks(parent)
        boot = guard._boot_id()
        cases = {
            "wrong start ticks": {"pid": parent, "start_ticks": ticks + 1, "boot_id": boot},
            "wrong boot id": {"pid": parent, "start_ticks": ticks, "boot_id": "other-boot"},
            "dead pid": {"pid": 2 ** 22 + 12345, "start_ticks": 1, "boot_id": boot},
            "garbage json": "{not json",
            "non-object json": "[1, 2]",
            "missing ticks": {"pid": parent, "start_ticks": None, "boot_id": boot},
        }
        for label, value in cases.items():
            with self.subTest(label):
                self.write_record(value)
                self.assertTrue(guard.claim("codex", UUID_A))
                self.assertEqual(self.read_record()["pid"], os.getpid())

    def test_providers_and_uuids_are_independent(self):
        parent = os.getppid()
        self.write_record({"pid": parent, "start_ticks": guard._start_ticks(parent),
                           "boot_id": guard._boot_id()})
        self.assertTrue(guard.claim("claude", UUID_A))
        self.assertTrue(guard.claim("codex", UUID_B))

    def test_claim_survives_exec_until_the_new_program_exits(self):
        code = (
            "import os, sys\n"
            "from workspace_state import conversation_guard as g\n"
            f"assert g.claim('codex', '{UUID_A}')\n"
            "print('claimed', flush=True)\n"
            "os.execvp('sleep', ['sleep', '30'])\n"
        )
        env = {**os.environ, "PYTHONPATH": SRC}
        child = subprocess.Popen([sys.executable, "-c", code], env=env,
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline().strip(), "claimed")
        self.addCleanup(child.stdout.close)
        # The line is printed before exec; wait until the process image is sleep.
        deadline = time.monotonic() + 10
        while Path(f"/proc/{child.pid}/comm").read_text().strip() != "sleep":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertFalse(guard.claim("codex", UUID_A))
        child.kill()
        child.wait()
        self.assertTrue(guard.claim("codex", UUID_A))


class LiveLocationTests(unittest.TestCase):
    PANES = "\n".join([
        "%1\t100\tmain\t0\t0\t/synthetic/work",
        "%2\t200\tmain\t0\t1\t/synthetic/work",
        "%3\t300\tother\t1\t2\t/synthetic/work",
        "%4\t400\tmain\t2\t0\t/synthetic/work",
        "%5\t500\tthird\t0\t0\t/synthetic/work",
        "bad line",
    ])
    TABLE = (
        {100: [101], 200: [201], 300: [301], 400: [], 500: [501]},
        {100: "zsh", 101: "codex", 200: "zsh", 201: "claude", 300: "zsh", 301: "python3",
         400: "zsh", 500: "zsh", 501: "codex"},
    )

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(guard, "_process_table", return_value=self.TABLE))
        self.identity = {
            100: ("codex", UUID_A.upper(), "resume-argv"),
            200: ("claude", UUID_B, "hook"),
            300: ("codex", UUID_C, "restore-wrapper"),
            500: ("codex", UUID_A, "rollout"),
        }
        self.calls = []

        def fake_identity(pid, cwd, pane_id, providers=("codex", "claude")):
            self.calls.append((pid, pane_id, set(providers)))
            found = self.identity.get(pid)
            return [found] if found else []

        stack.enter_context(patch.object(guard, "pane_identities", side_effect=fake_identity))
        self.runner = Mock(return_value=self.PANES)

    def test_keys_are_lowercase_and_locations_formatted(self):
        result = guard.live_locations(runner=self.runner)
        self.assertEqual(result, {
            f"codex:{UUID_A}": ["main:0.0", "third:0.0"],
            f"claude:{UUID_B}": ["main:0.1"],
        })  # The launcher in pane %3 is no live client.
        self.runner.assert_called_once_with(["tmux", "list-panes", "-a", "-F", guard.PANE_FORMAT])

    def test_pane_without_provider_process_is_not_identified(self):
        guard.live_locations(runner=self.runner)
        self.assertNotIn(400, [call[0] for call in self.calls])
        self.assertEqual({call[0]: call[2] for call in self.calls},
                         {100: {"codex"}, 200: {"claude"}, 300: {"codex"}, 500: {"codex"}})

    def test_the_excluded_pane_is_skipped(self):
        result = guard.live_locations(exclude_pane="%1", runner=self.runner)
        self.assertEqual(result[f"codex:{UUID_A}"], ["third:0.0"])
        self.assertNotIn(100, [call[0] for call in self.calls[-4:]])

    def test_runner_errors_give_empty_result(self):
        for error in (CommandError("no server"), FileNotFoundError("tmux")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(guard.live_locations(runner=Mock(side_effect=error)), {})

    def test_running_elsewhere_ignores_launchers_and_returns_first_location(self):
        with patch.object(guard, "live_locations", partial(guard.live_locations, runner=self.runner)):
            self.assertEqual(guard.running_elsewhere("codex", UUID_A.upper()), "main:0.0")
            self.assertEqual(guard.running_elsewhere("codex", UUID_A, exclude_pane="%1"), "third:0.0")
            self.assertIsNone(guard.running_elsewhere("codex", UUID_C))
            self.assertIsNone(guard.running_elsewhere("claude", UUID_A))

    def test_refuse_message_names_location_or_pending_launcher(self):
        self.assertIn("already runs in main:0.0", guard.refuse_message("codex", UUID_A, "main:0.0"))
        self.assertIn("is already being resumed", guard.refuse_message("claude", UUID_A, None))


class ProcessTableTests(unittest.TestCase):
    def test_children_and_names_come_from_the_readable_processes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for pid, name, parent in ((10, "zsh", 1), (11, "co) dex", 10)):
            (root / str(pid)).mkdir()
            (root / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} " + " ".join(["0"] * 17 + ["77"]))
        (root / "12").mkdir()  # It ended meanwhile.
        (root / "meminfo").mkdir()
        with patch.object(guard, "PROC_ROOT", root):
            children, names = guard._process_table()
        self.assertEqual((dict(children), names), ({1: [10], 10: [11]}, {10: "zsh", 11: "co) dex"}))


class CodexTitleEvidenceTests(unittest.TestCase):
    def identity(self, found, title):
        with patch("workspace_state.capture.codex_for_pane", return_value=found), \
                patch("workspace_state.codex_title._pane_title", return_value=title):
            return guard._codex_identities(100, "/synthetic/work", "%7")

    def test_title_of_another_thread_keeps_both_threads_refuse_only(self):
        # The client moved on with /resume, or the title is stale: either way
        # neither thread may start elsewhere, and neither counts as verified.
        found = {"pid": 101, "session_id": UUID_A, "confidence": "command-line"}
        self.assertEqual(self.identity(found, ("%7", 100, UUID_B[:29] + "...")),
                         [(UUID_A, "title-conflict"), (UUID_B[:29] + "...", "native-title")])

    def test_matching_title_keeps_the_argv_identity(self):
        found = {"pid": 101, "session_id": UUID_A, "confidence": "command-line"}
        self.assertEqual(self.identity(found, ("%7", 100, UUID_A[:29] + "...")), [(UUID_A, "command-line")])

    def test_title_of_a_reused_pane_is_ignored(self):
        found = {"pid": 101, "session_id": UUID_A, "confidence": "command-line"}
        self.assertEqual(self.identity(found, ("%7", 999, UUID_B[:29] + "...")), [(UUID_A, "command-line")])

    def test_open_rollout_and_waiting_launcher_ignore_the_title(self):
        for evidence in ("open-rollout", "restore-wrapper"):
            with self.subTest(evidence=evidence):
                found = {"pid": 101, "session_id": UUID_A, "confidence": evidence}
                self.assertEqual(self.identity(found, ("%7", 100, UUID_B[:29] + "...")), [(UUID_A, evidence)])

    def test_unidentified_foreground_client_is_known_by_its_title_prefix(self):
        found = {"pid": 101, "session_id": None, "confidence": "unknown"}
        self.assertEqual(self.identity(found, ("%7", 100, UUID_A[:29] + "...")),
                         [(UUID_A[:29] + "...", "native-title")])
        self.assertEqual(self.identity(found, ("%7", 100, UUID_A)), [(UUID_A, "native-title")])
        self.assertEqual(self.identity(found, None), [])
        self.assertEqual(self.identity({"pid": 101, "session_id": None,
                                        "confidence": "conflicting-identities"},
                                       ("%7", 100, UUID_A[:29] + "...")), [])

    def test_matching_includes_title_prefixes_of_the_same_provider_only(self):
        index = {f"codex:{UUID_A}": ["main:1.0"], f"codex:{UUID_A[:29]}...": ["work:2.0"],
                 f"claude:{UUID_A[:29]}...": ["notes:0.0"], f"codex:{UUID_B[:29]}...": ["x:0.0"]}
        self.assertEqual(sorted(guard.matching(index, "codex", UUID_A.upper())), ["main:1.0", "work:2.0"])
        self.assertEqual(guard.matching(index, "claude", UUID_B), [])

    def test_running_elsewhere_finds_a_client_by_title_prefix(self):
        with patch.object(guard, "live_locations", return_value={f"codex:{UUID_A[:29]}...": ["work:2.0"]}):
            self.assertEqual(guard.running_elsewhere("codex", UUID_A), "work:2.0")
            self.assertIsNone(guard.running_elsewhere("codex", UUID_B))


class CodexLauncherGuardTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"TMUX_PANE": "%987"}))
        self.claim = stack.enter_context(patch.object(guard, "claim", return_value=True))
        self.elsewhere = stack.enter_context(patch.object(guard, "running_elsewhere", return_value=None))
        self.release = stack.enter_context(patch.object(guard, "release"))
        self.resume = stack.enter_context(patch.object(codex_resume, "_resume", return_value=0))
        self.output = io.StringIO()
        stack.enter_context(redirect_stdout(self.output))
        stack.enter_context(redirect_stderr(io.StringIO()))

    def test_refused_claim_does_not_start_or_release(self):
        self.claim.return_value = False
        self.assertEqual(codex_resume.resume(UUID_A), 0)
        self.resume.assert_not_called()
        self.release.assert_not_called()
        self.elsewhere.assert_not_called()
        self.assertIn("is already being resumed", self.output.getvalue())

    def test_live_client_elsewhere_refuses_and_releases(self):
        self.elsewhere.return_value = "main:0.1"
        self.assertEqual(codex_resume.resume(UUID_A), 0)
        self.resume.assert_not_called()
        self.release.assert_called_once_with("codex", UUID_A)
        self.assertIn("already runs in main:0.1", self.output.getvalue())
        self.elsewhere.assert_called_once_with("codex", UUID_A, exclude_pane="%987")

    def test_normal_path_resumes_then_releases(self):
        order = []
        self.resume.side_effect = lambda value: order.append("resume") or 0
        self.release.side_effect = lambda *args: order.append("release")
        self.assertEqual(codex_resume.resume(UUID_A), 0)
        self.assertEqual(order, ["resume", "release"])
        self.claim.assert_called_once_with("codex", UUID_A)

    def test_release_happens_when_resume_raises(self):
        self.resume.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            codex_resume.resume(UUID_A)
        self.release.assert_called_once()

    def test_invalid_uuid_returns_2_without_claim(self):
        self.assertEqual(codex_resume.resume("not-a-uuid"), 2)
        self.claim.assert_not_called()
        self.resume.assert_not_called()

    def test_claim_oserror_returns_2(self):
        self.claim.side_effect = OSError("read-only")
        self.assertEqual(codex_resume.resume(UUID_A), 2)
        self.resume.assert_not_called()
        self.release.assert_not_called()


class ClaudeLauncherGuardTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"TMUX_PANE": "%987"}))
        self.claim = stack.enter_context(patch.object(guard, "claim", return_value=True))
        self.elsewhere = stack.enter_context(patch.object(guard, "running_elsewhere", return_value=None))
        self.release = stack.enter_context(patch.object(guard, "release"))
        self.execvp = stack.enter_context(patch.object(claude_resume.os, "execvp"))
        self.output = io.StringIO()
        stack.enter_context(redirect_stdout(self.output))
        stack.enter_context(redirect_stderr(io.StringIO()))

    def test_refused_claim_neither_execs_nor_releases(self):
        self.claim.return_value = False
        self.assertEqual(claude_resume.main([UUID_A]), 0)
        self.execvp.assert_not_called()
        self.release.assert_not_called()
        self.assertIn("is already being resumed", self.output.getvalue())

    def test_live_client_elsewhere_refuses_and_releases(self):
        self.elsewhere.return_value = "work:1.0"
        self.assertEqual(claude_resume.main([UUID_A]), 0)
        self.execvp.assert_not_called()
        self.release.assert_called_once_with("claude", UUID_A)
        self.assertIn("already runs in work:1.0", self.output.getvalue())
        self.elsewhere.assert_called_once_with("claude", UUID_A, exclude_pane="%987")

    def test_exec_happens_while_the_claim_is_still_held(self):
        def execute(*args):
            self.release.assert_not_called()
            self.claim.assert_called_once_with("claude", UUID_A)

        self.execvp.side_effect = execute
        claude_resume.main([UUID_A])
        self.execvp.assert_called_once_with("claude", ["claude", "--resume", UUID_A])

    def test_failed_exec_releases_the_claim(self):
        self.execvp.side_effect = FileNotFoundError("claude")
        self.assertEqual(claude_resume.main([UUID_A]), 2)
        self.release.assert_called_once_with("claude", UUID_A)

    def test_invalid_uuid_is_rejected_before_claiming(self):
        self.assertEqual(claude_resume.main(["nope"]), 2)
        self.claim.assert_not_called()


class CaptureDedupTests(unittest.TestCase):
    def sessions(self, *panes):
        return {"main": {"name": "main", "windows": {
            0: {"index": 0, "panes": [dict(pane, index=index) for index, pane in enumerate(panes)]}}}}

    def with_ticks(self, ticks):
        def identity(pid, _root):
            return Mock(start_ticks=ticks[pid]) if pid in ticks else None
        return patch.object(capture, "_process_identity", side_effect=identity)

    def test_later_client_of_same_codex_uuid_loses_identity(self):
        sessions = self.sessions(
            {"codex": {"session_id": UUID_A.upper(), "pid": 11}},
            {"codex": {"session_id": UUID_A, "pid": 12}},
        )
        with self.with_ticks({11: 900, 12: 100}):
            warnings = capture._keep_one_pane_per_conversation(sessions)
        first, second = sessions["main"]["windows"][0]["panes"]
        self.assertIsNone(first["codex"])
        self.assertEqual(second["codex"]["session_id"], UUID_A)
        self.assertEqual(len(warnings), 1)
        self.assertIn("main:0.1", warnings[0])
        self.assertIn("main:0.0", warnings[0])

    def test_claude_duplicates_are_deduplicated(self):
        def pane(pid):
            return {"conversation": {"provider": "claude", "session_id": UUID_B,
                                     "persisted": True, "pid": pid}}
        sessions = self.sessions(pane(21), pane(22))
        with self.with_ticks({21: 5, 22: 50}):
            warnings = capture._keep_one_pane_per_conversation(sessions)
        first, second = sessions["main"]["windows"][0]["panes"]
        self.assertIn("conversation", first)
        self.assertNotIn("conversation", second)
        self.assertIsNone(second["codex"])
        self.assertEqual(len(warnings), 1)

    def test_unknown_process_sorts_last_and_ties_use_location(self):
        sessions = self.sessions(
            {"codex": {"session_id": UUID_A, "pid": 99}},
            {"codex": {"session_id": UUID_A, "pid": 12}},
        )
        with self.with_ticks({12: 100}):
            capture._keep_one_pane_per_conversation(sessions)
        first, second = sessions["main"]["windows"][0]["panes"]
        self.assertIsNone(first["codex"])
        self.assertIsNotNone(second["codex"])
        sessions = self.sessions(
            {"codex": {"session_id": UUID_A, "pid": 1}},
            {"codex": {"session_id": UUID_A, "pid": 2}},
        )
        with self.with_ticks({1: 7, 2: 7}):
            capture._keep_one_pane_per_conversation(sessions)
        first, second = sessions["main"]["windows"][0]["panes"]
        self.assertIsNotNone(first["codex"])
        self.assertIsNone(second["codex"])

    def test_unique_and_unresolved_identities_are_untouched(self):
        sessions = self.sessions(
            {"codex": {"session_id": UUID_A, "pid": 1}},
            {"codex": {"session_id": UUID_B, "pid": 2}},
            {"codex": {"session_id": None, "confidence": "unknown"}},
            {"codex": {"session_id": None, "confidence": "unknown"}},
            {"command": "zsh"},
        )
        original = copy.deepcopy(sessions)
        with self.with_ticks({1: 1, 2: 2}):
            warnings = capture._keep_one_pane_per_conversation(sessions)
        self.assertEqual(warnings, [])
        self.assertEqual(sessions, original)

    def test_same_uuid_for_different_providers_is_not_a_duplicate(self):
        sessions = self.sessions(
            {"codex": {"session_id": UUID_A, "pid": 1}},
            {"conversation": {"provider": "claude", "session_id": UUID_A, "persisted": True, "pid": 2}},
        )
        with self.with_ticks({1: 1, 2: 2}):
            self.assertEqual(capture._keep_one_pane_per_conversation(sessions), [])


if __name__ == "__main__":
    unittest.main()
