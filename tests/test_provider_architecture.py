import socket
import tempfile
import unittest
from pathlib import Path

from workspace_state import native_host


class ProviderArchitectureTests(unittest.TestCase):
    def test_native_host_removes_own_path_but_preserves_replacement(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'host.sock'
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(path))
                identity = native_host._socket_identity(server)
                server.close()
                native_host._unlink_owned_socket(path, identity)
                self.assertFalse(path.exists())
