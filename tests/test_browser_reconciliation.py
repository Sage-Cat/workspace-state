"""What tells saved Chrome windows apart; synthetic data only."""
from copy import deepcopy
import unittest

from workspace_state import browser_reconciliation as reconciliation


def fixture():
    """A saved catalog with a retained observation, and the Chrome that shows the observed one."""
    def window(label, url, group=None):
        return {'id': label, 'type': 'normal', 'incognito': False,
                'tabs': [{'url': url, 'pinned': False, 'group': group}],
                'groups': ([{'id': group, 'title': 'Work', 'color': 'blue', 'collapsed': False}]
                           if group else []),
                'workspace_index': 2, 'monitor': {'index': 0},
                'geometry': {'x': 0, 'y': 0, 'width': 800, 'height': 600}}
    profile = {'profile': 'Default', 'profile_directory': 'Default', 'app_id': 'chrome',
               'windows': [window('window-1', 'https://example.test/new', 'g1'),
                           window('window-2', 'https://example.test/other')]}
    observed = {'available': True, 'errors': [], 'profiles': [profile]}
    saved = deepcopy(observed)
    saved['profiles'][0]['windows'][0]['tabs'][0]['url'] = 'https://example.test/old'
    snapshot = {'created_at': '2026-10-03T20:00:00+00:00',
                'browsers': {'google_chrome': saved},
                'capture_context': {'schema_version': 2, 'captured_at': '2026-10-03T20:00:00.125+00:00',
                                    'capture_id': '00000000-0000-4000-8000-000000000001',
                                    'completed_at': '2026-10-03T20:00:04.500+00:00',
                                    'snapshot_created_at': '2026-10-03T20:00:00+00:00',
                                    'provider_evidence': {'browsers': {'state': 'captured',
                                                                    'content_digest': reconciliation.digest(observed)}}},
                'capture_errors': {'preserved_categories': [
                    'retained the saved browsers recipe because restoration did not complete this login']}}
    saved['latest_observation'] = {
        'schema_version': 2, 'capture_id': snapshot['capture_context']['capture_id'],
        'captured_at': snapshot['capture_context']['completed_at'],
        'browser_digest': reconciliation.digest(observed),
        'retained_recipe_digest': reconciliation.recipe_digest(saved), 'browser_state': deepcopy(observed)}
    live = deepcopy(profile)
    for i, item in enumerate(live['windows']):
        item['runtime_window_id'] = 100 + i
    return snapshot, {'Default': live}


def observation(snapshot):
    return snapshot['browsers']['google_chrome']['latest_observation']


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
