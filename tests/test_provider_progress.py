from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workspace_state import cli, login_status, operations, provider_progress as progress
from workspace_state.provider_results import EvidenceState as S, PhaseEvidence as E, ProviderItemResult, ProviderRestoreError


class ProviderProgressTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {'XDG_RUNTIME_DIR': str(self.root),
                                                        'XDG_STATE_HOME': str(self.root / 'state')}))
        operations.bind(None)
        self.addCleanup(operations.bind, None)
        login_status.runtime_root().mkdir()
        (login_status.runtime_root() / 'login-generation').write_text('abc123')
        self.assertTrue(login_status.initialize('abc123'))
        self.context = operations.OperationContext.from_dict(self.document()['operation_context'])
        for category, _label in login_status.default_stages():
            login_status.update_stage(category, 'ready', 'Verified')
        self.stack.enter_context(patch.object(cli, '_publish_workspace_restored'))
        self.stack.enter_context(patch.object(cli, 'load', return_value={'sessions': [], 'created_at': 'saved'}))
        self.launch = self.stack.enter_context(patch.object(cli, '_restore'))

    def document(self):
        return json.loads(login_status.status_path().read_text())

    def stage(self, category='browsers'):
        return next(item for item in self.document()['stages'] if item['id'] == category)

    def item(self, name='request-1', state=S.VERIFIED):
        return ProviderItemResult('chrome', name, E(S.VERIFIED), E(S.VERIFIED), E(state, 'Not placed'))

    def seed(self, items, category='browsers'):
        self.assertTrue(login_status.publish_provider_results(category, items))
        cli._publish_workspace_attempt_completion()

    def test_failed_hud_row_names_unrecovered_group_and_verified_count(self):
        good = self.item('Default/window-1', S.VERIFIED)
        bad = replace(self.item('Default/window-2', S.VERIFIED),
                      attention=('Original tab group is unavailable; saved intent is preserved',))
        self.seed([good, bad])
        stage = self.stage()
        self.assertEqual(stage['state'], 'degraded')
        self.assertIn('1 of 2 item(s) need attention', stage['message'])
        self.assertIn('Default/window-2: Original tab group is unavailable', stage['message'])

    def test_failure_summary_retains_transport_fallback_and_bounds_text(self):
        self.assertEqual(progress.failure_summary([], 'Companion\n unavailable'), 'Companion unavailable')
        item = self.item(state=S.FAILED).to_dict()
        item['placement']['detail'] = 'Placement stalled ' * 50
        self.assertLessEqual(len(progress.failure_summary([item], 'Fallback')), 240)
        self.assertIn('Placement stalled', progress.failure_summary([item], 'Fallback'))

    def test_stage_failure_outside_item_evidence_is_not_erased(self):
        verified = self.item(state=S.VERIFIED)
        error = ProviderRestoreError('Another item could not be identified', [verified])
        self.assertEqual(cli._publish_category_outcome('browsers', {}, error=error), 'failed')
        self.assertEqual(self.stage()['state'], 'failed')
        login_status.finish()
        self.assertEqual(self.stage()['state'], 'failed')

    def test_force_is_accepted_and_ignored(self):
        self.assertTrue(cli.parser().parse_args(['startup', '--force']).force)
        self.launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
