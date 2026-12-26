"""A restored Chrome tab still shows its saved page after the page rewrote its address."""
import json
from pathlib import Path
import unittest

from workspace_state import browser_reconciliation

CASES = json.loads((Path(__file__).with_name("restored_url_cases.json")).read_text())


class RestoredUrlTests(unittest.TestCase):
    def test_shared_cases(self):
        for case in CASES:
            with self.subTest(case["why"]):
                self.assertIs(browser_reconciliation.same_restored_url(case["saved"], case["found"]), case["same"])


if __name__ == "__main__":
    unittest.main()
