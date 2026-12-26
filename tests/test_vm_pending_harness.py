from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).parent / 'integration'
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('vm_pending_test_module', HERE / 'run_vm_pending.py')
harness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness)
sys.path.remove(str(HERE))


def item(number, **changes):
    value = {'item_id': f'Default/window-{number}', 'success': True, 'identity': {'state': 'verified'}}
    value.update(changes)
    return value


class SlowPageRestoreProofTests(unittest.TestCase):
    def test_opened_windows_with_gated_pages_pass(self):
        self.assertEqual(harness.restore_problems([item(number) for number in range(1, 4)]), [])

    def test_too_few_windows_cannot_pass(self):
        self.assertTrue(harness.restore_problems([item(1), item(2)]))

    def test_a_window_that_did_not_open_fails(self):
        for change in ({'success': False}, {'identity': {'state': 'failed'}}):
            results = [item(number) for number in range(1, 4)]
            results[0].update(change)
            self.assertTrue(harness.restore_problems(results), change)


if __name__ == '__main__':
    unittest.main()
