"""Guest-side integration checks for a manually closed synthetic Nemo window.

This module is loaded alongside the shared lifecycle matrix witness inside
the explicitly selected disposable guest. Only an exact native file manager
window whose complete location list is inside the supplied fixture directory
may be closed.
"""
import argparse
import copy
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit


def safe_location(uri, fixture):
    parsed = urlsplit(uri)
    if parsed.scheme != "file" or parsed.netloc or parsed.query or parsed.fragment:
        return False
    path = Path(unquote(parsed.path))
    return path.is_absolute() and path.resolve(strict=True).is_relative_to(fixture)


def run_command(matrix, *args, expected=0):
    matrix.settle()
    matrix.check_config()
    proc = subprocess.run(["wsctl", "lifecycle", *args], capture_output=True, text=True,
                          timeout=matrix.timeout)
    require(proc.returncode == expected, f"lifecycle {args[0]} returned {proc.returncode}, expected {expected}")
    return json.loads(proc.stdout)


def drift_state(matrix, desired, workspace_id, checkpoint, initial_archives, initial_profile):
    """Validate every slot and resource with exactly one deliberate live omission."""
    result, rows = matrix.settle()
    require(result["current_profile"] == initial_profile and set(rows) == set(desired),
            "unexpected authoritative profile after manual close")
    shell = matrix.desktop.capture_shell()
    matrix.check_monitors(shell)
    require(shell["enable_epoch"] == matrix.epoch, "compositor epoch changed")
    slots = [workspace.name for key, workspace in matrix.config.workspaces.items() if desired[key] != "parked"]
    require([row["name"] for row in shell["workspaces"]] == slots, "native workspace order or membership changed")
    for key, target in desired.items():
        row = rows[key]
        count = sum(matrix.manifest["workspaces"][key]["window_kinds"].values()) if target != "parked" else 0
        count -= int(key == workspace_id)
        require((row["desired"], row["observed"], row["phase"], row["windows"]) == (target, target, "idle", count),
                f"{key}: unexpected lifecycle state/window count after manual close")
        expected_runtime = set(matrix.manifest["workspaces"][key]["runtime_ids"])
        require({unit["id"] for unit in row["runtime"]} == expected_runtime, f"{key}: runtime inventory changed")
        for unit in row["runtime"]:
            require(unit["state"] == ("stopped" if target == "parked" else "running")
                    and unit["measured"].get("populated") is (target != "parked"),
                    f"{key}: runtime state or cgroup differs")
        archive = matrix.recipe_for(matrix.config.workspaces[key])
        matrix.check_archive(initial_archives[key], archive, key)
    require(matrix.store.read(matrix.config.workspaces[workspace_id])["checkpoint"] == checkpoint,
            "last-good checkpoint was overwritten")
    names = [matrix.config.workspaces[key].name for key, state in desired.items() if state != "parked"]
    try:
        # The periodic checkpoint and this independent provider capture both
        # mark live windows. Settle outside the shared capture lock.
        with matrix.storage.capture_lock(timeout=15):
            captures, errors = matrix.session.capture_workspaces(names)
    except matrix.storage.StateBusy as error:
        raise MatrixFailure("native capture lock busy after manual close") from error
    require(not errors and set(captures) == set(names), "native capture after manual close failed")
    fresh = matrix.desktop.capture_shell()
    require(fresh["enable_epoch"] == matrix.epoch, "compositor epoch changed during capture")
    require(matrix.store.read(matrix.config.workspaces[workspace_id])["checkpoint"] == checkpoint,
            "last-good checkpoint was overwritten during capture")
    native = {}
    live = {}
    for key, target in desired.items():
        if target == "parked":
            continue
        name = matrix.config.workspaces[key].name
        snapshot = captures[name]
        witnesses = matrix.native_witnesses(fresh, name)
        require(set(matrix.switch._native_ids(snapshot)) == {row[0] for row in witnesses},
                f"{key}: native window changed during capture")
        native[key] = witnesses
        live[key] = snapshot
    return fresh, live, native


def assert_live_transition(matrix, previous, desired, expected_live, initial_archives,
                           previous_native, fresh, live, native):
    """Check common native identities and restored content across a profile change."""
    for key, target in desired.items():
        if target == "parked":
            continue
        unchanged = previous[key] != "parked"
        expected = expected_live[key] if unchanged else initial_archives[key]
        matrix.check_live(expected, live[key], fresh, key, retained=unchanged)
        if unchanged:
            require(native[key] == previous_native[key], f"{key}: a shared live window changed identity or frame")


def execute_drift(args, manifest):
    release = guest_guard(args)
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    require(runtime.stat().st_uid == os.getuid(), "invalid guest runtime directory")
    lock = os.open(runtime / "workspace-lifecycle-matrix.lock",
                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(lock)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "invalid integration lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        matrix = Matrix(manifest, args.command_timeout, release=release)
        initial = matrix.preflight(args.start_profile)
        current = initial
        previous = dict(manifest["profiles"][initial])
        key = args.drift_workspace
        require(previous[key] != "parked", "fixture Nemo workspace is parked")
        candidates = [profile for profile, targets in manifest["profiles"].items()
                      if profile != initial and targets[key] == previous[key]]
        target = args.target_profile or next(iter(candidates), None)
        require(target in candidates, "target must retain the fixture workspace in its current state")
        require(manifest["workspaces"][key]["window_kinds"].get("nemo") == 1,
                "fixture manifest must identify exactly one Nemo window in the selected workspace")
        fixture = (Path.home() / args.fixture_directory).resolve(strict=True)
        require(fixture.is_relative_to(Path.home().resolve()) and fixture.is_dir(),
                "fixture directory must be inside the verified guest home")
        require(fixture != Path.home().resolve(), "fixture root must be a dedicated synthetic directory")
        archives, live, native, shell = matrix.observe(previous, profile=initial)
        workspace = matrix.config.workspaces[key]
        nemo = [item for item, identity, _ in matrix.switch._window_recipes(live[key])
                if identity[0] == "nemo"]
        require(len(nemo) == 1 and bool(nemo[0].get("locations"))
                and all(safe_location(uri, fixture) for uri in nemo[0]["locations"]),
                "exact synthetic Nemo location proof failed")
        closed_id = nemo[0]["_native_id"]
        native_window = [row for row in shell["windows"] if row["id"] == closed_id]
        require(len(native_window) == 1, "fixture native window unavailable")
        window = native_window[0]
        require(any(row["id"] == closed_id and row["pid"] == window["pid"]
                    and row["workspace"] == window["workspace"]
                    for row in matrix.desktop.capture_shell()["windows"]),
                "fixture native identity changed before close")
        slot = next(row["index"] for row in shell["workspaces"] if row["name"] == workspace.name)
        require(window["workspace"] == slot and window.get("sticky") is not True,
                "fixture native window is not exclusively in the selected workspace")
        checkpoint = matrix.store.read(workspace)["checkpoint"]
        matrix.check_config()
        matrix.desktop.close_window(closed_id, workspace=slot, name=workspace.name,
                                    pid=window["pid"], epoch=matrix.epoch)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if not any(row["id"] == closed_id for row in matrix.desktop.capture_shell()["windows"]):
                break
            time.sleep(.2)
        else:
            raise MatrixFailure("synthetic Nemo native window did not close")
        shortened = copy.deepcopy(live)
        shortened[key]["file_manager"]["windows"] = [
            item for item in shortened[key]["file_manager"]["windows"] if item["_native_id"] != closed_id]
        expected_native = copy.deepcopy(native)
        expected_native[key] = [row for row in native[key] if row[0] != closed_id]
        fresh, actual, observed = drift_state(matrix, previous, key, checkpoint, archives, current)
        assert_live_transition(matrix, previous, previous, shortened, archives, expected_native, fresh, actual, observed)
        event("drift-close-pass", workspace=key, missing=1, retained=sum(map(len, observed.values())))

        checkpoint_result = run_command(matrix, "checkpoint", "--workspace", key, expected=3)
        require(checkpoint_result[key]["state"] == "failed", "checkpoint did not reject incomplete capture")
        require(matrix.store.read(workspace)["checkpoint"] == checkpoint, "last-good checkpoint was overwritten")
        event("drift-checkpoint-pass", workspace=key, retained_checkpoint=True)

        for profile in (initial, target):
            ledger = matrix.ledger()
            desired = manifest["profiles"][profile]
            run_command(matrix, "profile", profile)
            receipt = matrix.ledger()
            require(receipt.get("id") == profile and receipt.get("token")
                    and receipt["token"] != ledger.get("token")
                    and receipt.get("targets") == desired
                    and set(receipt.get("outcomes", {})) == set(desired)
                    and all(row.get("state") == "verified" for row in receipt["outcomes"].values()),
                    "profile receipt after manual close was not completely verified")
            fresh, actual, observed = drift_state(matrix, desired, key, checkpoint, archives, profile)
            assert_live_transition(matrix, previous, desired, shortened, archives, expected_native, fresh, actual, observed)
            event("drift-profile-pass", source=current, target=profile, missing=1,
                  retained_checkpoint=True, live=sum(map(len, observed.values())))
            current, previous, shortened, expected_native = profile, dict(desired), actual, observed

        run_command(matrix, "reconcile", key)
        _, restored_live, restored_native, fresh = matrix.observe(previous, profile=current)
        for identifier, state in previous.items():
            if state == "parked":
                continue
            if identifier != key:
                matrix.check_live(shortened[identifier], restored_live[identifier], fresh, identifier, retained=True)
                require(restored_native[identifier] == expected_native[identifier],
                        f"{identifier}: explicit reconciliation changed unrelated native windows")
                continue
            matrix.check_live(archives[key], restored_live[key], fresh, key, retained=False)
            old = {row[0]: row for row in expected_native[key]}
            new = {row[0]: row for row in restored_native[key]}
            require(all(new.get(id_) == witness for id_, witness in old.items())
                    and len(set(new) - set(old)) == 1 and closed_id not in new,
                    "reconcile did not restore exactly one missing window while retaining sibling identities")
            restored_ids = set(new) - set(old)
            require(any(identity[0] == "nemo" and item["_native_id"] in restored_ids
                        for item, identity, _ in matrix.switch._window_recipes(restored_live[key])),
                    "the additional window is not the missing Nemo recipe")
        event("drift-reconcile-pass", workspace=key, restored=1, saved=sum(
            sum(row["window_kinds"].values()) for row in manifest["workspaces"].values()))
        matrix.transition("profile", current, initial, purpose="restore")
        matrix.validate_states(manifest["profiles"][initial], profile=initial)
        event("drift-complete", profile=initial, release=release, profile_cases=2)
    finally:
        os.close(lock)


def drift_main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect-hostname", required=True)
    parser.add_argument("--expect-user", required=True)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--start-profile")
    parser.add_argument("--command-timeout", type=int, required=True)
    parser.add_argument("--drift-workspace", required=True)
    parser.add_argument("--target-profile")
    parser.add_argument("--fixture-directory", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        execute_drift(args, json.loads(args.manifest))
    except MatrixFailure as error:
        event("failed", reason=str(error))
        return 1
    except Exception as error:
        event("failed", reason=f"guest drift exception: {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(drift_main())
