#!/usr/bin/env python3
"""Optional manual-close/reconcile regression for an exact synthetic Nemo window."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess

from lifecycle_matrix_witness import BUSY_RETRIES
from run_vm_lifecycle_matrix import check_manifest, read_events


def verify_receipt(events, args, manifest):
    stages = [row["event"] for row in events]
    expected = ["preflight", "drift-close-pass", "drift-checkpoint-pass", "drift-profile-pass",
                "drift-profile-pass", "drift-reconcile-pass", "edge-start"]
    retries = len(stages) - len(expected) - 2
    if (not 0 <= retries <= BUSY_RETRIES
            or stages != [*expected, *["edge-retry"] * retries, "edge-pass", "drift-complete"]):
        raise ValueError("incomplete or failed drift witness sequence")
    for attempt, retry in enumerate(events[len(expected):len(expected) + retries], 1):
        if retry.get("attempt") != attempt or retry.get("purpose") != "restore":
            raise ValueError("unexpected restoration retry receipt")
    initial = events[0].get("profile")
    profiles = manifest["profiles"]
    if initial not in profiles or (args.start_profile is not None and initial != args.start_profile):
        raise ValueError("unexpected starting profile")
    previous = profiles[initial]
    key = args.drift_workspace
    counts = {identifier: sum(row["window_kinds"].values())
              for identifier, row in manifest["workspaces"].items()}
    saved = sum(counts.values())
    live = sum(counts[k] for k, state in previous.items() if state != "parked")
    if (events[0].get("states") != previous or events[0].get("saved") != saved
            or events[0].get("live") != live):
        raise ValueError("incorrect initial fixture inventory")
    if (events[1].get("workspace") != key or events[1].get("missing") != 1
            or events[1].get("retained") != live - 1 or events[2].get("workspace") != key
            or events[2].get("retained_checkpoint") is not True):
        raise ValueError("manual-close and checkpoint witness did not match fixture")
    alternatives = [profile for profile, targets in profiles.items()
                    if profile != initial and targets[key] == previous[key]]
    target = args.target_profile or next(iter(alternatives), None)
    if target not in alternatives:
        raise ValueError("unexpected retained-workspace target")
    for row, source, destination in ((events[3], initial, initial), (events[4], initial, target)):
        target_live = sum(counts[k] for k, state in profiles[destination].items() if state != "parked")
        if (row.get("source") != source or row.get("target") != destination or row.get("missing") != 1
                or row.get("retained_checkpoint") is not True or row.get("live") != target_live - 1):
            raise ValueError("profile switch did not preserve the deliberate missing window")
    if (events[5].get("workspace") != key or events[5].get("restored") != 1 or events[5].get("saved") != saved):
        raise ValueError("reconciliation did not confirm exactly one restored window")
    for row in events[6:-1]:
        if (row.get("mode"), row.get("source"), row.get("target"), row.get("purpose")) != (
                "profile", target, initial, "restore"):
            raise ValueError("unexpected profile restoration receipt")
    final_edge = events[-2]
    retained = sum(counts[k] for k in counts if profiles[target][k] != "parked" and previous[k] != "parked")
    restored = sum(counts[k] for k in counts if profiles[target][k] == "parked" and previous[k] != "parked")
    if (final_edge.get("retained"), final_edge.get("restored"), final_edge.get("saved")) != (
            retained, restored, saved):
        raise ValueError("final profile native witness count mismatch")
    last = events[-1]
    if last.get("release") != args.expected_release or initial != last.get("profile") or last.get("profile_cases") != 2:
        raise ValueError("drift test did not restore the initial profile on the expected release")
    return last


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--ssh-config", type=Path, required=True)
    parser.add_argument("--guest", required=True)
    parser.add_argument("--expect-hostname", required=True)
    parser.add_argument("--expect-user", required=True)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--expected-inventory", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--drift-workspace", required=True)
    parser.add_argument("--fixture-directory", required=True,
                        help="Guest-home-relative directory containing only synthetic Nemo locations")
    parser.add_argument("--start-profile")
    parser.add_argument("--target-profile")
    parser.add_argument("--command-timeout", type=int, default=180)
    args = parser.parse_args()
    if not args.run:
        parser.error("--run is required to close and restore the synthetic guest fixture window")
    manifest = check_manifest(json.loads(args.expected_inventory.read_text()))
    if args.drift_workspace not in manifest["workspaces"]:
        parser.error("drift workspace absent from fixture")
    fixture = Path(args.fixture_directory)
    if fixture.is_absolute() or not fixture.parts or ".." in fixture.parts:
        parser.error("fixture directory must be guest-home-relative without traversal")
    if not re.fullmatch(r"r-[a-f0-9]{24}", args.expected_release) or args.guest.startswith("-"):
        parser.error("immutable release and exact guest identity required")
    os.umask(0o077)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    here = Path(__file__).resolve().parent
    witness = (here / "lifecycle_matrix_witness.py").read_text()
    drift = (here / "lifecycle_drift_witness.py").read_text()
    source = ("_entry_name = globals()['__name__']\n"
              "globals()['__name__'] = 'lifecycle_drift_witness'\n"
              f"exec(compile({witness!r}, 'lifecycle_matrix_witness.py', 'exec'))\n"
              "globals()['__name__'] = _entry_name\n" + drift)
    arguments = ["--manifest", json.dumps(manifest, separators=(",", ":"))]
    for name in ("expect_hostname", "expect_user", "expected_release", "command_timeout",
                 "drift_workspace", "target_profile", "start_profile", "fixture_directory"):
        value = getattr(args, name)
        if value is not None:
            arguments.extend(("--" + name.replace("_", "-"), str(value)))
    env = ('export PATH="$HOME/.local/bin:/usr/bin:/bin:/snap/bin"; '
           'export XDG_RUNTIME_DIR="/run/user/$(id -u)"; '
           'export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"; '
           'export PYTHONPATH="$(dirname "$(dirname "$(readlink -f "$(command -v wsctl)")")")/src"; ')
    command = ["ssh", "-F", str(args.ssh_config), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "--", args.guest, env + "exec python3 -u - " + shlex.join(arguments)]
    events_path = args.output / "events.jsonl"
    try:
        with events_path.open("wb") as output, (args.output / "stderr.log").open("wb") as stderr:
            proc = subprocess.run(command, input=source.encode(), stdout=output, stderr=stderr,
                                  timeout=6 * args.command_timeout)
        events = read_events(events_path)
        if proc.returncode:
            raise ValueError("guest or SSH drift test failed")
        last = verify_receipt(events, args, manifest)
        result = {"passed": True, "events": events, "completed": last}
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        result = {"passed": False, "reason": str(error) if isinstance(error, ValueError) else type(error).__name__}
    with (args.output / "results.json").open("x") as stream:
        json.dump(result, stream, indent=2)
    print(json.dumps({key: value for key, value in result.items() if key != "events"}), flush=True)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
