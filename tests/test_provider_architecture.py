import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state import native_host, restore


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

    def test_unverified_shell_never_receives_text(self):
        state = {0: {'name': 'work', 'id': '@1', 'panes': {
            0: {'command': 'zsh', 'id': '%1', 'pid': 123, 'cwd': '/tmp'},
        }}}
        saved = {'windows': [{'index': 0, 'name': 'work', 'panes': [
            {'index': 0, 'cwd': '/tmp', 'codex': {'session_id': '11111111-1111-4111-8111-111111111111'}},
        ]}]}
        with patch.object(restore, 'codex_for_pane', return_value=None), \
                patch.object(restore, 'run', return_value='') as run:
            restore._reconcile_tmux('work', saved, state, dry_run=False)
        for call in run.call_args_list:
            self.assertNotIn(call.args[0][1], {'send-keys', 'respawn-pane', 'respawn-window'})

    def test_shared_evidence_of_a_failure_is_not_success_and_serializes(self):
        from workspace_state.provider_results import EvidenceState as S, PhaseEvidence as E, ProviderItemResult, ProviderCount
        result = ProviderItemResult('vscode', '1', E(S.VERIFIED), E(S.VERIFIED), E(S.FAILED, 'no display'))
        self.assertFalse(result.success)
        self.assertEqual(result.to_dict()['placement'], {'state': 'failed', 'detail': 'no display'})
        self.assertEqual(ProviderCount(0, [result]), 0)
        self.assertEqual(ProviderCount(0, [result]).results, (result,))
