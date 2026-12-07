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


def chrome_key(value, **options):
    [key] = [key for _, key, _ in workspace_switch._window_recipes(value, **options) if key[0] == "chrome"]
    return key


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
        self.assertEqual(chrome_key(live, restored=True), chrome_key(saved, restored=True))
        # Off still compares the exact addresses it archived.
        self.assertNotEqual(chrome_key(live), chrome_key(saved))

    def test_switch_on_rejects_a_redirected_tab(self):
        saved = snapshot("https://tracker.example.test/issues?filter=1")
        live = snapshot("https://login.example.test/sso?next=%2Fissues")
        self.assertNotEqual(chrome_key(live, restored=True), chrome_key(saved, restored=True))

    def test_restored_signature_keeps_group_and_pin_identity(self):
        saved = snapshot("https://docs.example.test/page")
        pinned = copy.deepcopy(saved)
        pinned["browsers"]["google_chrome"]["profiles"][0]["windows"][0]["tabs"][0]["pinned"] = True
        self.assertNotEqual(chrome_key(pinned, restored=True), chrome_key(saved, restored=True))


if __name__ == "__main__":
    unittest.main()
