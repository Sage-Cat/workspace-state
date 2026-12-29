from __future__ import annotations

import io
import os
import json
import signal
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from gi.repository import GLib

from workspace_state.gnome_session import DelayInhibitor, GnomeSessionClient, final_save_budget
from workspace_state import operations, session_ending


class FakeLoop:
    def __init__(self) -> None:
        self.stopped = False

    def quit(self) -> None:
        self.stopped = True


class FakeConnection:
    def __init__(self) -> None:
        self.calls = []

    def call_sync(self, *args):
        self.calls.append(args)


class FakeInhibitor:
    def __init__(self) -> None:
        self.active = False
        self.acquired = 0
        self.released = 0

    def acquire(self) -> None:
        if not self.active:
            self.acquired += 1
        self.active = True

    def release(self) -> None:
        if self.active:
            self.released += 1
        self.active = False


class FakeLogind:
    def __init__(self, delay_usec: int | None = 30_000_000) -> None:
        self.delay_usec = delay_usec

    def call_sync(self, *args):
        if self.delay_usec is None:
            raise GLib.Error("no such property")
        return GLib.Variant("(v)", (GLib.Variant("t", self.delay_usec),))


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode = None


class DelayInhibitorTests(unittest.TestCase):
    def test_delay_lock_is_taken_and_released_idempotently(self):
        original, peer = os.pipe()
        self.addCleanup(os.close, original)
        self.addCleanup(os.close, peer)
        held = os.dup(original)
        reply = MagicMock()
        reply.unpack.return_value = (0,)
        descriptors = MagicMock()
        descriptors.get.return_value = held
        connection = MagicMock()
        connection.call_with_unix_fd_list_sync.return_value = (reply, descriptors)
        inhibitor = DelayInhibitor(connection)

        inhibitor.acquire()
        inhibitor.acquire()

        self.assertTrue(inhibitor.active)
        connection.call_with_unix_fd_list_sync.assert_called_once()
        self.assertEqual(connection.call_with_unix_fd_list_sync.call_args.args[4].unpack(), (
            "shutdown", "workspace-state", "Saving the workspace before power-off", "delay"))
        os.fstat(held)
        inhibitor.release()
        inhibitor.release()
        self.assertFalse(inhibitor.active)
        with self.assertRaises(OSError):
            os.fstat(held)


class FinalSaveBudgetTests(unittest.TestCase):
    def test_budget_stays_inside_the_logind_delay_window(self):
        self.assertEqual(final_save_budget(30.0), 20.0)
        self.assertEqual(final_save_budget(5.0), 2.0)
        self.assertEqual(final_save_budget(3.0), 1.0)
        self.assertEqual(final_save_budget(0.5), 1.0)

    def test_unreadable_delay_property_uses_the_systemd_default(self):
        client = GnomeSessionClient(FakeConnection(), FakeLoop(), Path("/tools"),
                                    system_connection=FakeLogind(None))
        self.assertEqual(final_save_budget(client._inhibit_delay_seconds()), 2.0)
        client = GnomeSessionClient(FakeConnection(), FakeLoop(), Path("/tools"),
                                    system_connection=FakeLogind(30_000_000))
        self.assertEqual(final_save_budget(client._inhibit_delay_seconds()), 20.0)


class FinalSaveTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.output = io.StringIO()
        self.stack.enter_context(redirect_stdout(self.output))
        runtime = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}))
        self.marker = Path(runtime) / "workspace-state" / "session-ending.json"
        self.inhibitor = FakeInhibitor()
        self.inhibitor.acquire()
        self.connection = FakeConnection()
        self.loop = FakeLoop()
        self.client = GnomeSessionClient(
            self.connection, self.loop, Path("/tools"),
            delay_inhibitor=self.inhibitor, system_connection=FakeLogind(30_000_000))
        self.client.client_path = "/org/gnome/SessionManager/Client99"
        self.spawned = []
        self.watches = []
        self.timeouts = {}
        self.removed = []
        self.signals = []

        def popen(command, **kwargs):
            self.spawned.append((command, kwargs))
            return FakeProcess(4000 + len(self.spawned))

        def timeout_add(milliseconds, callback, *args):
            identifier = 100 + len(self.timeouts)
            self.timeouts[identifier] = (milliseconds, callback)
            return identifier

        self.stack.enter_context(patch("workspace_state.gnome_session.subprocess.Popen", side_effect=popen))
        self.stack.enter_context(patch.object(GLib, "child_watch_add",
                                              side_effect=lambda *args: self.watches.append(args)))
        self.stack.enter_context(patch.object(GLib, "timeout_add", side_effect=timeout_add))
        self.stack.enter_context(patch.object(GLib, "source_remove", side_effect=self.removed.append))
        self.stack.enter_context(patch("workspace_state.gnome_session.os.killpg",
                                       side_effect=lambda pid, number: self.signals.append((pid, number))))

    def responses(self):
        return [item[4].unpack() for item in self.connection.calls]

    def lines(self):
        return self.output.getvalue().splitlines()

    def finish(self, code=0, index=-1):
        pid = self.watches[index][1]
        self.client._final_child_exited(pid, code << 8)

    def test_prepare_for_shutdown_starts_exactly_one_bounded_save(self):
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_signal("EndSession")
        self.assertEqual(len(self.spawned), 1)
        command, kwargs = self.spawned[0]
        self.assertEqual(command, ["/tools/wsctl", "lifecycle", "checkpoint", "--auto", "--final"])
        self.assertIs(kwargs["start_new_session"], True)
        self.assertIn("wsctl: final save started; trigger=prepare-for-shutdown; budget=20.0s", self.lines())
        self.assertEqual(next(iter(self.timeouts.values()))[0], 20000)
        self.assertTrue(self.inhibitor.active)

    def test_end_session_waits_for_the_save_then_answers_true(self):
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_signal("EndSession")
        self.assertEqual(self.responses(), [])
        self.finish(0)
        self.assertEqual(self.responses(), [(True, "")])
        self.assertFalse(self.inhibitor.active)
        self.assertTrue(any(line.startswith("wsctl: final save finished; rc=0; elapsed=") for line in self.lines()))
        self.assertIn("wsctl: logind delay lock released", self.lines())
        self.assertIn(next(iter(self.timeouts)), self.removed)

    def test_end_session_after_a_finished_save_answers_at_once(self):
        self.client.handle_prepare_for_shutdown(True)
        self.finish(3)
        self.client.handle_signal("EndSession")
        self.assertEqual(self.responses(), [(True, "")])
        self.assertEqual(len(self.spawned), 1)
        self.assertTrue(any("rc=3" in line for line in self.lines()))

    def test_query_end_session_answers_at_once_and_saves_while_applications_remain(self):
        self.client.handle_signal("QueryEndSession")
        self.assertEqual(self.responses(), [(True, "")])
        self.assertEqual(len(self.spawned), 1)
        self.assertIn("wsctl: final save started; trigger=query-end-session; budget=20.0s", self.lines())
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_signal("EndSession")
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.responses(), [(True, "")])
        self.finish(0)
        self.assertEqual(self.responses(), [(True, ""), (True, "")])
        self.assertFalse(self.inhibitor.active)

    def test_end_session_after_a_save_from_the_query_answers_at_once(self):
        self.client.handle_signal("QueryEndSession")
        self.finish(0)
        self.client.handle_signal("EndSession")
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.responses(), [(True, ""), (True, "")])

    def test_cancelled_logout_dialog_rearms_the_agent_after_the_save_from_the_query(self):
        self.client.handle_signal("QueryEndSession")
        self.client.handle_signal("CancelEndSession")
        self.finish(0)
        self.assertTrue(self.inhibitor.active)
        self.client.handle_signal("QueryEndSession")
        self.assertEqual(len(self.spawned), 2)

    def test_end_session_without_query_or_prepare_starts_the_save(self):
        self.client.handle_signal("EndSession")
        self.assertEqual(len(self.spawned), 1)
        self.assertIn("wsctl: final save started; trigger=end-session; budget=20.0s", self.lines())
        self.assertEqual(self.responses(), [])
        self.finish(0)
        self.assertEqual(self.responses(), [(True, "")])
        self.client.handle_prepare_for_shutdown(True)
        self.assertEqual(len(self.spawned), 1)

    def test_deadline_terminates_then_kills_the_process_group_and_releases_the_lock(self):
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_signal("EndSession")
        _milliseconds, deadline = self.timeouts[min(self.timeouts)]
        pid = self.watches[0][1]
        self.assertEqual(deadline(), GLib.SOURCE_REMOVE)
        self.assertEqual(self.signals, [(pid, signal.SIGTERM)])
        self.assertTrue(self.inhibitor.active)
        self.assertEqual(self.responses(), [])
        self.assertTrue(any(line.startswith("wsctl: final save stopped at deadline; elapsed=")
                            for line in self.lines()))
        milliseconds, kill = self.timeouts[max(self.timeouts)]
        self.assertEqual(milliseconds, 1000)
        kill()
        self.assertEqual(self.signals, [(pid, signal.SIGTERM), (pid, signal.SIGKILL)])
        self.assertFalse(self.inhibitor.active)
        self.assertIn("wsctl: logind delay lock released", self.lines())
        self.assertEqual(self.responses(), [(True, "")])
        # The reaped child is not reported as a second finished save.
        self.client._final_child_exited(pid, 9)
        self.assertFalse(any("final save finished" in line for line in self.lines()))

    def test_cancelled_shutdown_takes_the_lock_again_and_allows_a_new_save(self):
        self.client.handle_prepare_for_shutdown(True)
        self.finish(0)
        self.assertFalse(self.inhibitor.active)
        self.client.handle_prepare_for_shutdown(False)
        self.assertTrue(self.inhibitor.active)
        self.assertEqual(self.inhibitor.acquired, 2)
        self.client.handle_prepare_for_shutdown(True)
        self.assertEqual(len(self.spawned), 2)

    def test_gnome_cancel_during_the_save_rearms_the_agent_when_it_ends(self):
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_signal("CancelEndSession")
        self.assertIn("wsctl: GNOME CancelEndSession", self.lines())
        self.client.handle_prepare_for_shutdown(True)
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.signals, [])
        self.finish(0)
        self.assertTrue(self.inhibitor.active)
        self.client.handle_signal("EndSession")
        self.assertEqual(len(self.spawned), 2)

    def test_gnome_cancel_after_the_save_takes_the_lock_again(self):
        self.client.handle_signal("EndSession")
        self.finish(0)
        self.assertFalse(self.inhibitor.active)
        self.client.handle_signal("CancelEndSession")
        self.assertTrue(self.inhibitor.active)

    def test_the_agent_never_refuses_or_cancels_the_session_end(self):
        for name in ("QueryEndSession", "EndSession", "CancelEndSession", "EndSession", "Stop"):
            self.client.handle_signal(name)
            self.assertIn(f"wsctl: GNOME {name}", self.lines())
        self.finish(1)
        self.assertTrue(all(value == (True, "") for value in self.responses()))
        self.assertTrue(self.loop.stopped)

    def test_a_save_that_cannot_start_does_not_hold_the_shutdown(self):
        with patch("workspace_state.gnome_session.subprocess.Popen", side_effect=OSError("missing")):
            self.client.handle_signal("EndSession")
        self.assertEqual(self.responses(), [(True, "")])
        self.assertFalse(self.inhibitor.active)

    def test_stop_without_a_save_exits_at_once(self):
        self.client.handle_signal("Stop")
        self.assertTrue(self.loop.stopped)

    def test_stop_during_the_save_exits_after_it(self):
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_signal("Stop")
        self.assertFalse(self.loop.stopped)
        self.finish(0)
        self.assertTrue(self.loop.stopped)

    def marker_document(self):
        return json.loads(self.marker.read_text())

    def test_the_end_signals_write_a_private_marker(self):
        for start in (lambda: self.client.handle_prepare_for_shutdown(True),
                      lambda: self.client.handle_signal("EndSession")):
            with self.subTest(start=start):
                self.marker.unlink(missing_ok=True)
                self.client._final_started = False
                start()
                document = self.marker_document()
                self.assertEqual(document["pid"], os.getpid())
                self.assertEqual(document["boot_id"], operations.boot_id())
                self.assertEqual(document["process_start"], session_ending.process_start_time(os.getpid()))
                self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.marker.parent.stat().st_mode & 0o777, 0o700)
        self.assertIn(document["trigger"], {"prepare-for-shutdown", "end-session"})
        self.assertEqual(document["trigger"], "end-session")

    def test_only_the_marker_of_a_living_agent_of_this_boot_says_that_the_session_ends(self):
        self.assertIsNone(session_ending.marker_active())
        self.client.handle_prepare_for_shutdown(True)
        self.assertEqual(session_ending.marker_active(), "prepare-for-shutdown")
        written = self.marker_document()
        for change in ({"boot_id": "another"}, {"process_start": "1"}, {"pid": -1}, {"process_start": None}):
            self.marker.write_text(json.dumps({**written, **change}))
            self.assertIsNone(session_ending.marker_active(), change)
        self.marker.write_text(json.dumps(written))
        self.marker.chmod(0o644)
        self.assertIsNone(session_ending.marker_active())

    def test_the_marker_is_removed_when_the_agent_rearms(self):
        self.client.handle_prepare_for_shutdown(True)
        self.finish(0)
        self.assertTrue(self.marker.exists())
        self.client.handle_signal("CancelEndSession")
        self.assertFalse(self.marker.exists())

    def test_the_marker_is_removed_by_a_rearm_deferred_until_the_save_ends(self):
        self.client.handle_prepare_for_shutdown(True)
        self.client.handle_prepare_for_shutdown(False)
        self.assertTrue(self.marker.exists())
        self.finish(0)
        self.assertFalse(self.marker.exists())

    def test_register_removes_a_stale_marker_first(self):
        self.client.handle_prepare_for_shutdown(True)
        self.assertTrue(self.marker.exists())
        self.client.connection = MagicMock()
        self.client.connection.call_sync.side_effect = RuntimeError("stop here")
        with self.assertRaises(RuntimeError):
            self.client.register()
        self.assertFalse(self.marker.exists())

    def test_sigterm_during_the_save_defers_the_exit(self):
        self.client.handle_prepare_for_shutdown(True)
        self.client.stop()
        self.assertFalse(self.loop.stopped)
        self.finish(0)
        self.assertTrue(self.loop.stopped)
