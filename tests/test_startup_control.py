import os
import tempfile
import unittest
from unittest.mock import patch

from workspace_state import operations, login_status, startup_control
from workspace_state.util import atomic_json


class StartupControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {'XDG_RUNTIME_DIR': self.temp.name, 'XDG_STATE_HOME': self.temp.name + '/state'})
        env.start(); self.addCleanup(env.stop)
        self.context = operations.OperationContext.create('a' * 16, 'startup', budget=60)
        self.path = login_status.runtime_root() / 'startup-abort.json'

    def receipt(self, **changes):
        value = dict(schema_version=1, mode='startup', session_id=self.context.login_generation,
                     operation_id=self.context.operation_id, operation_context=self.context.to_dict(), requested_at='test')
        atomic_json(self.path, value | changes)

    def test_only_the_request_for_this_restore_stops_it(self):
        self.assertFalse(startup_control.abort_requested(self.context))
        for changes in ({'session_id': 'b' * 16}, {'operation_id': 'other'}, {'schema_version': 2}, {'mode': 'shutdown'}):
            self.receipt(**changes)
            self.assertFalse(startup_control.abort_requested(self.context))
        self.receipt()
        self.assertTrue(startup_control.abort_requested(self.context))

    def test_an_operation_has_a_complete_identity_and_ends_once(self):
        value = self.context.to_dict()
        for broken in ({}, {**value, 'boot_id': ''}, {**value, 'mode': 'save'}, {**value, 'attempt': 0},
                       {**value, 'deadline': float('inf')}):
            with self.assertRaises(ValueError):
                operations.OperationContext.from_dict(broken)
        document = {}
        operations.transition(document, 'completed')
        operations.transition(document, 'completed')
        with self.assertRaisesRegex(ValueError, 'completed -> running'):
            operations.transition(document, 'running')

    def test_untrusted_symlink_permissions_and_oversized_receipts_ignored(self):
        self.receipt(); self.path.chmod(0o644)
        self.assertFalse(startup_control.abort_requested(self.context))
        self.path.chmod(0o600); target = self.path.with_name('target.json'); self.path.rename(target)
        self.path.symlink_to(target)
        self.assertFalse(startup_control.abort_requested(self.context))
        self.path.unlink(); self.path.write_text(' ' * 8193); self.path.chmod(0o600)
        self.assertFalse(startup_control.abort_requested(self.context))


if __name__=='__main__':unittest.main()
