from __future__ import annotations

import argparse
import copy
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workspace_state import cli, operations, storage


class CheckpointAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {
            'XDG_DATA_HOME': str(self.root / 'data'),
            'XDG_RUNTIME_DIR': str(self.root / 'runtime'),
            'XDG_CONFIG_HOME': str(self.root / 'config'),
            'WSCTL_OPERATION_CONTEXT': '',
        }))
        self.stack.enter_context(patch.object(operations, 'current', return_value=None))
        self.stack.enter_context(patch.object(cli, '_boot_id', return_value='test-boot'))
        self.generation = self.stack.enter_context(patch.object(cli, '_login_generation_file', return_value='a' * 16))
        self.context = operations.OperationContext('test-boot', 'a' * 16, 'b' * 32, 'startup', 1, 100)
        self.stack.enter_context(patch.object(cli, '_marker_context', return_value=self.context))
        self.stack.enter_context(patch.object(cli, 'update_stage'))
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.stack.enter_context(redirect_stderr(io.StringIO()))

    def recipe(self, label='original'):
        return {
            'created_at': label,
            'desktop': {'shell_companion': True}, 'sessions': [], 'terminals': [],
            'browsers': {'google_chrome': {'available': True, 'profiles': [{
                'profile': 'Default', 'windows': [{
                    'id': 'one', 'workspace_index': 0, 'monitor': 0,
                    'tabs': [{'url': f'https://example.test/{label}'}],
                }],
            }]}},
        }

    def save(self, snapshot, *, partial=False):
        with patch.object(cli, '_capture_all', return_value=copy.deepcopy(snapshot)):
            result = cli.cmd_save(argparse.Namespace(allow_partial=partial))
        return result, storage.load()

    def test_manual_save_adopts_failed_restore(self):
        storage.save(self.recipe())
        _, adopted = self.save(self.recipe('manual'))
        self.assertIn('adoption', adopted['category_provenance']['browsers'])

    def test_partial_save_adopts_healthy_browser_but_not_failed_terminal_capture(self):
        snapshot = self.recipe('manual')
        snapshot['capture_errors'] = {'tmux': ['capture failed']}
        _, saved = self.save(snapshot, partial=True)
        self.assertIn('adoption', saved['category_provenance']['browsers'])
        self.assertNotIn('adoption', saved['category_provenance']['terminals'])

    def test_partial_failed_browser_capture_preserves_unadopted_recipe(self):
        storage.save(self.recipe('protected'))
        broken = self.recipe('partial')
        broken['browsers']['google_chrome']['errors'] = ['missing profile']
        _, saved = self.save(broken, partial=True)
        self.assertEqual(saved['browsers'], self.recipe('protected')['browsers'])
        self.assertNotIn('adoption', saved['category_provenance']['browsers'])
        self.assertTrue(saved['capture_errors']['preserved_categories'])

    def test_no_login_identity_does_not_create_adoption(self):
        self.generation.return_value = None
        _, saved = self.save(self.recipe('manual'))
        self.assertNotIn('adoption', saved['category_provenance']['browsers'])

    def test_stale_inherited_worker_cannot_adopt_current_login_capture(self):
        stale = operations.OperationContext('test-boot', 'old-login', 'b' * 32, 'startup', 1, 100)
        with patch.object(operations, 'current', return_value=stale):
            _, saved = self.save(self.recipe('manual'))
        self.assertNotIn('adoption', saved['category_provenance']['browsers'])

    def test_login_change_during_capture_preserves_existing_checkpoint(self):
        storage.save(self.recipe('protected'))
        before = storage.path_for().read_bytes()
        self.generation.side_effect = ['a' * 16, 'c' * 16]
        with self.assertRaisesRegex(RuntimeError, 'login changed'):
            self.save(self.recipe('manual'))
        self.assertEqual(storage.path_for().read_bytes(), before)

    def test_failed_capture_after_adoption_retains_baseline_and_error_evidence(self):
        _, adopted = self.save(self.recipe('manual'))
        broken = self.recipe('broken')
        broken['browsers']['google_chrome']['available'] = False
        _, saved = self.save(broken)
        self.assertEqual(saved['browsers'], adopted['browsers'])
        record = saved['category_provenance']['browsers']
        self.assertEqual(record['captured_at'], 'manual')
        self.assertEqual(record['adoption'], adopted['category_provenance']['browsers']['adoption'])
        self.assertIn('unavailable', record['retention_evidence']['capture_errors'][0])
        _, saved = self.save(self.recipe('healthy'), partial=True)
        self.assertEqual(saved['browsers'], self.recipe('healthy')['browsers'])

    def test_failed_manual_publication_cannot_change_adoption_or_checkpoint(self):
        storage.save(self.recipe('original'))
        before = storage.path_for().read_bytes()
        with patch.object(cli, 'save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.save(self.recipe('manual'))
        self.assertEqual(storage.path_for().read_bytes(), before)

    def test_partial_save_keeps_last_good_browsers_and_adopts_only_complete_categories(self):
        storage.save(self.recipe('original'))
        broken = self.recipe('partial')
        broken['browsers']['google_chrome']['available'] = False
        result, saved = self.save(broken)
        self.assertEqual(result, 3)
        self.assertEqual(saved['browsers'], self.recipe('original')['browsers'])
        records = saved['category_provenance']
        self.assertEqual(records['browsers']['state'], 'retained')
        self.assertNotIn('adoption', records['browsers'])
        self.assertIn('adoption', records['terminals'])
        history = list((self.root / 'data/workspace-state/recovery/history').iterdir())
        self.assertEqual(len(history), 1)


if __name__ == '__main__':
    unittest.main()
