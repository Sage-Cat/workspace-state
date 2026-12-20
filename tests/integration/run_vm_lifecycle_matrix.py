#!/usr/bin/env python3
"""Run a witnessed profile, direct-state and concurrency matrix in a disposable Ubuntu VM."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess

from lifecycle_matrix_witness import (MONITOR_FIELDS, BUSY_RETRIES, CAPTURE_RETRIES,
                                      CAPTURE_RETRY_REASONS, STATES, route)

ID = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
GUEST_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")


def check_manifest(document):
    if not isinstance(document, dict) or document.get("version") != 1:
        raise ValueError("invalid fixture manifest version")
    workspaces = document.get("workspaces")
    profiles = document.get("profiles")
    if not isinstance(workspaces, dict) or not workspaces or not isinstance(profiles, dict) or not profiles:
        raise ValueError("fixture manifest requires workspaces and profiles")
    if document.get("direct_workspace") not in workspaces:
        raise ValueError("fixture manifest requires a configured direct-test workspace")
    for key, row in workspaces.items():
        if not ID.fullmatch(key) or not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ValueError("invalid fixture workspace")
        for field in ("window_kinds", "desktop_apps"):
            counts = row.get(field)
            if (not isinstance(counts, dict) or any(not isinstance(name, str) or type(count) is not int
                    or count <= 0 for name, count in counts.items())):
                raise ValueError("invalid fixture recipe inventory")
        if sum(row["desktop_apps"].values()) != row["window_kinds"].get("desktop app", 0):
            raise ValueError("desktop application counts disagree with recipe categories")
        if type(row.get("sessions")) is not int or row["sessions"] < 0:
            raise ValueError("invalid fixture tmux inventory")
        runtime = row.get("runtime_ids")
        if (not isinstance(runtime, list) or any(not isinstance(name, str) or not ID.fullmatch(name)
                for name in runtime) or len(runtime) != len(set(runtime))):
            raise ValueError("invalid fixture runtime inventory")
    if len({row["name"] for row in workspaces.values()}) != len(workspaces):
        raise ValueError("duplicate fixture workspace names")
    for key, targets in profiles.items():
        if (not ID.fullmatch(key) or not isinstance(targets, dict) or set(targets) != set(workspaces) or
                any(state not in STATES for state in targets.values()) or all(state == "parked" for state in targets.values())):
            raise ValueError("invalid fixture profile")
    if "monitors" in document:
        monitors = document["monitors"]
        if not isinstance(monitors, list) or not monitors or any(
                not isinstance(row, dict) or set(row) != set(MONITOR_FIELDS)
                or not isinstance(row["connector"], str) or not row["connector"]
                or any(type(row[key]) is not int for key in ("x", "y", "width", "height"))
                or min(row["width"], row["height"]) <= 0
                or type(row["scale"]) not in (int, float) or row["scale"] <= 0
                or type(row["primary"]) is not bool for row in monitors):
            raise ValueError("invalid monitor topology fixture")
        if len({row["connector"] for row in monitors}) != len(monitors) or sum(row["primary"] for row in monitors) != 1:
            raise ValueError("invalid monitor topology identities")
    return document


def validate_args(args, manifest):
    if any(not GUEST_NAME.fullmatch(value) for value in (args.guest, args.expect_hostname, args.expect_user)):
        raise ValueError("invalid SSH alias or expected guest identity")
    if args.expected_release and not re.fullmatch(r"r-[0-9a-f]{24}", args.expected_release):
        raise ValueError("invalid immutable guest revision")
    for profile in (args.start_profile, args.final_profile):
        if profile is not None and profile not in manifest["profiles"]:
            raise ValueError("unknown requested profile")
    if args.edge:
        values = manifest["profiles"] if args.mode == "profile" else STATES if args.mode == "direct" else ()
        if any(value not in values for value in args.edge):
            raise ValueError("--edge requires profile or direct mode with valid vertices")
        if args.mode == "profile" and args.start_profile and args.start_profile != args.edge[0]:
            raise ValueError("edge source conflicts with starting profile")
    if args.direct_workspace and (args.direct_workspace not in manifest["workspaces"] or args.mode not in {"all", "direct"}):
        raise ValueError("select a configured direct-test workspace in all or direct mode")
    if args.all_direct_workspaces and (args.mode not in {"all", "direct"} or args.edge or args.direct_workspace):
        raise ValueError("extended direct matrix requires all or direct mode without an individual workspace or edge")
    if (args.all_direct_workspaces and args.start_profile and
            sum(state != "parked" for state in manifest["profiles"][args.start_profile].values()) < 2):
        raise ValueError("extended direct matrix requires at least two visible workspaces in the starting profile")
    if (args.mode in {"all", "direct"} and args.start_profile and not args.all_direct_workspaces
            and (not args.edge or args.edge[1] == "parked")):
        selected = args.direct_workspace or manifest["direct_workspace"]
        if not any(state != "parked" for key, state in manifest["profiles"][args.start_profile].items() if key != selected):
            raise ValueError("direct matrix cannot park the sole visible workspace")


def expected_counts(args, manifest):
    return {
        "profile_edges": (1 if args.edge else len(manifest["profiles"]) ** 2)
        if args.mode in {"all", "profile"} else 0,
        "direct_edges": (1 if args.edge else len(STATES) ** 2 *
                         (len(manifest["workspaces"]) if getattr(args, "all_direct_workspaces", False) else 1))
        if args.mode in {"all", "direct"} else 0,
        "concurrent_cases": int(args.mode in {"all", "concurrency"}),
    }


def command(args, manifest):
    guest_args = ["--manifest", json.dumps(manifest, separators=(",", ":")),
                  "--expect-hostname", args.expect_hostname, "--expect-user", args.expect_user,
                  "--mode", args.mode, "--command-timeout", str(args.command_timeout)]
    for option, value in (("--expected-release", args.expected_release),
                          ("--start-profile", args.start_profile), ("--final-profile", args.final_profile),
                          ("--direct-workspace", args.direct_workspace)):
        if value is not None:
            guest_args += [option, value]
    if args.edge:
        guest_args += ["--edge", *args.edge]
    if args.all_direct_workspaces:
        guest_args.append("--all-direct-workspaces")
    # Source the installed package for the selected guest user. Shell values
    # are fixed here; all manifest data and options are passed as quoted args.
    env = ('export PATH="$HOME/.local/bin:/usr/bin:/bin:/snap/bin"; '
           'export XDG_RUNTIME_DIR="/run/user/$(id -u)"; '
           'export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"; '
           'export PYTHONPATH="$(dirname "$(dirname "$(readlink -f "$(command -v wsctl)")")")/src"; ')
    return ["ssh", "-F", str(args.ssh_config), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "--", args.guest, env + "exec python3 -u - " + shlex.join(guest_args)]


def read_events(path):
    events = []
    with path.open() as stream:
        for line in stream:
            try:
                item = json.loads(line)
            except ValueError:
                continue  # legacy providers may write diagnostic lines
            if isinstance(item, dict) and isinstance(item.get("event"), str):
                events.append(item)
    return events


def verify_capture_retries(events):
    """Validate bounded capture-only retry evidence before checking the transition trajectory."""
    observations = {}
    remaining = []
    for row in events:
        if row["event"] != "capture-retry":
            remaining.append(row)
            continue
        observation, attempt, reasons = row.get("observation"), row.get("attempt"), row.get("reasons")
        if (type(observation) is not int or observation < 1 or observation < max(observations, default=0)
                or type(attempt) is not int or attempt != observations.get(observation, 0) + 1
                or attempt > CAPTURE_RETRIES or not isinstance(reasons, list) or not reasons
                or any(reason not in CAPTURE_RETRY_REASONS for reason in reasons)
                or reasons != sorted(set(reasons))):
            raise ValueError("invalid capture retry receipt")
        observations[observation] = attempt
    if (not remaining or not events or events[-1]["event"] != "complete" or
            remaining[-1].get("capture_retries") != sum(observations.values())):
        raise ValueError("capture retry count differs from receipt")
    return remaining


def verify_events(events, args, manifest):
    events = verify_capture_retries(events)
    if not events or events[0]["event"] != "preflight" or events[-1]["event"] != "complete":
        raise ValueError("matrix did not emit a complete run receipt")
    if any(row["event"] == "failed" for row in events):
        raise ValueError("guest reported an integration test failure")
    preflight = events[0]
    complete = events[-1]
    expected = expected_counts(args, manifest)
    if any(complete.get(key) != count for key, count in expected.items()):
        raise ValueError("matrix completion counts differ from plan")
    counts = {key: sum(row["window_kinds"].values()) for key, row in manifest["workspaces"].items()}
    saved = sum(counts.values())
    initial_profile = preflight.get("profile")
    if (initial_profile not in manifest["profiles"] or
            (getattr(args, "start_profile", None) and initial_profile != args.start_profile) or
            preflight.get("states") != manifest["profiles"][initial_profile]):
        raise ValueError("preflight did not confirm the exact starting profile")
    initial_live = sum(counts[key] for key, state in preflight["states"].items() if state != "parked")
    if preflight.get("saved") != saved or preflight.get("live") != initial_live:
        raise ValueError("preflight inventory count differs from manifest")

    previous = preflight["states"]
    current_profile = initial_profile
    last_receipt_profile = preflight.get("last_verified_profile")
    if last_receipt_profile is not None and last_receipt_profile not in manifest["profiles"]:
        raise ValueError("preflight reported an unknown verified profile receipt")
    aliases = [name for name, targets in manifest["profiles"].items() if targets == previous]
    if len(aliases) > 1 and last_receipt_profile != initial_profile:
        raise ValueError("preflight current alias does not match its verified profile receipt")
    by_mode = {"profile": [], "direct": []}
    direct_ids = (list(manifest["workspaces"]) if getattr(args, "all_direct_workspaces", False)
                  else [getattr(args, "direct_workspace", None) or manifest["direct_workspace"]])
    def edge_identity(row):
        fields = ("source", "target", "mode", "purpose", "workspace")
        return tuple(row.get(field) for field in fields)
    pending = None
    retries = 0
    concurrent = 0
    for row in events[1:-1]:
        event = row["event"]
        if event in {"edge-start", "concurrent-start"}:
            if pending is not None:
                raise ValueError("an integration transition did not finish")
            pending = row
            retries = 0
            continue
        if event in {"edge-retry", "concurrent-retry"}:
            if (pending is None or event != pending["event"].replace("-start", "-retry") or
                    edge_identity(pending) != edge_identity(row) or
                    row.get("attempt") != retries + 1 or retries >= BUSY_RETRIES):
                raise ValueError("unexpected busy retry receipt")
            retries += 1
            continue
        if event not in {"edge-pass", "concurrent-pass"} or pending is None:
            raise ValueError("unexpected integration event")
        if event != pending["event"].replace("-start", "-pass") or edge_identity(pending) != edge_identity(row):
            raise ValueError("integration start and completion receipts disagree")
        pending = None
        source, target = row["source"], row["target"]
        if row.get("mode") == "direct":
            identifier = row.get("workspace")
            if identifier not in direct_ids or previous[identifier] != source:
                raise ValueError("direct transition source differs from previous state")
            desired = {**previous, identifier: target}
        else:
            if current_profile != source:
                raise ValueError("profile transition source differs from previous state")
            desired = manifest["profiles"][target]
        retained = sum(counts[key] for key in counts
                       if previous[key] != "parked" and desired[key] != "parked")
        restored = sum(counts[key] for key in counts
                       if previous[key] == "parked" and desired[key] != "parked")
        if (row.get("retained"), row.get("restored"), row.get("saved")) != (retained, restored, saved):
            raise ValueError("native and archived witness counts disagree with transition")
        if event == "concurrent-pass":
            if row.get("accepted") != 1 or row.get("busy_refused") != 1:
                raise ValueError("concurrency evidence differs from plan")
            concurrent += 1
        elif row.get("purpose") == "matrix":
            if row["mode"] == "direct":
                by_mode["direct"].append((identifier, source, target))
            else:
                by_mode["profile"].append((source, target))
        else:
            if row.get("purpose") != "restore":
                raise ValueError("unexpected edge purpose")
        previous = desired
        if row.get("mode") == "direct":
            matches = [name for name, targets in manifest["profiles"].items() if targets == desired]
            current_profile = (matches[0] if len(matches) == 1 else
                               last_receipt_profile if last_receipt_profile in matches else None)
        else:
            current_profile = last_receipt_profile = target

    if pending is not None or concurrent != expected["concurrent_cases"]:
        raise ValueError("incomplete transition or concurrency receipt")
    for mode, actual in by_mode.items():
        if expected[f"{mode}_edges"]:
            values = list(manifest["profiles"]) if mode == "profile" else STATES
            if mode == "direct":
                planned = [(identifier, source, target) for identifier in direct_ids
                           for source, target in ([tuple(args.edge)] if args.edge else
                                                  route(values, preflight["states"][identifier]))]
            else:
                planned = [tuple(args.edge)] if args.edge else route(values, initial_profile)
            if actual != planned:
                raise ValueError(f"{mode}: actual directed transition sequence differs from plan")
        elif actual:
            raise ValueError(f"{mode}: unexpected tested transition")

    final = initial_profile if args.mode == "preflight" else args.final_profile or initial_profile
    if complete.get("profile") != final or previous != manifest["profiles"][final]:
        raise ValueError("final profile differs from plan")
    if (preflight.get("winctl_revision") != complete.get("release") or
            (args.expected_release and complete.get("release") != args.expected_release)):
        raise ValueError("actual loaded or installed revision differs from plan")
    return complete


def exclusive_output(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.stat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("evidence directory must be private and owned by the runner")
    if any(path.iterdir()):
        raise ValueError("evidence directory must be empty")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="authorize the real guest test; otherwise print the plan")
    parser.add_argument("--ssh-config", required=True, type=Path)
    parser.add_argument("--guest", required=True, help="explicit alias of the disposable VM")
    parser.add_argument("--expect-hostname", required=True)
    parser.add_argument("--expect-user", required=True)
    parser.add_argument("--expected-inventory", required=True, type=Path)
    parser.add_argument("--expected-release", help="require the exact installed immutable release")
    parser.add_argument("--mode", choices=("preflight", "profile", "direct", "concurrency", "all"), default="all")
    parser.add_argument("--edge", nargs=2, metavar=("SOURCE", "TARGET"))
    parser.add_argument("--all-direct-workspaces", action="store_true",
                        help="test every ordered state pair on every configured workspace")
    parser.add_argument("--start-profile", help="require this profile at the beginning of the test")
    parser.add_argument("--final-profile", help="restore this verified profile on successful completion; defaults to starting profile")
    parser.add_argument("--direct-workspace", help="select a configured workspace for the nine direct-state pairs")
    parser.add_argument("--command-timeout", type=int, default=300)
    parser.add_argument("--wall-timeout", type=int, default=14400)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        manifest = check_manifest(json.loads(args.expected_inventory.read_text()))
        validate_args(args, manifest)
        if args.command_timeout < 1 or args.wall_timeout < 1:
            raise ValueError("timeouts must be positive")
        if not args.run:
            print(json.dumps({"executed": False, "planned": expected_counts(args, manifest)}, indent=2))
            return 0
        if not args.ssh_config.is_file():
            raise ValueError("SSH config does not exist")
        exclusive_output(args.output)
    except (OSError, ValueError) as error:
        parser.error(str(error))

    log = args.output / "matrix-events.jsonl"
    transport = args.output / "matrix-transport.log"
    source = Path(__file__).with_name("lifecycle_matrix_witness.py").read_text()
    error = None
    try:
        with log.open("x") as output, transport.open("x") as stderr:
            proc = subprocess.run(command(args, manifest), input=source, text=True, stdout=output,
                                  stderr=stderr, timeout=args.wall_timeout)
        if proc.returncode:
            error = f"guest or SSH process exited {proc.returncode}"
        events = read_events(log)
        if error is None:
            complete = verify_events(events, args, manifest)
    except subprocess.TimeoutExpired:
        error = "matrix wall timeout"
    except (OSError, ValueError, KeyError, TypeError) as failure:
        error = str(failure)

    result = {"passed": error is None, "planned": expected_counts(args, manifest)}
    if error:
        result["error"] = error
        try:
            events = read_events(log)
            result["completed_cases"] = sum(row["event"] in {"edge-pass", "concurrent-pass"} for row in events)
            result["last_event"] = events[-1] if events else None
        except OSError:
            pass
    else:
        result["completed"] = complete
    temporary = args.output / ".results.json.tmp"
    temporary.write_text(json.dumps(result, indent=2) + "\n")
    temporary.replace(args.output / "results.json")
    print(json.dumps(result, indent=2))
    return int(error is not None)


if __name__ == "__main__":
    raise SystemExit(main())
