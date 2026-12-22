"""A restored Chrome tab still shows its saved page after the page rewrote its address."""
import copy
import json
from pathlib import Path
import unittest

from workspace_state import browser_reconciliation, workspace_switch

CASES = json.loads((Path(__file__).with_name("restored_url_cases.json")).read_text())


def snapshot(*urls):
    window = {
        "id": "window-1", "type": "normal", "incognito": False, "state": "maximized",
        "workspace": "Work", "workspace_index": 1, "monitor": {"index": 0},
        "geometry": {"x": 0, "y": 0, "width": 1000, "height": 700}, "groups": [],
        "tabs": [{"url": url, "pinned": False, "active": index == 0} for index, url in enumerate(urls)],
    }
    return {"terminals": [], "browsers": {"google_chrome": {"available": True, "errors": [], "profiles": [
        {"profile": "Default", "profile_directory": "Default", "app_id": "google-chrome", "windows": [window]}]}}}


def recipe(value):
    [found] = [(item, key) for item, key, _ in workspace_switch._window_recipes(value) if key[0] == "chrome"]
    return found


def shows(saved, live):
    return workspace_switch._shows_recipe(*recipe(saved), *recipe(live))


class RestoredUrlTests(unittest.TestCase):
    def test_shared_cases(self):
        # tests/test_chrome_extension.js checks the extension against the same table.
        for case in CASES:
            with self.subTest(case["why"]):
                self.assertIs(browser_reconciliation.same_restored_url(case["saved"], case["found"]), case["same"])

    def test_switch_on_accepts_a_window_whose_page_rewrote_its_address(self):
        saved = snapshot("https://tracker.example.test/issues?filter=owner%20%3D%20alice",
                         "https://search.example.test/search?q=cats#sv=abc")
        live = snapshot("https://tracker.example.test/issues?filter=owner+%3D+alice",
                        "https://search.example.test/search?q=cats#ip=1&sv=abc")
        self.assertTrue(shows(saved, live))
        # Off still compares the exact addresses it archived.
        self.assertNotEqual(recipe(live)[1], recipe(saved)[1])

    def test_switch_on_accepts_a_window_whose_page_dropped_and_reordered_parameters(self):
        saved = snapshot("https://tracker.example.test/browse/AB-1?comment=7&source=mention&page=2&origin=mail")
        live = snapshot("https://tracker.example.test/browse/AB-1?comment=7&page=2&source=mention")
        self.assertTrue(shows(saved, live))
        self.assertFalse(shows(live, saved), "a page may not add a parameter")

    def test_switch_on_rejects_a_redirected_tab(self):
        saved = snapshot("https://tracker.example.test/issues?filter=1")
        live = snapshot("https://login.example.test/sso?next=%2Fissues")
        self.assertFalse(shows(saved, live))

    def test_site_root_is_only_allowed_with_specific_claim_evidence(self):
        saved = snapshot("https://portal.example.test/form")
        live = snapshot("https://portal.example.test/")
        self.assertFalse(shows(saved, live))
        expected, actual = recipe(saved)[0], recipe(live)[0]
        proof = browser_reconciliation.claimed_redirects(expected, [
            {"index": 0, "saved": expected["tabs"][0]["url"], "found": actual["tabs"][0]["url"]}])
        self.assertTrue(browser_reconciliation.same_claimed_redirected_window(expected, actual, proof))
        for url in ("https://portal.example.test/other", "https://login.example.test/", "https://portal.example.test/?q=1", "https://portal.example.test:0/", "http://portal.example.test/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                browser_reconciliation.claimed_redirects(expected, [
                    {"index": 0, "saved": expected["tabs"][0]["url"], "found": url}])

    def test_switch_on_keeps_pin_active_tab_and_tab_count(self):
        saved = snapshot("https://docs.example.test/page")
        pinned = copy.deepcopy(saved)
        pinned["browsers"]["google_chrome"]["profiles"][0]["windows"][0]["tabs"][0]["pinned"] = True
        self.assertFalse(shows(saved, pinned))
        two = snapshot("https://docs.example.test/page", "https://docs.example.test/other")
        self.assertFalse(shows(saved, two))
        self.assertFalse(shows(two, saved))
        selected = copy.deepcopy(two)
        for tab in selected["browsers"]["google_chrome"]["profiles"][0]["windows"][0]["tabs"]:
            tab["active"] = not tab["active"]
        self.assertFalse(shows(two, selected))


if __name__ == "__main__":
    unittest.main()
