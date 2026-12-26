"""Only a silent native host counts as stalled; a refused connection does not."""
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state.browser import BrowserHostStalled, BrowserTransportUnavailable, _request_path


class TransportDeadlineTests(unittest.TestCase):
    def test_only_a_spent_deadline_or_a_silent_close_marks_the_host_stalled(self):
        missing = Path(tempfile.mkdtemp()) / "none.sock"
        with self.assertRaises(BrowserTransportUnavailable) as refused:
            _request_path(missing, "ping", timeout=1, check_operation=False)
        self.assertNotIsInstance(refused.exception, BrowserHostStalled)
        with patch("workspace_state.browser.time.monotonic", side_effect=[0, 100, 100, 100]), \
                self.assertRaises(BrowserHostStalled):
            _request_path(missing, "ping", timeout=1, check_operation=False)


if __name__ == "__main__":
    unittest.main()
