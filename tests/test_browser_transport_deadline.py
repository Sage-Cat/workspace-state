"""Only a silent native host counts as stalled; a refused connection does not."""
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state.browser import BrowserHostStalled, BrowserTransportUnavailable, BrowserUnavailable, _request_path


class TransportDeadlineTests(unittest.TestCase):
    def test_only_a_spent_deadline_or_a_silent_close_marks_the_host_stalled(self):
        missing = Path(tempfile.mkdtemp()) / "none.sock"
        with self.assertRaises(BrowserTransportUnavailable) as refused:
            _request_path(missing, "ping", timeout=1)
        self.assertNotIsInstance(refused.exception, BrowserHostStalled)
        with patch("workspace_state.browser.time.monotonic", side_effect=[0, 100, 100, 100]), \
                self.assertRaises(BrowserHostStalled):
            _request_path(missing, "ping", timeout=1)

    def answer(self, *chunks):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "host.sock"
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(path))
        server.listen(1)
        received = []

        def serve():
            connection, _ = server.accept()
            with connection:
                received.append(json.loads(connection.recv(65536)))
                for chunk in chunks:
                    connection.sendall(chunk)
        worker = threading.Thread(target=serve)
        worker.start()
        self.addCleanup(worker.join)
        try:
            return _request_path(path, "ping", {"wait": 1}, timeout=5)
        finally:
            self.assertEqual(received, [{"action": "ping", "payload": {"wait": 1}}])

    def test_an_answer_may_come_in_pieces(self):
        self.assertEqual(self.answer(b'{"ok": true, "res', b'ult": {"tabs": 2}}\n'), {"tabs": 2})

    def test_a_refusal_broken_json_and_a_closed_line_are_errors(self):
        for chunks, message in (([b'{"ok": false, "error": "no window"}\n'], "no window"), ([b"{\n"], "invalid JSON"),
                                ([], "without a response")):
            with self.assertRaisesRegex(BrowserUnavailable, message):
                self.answer(*chunks)


if __name__ == "__main__":
    unittest.main()
