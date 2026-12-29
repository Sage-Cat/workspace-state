from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import os
import threading

from workspace_state import lifecycle_store
from workspace_state.lifecycle_store import HISTORY_LIMIT, StateError, Store, Workspace, load_config
from workspace_state.util import atomic_json


def snapshot(**fields):
    return {"version": 7, "name": "current", "created_at": "2030-01-01T00:00:00+00:00",
            "desktop": {"workspace_names": ["Writing"]}, "sessions": [], "terminals": [], **fields}


class StoreTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)}))
        self.session = self.enterContext(patch.object(lifecycle_store, "session_id", return_value="one"))
        self.store = Store(self.root / "lifecycle")
        self.one = Workspace("writing", "Writing")
        self.two = Workspace("research", "Research")
        for workspace in (self.one, self.two):
            self.store.choose({workspace: "active"}, None)
            self.store.join(workspace, "active", {})

    def save(self, workspace=None, windows=None, services=(), **fields):
        self.assertEqual({}, self.store.save(
            {workspace or self.one: (snapshot(**fields), windows or {}, list(services))}))
        return self.store.read(workspace or self.one)["checkpoint"]

    def test_a_new_terminal_learns_the_session_names_of_every_current_save(self):
        self.enterContext(patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root), "XDG_DATA_HOME": str(self.root / "data")}))
        self.assertEqual(set(), lifecycle_store.saved_sessions())  # Not configured.
        self.store = Store()
        self.save(sessions=[{"name": "old", "windows": []}])
        self.save(sessions=[{"name": "draft", "windows": []}])
        self.save(self.two, sessions=[{"name": "notes", "windows": []}])
        with patch.object(lifecycle_store, "configured", return_value=True), \
                patch.object(lifecycle_store, "load_config") as config:
            config.return_value.workspaces = {"writing": self.one, "research": self.two,
                                              "empty": Workspace("empty", "Empty")}
            self.assertEqual({"draft", "notes"}, lifecycle_store.saved_sessions())

    # Saves

    def test_a_save_writes_the_open_workspaces_and_leaves_a_parked_one_alone(self):
        self.store.leave(["research"])
        self.assertEqual({}, self.store.save({self.one: (snapshot(), {7: 0}, ["worker"]),
                                              self.two: (snapshot(), {8: 0}, [])}))
        self.assertEqual({7: 0}, self.store.opened()["writing"].windows)
        self.assertEqual(["worker"], self.store.read(self.one)["services"])
        self.assertIsNone(self.store.read(self.two)["checkpoint"])
        self.assertEqual(["writing"], [*self.store.opened()])

    def test_a_new_time_alone_makes_no_new_save(self):
        first = self.save()
        self.assertEqual(first, self.save(created_at="2030-01-01T00:05:00+00:00"))
        self.assertEqual("2030-01-01T00:05:00+00:00", self.store.read(self.one)["saved_at"])
        self.assertNotEqual(first, self.save(generation=2))

    def test_a_workspace_that_cannot_be_written_does_not_stop_the_others(self):
        self.store._state_path(self.one).write_text("{")
        errors = self.store.save({self.one: (snapshot(), {}, []), self.two: (snapshot(), {}, [])})
        self.assertEqual(["writing"], [*errors])
        self.assertIsNotNone(self.store.read(self.two)["checkpoint"])
        self.assertEqual({"writing", "research"}, set(self.store.opened()))

    def test_a_workspace_that_cannot_be_written_stops_no_other(self):
        publish = self.store._publish

        def full(workspace, *arguments):
            if workspace is self.one:
                raise OSError("no space left on device")
            return publish(workspace, *arguments)

        for workspace in (self.one, self.two):
            self.store.join(workspace, "active", {})
        with patch.object(self.store, "_publish", side_effect=full):
            errors = self.store.save({self.one: (snapshot(), {}, []), self.two: (snapshot(), {7: 0}, [])})
        self.assertEqual({"writing": "no space left on device"}, errors)
        self.assertEqual({7: 0}, self.store.opened()["research"].windows)

    def test_an_interrupted_write_keeps_the_previous_save(self):
        first = self.save(generation=1)
        with patch.object(lifecycle_store, "atomic_json", side_effect=OSError("disk is full")), self.assertRaises(OSError):
            self.save(generation=2)
        self.assertEqual(first, self.store.read(self.one)["checkpoint"])
        self.assertEqual(1, self.store.recipe(self.one, first)["generation"])

    def test_a_damaged_or_missing_save_is_refused(self):
        digest = self.save()
        path = self.store._save_path(self.one, digest)
        path.write_text('{"version": 1}')
        with self.assertRaisesRegex(StateError, "damaged"):
            self.store.recipe(self.one, digest)
        self.assertEqual([False], [row["valid"] for row in self.store.history(self.one)])
        path.unlink()
        with self.assertRaisesRegex(StateError, "missing"):
            self.store.recipe(self.one, digest)

    def test_the_history_keeps_the_newest_saves_the_last_openings_and_the_pinned_ones(self):
        pinned = self.save(generation="pinned")
        state = self.store.read(self.one)
        self.store._write(self.one, {**state, "recovery_checkpoints": [pinned]})
        opened = []
        for number in range(HISTORY_LIMIT + 2):
            opened.append(self.save(generation=f"opening {number}"))
            self.store.start_opening(self.one)
        newest = [self.save(generation=number) for number in range(HISTORY_LIMIT + 2)]
        rows = {row["digest"]: row for row in self.store.history(self.one)}
        self.assertEqual({pinned, *opened[2:], *newest[2:]}, set(rows))
        self.assertEqual(set(opened[2:]), {key for key, row in rows.items() if row["opened_from"]})
        self.assertEqual((True, newest[-1]), (rows[pinned]["pinned"], next(k for k, row in rows.items() if row["current"])))

    def test_an_older_save_can_be_selected_also_after_the_state_was_damaged(self):
        old, new = self.save(generation=1), self.save(generation=2)
        self.store.select(self.one, old)
        self.assertEqual((old, "active"), (self.store.read(self.one)["checkpoint"], self.store.read(self.one)["desired"]))
        self.store._state_path(self.one).write_text("{")
        self.assertEqual({old, new}, {row["digest"] for row in self.store.history(self.one)})
        self.store.select(self.one, new)
        self.assertEqual((new, "parked"), (self.store.read(self.one)["checkpoint"], self.store.read(self.one)["desired"]))
        self.assertEqual(1, len([*self.store._directory(self.one).glob("damaged-*.json")]))
        for wrong in ("../state", "0" * 64):
            with self.assertRaises(StateError):
                self.store.select(self.one, wrong)

    def test_conversations_of_older_saves_stay_available(self):
        pane = {"index": 0, "cwd": "/fixture", "command": "bash",
                "conversation": {"provider": "claude", "id": "11111111-1111-4111-8111-111111111111"}}
        session = {"name": "notes", "windows": [{"name": "1", "index": 0, "layout": "", "panes": [pane]}]}
        with patch("workspace_state.conversations.identity", side_effect=lambda pane: pane.get("conversation") and ("claude", "one")), \
                patch("workspace_state.conversations.record", return_value={"id": "one"}):
            self.save(sessions=[session])
            self.save()
        self.assertEqual({"claude:one": {"conversation": {"id": "one"}, "session": "notes", "window": 0, "pane": 0,
                                         "cwd": "/fixture"}}, self.store.read(self.one)["retained_conversations"])

    # States

    def test_a_workspace_without_a_state_is_parked(self):
        state = self.store.read(Workspace("new", "New"))
        self.assertEqual(("parked", None), (state["desired"], state["checkpoint"]))

    def test_the_last_choice_is_recorded_with_its_profile(self):
        self.store.choose({self.one: "background", self.two: "parked"}, "quiet")
        self.assertEqual(("background", "parked", "quiet"), (
            self.store.read(self.one)["desired"], self.store.read(self.two)["desired"], self.store.profile()))
        self.store.choose({self.one: "active"}, None)
        self.assertIsNone(self.store.profile())

    def test_a_state_of_the_previous_release_is_read_and_a_new_one_suits_it(self):
        digest = self.save()
        path = self.store._state_path(self.one)
        old = {key: value for key, value in json.loads(path.read_text()).items()
               if key not in {"openings", "services", "saved_at", "recovery_checkpoints", "retained_conversations"}}
        atomic_json(path, {**old, "runtime": {"worker": {"state": "running"}}, "phase": "opening",
                           "receipts": {"window-1": {}}, "observed": "partial"})
        state = self.store.read(self.one)
        self.assertEqual((digest, ["worker"], []), (state["checkpoint"], state["services"], state["openings"]))
        self.save()
        written = json.loads(path.read_text())
        self.assertEqual({"observed": "unknown", "phase": "idle", "last_good": None, "transition": None, "receipts": {},
                          "runtime": {}, "attention": []}, {key: written[key] for key in (
                              "observed", "phase", "last_good", "transition", "receipts", "runtime", "attention")})

    def test_a_damaged_or_unsafe_state_is_refused(self):
        digest = self.save()
        path = self.store._state_path(self.one)
        good = json.loads(path.read_text())
        for fields in ({"desired": "open"}, {"checkpoint": "../other"}, {"openings": digest}, {"openings": ["bad"]},
                       {"recovery_checkpoints": [[digest]]}, {"services": {}}, {"id": "other"}, {"version": 99}):
            with self.subTest(fields):
                atomic_json(path, {**good, **fields})
                with self.assertRaises(StateError):
                    self.store.read(self.one)
        target = path.with_name("other.json")
        atomic_json(target, good)
        path.unlink()
        path.symlink_to(target)
        with self.assertRaises(StateError):
            self.store.read(self.one)

    def test_changes_of_two_threads_do_not_overwrite_each_other(self):
        workspaces = [Workspace(f"w{number}", f"W{number}") for number in range(8)]
        threads = [threading.Thread(target=self.store.join, args=(item, "active", {number: 0}))
                   for number, item in enumerate(workspaces)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual({item.id for item in workspaces}, set(self.store.opened()) - {"writing", "research"})

    # The list of open workspaces

    def test_the_list_belongs_to_one_session(self):
        self.store.join(self.one, "background")
        self.assertEqual("background", self.store.opened()["writing"].state)
        self.session.return_value = None  # The bus does not answer while the session ends.
        self.assertEqual({"writing", "research"}, set(self.store.opened()))
        self.session.return_value = "two"
        self.assertEqual({}, self.store.opened())
        self.store.clear_opened()
        (self.root / "workspace-state/open-workspaces.json").write_text("{")
        with self.assertRaises(StateError):
            self.store.opened()

    def test_the_result_of_the_last_save_is_kept(self):
        self.assertIsNone(self.store.last_save())
        self.store.write_last_save(["Writing: Viber: 1 window was not saved"], "disk is full")
        found = self.store.last_save()
        self.assertEqual((["Writing: Viber: 1 window was not saved"], "disk is full"), (found["notes"], found["error"]))


class ConfigurationTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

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
        cfg.chmod(0o600)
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

    def test_keys_of_the_previous_release_are_ignored(self):
        cfg = self.root / "lifecycle.toml"
        cfg.write_text('version=1\n[workspaces.writing]\nname="Writing"\nclose_safe_apps=["slack"]\n'
                       '[singleton_owners]\ndiscord="writing"\n')
        cfg.chmod(0o600)
        self.assertEqual(["writing"], [*load_config(cfg).workspaces])

    def test_external_configuration_exact_aliases_and_validation(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "lifecycle.toml"
            prefix = 'version=1\n[workspaces.alpha]\nname="Alpha"\n'
            path.write_text(prefix + 'external_app_ids=["Fixture.Viewer", "fixture.quick-access"]\n')
            path.chmod(0o600)
            self.assertEqual(load_config(path).workspaces["alpha"].external_app_ids, ("fixture.viewer", "fixture.quick-access"))
            for value in ('["fixture.*"]', '["a", "A"]', '[""]', '[5]', '"viewer"'):
                path.write_text(prefix + 'external_app_ids=' + value + '\n')
                with self.assertRaisesRegex(StateError, "external native application IDs"):
                    load_config(path)

    def test_external_stop_configuration_rejects_unknown_alias_relative_argv_and_duplicates(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "lifecycle.toml"
            prefix = ('version=1\n[workspaces.alpha]\nname="Alpha"\nexternal_app_ids=["Fixture.Viewer"]\n'
                      '[workspaces.alpha.external_stop_argv]\n')
            path.write_text(prefix + '"FIXTURE.VIEWER"=["/usr/bin/true","--fixture"]\n')
            path.chmod(0o600)
            self.assertEqual(load_config(path).workspaces["alpha"].external_stop_argv,
                             (("fixture.viewer", ("/usr/bin/true", "--fixture")),))
            for wrong in ('"wrong"=["/usr/bin/true"]', '"fixture.viewer"=["relative"]', '"fixture.viewer"=[]',
                          '"fixture.viewer"=["/usr/bin/true"]\n"FIXTURE.VIEWER"=["/usr/bin/false"]'):
                path.write_text(prefix + wrong + '\n')
                with self.assertRaisesRegex(StateError, "external stop arguments"):
                    load_config(path)
