"""What tells saved Chrome windows apart; synthetic data only."""
import unittest

from workspace_state import browser_reconciliation as reconciliation


def saved(*urls, **fields):
    return {"type": "normal", "tabs": [{"url": f"https://example.test/{url}"} for url in urls], **fields}


def opened(window_id, *urls, **fields):
    return {"id": window_id, "type": "normal", "incognito": False,
            "tabs": [f"https://example.test/{url}" for url in urls], **fields}


class PairWindowsTests(unittest.TestCase):
    def test_a_window_is_the_saved_one_when_most_tabs_of_both_agree(self):
        windows = {"mail": saved("inbox", "calendar", "old"), "docs": saved("plan")}
        self.assertEqual(reconciliation.pair_windows(windows, [
            opened(7, "plan"), opened(8, "inbox", "calendar", "new")]), {"mail": 8, "docs": 7})

    def test_half_of_the_tabs_is_not_enough(self):
        self.assertEqual(reconciliation.pair_windows(
            {"mail": saved("inbox", "calendar")}, [opened(7, "inbox", "other")]), {})

    def test_the_closest_window_goes_first(self):
        windows = {"short": saved("a", "b"), "long": saved("a", "b", "c")}
        self.assertEqual(reconciliation.pair_windows(windows, [opened(7, "a", "b", "c"), opened(8, "a", "b")]),
                         {"long": 7, "short": 8})

    def test_identical_windows_are_taken_in_order_and_only_once(self):
        windows = {1: saved("same"), 2: saved("same")}
        self.assertEqual(reconciliation.pair_windows(windows, [opened(7, "same")]), {1: 7})

    def test_type_and_incognito_must_agree(self):
        windows = {"popup": saved("a", type="popup"), "private": saved("b", incognito=True)}
        self.assertEqual(reconciliation.pair_windows(windows, [opened(7, "a"), opened(8, "b")]), {})

    def test_new_tab_pages_tell_nothing_beside_real_ones(self):
        window = {"type": "normal", "tabs": [{"url": "chrome://newtab/"}, {"url": "https://example.test/a"}]}
        self.assertEqual(reconciliation.pair_windows({1: window}, [opened(7, "a")]), {1: 7})


if __name__ == "__main__":
    unittest.main()
