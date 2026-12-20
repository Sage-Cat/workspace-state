"""Regression tests for the real guest matrix planner, receipts and retry guard."""

import copy
from contextlib import contextmanager, nullcontext
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "integration"))
import lifecycle_matrix_witness as witness
import run_vm_lifecycle_matrix as runner


MANIFEST = {
    "version": 1,
    "direct_workspace": "project",
    "workspaces": {
        "main": {"name": "Main", "window_kinds": {"chrome": 1}, "desktop_apps": {},
                 "sessions": 0, "runtime_ids": []},
        "project": {"name": "Project", "window_kinds": {"desktop app": 1, "vscode": 1},
                    "desktop_apps": {"fixture": 1}, "sessions": 0, "runtime_ids": ["memory"]},
    },
    "profiles": {
        "a": {"main": "active", "project": "parked"},
        "b": {"main": "active", "project": "active"},
    },
}


def arguments(mode="all", **changes):
    values = {"mode": mode, "edge": None, "start_profile": None, "final_profile": None,
              "all_direct_workspaces": False, "direct_workspace": None,
              "expected_release": "r-" + "1" * 24}
    return SimpleNamespace(**(values | changes))


def simulated_events(args):
    profile = args.start_profile or "a"
    starting = profile
    states = MANIFEST["profiles"][profile]
    counts = {"main": 1, "project": 2}
    events = [{"event": "preflight", "profile": profile, "states": states, "saved": 3,
               "winctl_revision": args.expected_release,
               "live": sum(counts[key] for key in counts if states[key] != "parked")}]

    def edge(mode, source, target, purpose="matrix", workspace="project"):
        nonlocal states, profile
        if mode == "direct":
            desired = {**states, workspace: target}
        else:
            desired = MANIFEST["profiles"][target]
        fields = {"mode": mode, "source": source, "target": target, "purpose": purpose} if mode != "concurrent" else {
            "source": source, "target": target}
        if mode == "direct":
            fields["workspace"] = workspace
        prefix = "concurrent" if mode == "concurrent" else "edge"
        events.append({"event": prefix + "-start", **fields})
        retained = sum(counts[key] for key in counts if states[key] != "parked" and desired[key] != "parked")
        restored = sum(counts[key] for key in counts if states[key] == "parked" and desired[key] != "parked")
        events.append({"event": prefix + "-pass", **fields, "retained": retained, "restored": restored, "saved": 3,
                       **({"accepted": 1, "busy_refused": 1} if mode == "concurrent" else {})})
        states = desired
        profile = next((name for name, targets in MANIFEST["profiles"].items() if targets == desired), None)

    if args.mode in {"all", "profile"}:
        for source, target in ([tuple(args.edge)] if args.edge else witness.route(list(MANIFEST["profiles"]), profile)):
            edge("profile", source, target)
    if args.mode in {"all", "direct"}:
        identifiers = list(MANIFEST["workspaces"]) if args.all_direct_workspaces else [args.direct_workspace or "project"]
        for identifier in identifiers:
            for source, target in ([tuple(args.edge)] if args.edge else witness.route(witness.STATES, states[identifier])):
                edge("direct", source, target, workspace=identifier)
    final = args.final_profile or starting
    if args.mode != "preflight" and final != profile:
        edge("final", profile, final, purpose="restore")
    if args.mode in {"all", "concurrency"}:
        target = "b" if final == "a" else "a"
        edge("concurrent", final, target)
        edge("profile", target, final, purpose="restore")
    events.append({"event": "complete", "profile": profile, "release": args.expected_release, "capture_retries": 0,
                   **runner.expected_counts(args, MANIFEST)})
    return events


class MatrixPlannerTests(unittest.TestCase):
    def test_every_directed_pair_and_self_edge_exactly_once_from_each_start(self):
        vertices = ["p1", "p2", "p3", "p4", "p5"]
        for start in vertices:
            with self.subTest(start=start):
                edges = witness.route(vertices, start)
                self.assertEqual(len(edges), 25)
                self.assertEqual(set(edges), {(a, b) for a in vertices for b in vertices})
                self.assertEqual(edges[0][0], start)
                self.assertEqual(edges[-1][1], start)
                self.assertTrue(all(a[1] == b[0] for a, b in zip(edges, edges[1:])))

    def test_exact_inventory_includes_desktop_application_and_sessions(self):
        expected = MANIFEST["workspaces"]["project"]
        snapshots = {"sessions": [], "recipes": [(None, ("desktop app", "fixture"), None),
                                                  (None, ("vscode", "fixture"), None)]}
        recipe_reader = lambda snapshot: snapshot["recipes"]
        self.assertEqual(witness.validate_inventory(snapshots, expected, recipe_reader, "project"), 2)
        wrong = copy.deepcopy(snapshots)
        wrong["recipes"][0] = (None, ("desktop app", "other"), None)
        with self.assertRaises(witness.MatrixFailure):
            witness.validate_inventory(wrong, expected, recipe_reader, "project")
        wrong = copy.deepcopy(snapshots)
        wrong["sessions"] = [{"name": "unexpected"}]
        with self.assertRaises(witness.MatrixFailure):
            witness.validate_inventory(wrong, expected, recipe_reader, "project")

    def test_verified_alias_receipt_requires_exact_targets_and_all_outcomes(self):
        targets = MANIFEST["profiles"]["b"]
        profiles = dict(MANIFEST["profiles"], alias=targets)
        receipt = {"version": 1, "id": "alias", "token": "a" * 32,
                   "targets": targets,
                   "outcomes": {key: {"state": "verified", "desired": state}
                                for key, state in targets.items()}}
        self.assertEqual(witness.verified_profile_receipt(profiles, receipt), "alias")
        self.assertIsNone(witness.verified_profile_receipt(profiles, dict(receipt, outcomes={})))
        self.assertIsNone(witness.verified_profile_receipt(profiles, dict(receipt, token="invalid")))
        self.assertIsNone(witness.verified_profile_receipt(profiles, dict(receipt, targets=MANIFEST["profiles"]["a"])))

    def test_manifest_rejects_partial_profile_and_malformed_category_totals(self):
        self.assertEqual(runner.check_manifest(copy.deepcopy(MANIFEST)), MANIFEST)
        wrong = copy.deepcopy(MANIFEST)
        del wrong["profiles"]["a"]["project"]
        with self.assertRaises(ValueError):
            runner.check_manifest(wrong)
        wrong = copy.deepcopy(MANIFEST)
        wrong["workspaces"]["project"]["desktop_apps"] = {"fixture": 2}
        with self.assertRaises(ValueError):
            runner.check_manifest(wrong)


class MonitorTopologyTests(unittest.TestCase):
    def test_missing_or_changed_monitor_is_not_a_verified_fixture(self):
        topology = [
            {"connector": "virtual-a", "x": 0, "y": 0, "width": 100, "height": 80,
             "scale": 1, "primary": True},
            {"connector": "virtual-b", "x": 100, "y": 0, "width": 100, "height": 80,
             "scale": 1, "primary": False},
        ]
        document = copy.deepcopy(MANIFEST)
        document["monitors"] = topology
        runner.check_manifest(document)
        matrix = witness.Matrix.__new__(witness.Matrix)
        matrix.manifest = document
        matrix.check_monitors({"monitors": list(reversed(topology))})
        with self.assertRaisesRegex(witness.MatrixFailure, "physical monitor topology"):
            matrix.check_monitors({"monitors": topology[:1]})
        changed = copy.deepcopy(topology)
        changed[1]["x"] = 80
        with self.assertRaisesRegex(witness.MatrixFailure, "physical monitor topology"):
            matrix.check_monitors({"monitors": changed})
        document["monitors"][1]["primary"] = True
        with self.assertRaises(ValueError):
            runner.check_manifest(document)


class GuestGuardTests(unittest.TestCase):
    def test_loaded_graphical_revisions_are_required_as_well_as_installed_path(self):
        release = "r-" + "1" * 24
        args = SimpleNamespace(expect_user="tester", expect_hostname="fixture-vm", expected_release=release)
        package = ModuleType("workspace_state")
        package.__path__ = []
        deployment = ModuleType("workspace_state.deployment")
        package.deployment = deployment
        deployment._runtime_state = Mock(side_effect=[
            {"build": {"revision": release}, "enable_epoch": "epoch"},
            {"build": {"revision": release}},
        ])
        with (patch.dict(sys.modules, {"workspace_state": package, "workspace_state.deployment": deployment}),
              patch.object(witness.os, "getuid", return_value=1000),
              patch.object(witness.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="tester")),
              patch.object(witness.socket, "gethostname", return_value="fixture-vm"),
              patch.object(witness.shutil, "which", return_value=f"/fixture/{release}/components/workspace-state/bin/wsctl"),
              patch.object(witness.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "kvm\n", ""))):
            self.assertEqual(witness.guest_guard(args), release)
            self.assertEqual([call.args[0]["interface"] for call in deployment._runtime_state.call_args_list],
                             ["org.sagecat.GnomeWinCtl1", "org.sagecat.LoginHud"])
            deployment._runtime_state.side_effect = [
                {"build": {"revision": release}, "enable_epoch": "epoch"},
                {"build": {"revision": "development"}},
            ]
            with self.assertRaisesRegex(witness.MatrixFailure, "running LoginHud revision"):
                witness.guest_guard(args)
            deployment._runtime_state.reset_mock()
            self.assertEqual(witness.guest_guard(args, require_graphical=False), release)
            deployment._runtime_state.assert_not_called()


class ConfigFenceTests(unittest.TestCase):
    def test_configuration_change_during_load_detected_before_store_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "lifecycle.toml"
            path.write_text("original")
            package = ModuleType("workspace_state")
            store = SimpleNamespace(config_path=lambda: path, Store=Mock())

            def changed_load():
                path.write_text("changed while loading")
                return None

            store.load_config = changed_load
            package.lifecycle_store = store
            for field in ("desktop", "lifecycle_force", "lifecycle_session", "restore", "storage", "workspace_switch"):
                setattr(package, field, SimpleNamespace())
            with patch.dict(sys.modules, {"workspace_state": package}):
                with self.assertRaisesRegex(witness.MatrixFailure, "configuration changed"):
                    witness.Matrix(MANIFEST, 1)
            store.Store.assert_not_called()


class ResourceOracleTests(unittest.TestCase):
    def test_kernel_population_and_memory_are_independently_observed(self):
        with tempfile.TemporaryDirectory() as temporary:
            cgroups = Path(temporary)
            group = cgroups / "fixture"
            group.mkdir()
            (group / "cgroup.events").write_text("populated 1\nfrozen 0\n")
            (group / "memory.current").write_text("134217728\n")
            self.assertEqual(witness.cgroup_observation("/fixture", cgroups), (True, 134217728))
            (group / "cgroup.events").write_text("populated 0\n")
            (group / "memory.current").write_text("64\n")
            self.assertEqual(witness.cgroup_observation("/fixture", cgroups), (False, 64))
            self.assertEqual(witness.cgroup_observation("/absent", cgroups), (False, 0))
            (group / "cgroup.events").unlink()
            with self.assertRaises(witness.MatrixFailure):
                witness.cgroup_observation("/fixture", cgroups)
            with self.assertRaises(witness.MatrixFailure):
                witness.cgroup_observation("/../escape", cgroups)

    def test_only_exact_same_boot_pid_start_identity_counts_as_leftover(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc = Path(temporary)
            member = proc / "123"
            member.mkdir()
            data = ["S"] + ["0"] * 18 + ["900"]
            (member / "stat").write_text("123 (fixture) " + " ".join(data))
            self.assertTrue(witness.member_still_running("123", 900, proc))
            self.assertFalse(witness.member_still_running("123", 899, proc))
            data[0] = "Z"
            (member / "stat").write_text("123 (fixture) " + " ".join(data))
            self.assertFalse(witness.member_still_running("123", 900, proc))
            self.assertFalse(witness.member_still_running("124", 900, proc))


class MatrixReceiptTests(unittest.TestCase):
    def test_guest_execute_counts_only_the_requested_transition_families(self):
        for mode in ("preflight", "profile", "direct", "concurrency", "all"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                args = arguments(mode, start_profile="b", command_timeout=10)
                matrix = Mock()
                matrix.config = SimpleNamespace(profiles=MANIFEST["profiles"], workspaces=MANIFEST["workspaces"])
                matrix.preflight.return_value = "b"
                matrix.state_targets.return_value = ("b", MANIFEST["profiles"]["b"])
                matrix.capture_retries = 0
                matrix.unsupported_priorities = set()
                with (patch.dict(witness.os.environ, {"XDG_RUNTIME_DIR": directory}),
                      patch.object(witness, "guest_guard", return_value=args.expected_release),
                      patch.object(witness, "Matrix", return_value=matrix), patch.object(witness, "event") as emit):
                    witness.execute(args, MANIFEST)
                kind, = emit.call_args.args
                self.assertEqual(kind, "complete")
                self.assertEqual({field: emit.call_args.kwargs[field] for field in runner.expected_counts(args, MANIFEST)},
                                 runner.expected_counts(args, MANIFEST))
                self.assertEqual(matrix.concurrent.call_count, int(mode in {"all", "concurrency"}))

    def test_preflight_profile_direct_concurrency_and_combined_run_receipts(self):
        for mode in ("preflight", "profile", "direct", "concurrency", "all"):
            with self.subTest(mode=mode):
                args = arguments(mode)
                events = simulated_events(args)
                self.assertEqual(runner.verify_events(events, args, MANIFEST), events[-1])

    def test_final_restore_after_single_edge_is_witnessed_and_validated(self):
        args = arguments("direct", edge=("parked", "background"))
        events = simulated_events(args)
        self.assertEqual(runner.verify_events(events, args, MANIFEST), events[-1])
        del events[-3:-1]
        with self.assertRaises(ValueError):
            runner.verify_events(events, args, MANIFEST)

    def test_missing_duplicate_misordered_or_inexact_witness_cannot_pass(self):
        args = arguments()
        good = simulated_events(args)
        changes = [
            lambda events: events.pop(2),
            lambda events: events.insert(2, copy.deepcopy(events[2])),
            lambda events: events[2].update(saved=2),
            lambda events: events[2].update(retained=0),
            lambda events: events[0].update(live=3),
            lambda events: events[0].update(winctl_revision="development"),
            lambda events: events[-1].update(profile="b"),
        ]
        for change in changes:
            with self.subTest(change=change):
                events = copy.deepcopy(good)
                change(events)
                with self.assertRaises(ValueError):
                    runner.verify_events(events, args, MANIFEST)

    def test_extended_direct_matrix_proves_all_nine_pairs_for_each_workspace(self):
        args = arguments("direct", start_profile="b", all_direct_workspaces=True)
        events = simulated_events(args)
        self.assertEqual(runner.expected_counts(args, MANIFEST)["direct_edges"], 18)
        self.assertEqual(runner.verify_events(events, args, MANIFEST), events[-1])
        steps = [row for row in events if row["event"] == "edge-pass"]
        self.assertEqual({(row["workspace"], row["source"], row["target"]) for row in steps},
                         {(key, source, target) for key in MANIFEST["workspaces"]
                          for source in witness.STATES for target in witness.STATES})
        corrupted = copy.deepcopy(events)
        corrupted[1]["workspace"] = corrupted[2]["workspace"] = "project"
        with self.assertRaises(ValueError):
            runner.verify_events(corrupted, args, MANIFEST)

    def test_selected_direct_workspace_requires_exact_nine_pairs(self):
        args = arguments("direct", start_profile="b", direct_workspace="main", guest="test", expect_hostname="test",
                         expect_user="tester", command_timeout=10, ssh_config=Path("fixture"))
        runner.validate_args(args, MANIFEST)
        self.assertIn("--direct-workspace main", runner.command(args, MANIFEST)[-1])
        events = simulated_events(args)
        runner.verify_events(events, args, MANIFEST)
        self.assertEqual({(row["workspace"], row["source"], row["target"]) for row in events
                          if row["event"] == "edge-pass" and row["mode"] == "direct"},
                         {("main", source, target) for source in witness.STATES for target in witness.STATES})
        with self.assertRaises(ValueError):
            runner.verify_events(events, arguments("direct", start_profile="b"), MANIFEST)
        for field, value in (("start_profile", "a"), ("direct_workspace", "missing"), ("mode", "profile")):
            with self.assertRaises(ValueError):
                runner.validate_args(SimpleNamespace(**(vars(args) | {field: value})), MANIFEST)

    def test_capture_retry_receipts_require_bounded_attempts_and_exact_count(self):
        args = arguments("profile")
        events = simulated_events(args)
        retry = {"event": "capture-retry", "observation": 1, "attempt": 1, "reasons": ["capture-lock-busy"]}
        events.insert(0, retry)
        events.insert(3, {**retry, "observation": 2, "reasons": ["provider-busy"]})
        events[-1]["capture_retries"] = 2
        runner.verify_events(events, args, MANIFEST)
        for changes in ({"attempt": 3}, {"observation": 0}, {"reasons": ["unexpected"]}):
            corrupted = copy.deepcopy(events)
            corrupted[3].update(changes)
            with self.assertRaises(ValueError):
                runner.verify_events(corrupted, args, MANIFEST)
        events[-1]["capture_retries"] = 1
        with self.assertRaises(ValueError):
            runner.verify_events(events, args, MANIFEST)

    def test_starting_profile_and_event_family_are_independently_verified(self):
        args = arguments("profile")
        events = simulated_events(args)
        with self.assertRaises(ValueError):
            runner.verify_events(events, arguments("profile", start_profile="b"), MANIFEST)
        events[1]["event"] = "concurrent-start"
        with self.assertRaisesRegex(ValueError, "start and completion"):
            runner.verify_events(events, args, MANIFEST)

    def test_direct_matrix_restores_exact_alias_from_verified_receipt(self):
        manifest = copy.deepcopy(MANIFEST)
        manifest["profiles"]["alias"] = manifest["profiles"]["b"]
        args = arguments("direct", start_profile="alias")
        # The initial alias matches B. All nine direct-state pairs return to
        # that mapping, so the saved receipt should select alias, not B or None.
        baseline = simulated_events(arguments("direct", start_profile="b"))
        baseline[0].update(profile="alias", last_verified_profile="alias")
        baseline[-1]["profile"] = "alias"
        self.assertEqual(runner.verify_events(baseline, args, manifest), baseline[-1])
        # A further final restoration from the alias must use the alias as its
        # source, even though the direct circuit itself made no profile call.
        final = arguments("direct", start_profile="alias", final_profile="a")
        start = {"event": "edge-start", "mode": "final", "source": "alias", "target": "a", "purpose": "restore"}
        baseline[-1:-1] = [start, {**start, "event": "edge-pass", "retained": 1, "restored": 0, "saved": 3}]
        baseline[-1]["profile"] = "a"
        runner.verify_events(baseline, final, manifest)
        baseline[0]["last_verified_profile"] = "b"
        with self.assertRaises(ValueError):
            runner.verify_events(baseline, final, manifest)

    def test_only_matched_bounded_busy_retries_are_accepted(self):
        args = arguments("profile")
        events = simulated_events(args)
        retry = {**events[1], "event": "edge-retry", "attempt": 1}
        events.insert(2, retry)
        runner.verify_events(events, args, MANIFEST)
        events.insert(3, {**retry, "attempt": 2})
        runner.verify_events(events, args, MANIFEST)
        events.insert(4, {**retry, "attempt": 3})
        with self.assertRaises(ValueError):
            runner.verify_events(events, args, MANIFEST)


class CaptureRetryTests(unittest.TestCase):
    def setUp(self):
        self.matrix = witness.Matrix.__new__(witness.Matrix)
        self.matrix.record_capture_retries = True
        self.matrix.capture_retries = self.matrix.capture_observations = 0
        self.matrix.manifest = MANIFEST
        self.matrix.config = SimpleNamespace(workspaces={key: SimpleNamespace(name=row["name"])
                                                         for key, row in MANIFEST["workspaces"].items()})
        self.shell = {"enable_epoch": "fixture"}
        self.native = [[42, 100, 0, "normal", [1, 2, 100, 100]]]
        self.snapshot = {"sessions": [], "recipes": [({"_native_id": 42, "_lifecycle_id": "window-1"},
                                                       ("chrome", "fixture"), {})]}
        self.archives = {"main": self.snapshot, "project": {"sessions": [], "recipes": []}}
        self.matrix.read_archives = Mock(return_value=self.archives)
        self.matrix.ledger = Mock(return_value={"token": "old"})
        self.matrix.check_config = Mock()
        self.matrix.check_archive = Mock()
        self.matrix.check_live = Mock()
        self.matrix.native_witnesses = Mock(return_value=self.native)
        self.matrix.switch = SimpleNamespace(_window_recipes=lambda snapshot: snapshot["recipes"],
                                             _native_ids=lambda snapshot: [row[0]["_native_id"] for row in snapshot["recipes"]],
                                             _recipe=lambda snapshot: {row[0]["_native_id"]: row[1] for row in snapshot["recipes"]})
        self.busy = type("StateBusy", (RuntimeError,), {})
        self.locked = False
        self.lock_attempts = 0

        @contextmanager
        def capture_lock(*, timeout):
            self.assertEqual(timeout, 3)
            self.lock_attempts += 1
            if self.lock_attempts == 1:
                raise self.busy()
            self.assertFalse(self.locked)
            self.locked = True
            try:
                yield
            finally:
                self.locked = False

        self.matrix.storage = SimpleNamespace(capture_lock=capture_lock, StateBusy=self.busy)

        def states(*args, **kwargs):
            self.assertFalse(self.locked, "state settlement under capture lock would invert lock order")
            return self.shell

        self.matrix.validate_states = Mock(side_effect=states)

        def capture(names):
            self.assertTrue(self.locked)
            self.assertEqual(list(names), ["Main"])
            return {"Main": self.snapshot}, {}

        self.matrix.session = SimpleNamespace(capture_workspaces=Mock(side_effect=capture))

    @patch.object(witness, "event")
    def test_capture_lock_busy_retries_only_after_complete_unchanged_witness(self, emit):
        self.matrix.observe(MANIFEST["profiles"]["a"], profile="a")
        self.assertEqual(self.lock_attempts, 2)
        self.matrix.session.capture_workspaces.assert_called_once()
        self.assertEqual(self.matrix.capture_retries, 1)
        emit.assert_called_once_with("capture-retry", observation=1, attempt=1, reasons=["capture-lock-busy"])
        self.matrix.check_live.assert_called_once_with(self.snapshot, self.snapshot, self.shell, "main", retained=False)

    def test_capture_retry_rejects_changed_ledger_native_or_archived_identity(self):
        changed = copy.deepcopy(self.archives)
        changed["main"]["recipes"][0][0]["_lifecycle_id"] = "window-2"
        for field, before, after in (("ledger", {"token": "old"}, {"token": "new"}),
                                     ("native_witnesses", self.native, []),
                                     ("read_archives", self.archives, changed)):
            with self.subTest(field=field):
                self.lock_attempts = 0
                with patch.object(self.matrix, field, side_effect=[before, after]):
                    with self.assertRaises(witness.MatrixFailure):
                        self.matrix.observe(MANIFEST["profiles"]["a"], profile="a")
                self.assertEqual(self.lock_attempts, 1)
                self.matrix.session.capture_workspaces.assert_not_called()

    @patch.object(witness, "event")
    def test_known_transient_provider_failure_can_retry_but_is_bounded(self, emit):
        self.lock_attempts = 1  # No initial contention in this case.
        self.matrix.session.capture_workspaces.side_effect = None
        self.matrix.session.capture_workspaces.return_value = {}, {"Main": "VS Code windows changed while capturing"}
        with self.assertRaisesRegex(witness.MatrixFailure, "retry limit"):
            self.matrix.observe(MANIFEST["profiles"]["a"], profile="a")
        self.assertEqual(self.matrix.session.capture_workspaces.call_count, witness.CAPTURE_RETRIES + 1)
        self.assertEqual(self.matrix.capture_retries, witness.CAPTURE_RETRIES)
        self.assertEqual(emit.call_count, witness.CAPTURE_RETRIES)
        self.matrix.session.capture_workspaces.reset_mock()
        self.matrix.session.capture_workspaces.return_value = {}, {"Main": "unknown provider failure"}
        with self.assertRaisesRegex(witness.MatrixFailure, "native provider capture failed"):
            self.matrix.observe(MANIFEST["profiles"]["a"], profile="a")
        self.matrix.session.capture_workspaces.assert_called_once()


class MatrixPlacementTests(unittest.TestCase):
    def test_live_frames_use_native_product_tolerance_while_archives_remain_exact(self):
        from workspace_state import lifecycle_session, restore, workspace_switch

        frame = {"x": 20, "y": 40, "width": 400, "height": 300}
        monitor = {"index": 0, "connector": "Virtual-1", "identity": {"connector": "Virtual-1"},
                   "x": 0, "y": 0, "width": 1000, "height": 700, "primary": True}
        other = {**monitor, "index": 1, "connector": "Virtual-2", "identity": {"connector": "Virtual-2"},
                 "x": 1000, "primary": False}
        placement = {"workspace": 0, "workspace_name": "Main", "monitor": 0,
                     "monitor_identity": monitor["identity"], "monitor_geometry": monitor,
                     "state": "normal", "geometry": frame, "geometry_relative": frame}
        saved = {"sessions": [], "terminals": [], "desktop": {"monitors": [monitor, other]},
                 "file_manager": {"windows": [{"_native_id": 41, "_lifecycle_id": "window-1",
                                                "locations": ["file:///fixture"], "active_tab": 0,
                                                "placement": placement}]}}
        original = copy.deepcopy(saved)
        live = copy.deepcopy(saved)
        item = live["file_manager"]["windows"][0]
        item["_native_id"] = 42
        item["placement"]["geometry"]["x"] += 1  # Shared relative rectangle changes too.
        shell = {"available": True, "enable_epoch": "fixture", "monitors": [monitor, other],
                 "workspaces": [{"index": 0, "name": "Main"}],
                 "windows": [{"id": 42, "pid": 100, "workspace": 0, "monitor": 0,
                              "state": "normal", "geometry": item["placement"]["geometry"]}]}
        matrix = witness.Matrix.__new__(witness.Matrix)
        matrix.capture_observations = matrix.capture_retries = 0
        matrix.record_capture_retries = False
        matrix.config = SimpleNamespace(workspaces={"main": SimpleNamespace(name="Main")})
        matrix.manifest = {"workspaces": {"main": {"window_kinds": {"nemo": 1}, "desktop_apps": {}, "sessions": 0}}}
        matrix.storage = SimpleNamespace(capture_lock=lambda **kwargs: nullcontext(), StateBusy=RuntimeError)
        matrix.session = lifecycle_session
        matrix.switch = workspace_switch
        matrix.restore = restore
        matrix.check_config = Mock()
        matrix.ledger = Mock(return_value={})
        matrix.validate_states = Mock(return_value=shell)
        matrix.read_archives = Mock(return_value={"main": saved})
        with patch.object(lifecycle_session, "capture_workspaces", return_value=({"Main": live}, {})):
            archives, actual, _, _ = matrix.observe({"main": "active"})
            self.assertEqual(actual["main"], live)
            self.assertEqual(archives["main"], original)
            self.assertEqual(saved, original)
            with self.assertRaisesRegex(witness.MatrixFailure, "archived content/placement changed"):
                matrix.check_archive(saved, live, "main")
            shell["windows"][0]["monitor"] = 1
            with self.assertRaisesRegex(witness.MatrixFailure, "content/placement ambiguous or missing"):
                matrix.observe({"main": "active"})


class BusyRetryTests(unittest.TestCase):
    def setUp(self):
        self.matrix = witness.Matrix.__new__(witness.Matrix)
        self.matrix.timeout = 3
        self.matrix.verify_unchanged = Mock()
        self.matrix.check_config = Mock()
        self.matrix.report = Mock(return_value=({}, {"main": {
            "observed": "active", "desired": "active", "phase": "idle"}}))
        self.arguments = (["profile", "b"], "profile", "a", "b", "matrix",
                          "a", MANIFEST["profiles"]["a"], {}, {}, {}, {"token": "old"})
        self.busy = subprocess.CompletedProcess([], 2, "", "Error: another workspace switch is running")
        self.success = subprocess.CompletedProcess([], 0, "{}", "")

    @patch.object(witness.subprocess, "run")
    def test_configuration_change_prevents_mutating_command(self, run):
        self.matrix.check_config.side_effect = witness.MatrixFailure("configuration changed")
        with self.assertRaises(witness.MatrixFailure):
            self.matrix.submit(*self.arguments)
        run.assert_not_called()

    @patch.object(witness, "event")
    @patch.object(witness.subprocess, "run")
    def test_busy_refusal_is_retried_only_after_unchanged_witness(self, run, event):
        run.side_effect = [self.busy, self.success]
        self.matrix.submit(*self.arguments)
        self.assertEqual(run.call_count, 2)
        self.matrix.verify_unchanged.assert_called_once_with(*self.arguments[5:])
        event.assert_called_once()

    @patch.object(witness, "event")
    @patch.object(witness.subprocess, "run")
    def test_partial_or_unverified_busy_has_no_retry(self, run, event):
        for rc, stderr in ((3, self.busy.stderr), (2, "login restore running"), (1, self.busy.stderr)):
            with self.subTest(returncode=rc, stderr=stderr):
                run.reset_mock()
                run.return_value = subprocess.CompletedProcess([], rc, "", stderr)
                with self.assertRaises(witness.MatrixFailure):
                    self.matrix.submit(*self.arguments)
                self.assertEqual(run.call_count, 1)
        self.matrix.verify_unchanged.assert_not_called()
        event.assert_not_called()

    @patch.object(witness, "event")
    @patch.object(witness.subprocess, "run")
    def test_changed_witness_during_busy_refusal_prevents_any_retry(self, run, event):
        run.return_value = self.busy
        self.matrix.verify_unchanged.side_effect = witness.MatrixFailure("native window changed")
        with self.assertRaises(witness.MatrixFailure):
            self.matrix.submit(*self.arguments)
        self.assertEqual(run.call_count, 1)
        event.assert_not_called()

    @patch.object(witness, "event")
    @patch.object(witness.subprocess, "run")
    def test_repeated_busy_refusals_are_bounded(self, run, event):
        run.return_value = self.busy
        with self.assertRaises(witness.MatrixFailure):
            self.matrix.submit(*self.arguments)
        self.assertEqual(run.call_count, witness.BUSY_RETRIES + 1)
        self.assertEqual(self.matrix.verify_unchanged.call_count, witness.BUSY_RETRIES)


if __name__ == "__main__":
    unittest.main()
