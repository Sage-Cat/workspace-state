from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import copy
import json

from workspace_state.lifecycle_store import (
    Store, StateError, Workspace, initial_state, load_config,
)


def snapshot(name="Writing", **fields):
    return {"version": 7, "name": "current", "desktop": {"workspace_names": [name]},
            "sessions": [], "terminals": [], **fields}


class LifecycleStoreTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "lifecycle")
        self.one = Workspace("writing", "Writing")
        self.two = Workspace("research", "Research")

    def test_independent_generations_and_integrity(self):
        a = self.store.publish(self.one, initial_state(self.one), snapshot())
        b = self.store.publish(self.two, initial_state(self.two), snapshot("Research"))
        next_a = self.store.publish(self.one, a, snapshot(created_at="new"))
        self.assertEqual(next_a["last_good"], a["checkpoint"])
        self.assertEqual(self.store.recipe(self.one, next_a)["created_at"], "new")
        self.assertNotIn("created_at", self.store.recipe(self.one, next_a, last_good=True))
        self.assertEqual(self.store.read(self.two), b)
        path = self.store._checkpoint_path(self.one, next_a["checkpoint"])
        path.write_text('{"corrupt": true}')
        with self.assertRaises(StateError):
            self.store.recipe(self.one, next_a)
        self.assertEqual(self.store.recipe(self.two, b)["desktop"]["workspace_names"], ["Research"])
        with self.assertRaises(StateError):
            self.store.publish(self.one, next_a, snapshot())
        self.assertEqual(self.store.read(self.one), next_a)
        self.assertIsNotNone(self.store.recipe(self.one, next_a, last_good=True))

    def test_corrupt_intent_never_falls_back_to_active(self):
        state = self.store.publish(self.one, initial_state(self.one), snapshot())
        state.update(desired="parked", observed="partial", phase="parking", transition={"token": "operation",
                     "name": self.one.name, "epoch": "fixture", "boot_id": "boot", "originals": {}, "close_safe_apps": []})
        parked = self.store.write(self.one, state)
        self.assertEqual(self.store.read(self.one)["desired"], "parked")
        self.store._state_path(self.one).write_text('{')
        with self.assertRaises(StateError):
            self.store.read(self.one)
        with self.assertRaises(StateError):
            self.store.publish(self.one, parked, snapshot())

    def test_publish_failure_preserves_pointer_and_other_workspace(self):
        a = self.store.publish(self.one, initial_state(self.one), snapshot())
        b = self.store.publish(self.two, initial_state(self.two), snapshot("Research"))
        actual_write = self.store.write
        with patch.object(self.store, "write", side_effect=OSError("interruption")):
            with self.assertRaises(OSError):
                self.store.publish(self.one, a, snapshot(created_at="new"))
        self.assertEqual(self.store.read(self.one), a)
        self.assertEqual(self.store.read(self.two), b)
        self.assertEqual(self.store.recipe(self.one, a)["desktop"]["workspace_names"], ["Writing"])
        recovered = actual_write(self.one, a)
        self.assertEqual(recovered["revision"], a["revision"] + 1)

    def test_stale_and_incomplete_writes_refused(self):
        a = self.store.publish(self.one, initial_state(self.one), snapshot())
        newer = self.store.write(self.one, a)
        with self.assertRaises(StateError):
            self.store.write(self.one, a)
        with self.assertRaises(StateError):
            self.store.publish(self.one, newer, snapshot(capture_errors={"vscode": ["incomplete"]}))
        self.assertEqual(self.store.read(self.one), newer)

    def test_bad_schema_rename_and_symlink_fail_closed(self):
        a = self.store.publish(self.one, initial_state(self.one), snapshot())
        with self.assertRaises(StateError):
            self.store.read(Workspace("writing", "New name"))
        invalid = copy.deepcopy(a)
        invalid["version"] = 999
        with self.assertRaises(StateError):
            self.store.write(self.one, invalid)
        path = self.store._state_path(self.one)
        copy_path = path.with_name("other.json")
        path.rename(copy_path)
        path.symlink_to(copy_path)
        with self.assertRaises(StateError):
            self.store.read(self.one)

    def test_last_good_not_discarded_by_checkpoint_gc(self):
        state = self.store.publish(self.one, initial_state(self.one), snapshot())
        for n in range(12):
            state = self.store.publish(self.one, state, snapshot(generation=n))
        self.assertEqual(self.store.recipe(self.one, state)["generation"], 11)
        self.assertEqual(self.store.recipe(self.one, state, last_good=True)["generation"], 10)
        self.assertLessEqual(len(list((self.root / "lifecycle/writing/checkpoints").glob("*.json"))), 8)

    def test_explicit_recovery_of_corrupt_intent_remains_fenced(self):
        old = self.store.publish(self.one, initial_state(self.one), snapshot())
        path = self.store._state_path(self.one)
        path.write_text("{damaged")
        recovered = self.store.recover(self.one, old["checkpoint"])
        self.assertEqual(recovered["desired"], "parked")
        self.assertTrue(recovered["migration_blocked"])
        self.assertEqual(self.store.read(self.one), recovered)
        self.assertEqual(len(list(path.parent.glob("damaged-*.json"))), 1)
        self.assertTrue(self.store.history(self.one)[0]["valid"])
        again = self.store.recover(self.one, old["checkpoint"])
        self.assertTrue(again["migration_blocked"])

    def test_corrupted_nested_state_is_fenced_and_other_workspace_readable(self):
        first = self.store.publish(self.one, initial_state(self.one), snapshot())
        second = self.store.publish(self.two, initial_state(self.two), snapshot("Research"))
        for fields in ({"receipts": {"window-1": {"witness": {"id": []}}}},
                       {"checkpoint_windows": {"1": None}}, {"runtime": {"x": [1]}}):
            self.store._state_path(self.one).write_text(json.dumps({**first, **fields}))
            with self.assertRaises(StateError):
                self.store.read(self.one)
            self.assertEqual(self.store.read(self.two), second)

    def test_config_requires_complete_profiles_and_safe_arguments(self):
        cfg = self.root / "lifecycle.toml"
        text = '''version=1
[workspaces.writing]
name="Writing"
[workspaces.research]
name="Research"
[profiles.quiet]
writing="active"
research="parked"
[applications.helper]
workspace="writing"
argv=["/usr/bin/sleep", "30"]
stateless=true
headless=true
'''
        cfg.write_text(text)
        config = load_config(cfg)
        self.assertEqual(config.profiles["quiet"]["research"], "parked")
        self.assertEqual(config.applications["helper"].argv, ("/usr/bin/sleep", "30"))
        cfg.write_text(text.replace('research="parked"', 'research="invalid"'))
        with self.assertRaises(StateError):
            load_config(cfg)
        cfg.write_text(text.replace('name="Research"', 'name="writing"'))
        with self.assertRaises(StateError):
            load_config(cfg)
        cfg.write_text(text.replace('/usr/bin/sleep', 'sleep'))
        with self.assertRaises(StateError):
            load_config(cfg)
