import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state import browser, native_host, restore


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

    def test_chrome_capture_requires_native_identity_not_same_title_geometry(self):
        windows = [{'id': f'window-{i}', 'runtime_window_id': i, 'tabs': [],
                    'bounds': {'left': 0, 'top': 0, 'width': 100, 'height': 100}} for i in (1, 2)]
        profiles = [{'profile': 'Default', 'windows': windows}]
        shell = {'windows': [{'id': i, 'app_id': 'google-chrome', 'title': 'Same',
                             'workspace': i - 10, 'monitor': 0,
                             'geometry': {'x': 0, 'y': 0, 'width': 100, 'height': 100}}
                            for i in (10, 11)]}
        with patch.object(browser, '_identify_native_window', side_effect=[(11, {}), (10, {})]), patch.object(browser, 'request_browser', return_value={'released': True}):
            browser._attach_desktop_placements(profiles, shell, ['One', 'Two'])
        self.assertEqual([window['workspace'] for window in windows], ['Two', 'One'])
        self.assertTrue(all('runtime_window_id' not in window for window in windows))

    def test_chrome_ambiguous_capture_does_not_fall_back_to_geometry(self):
        profiles = [{'profile': 'Default', 'windows': [{'id': 'saved', 'runtime_window_id': 1, 'tabs': []}]}]
        with patch.object(browser, '_identify_native_window', side_effect=browser.BrowserUnavailable('ambiguous')), patch.object(browser, 'request_browser'):
            with self.assertRaises(browser.BrowserUnavailable):
                browser._attach_desktop_placements(profiles, {'windows': []}, [])

    def test_chrome_capture_refuses_unconfirmed_marker_cleanup(self):
        for response in ({'released': False}, {}, None):
            with self.subTest(response=response):
                saved = {'id': 'one', 'runtime_window_id': 1, 'tabs': []}
                profiles = [{'profile': 'Default', 'windows': [saved]}]
                shell = {'windows': [{'id': 10, 'app_id': 'google-chrome', 'workspace': 0}]}
                with patch.object(browser, '_identify_native_window', return_value=(10, {
                    'window_id': 1, 'token': 'capture-token',
                })), patch.object(browser, 'request_browser', return_value=response):
                    with self.assertRaisesRegex(browser.BrowserUnavailable, 'cleanup was not confirmed'):
                        browser._attach_desktop_placements(profiles, shell, ['One'])
                self.assertNotIn('workspace_index', saved)

    def test_inactive_popup_capture_never_focuses_or_mutates_tabs(self):
        with patch.object(browser, 'request_browser', return_value=[{'id': 12, 'focused': False}]) as request:
            with self.assertRaisesRegex(browser.BrowserUnavailable, 'Inactive Chrome popup'):
                browser._identify_native_window(profile='Default', chrome_window_id=12,
                                                app_id='google-chrome', window_type='popup')
        self.assertEqual([call.args[0] for call in request.call_args_list], ['list_windows'])

    def test_shared_evidence_of_a_failure_is_not_success_and_serializes(self):
        from workspace_state.provider_results import EvidenceState as S, PhaseEvidence as E, ProviderItemResult, ProviderCount
        result = ProviderItemResult('vscode', '1', E(S.VERIFIED), E(S.VERIFIED), E(S.FAILED, 'no display'))
        self.assertFalse(result.success)
        self.assertEqual(result.to_dict()['placement'], {'state': 'failed', 'detail': 'no display'})
        self.assertEqual(ProviderCount(0, [result]), 0)
        self.assertEqual(ProviderCount(0, [result]).results, (result,))

    def test_partial_chrome_profile_capture_cannot_drop_unobserved_native_window(self):
        profiles = [{'profile': 'Default', 'windows': [{'id': 'one', 'runtime_window_id': 1, 'tabs': []}]}]
        shell = {'windows': [{'id': value, 'app_id': 'google-chrome'} for value in (10, 11)]}
        with patch.object(browser, '_identify_native_window', return_value=(10, {})), patch.object(browser, 'request_browser', return_value={'released': True}):
            with self.assertRaisesRegex(browser.BrowserUnavailable, 'Not every native Chrome window'):
                browser._attach_desktop_placements(profiles, shell, [])
