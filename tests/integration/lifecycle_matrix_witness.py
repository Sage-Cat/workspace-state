#!/usr/bin/env python3
"""Guest-side witness for the opt-in disposable VM lifecycle matrix."""

import argparse
from collections import Counter
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import uuid

STATES = ("active", "background", "parked")
BUSY_RETRIES = 2
CAPTURE_RETRIES = 2
CAPTURE_RETRY_REASONS = ("capture-lock-busy", "provider-busy", "provider-inventory-changed")
MONITOR_FIELDS = ("connector", "x", "y", "width", "height", "scale", "primary")


class MatrixFailure(RuntimeError):
    """A failed matrix assertion, with a diagnostic that excludes recipe contents."""


def require(condition, detail):
    if not condition:
        raise MatrixFailure(detail)


def route(values, start):
    """One continuous Eulerian circuit through all ordered pairs, including loops."""
    require(start in values and len(values) == len(set(values)), "invalid matrix vertices")
    edges = {value: list(values) for value in values}
    stack, circuit = [start], []
    while stack:
        if edges[stack[-1]]:
            stack.append(edges[stack[-1]].pop(0))
        else:
            circuit.append(stack.pop())
    path = list(reversed(circuit))
    return list(zip(path, path[1:]))


def busy_refusal(returncode, stderr):
    return returncode == 2 and "another workspace switch is running" in stderr.lower()


def capture_retry_reasons(errors):
    """Classify known transient capture diagnostics without exposing content."""
    reasons = set()
    for detail in errors.values():
        detail = detail.lower()
        if "nemo window identification is busy" in detail:
            reasons.add("provider-busy")
        elif ("vs code windows changed while capturing" in detail or
              "workspace windows or topology changed during capture" in detail):
            reasons.add("provider-inventory-changed")
        else:
            return []
    return sorted(reasons)


def event(kind, **details):
    print(json.dumps({"event": kind, **details}, sort_keys=True), flush=True)


def guest_guard(args, *, require_graphical=True):
    require(os.getuid() != 0 and pwd.getpwuid(os.getuid()).pw_name == args.expect_user
            and socket.gethostname() == args.expect_hostname, "wrong guest identity")
    virt = subprocess.run(["systemd-detect-virt", "--vm"], capture_output=True,
                          text=True, timeout=5)
    require(virt.returncode == 0 and virt.stdout.strip() in {"kvm", "qemu"},
            "target is not the expected kind of disposable VM")
    executable = shutil.which("wsctl")
    require(executable, "wsctl unavailable")
    installed = Path(executable).resolve()
    release = next((part for part in installed.parts if part.startswith("r-") and
                    len(part) == 26 and all(char in "0123456789abcdef" for char in part[2:])), None)
    require(not args.expected_release or release == args.expected_release,
            "unexpected installed wsctl release")
    require(release is not None, "wsctl is not an immutable release")
    if not require_graphical:
        return release
    # Installed paths do not establish the revision of the running graphical
    # session. Reuse the desktop deployment diagnostics' read-only GetState
    # probes and require the loaded components to agree exactly.
    from workspace_state.deployment import _runtime_state
    for name in ("GnomeWinCtl1", "LoginHud"):
        state = _runtime_state({"destination": "org.gnome.Shell", "path": f"/org/sagecat/{name}",
                                "interface": f"org.sagecat.{name}"})
        require(state.get("build", {}).get("revision") == release,
                f"running {name} revision differs from installed wsctl")
        if name == "GnomeWinCtl1":
            require(bool(state.get("enable_epoch")), "native compositor epoch unavailable")
    return release


def validate_config(config, manifest):
    require(config.enabled and config.compact_workspaces,
            "fixture requires enabled compact lifecycle")
    require(set(config.workspaces) == set(manifest["workspaces"]) and
            config.profiles == manifest["profiles"], "fixture workspace/profile configuration changed")
    for key, expected in manifest["workspaces"].items():
        require(config.workspaces[key].name == expected["name"], f"{key}: workspace name changed")
        runtime = {app.id for app in config.applications.values() if app.workspace == key}
        require(runtime == set(expected["runtime_ids"]), f"{key}: managed applications changed")


def verified_profile_receipt(profiles, receipt):
    """The last verified named application may disambiguate identical mappings."""
    identifier = receipt.get("id")
    token = receipt.get("token")
    if (not isinstance(identifier, str) or identifier not in profiles or not isinstance(token, str)
            or type(receipt.get("version")) is not int or receipt["version"] != 1
            or set(receipt) != {"version", "id", "token", "targets", "outcomes"}):
        return None
    try:
        if uuid.UUID(token).hex != token:
            return None
    except ValueError:
        return None
    targets = profiles[identifier]
    outcomes = {key: {"state": "verified", "desired": state} for key, state in targets.items()}
    return identifier if receipt["targets"] == targets and receipt["outcomes"] == outcomes else None


def cgroup_observation(group, cgroups=Path("/sys/fs/cgroup")):
    """Read kernel population and memory directly, apart from controller receipts."""
    require(isinstance(group, str) and group.startswith("/") and not group.startswith("//")
            and str(Path(group)) == group and ".." not in Path(group).parts,
            "invalid owned cgroup path")
    directory = cgroups / group.lstrip("/")
    require(cgroups.is_dir() and directory.resolve().is_relative_to(cgroups.resolve()),
            "owned cgroup hierarchy unavailable")
    try:
        events = dict(line.split(maxsplit=1) for line in (directory / "cgroup.events").read_text().splitlines())
    except FileNotFoundError:
        require(not directory.exists(), "owned cgroup population unavailable")
        return False, 0
    require(events.get("populated") in {"0", "1"}, "owned cgroup population unavailable")
    try:
        memory = int((directory / "memory.current").read_text())
    except (OSError, ValueError):
        memory = None
    return events["populated"] == "1", memory


def member_still_running(pid, started, proc=Path("/proc")):
    """Check only an exact, recorded same-boot PID/start identity."""
    try:
        fields = (proc / pid / "stat").read_text().rsplit(") ", 1)[1].split()
    except FileNotFoundError:
        return False
    return int(fields[19]) == started and fields[0] != "Z"


def recipe_inventory(snapshot, recipes):
    windows = list(recipes(snapshot))
    return {
        "window_kinds": dict(Counter(key[0] for _, key, _ in windows)),
        "desktop_apps": dict(Counter(key[1] for _, key, _ in windows if key[0] == "desktop app")),
        "sessions": len(snapshot["sessions"]),
    }


def validate_inventory(snapshot, expected, recipes, key):
    actual = recipe_inventory(snapshot, recipes)
    require(all(actual[field] == expected[field] for field in actual),
            f"{key}: exact fixture recipe inventory differs")
    return sum(actual["window_kinds"].values())


class Matrix:
    def __init__(self, manifest, timeout, *, release=None, record_capture_retries=False):
        from workspace_state import (desktop, lifecycle_force, lifecycle_session, lifecycle_store,
                                     restore, storage, workspace_switch)
        self.desktop = desktop
        self.force = lifecycle_force
        self.session = lifecycle_session
        self.restore = restore
        self.storage = storage
        self.switch = workspace_switch
        self.config_path = lifecycle_store.config_path()
        self.config_digest = hashlib.sha256(self.config_path.read_bytes()).digest()
        self.config = lifecycle_store.load_config()
        self.check_config()
        self.store = lifecycle_store.Store()
        self.manifest = manifest
        self.direct_workspace = manifest["direct_workspace"]
        self.timeout = timeout
        self.expected_release = release
        self.boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.epoch = None
        self.native_revision = None
        self.archives = None
        self.unsupported_priorities = set()
        self.resource_observations = Counter()
        self.running_memory_max = 0
        self.parked_memory_max = 0
        self.record_capture_retries = record_capture_retries
        self.capture_retries = 0
        self.capture_observations = 0
        validate_config(self.config, manifest)

    def report(self):
        proc = subprocess.run(["wsctl", "lifecycle", "list", "--json"],
                              capture_output=True, text=True, timeout=15)
        require(proc.returncode == 0, "lifecycle list failed")
        result = json.loads(proc.stdout)
        require(result.get("enabled") is True and result.get("compact_workspaces") is True
                and "current_profile" in result, "unexpected lifecycle list protocol")
        rows = {row["id"]: row for row in result["workspaces"]}
        require(len(rows) == len(result["workspaces"]), "duplicate lifecycle workspace ID")
        return result, rows

    def settle(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            result, rows = self.report()
            if not result["busy"]:
                return result, rows
            time.sleep(0.5)
        raise MatrixFailure("lifecycle controller did not become idle")

    def recipe_for(self, workspace):
        return self.store.recipe(workspace, self.store.read(workspace))

    def ledger(self):
        path = self.store.root / "profile.json"
        return json.loads(path.read_text()) if path.is_file() else {}

    def state_targets(self):
        result, rows = self.settle()
        return result["current_profile"], {key: row["desired"] for key, row in rows.items()}

    def check_config(self):
        require(hashlib.sha256(self.config_path.read_bytes()).digest() == self.config_digest,
                "lifecycle configuration changed during test")

    def check_monitors(self, shell):
        expected = self.manifest.get("monitors")
        if expected is not None:
            actual = [{key: row[key] for key in MONITOR_FIELDS} for row in shell["monitors"]]
            require(sorted(actual, key=lambda row: row["connector"]) ==
                    sorted(expected, key=lambda row: row["connector"]),
                    "physical monitor topology differs from the fixture")

    def validate_states(self, targets, *, profile=None):
        self.check_config()
        require(Path("/proc/sys/kernel/random/boot_id").read_text().strip() == self.boot,
                "guest boot changed during test")
        result, rows = self.settle()
        require(set(rows) == set(targets) == set(self.config.workspaces),
                "workspace membership changed")
        matches = [name for name, mapping in self.config.profiles.items() if mapping == targets]
        # The profile command must confirm the applied name even if there are
        # other profiles with identical mappings. Individual changes may make
        # the configuration match no named profile at all.
        if profile is not None:
            require(result["current_profile"] == profile, "requested profile was not confirmed")
        elif len(matches) <= 1:
            require(result["current_profile"] == (matches[0] if matches else None),
                    "current profile disagrees with exact workspace states")
        else:
            receipt_profile = verified_profile_receipt(self.config.profiles, self.ledger())
            expected = receipt_profile if receipt_profile in matches else None
            require(result["current_profile"] == expected, "duplicate profile identity disagrees with verified ledger")

        shell = self.desktop.capture_shell()
        self.check_monitors(shell)
        require(shell.get("available") and shell.get("enable_epoch") and
                shell.get("dynamic_workspaces") is False, "native workspace state unavailable")
        if self.epoch is not None:
            require(shell["enable_epoch"] == self.epoch, "compositor epoch changed")
            require(shell.get("build", {}).get("revision") == self.native_revision,
                    "running native revision changed")
        expected_slots = [workspace.name for workspace in self.config.workspaces.values()
                          if targets[workspace.id] != "parked"]
        require([row["name"] for row in shell["workspaces"]] == expected_slots,
                "native workspace order or membership differs")

        for key, target in targets.items():
            row = rows[key]
            expected = self.manifest["workspaces"][key]
            require((row["desired"], row["observed"], row["phase"]) == (target, target, "idle"),
                    f"{key}: desired/observed/phase differs ({row['desired']}/{row['observed']}/{row['phase']})")
            count = 0 if target == "parked" else sum(expected["window_kinds"].values())
            require(row["windows"] == count and row.get("checkpoint"),
                    f"{key}: live count or checkpoint differs")
            runtime = {unit["id"]: unit for unit in row["runtime"]}
            require(set(runtime) == set(expected["runtime_ids"]), f"{key}: runtime inventory differs")
            for unit in runtime.values():
                state = "stopped" if target == "parked" else "running"
                require(unit["state"] == state and unit["measured"].get("populated") is (target != "parked"),
                        f"{key}: cgroup state or population differs")
            self.check_resources(key, target, runtime)
            if runtime and target != "parked":
                self.check_priorities(key, row, target)
        return shell

    def check_resources(self, key, target, runtime):
        state = self.store.read(self.config.workspaces[key])
        for identifier, receipt in state["runtime"].items():
            require(identifier in runtime, f"{key}: owned cgroup receipt missing from list")
            if receipt.get("boot_id") != self.boot:
                require(target == "parked", f"{key}: running owned unit has old boot identity")
                self.resource_observations["earlier_boot_units"] += 1
                continue
            population, memory = cgroup_observation(receipt["control_group"])
            require(population is (target != "parked"), f"{key}: kernel cgroup population differs")
            self.resource_observations["running_units" if population else "empty_parked_units"] += 1
            if memory is not None:
                self.resource_observations["memory_samples"] += 1
                if population:
                    self.running_memory_max = max(self.running_memory_max, memory)
                else:
                    self.parked_memory_max = max(self.parked_memory_max, memory)
        if target != "parked":
            return
        for receipt in state["receipts"].values():
            scope = self.force.receipt_scope(receipt)
            if scope is None:
                continue
            require(receipt.get("state") == "verified", f"{key}: unverified graphical scope close receipt")
            if scope["boot_id"] != self.boot:
                self.resource_observations["earlier_boot_graphical_scopes"] += 1
                continue
            population, _ = cgroup_observation(scope["group"])
            require(not population, f"{key}: closed graphical scope still populated")
            for pid, identity in scope.get("members", {}).items():
                require(not member_still_running(pid, identity["started"]),
                        f"{key}: recorded graphical scope member still running")
            self.resource_observations["empty_graphical_scopes"] += 1

    def resource_evidence(self):
        return {"observations": dict(self.resource_observations),
                "max_running_owned_cgroup_memory_bytes": self.running_memory_max,
                "max_empty_owned_cgroup_memory_bytes": self.parked_memory_max,
                "unattributed_processes": "not measured"}

    def check_priorities(self, key, row, state):
        workspace = self.config.workspaces[key]
        priority = row.get("priority") or {}
        if priority.get("cpu") != "verified":
            self.unsupported_priorities.add("cpu")
            return
        expected_weight = workspace.background_cpu_weight if state == "background" else workspace.active_cpu_weight
        for receipt in self.store.read(workspace)["runtime"].values():
            group = Path("/sys/fs/cgroup") / receipt["control_group"].lstrip("/")
            require(group.resolve().is_relative_to(Path("/sys/fs/cgroup")),
                    f"{key}: invalid cgroup path")
            weight = group.parent / "cpu.weight"
            require(weight.read_text().strip() == str(expected_weight), f"{key}: CPU weight differs")
        if workspace.active_io_weight is not None or workspace.background_io_weight is not None:
            if priority.get("io") != "verified":
                self.unsupported_priorities.add("io")
            else:
                expected_io = workspace.background_io_weight if state == "background" else workspace.active_io_weight
                for receipt in self.store.read(workspace)["runtime"].values():
                    group = Path("/sys/fs/cgroup") / receipt["control_group"].lstrip("/")
                    value = (group.parent / "io.weight").read_text().strip().splitlines()
                    require(f"default {expected_io}" in value or str(expected_io) in value,
                            f"{key}: I/O weight differs")

    def native_witnesses(self, shell, name):
        indices = {row["index"]: row["name"] for row in shell["workspaces"]}
        return sorted([row["id"], row["pid"], row["monitor"], row.get("state"),
                       [(row.get("geometry") or {}).get(field)
                        for field in ("x", "y", "width", "height")]]
                      for row in shell["windows"] if indices.get(row["workspace"]) == name
                      and row.get("sticky") is not True)

    def check_tmux(self, expected, actual, key):
        previous = {item["name"]: item for item in expected["sessions"]}
        current = {item["name"]: item for item in actual["sessions"]}
        require(set(previous) == set(current), f"{key}: tmux session inventory changed")
        for identifier, saved in previous.items():
            observed = current[identifier]
            require(self.restore._session_fingerprint(saved) == self.restore._session_fingerprint(observed),
                    f"{key}: tmux layout/content changed")
            if saved.get("tmux_identity"):
                require(saved["tmux_identity"] == observed.get("tmux_identity"),
                        f"{key}: tmux process identity changed")

    def check_live(self, expected, actual, shell, key, *, retained):
        name = self.config.workspaces[key].name
        targets = self.session._targets(expected, name, shell)
        candidates = list(self.switch._window_recipes(actual))
        require(len(targets) == len(candidates), f"{key}: native recipe count changed")
        claimed = set()
        for saved, identity, placement in targets:
            matched = []
            for observed, observed_key, _ in candidates:
                native = observed["_native_id"]
                if (native in claimed or (retained and native != saved["_native_id"])
                        or not self.session._matches(saved, identity, observed, observed_key)):
                    continue
                try:
                    self.session._verify_item(expected, actual, shell, saved, identity, placement, observed)
                except (RuntimeError, ValueError):
                    continue
                matched.append(native)
            require(len(matched) == 1, f"{key}: {identity[0]} content/placement ambiguous or missing")
            claimed.add(matched[0])
        self.check_tmux(expected, actual, key)
        return len(claimed)

    def check_archive(self, expected, actual, key):
        original = list(self.switch._window_recipes(expected))
        archived = list(self.switch._window_recipes(actual))
        require(len(original) == len(archived), f"{key}: archive count changed")
        used = set()
        for saved, identity, placement in original:
            found = [index for index, (item, observed_key, observed) in enumerate(archived)
                     if index not in used and self.session._matches(saved, identity, item, observed_key)
                     and all(placement.get(field) == observed.get(field) for field in
                             ("workspace_name", "monitor_identity", "geometry_relative", "state"))]
            require(len(found) == 1, f"{key}: {identity[0]} archived content/placement changed or ambiguous")
            used.add(found[0])
        self.check_tmux(expected, actual, key)
        return len(archived)

    def read_archives(self):
        archives = {key: self.recipe_for(workspace) for key, workspace in self.config.workspaces.items()}
        for key, recipe in archives.items():
            validate_inventory(recipe, self.manifest["workspaces"][key], self.switch._window_recipes, key)
            if self.archives is not None:
                self.check_archive(self.archives[key], recipe, key)
        return archives

    def check_capture_retry(self, archives, native, ledger, targets, active, shell, *, profile):
        fresh_shell = self.validate_states(targets, profile=profile)
        require(fresh_shell["enable_epoch"] == shell["enable_epoch"] and self.ledger() == ledger,
                "capture retry changed compositor or named profile receipt")
        require({key: self.native_witnesses(fresh_shell, name) for key, name in active.items()} == native,
                "capture retry changed native identities or frames")
        fresh_archives = self.read_archives()
        for key, saved in archives.items():
            current = fresh_archives[key]
            self.check_archive(saved, current, key)
            # _recipe compares exact native-ID/content and tmux identities.
            # Occurrence IDs must also remain bound to the same native IDs.
            occurrences = lambda snapshot: {item["_native_id"]: item["_lifecycle_id"]
                                            for item, _, _ in self.switch._window_recipes(snapshot)}
            require(self.switch._recipe(saved) == self.switch._recipe(current) and
                    occurrences(saved) == occurrences(current),
                    f"{key}: archive identities changed during capture retry")

    def observe(self, targets, *, profile=None):
        self.capture_observations += 1
        shell = self.validate_states(targets, profile=profile)
        archives = self.read_archives()
        active = {key: workspace.name for key, workspace in self.config.workspaces.items()
                  if targets[key] != "parked"}
        native_before = {key: self.native_witnesses(shell, name) for key, name in active.items()}
        ledger = self.ledger()
        for attempt in range(CAPTURE_RETRIES + 1):
            self.check_config()
            try:
                # Providers temporarily mark live windows. Share the real
                # checkpoint lock, but never call settle with it held: the
                # checkpoint takes the switch lock before the capture lock.
                with self.storage.capture_lock(timeout=3):
                    captures, errors = self.session.capture_workspaces(active.values())
            except self.storage.StateBusy:
                reasons = ["capture-lock-busy"]
            else:
                if not errors and set(captures) == set(active.values()):
                    break
                reasons = capture_retry_reasons(errors)
                require(reasons and set(captures).isdisjoint(errors) and
                        set(captures) | set(errors) == set(active.values()),
                        "native provider capture failed")
            require(attempt < CAPTURE_RETRIES, "native provider capture retry limit exceeded")
            self.check_capture_retry(archives, native_before, ledger, targets, active, shell, profile=profile)
            self.capture_retries += 1
            if self.record_capture_retries:
                event("capture-retry", observation=self.capture_observations, attempt=attempt + 1,
                      reasons=reasons)
        shell_after = self.validate_states(targets, profile=profile)
        require(shell["enable_epoch"] == shell_after["enable_epoch"], "compositor changed during capture")
        live = {key: captures[name] for key, name in active.items()}
        native = {key: self.native_witnesses(shell_after, name) for key, name in active.items()}
        require(native == native_before and self.ledger() == ledger,
                "native identities, frames or named profile receipt changed during capture")
        for key, snapshot in live.items():
            validate_inventory(snapshot, self.manifest["workspaces"][key], self.switch._window_recipes, key)
            require(set(self.switch._native_ids(snapshot)) == {row[0] for row in native[key]},
                    f"{key}: native window changed during capture")
            self.check_live(archives[key], snapshot, shell_after, key, retained=False)
        return archives, live, native, shell_after

    def preflight(self, initial_profile):
        current_profile, targets = self.state_targets()
        require(current_profile in self.config.profiles, "start from a verified named profile")
        require(not initial_profile or current_profile == initial_profile, "unexpected starting profile")
        archives, live, _, shell = self.observe(targets, profile=current_profile)
        self.epoch = shell["enable_epoch"]
        self.native_revision = shell.get("build", {}).get("revision")
        require(self.native_revision and (not self.expected_release or self.native_revision == self.expected_release),
                "running native revision unavailable or changed after guest identity check")
        self.archives = archives
        # The archived recipe and live provider captures are separate evidence;
        # check actual native placement here too, before any lifecycle action.
        for key, snapshot in live.items():
            expected = archives[key]
            self.check_live(expected, snapshot, shell, key, retained=False)
        event("preflight", profile=current_profile, saved=sum(len(list(self.switch._window_recipes(value)))
               for value in archives.values()), live=sum(len(list(self.switch._window_recipes(value)))
               for value in live.values()), profiles=list(self.config.profiles), states=targets,
               winctl_revision=self.native_revision,
               last_verified_profile=verified_profile_receipt(self.config.profiles, self.ledger()))
        return current_profile

    def transition(self, mode, source, target, *, purpose="matrix"):
        current, previous = self.state_targets()
        if mode == "profile":
            require(current == source and previous == self.config.profiles[source], "unexpected source profile")
            desired = self.config.profiles[target]
        elif mode == "direct":
            identifier = self.direct_workspace
            require(previous[identifier] == source, "unexpected source workspace state")
            desired = {**previous, identifier: target}
        else:
            # The fixture can finish a direct matrix in a custom state. An
            # explicit final named profile restores the requested desktop.
            desired = self.config.profiles[target]
        archives, live, native, _ = self.observe(previous, profile=source if mode == "profile" else None)
        ledger = self.ledger()
        direct_fields = {"workspace": self.direct_workspace} if mode == "direct" else {}
        event("edge-start", mode=mode, source=source, target=target, purpose=purpose, **direct_fields)
        command = (["set", self.direct_workspace, target] if mode == "direct"
                   else ["profile", target])
        self.submit(command, mode, source, target, purpose, current, previous, archives, live, native, ledger)
        result = self.verify_transition(previous, desired, archives, live, native, ledger,
                                        profile=target if mode != "direct" else None)
        event("edge-pass", mode=mode, source=source, target=target, purpose=purpose, **direct_fields, **result)

    def verify_unchanged(self, profile, previous, archives, live, native, ledger):
        current, states = self.state_targets()
        require(current == profile and states == previous and self.ledger() == ledger,
                "busy refusal changed the original profile, states or ledger")
        current_archives, actual, fresh_native, shell = self.observe(previous, profile=profile)
        require(fresh_native == native, "busy refusal changed native window identities or frames")
        for key in archives:
            self.check_archive(archives[key], current_archives[key], key)
        for key in live:
            self.check_live(live[key], actual[key], shell, key, retained=True)

    def submit(self, command, mode, source, target, purpose, profile, previous, archives, live, native, ledger):
        for attempt in range(BUSY_RETRIES + 1):
            self.check_config()
            proc = subprocess.run(["wsctl", "lifecycle", *command],
                                  capture_output=True, text=True, timeout=self.timeout)
            if proc.returncode == 0:
                return
            if busy_refusal(proc.returncode, proc.stderr) and attempt < BUSY_RETRIES:
                # The normal checkpoint timer can briefly own the switch
                # lock. A verified refusal and complete unchanged witness
                # make a bounded retry safe; a partial effect never does.
                self.verify_unchanged(profile, previous, archives, live, native, ledger)
                fields = {"workspace": self.direct_workspace} if mode == "direct" else {}
                event("edge-retry", mode=mode, source=source, target=target, purpose=purpose,
                      attempt=attempt + 1, **fields)
                continue
            _, rows = self.report()
            partial = sorted(key for key, row in rows.items() if row["observed"] != row["desired"]
                             or row["phase"] != "idle")
            raise MatrixFailure(f"lifecycle command exited {proc.returncode}; unsettled workspaces: {','.join(partial)}")

    def verify_transition(self, previous, desired, archives, live, native, ledger, *, profile=None):
        current_archives, actual, fresh_native, shell = self.observe(desired, profile=profile)
        retained = restored = saved_total = 0
        for key in self.config.workspaces:
            expected = live.get(key, archives[key])
            if desired[key] != "parked":
                same = previous[key] != "parked"
                count = self.check_live(expected, actual[key], shell, key, retained=same)
                if same:
                    require(fresh_native[key] == native[key], f"{key}: retained native identities or frames changed")
                    retained += count
                else:
                    restored += count
            self.check_archive(expected, current_archives[key], key)
            saved_total += len(list(self.switch._window_recipes(current_archives[key])))
        if profile is not None:
            receipt = self.ledger()
            require(verified_profile_receipt(self.config.profiles, receipt) == profile and
                    receipt["token"] != ledger.get("token") and receipt.get("targets") == desired,
                    "current profile ledger was not completely verified")
        else:
            require(self.ledger() == ledger, "individual state transition changed the named profile receipt")
        self.validate_states(desired, profile=profile)
        return {"retained": retained, "restored": restored, "saved": saved_total}

    def concurrent(self):
        source, previous = self.state_targets()
        require(source in self.config.profiles, "concurrency fixture requires a named profile")
        target = max(self.config.profiles, key=lambda profile: sum(
            previous[key] != self.config.profiles[profile][key] for key in previous))
        desired = self.config.profiles[target]
        require(desired != previous, "concurrency fixture requires a nontrivial transition")
        archives, live, native, _ = self.observe(previous, profile=source)
        ledger = self.ledger()
        command = ["wsctl", "lifecycle", "profile", target]
        event("concurrent-start", source=source, target=target)
        for attempt in range(BUSY_RETRIES + 1):
            retry = False
            with tempfile.TemporaryFile(mode="w+t") as diagnostics:
                self.check_config()
                first = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=diagnostics)
                try:
                    deadline = time.monotonic() + min(20, self.timeout)
                    while time.monotonic() < deadline and first.poll() is None:
                        receipt = self.ledger()
                        if (self.switch._busy() and receipt.get("id") == target
                                and receipt.get("token") and receipt.get("token") != ledger.get("token")):
                            break
                        time.sleep(0.05)
                    else:
                        if first.poll() is not None:
                            diagnostics.seek(0)
                            if busy_refusal(first.returncode, diagnostics.read()) and attempt < BUSY_RETRIES:
                                retry = True
                            else:
                                raise MatrixFailure("first concurrent operation ended before lock contention")
                        else:
                            raise MatrixFailure("could not observe the accepted concurrent operation holding its lock")
                    if not retry:
                        self.check_config()
                        second = subprocess.run(command, text=True, capture_output=True, timeout=self.timeout)
                        require(busy_refusal(second.returncode, second.stderr),
                                "second concurrent request was not explicitly refused as busy")
                        require(first.wait(timeout=self.timeout) == 0, "accepted concurrent operation failed")
                finally:
                    # Let an already accepted request settle if the experiment
                    # failed; do not force-close any fixture applications.
                    if first.poll() is None:
                        first.wait(timeout=self.timeout)
            if not retry:
                break
            self.verify_unchanged(source, previous, archives, live, native, ledger)
            event("concurrent-retry", source=source, target=target, attempt=attempt + 1)
        result = self.verify_transition(previous, desired, archives, live, native, ledger, profile=target)
        event("concurrent-pass", source=source, target=target, accepted=1, busy_refused=1, **result)
        self.transition("profile", target, source, purpose="restore")


def execute(args, manifest):
    release = guest_guard(args)
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    require(runtime.stat().st_uid == os.getuid(), "invalid guest runtime directory")
    lock = os.open(runtime / "workspace-lifecycle-matrix.lock",
                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(lock)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "invalid integration lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise MatrixFailure("another lifecycle matrix is running") from error

        matrix = Matrix(manifest, args.command_timeout, release=release, record_capture_retries=True)
        initial = matrix.preflight(args.start_profile)
        final = args.final_profile or initial
        require(final in matrix.config.profiles, "unknown final profile")
        if args.all_direct_workspaces:
            require(sum(state != "parked" for state in matrix.config.profiles[initial].values()) >= 2,
                    "extended direct matrix requires a starting profile with two visible workspaces")
        selected_workspace = args.direct_workspace or manifest["direct_workspace"]
        require(selected_workspace in matrix.config.workspaces, "unknown direct-test workspace")
        if args.mode in {"all", "direct"} and not args.all_direct_workspaces and (not args.edge or args.edge[1] == "parked"):
            initial_targets = matrix.config.profiles[initial]
            require(any(state != "parked" for key, state in initial_targets.items() if key != selected_workspace),
                    "direct matrix cannot park the sole visible workspace")
        if args.mode == "preflight":
            event("complete", profile=initial, release=release, profile_edges=0, direct_edges=0, concurrent_cases=0,
                  capture_retries=matrix.capture_retries,
                  unsupported_priorities=sorted(matrix.unsupported_priorities),
                  resources=matrix.resource_evidence())
            return
        profile_pairs = []
        direct_pairs = []
        if args.mode in {"all", "profile"}:
            profile_pairs = [tuple(args.edge)] if args.edge else route(list(matrix.config.profiles), initial)
            for source, target in profile_pairs:
                matrix.transition("profile", source, target)
        if args.mode in {"all", "direct"}:
            identifiers = list(manifest["workspaces"]) if args.all_direct_workspaces else [selected_workspace]
            for identifier in identifiers:
                matrix.direct_workspace = identifier
                _, states = matrix.state_targets()
                pairs = [tuple(args.edge)] if args.edge else route(STATES, states[identifier])
                for source, target in pairs:
                    matrix.transition("direct", source, target)
                direct_pairs.extend((identifier, source, target) for source, target in pairs)
        current, _ = matrix.state_targets()
        if current != final:
            matrix.transition("final", current, final, purpose="restore")
        matrix.validate_states(matrix.config.profiles[final], profile=final)
        concurrency = args.mode in {"all", "concurrency"}
        if concurrency:
            matrix.concurrent()
            matrix.validate_states(matrix.config.profiles[final], profile=final)
        event("complete", profile=final, release=release, profile_edges=len(profile_pairs),
              direct_edges=len(direct_pairs), concurrent_cases=int(concurrency), unsupported_priorities=sorted(matrix.unsupported_priorities),
              capture_retries=matrix.capture_retries, resources=matrix.resource_evidence())
    finally:
        os.close(lock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-hostname", required=True)
    parser.add_argument("--expect-user", required=True)
    parser.add_argument("--expected-release")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--mode", choices=("preflight", "profile", "direct", "concurrency", "all"), required=True)
    parser.add_argument("--edge", nargs=2)
    parser.add_argument("--all-direct-workspaces", action="store_true")
    parser.add_argument("--direct-workspace")
    parser.add_argument("--start-profile")
    parser.add_argument("--final-profile")
    parser.add_argument("--command-timeout", type=int, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        execute(args, json.loads(args.manifest))
    except MatrixFailure as error:
        event("failed", reason=str(error))
        return 1
    except subprocess.TimeoutExpired:
        event("failed", reason="guest command timed out")
        return 1
    except Exception as error:
        # Provider exceptions can contain browser paths and other checkpoint
        # contents. Evidence stays restricted to their type and failing edge.
        event("failed", reason=f"unexpected guest exception: {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
