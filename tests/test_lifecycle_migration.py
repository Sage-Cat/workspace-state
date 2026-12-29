"""Read-only migration of synthetic legacy recipes, without desktop access."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from workspace_state import checkpoint, pending, storage
from workspace_state.lifecycle_migration import plan_migration
from workspace_state.util import atomic_json


WORKSPACES = {"alpha-id": "Alpha", "beta-id": "Beta"}
NAMES = list(WORKSPACES.values())


def placement(name, index):
    geometry = {"x": 0, "y": 0, "width": 640, "height": 480}
    return {"workspace_name": name, "workspace": index, "monitor": 0,
            "monitor_identity": {"connector": "DP-1"}, "state": "normal",
            "geometry": geometry, "geometry_relative": dict(geometry)}


def snapshot(names=NAMES, **values):
    return {"version": checkpoint.CURRENT_VERSION, "name": "current",
            "desktop": {"workspace_names": names}, "sessions": [], "terminals": [], **values}


def vscode(path, name="Alpha", index=0):
    return {"kind": "folder", "workspace_file": None,
            "folders": [{"uri": f"file:///fiction/{path}", "name": path}],
            "editor_uris": [f"file:///fiction/{path}/a.txt"], "dirty_count": 0,
            "profile": {"id": "default", "name": "Default"}, "user_data_dir": "/fiction/profile",
            "remote_name": None, "window_key": "one", "hot_exit": "on",
            "placement": placement(name, index)}


def editors(*windows):
    return {"provider": "vscode", "version": 1, "windows": list(windows)}


def nemo(path, name="Beta", index=1):
    return {"locations": [f"file:///fiction/{path}"], "active_tab": 0,
            "placement": placement(name, index)}


def browser(*windows):
    return {"google_chrome": {"profiles": [{"profile": "Default", "windows": list(windows)}]}}


def chrome(wid, name, index):
    return {"id": wid, "workspace": name, "workspace_index": index,
            "tabs": [{"url": "https://example.invalid/" + wid}]}


def archive(name, phase, recipe):
    return {"version": 1, "name": name, "phase": phase, "snapshot": recipe,
            "epoch": "fictional", "token": "fictional", "originals": {}}


def archive_name(name):
    return "workspaces/" + hashlib.sha256(name.casefold().encode()).hexdigest() + ".json"


class LifecycleMigrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, relative, value):
        atomic_json(self.root / relative, value)

    def history(self, value):
        """An earlier checkpoint, as the older releases kept it."""
        digest = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]
        self.write(f"recovery/history/20260101T000000000000Z-{digest}.json", value)

    def inventory(self):
        return {str(path.relative_to(self.root)): path.read_bytes() for path in self.root.rglob("*")
                if path.is_file()}

    def plan(self, names=WORKSPACES):
        before = self.inventory()
        result = plan_migration(self.root, names)
        self.assertEqual(before, self.inventory(), "migration planner mutated source")
        for path, digest in result["source_digests"].items():
            self.assertEqual(digest, hashlib.sha256(before[path]).hexdigest())
        # The private manifest has a stable JSON contract, not open handles.
        self.assertEqual(result, json.loads(json.dumps(result)))
        for row in result["workspaces"].values():
            if row["snapshot"] is not None:
                storage.validate(row["snapshot"])
        return result

    def test_incomplete_checkpoint_fences_imported_workspace_intent(self):
        self.write("snapshots/current.json", snapshot(capture_errors={"vscode": ["missing"]}))
        result = self.plan()
        self.assertTrue(all(row["attention"] for row in result["workspaces"].values()))
        self.assertTrue(any(row["kind"] == "incomplete_capture" for row in result["unassigned"]))

    def test_projects_valid_recipes_by_exact_name(self):
        data = snapshot(vscode=editors(vscode("project")),
                        file_manager={"provider": "nemo", "desktop_id": "nemo.desktop", "windows": [nemo("folder")]},
                        browsers=browser(chrome("one", "Alpha", 1), chrome("two", "Beta", 0)))
        self.write("snapshots/current.json", data)
        result = self.plan()
        a, b = (result["workspaces"][wid] for wid in WORKSPACES)
        self.assertEqual((a["desired"], b["desired"]), ("active", "active"))
        self.assertEqual(len(a["snapshot"]["vscode"]["windows"]), 1)
        self.assertEqual(b["snapshot"]["vscode"]["windows"], [])
        self.assertEqual(a["snapshot"]["file_manager"]["windows"], [])
        self.assertEqual(len(b["snapshot"]["file_manager"]["windows"]), 1)
        self.assertEqual(a["snapshot"]["browsers"]["google_chrome"]["profiles"][0]["windows"][0]["id"], "one")
        self.assertEqual(b["snapshot"]["browsers"]["google_chrome"]["profiles"][0]["windows"][0]["id"], "two")

    def test_dangling_vscode_pending_never_rekeys_and_keeps_exact_history(self):
        old_project = vscode("old")
        key = pending.vscode_key(old_project)
        entry = {"category": "vscode", "since": "2026-01-01T00:00:00Z"}
        original = snapshot(vscode=editors(old_project), pending={key: entry},
                            file_manager={"provider": "nemo", "desktop_id": "nemo.desktop", "windows": [nemo("folder")]})
        self.history(original)
        broken = deepcopy(original)
        broken["vscode"] = editors(vscode("changed"))
        self.write("snapshots/current.json", broken)
        self.write("recovery/current.last-good.json", broken)
        result = self.plan()
        a, b = (result["workspaces"][wid] for wid in WORKSPACES)
        self.assertEqual(a["desired"], "parked")
        self.assertEqual(a["snapshot"]["vscode"]["windows"], [vscode("changed")])
        self.assertNotIn("pending", a["snapshot"])
        self.assertEqual(b["desired"], "active")
        self.assertEqual(b["snapshot"]["file_manager"]["windows"], [nemo("folder")])
        unresolved = [item for item in result["unassigned"] if item["kind"] == "unresolved_pending"]
        self.assertEqual(len(unresolved), 1)
        self.assertEqual(unresolved[0]["key"], key)
        self.assertEqual(unresolved[0]["data"], entry)
        self.assertEqual(unresolved[0]["prior"]["recipe"], old_project)

    def test_invalid_provider_does_not_discard_other_workspace(self):
        broken = vscode("folder")
        broken["dirty_count"] = -1
        self.write("snapshots/current.json", snapshot(vscode=editors(broken),
                   file_manager={"provider": "nemo", "desktop_id": "nemo.desktop", "windows": [nemo("folder")]}))
        result = self.plan()
        a, b = (result["workspaces"][wid] for wid in WORKSPACES)
        self.assertEqual(a["desired"], "parked")
        self.assertNotIn("vscode", a["snapshot"])
        self.assertEqual(b["desired"], "active")
        self.assertEqual(b["snapshot"]["file_manager"]["windows"], [nemo("folder")])
        self.assertTrue(any(item["kind"] == "invalid_category" for item in result["unassigned"]))

    def test_parked_archive_overrides_global_recipe_and_partial_stays_fenced(self):
        self.write("snapshots/current.json", snapshot(vscode=editors(vscode("global"))))
        parked = snapshot(vscode=editors(vscode("parked")))
        self.write(archive_name("Alpha"), archive("Alpha", "off", parked))
        self.write(archive_name("Beta"), archive("Beta", "opening", snapshot()))
        result = self.plan()
        a, b = (result["workspaces"][wid] for wid in WORKSPACES)
        self.assertEqual(a["desired"], "parked")
        self.assertEqual(a["snapshot"]["vscode"]["windows"], [vscode("parked")])
        self.assertIsNone(a["transition"])
        self.assertEqual(b["desired"], "parked")
        self.assertEqual(b["transition"]["legacy_phase"], "opening")
        self.assertTrue(b["transition"]["requires_review"])
        self.assertTrue(any(item["kind"] == "superseded_global_recipe" for item in result["unassigned"]))

    def test_missing_and_corrupt_archives_fence_workspace(self):
        self.write("snapshots/current.json", snapshot(["Alpha"], vscode=editors(vscode("project"))))
        raw = self.root / archive_name("Alpha")
        raw.parent.mkdir(mode=0o700, exist_ok=True)
        raw.write_bytes(b'{"version":')
        raw.chmod(0o600)
        result = self.plan()
        a, b = (result["workspaces"][wid] for wid in WORKSPACES)
        self.assertEqual(a["desired"], "parked")
        self.assertIsNone(a["snapshot"])
        self.assertTrue(a["attention"])
        self.assertEqual(b["desired"], "parked")
        self.assertTrue(b["attention"])

    def test_older_schema_is_migrated_and_newer_schema_fallback_stays_fenced(self):
        older = snapshot(version=3)
        older["chrome"] = browser(chrome("one", "Alpha", 0))["google_chrome"]
        self.write("snapshots/current.json", older)
        result = self.plan()
        self.assertEqual(result["workspaces"]["alpha-id"]["desired"], "active")
        self.assertEqual(result["workspaces"]["alpha-id"]["snapshot"]["version"], checkpoint.CURRENT_VERSION)
        self.assertNotIn("chrome", result["workspaces"]["alpha-id"]["snapshot"])
        self.write("recovery/current.last-good.json", older)
        self.write("snapshots/current.json", snapshot(version=checkpoint.CURRENT_VERSION + 1))
        result = self.plan()
        self.assertEqual({row["desired"] for row in result["workspaces"].values()}, {"parked"})
        self.assertTrue(any(item["kind"] == "unsupported_checkpoint" for item in result["unassigned"]))
        self.assertIsNotNone(result["workspaces"]["alpha-id"]["snapshot"])

    def test_shared_and_detached_terminal_recipes_are_not_duplicated(self):
        shared = {"name": "shared", "windows": []}
        detached = {"name": "detached", "windows": []}
        own = {"name": "owned", "windows": []}
        terminals = [{"session": "shared", "placement": placement("Alpha", 0)},
                     {"session": "shared", "placement": placement("Beta", 1)},
                     {"session": "owned", "placement": placement("Beta", 1)}]
        data = snapshot(sessions=[shared, detached, own], terminals=terminals)
        self.write("snapshots/current.json", data)
        result = self.plan()
        a, b = (result["workspaces"][wid] for wid in WORKSPACES)
        self.assertEqual(a["snapshot"]["sessions"], [])
        self.assertEqual(b["snapshot"]["sessions"], [own])
        records = [item["data"] for item in result["unassigned"] if item["kind"] == "unassigned_recipes"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["sessions"], [shared, detached])
        self.assertEqual(records[0]["terminals"], terminals[:2])
        self.assertEqual((a["desired"], b["desired"]), ("parked", "parked"))

    def test_ambiguous_mapping_keeps_recipes_once_and_fences_both_ids(self):
        self.write("snapshots/current.json", snapshot(vscode=editors(vscode("project"))))
        result = self.plan({"first": "Alpha", "second": "alpha"})
        self.assertEqual({row["desired"] for row in result["workspaces"].values()}, {"parked"})
        records = [item["data"] for item in result["unassigned"] if item["kind"] == "unassigned_recipes"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["vscode"]["windows"], [vscode("project")])

    def test_symlink_to_archive_is_fenced_and_never_read(self):
        self.write("snapshots/current.json", snapshot())
        self.write("outside.json", archive("Alpha", "off", snapshot()))
        path = self.root / archive_name("Alpha")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.symlink_to(self.root / "outside.json")
        result = self.plan()
        self.assertEqual(result["workspaces"]["alpha-id"]["desired"], "parked")
        self.assertNotIn(archive_name("Alpha"), result["source_digests"])
        self.assertTrue(path.is_symlink())

    def test_duplicate_owner_between_global_and_parked_archive_fences_both(self):
        session = {"name": "shared", "windows": []}
        self.write("snapshots/current.json", snapshot(sessions=[session], terminals=[
            {"session": "shared", "placement": placement("Beta", 1)}]))
        self.write(archive_name("Alpha"), archive("Alpha", "off", snapshot(sessions=[session], terminals=[
            {"session": "shared", "placement": placement("Alpha", 0)}])))
        result = self.plan()
        self.assertEqual({row["desired"] for row in result["workspaces"].values()}, {"parked"})
        self.assertTrue(all(row["snapshot"] is None for row in result["workspaces"].values()))
        conflicts = [item for item in result["unassigned"] if item["kind"] == "cross_workspace_conflict"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(set(conflicts[0]["data"]), set(WORKSPACES))

    def test_invalid_editor_window_does_not_discard_valid_editor_elsewhere(self):
        broken = vscode("broken")
        broken["dirty_count"] = -1
        valid = vscode("clean", "Beta", 1)
        self.write("snapshots/current.json", snapshot(vscode=editors(broken, valid)))
        result = self.plan()
        a, b = (result["workspaces"][wid] for wid in WORKSPACES)
        self.assertEqual(a["desired"], "parked")
        self.assertEqual(b["desired"], "active")
        self.assertEqual(b["snapshot"]["vscode"]["windows"], [valid])
        self.assertTrue(any(item["kind"] == "invalid_window" for item in result["unassigned"]))
