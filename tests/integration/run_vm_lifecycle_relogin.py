#!/usr/bin/env python3
"""Verify real GNOME logout/login restoration in the guarded lifecycle fixture."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess

from run_vm_lifecycle_matrix import GUEST_NAME, check_manifest, exclusive_output, read_events


def command(args, manifest):
    options = {key: getattr(args, key) for key in (
        "expect_hostname", "expect_user", "expected_release", "initial_profile",
        "command_timeout", "login_timeout", "restore_timeout", "relogin", "autologin")}
    guest_args = [json.dumps(options, separators=(",", ":")),
                  json.dumps(manifest, separators=(",", ":"))]
    env = ('export PATH="$HOME/.local/bin:/usr/bin:/bin:/snap/bin"; '
           'export XDG_RUNTIME_DIR="/run/user/$(id -u)"; '
           'export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"; '
           'export PYTHONPATH="$(dirname "$(dirname "$(readlink -f "$(command -v wsctl)")")")/src"; ')
    return ["ssh", "-F", str(args.ssh_config), "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "--", args.guest, env + "exec python3 -u - " + shlex.join(guest_args)]


def source_text():
    folder = Path(__file__).resolve().parent
    matrix = (folder / "lifecycle_matrix_witness.py").read_text()
    relogin = (folder / "vm_lifecycle_relogin_witness.py").read_text()
    return ("_entry_name = globals()['__name__']\n"
            "globals()['__name__'] = 'lifecycle_relogin_witness'\n"
            f"exec(compile({matrix!r}, 'lifecycle_matrix_witness.py', 'exec'))\n"
            "globals()['__name__'] = _entry_name\n" + relogin)


def verify_events(events, args, manifest):
    kinds = [row["event"] for row in events]
    expected = ["preflight", "logout-request", "logout-complete", "login-active", "complete"]
    restarted = "autologin-restart" in kinds
    if restarted:
        if not args.autologin:
            raise ValueError("guest GDM restart was not authorized")
        expected.insert(3, "autologin-restart")
    if kinds != expected:
        raise ValueError("incomplete or unexpected logout/login evidence")
    initial = events[0]
    complete = events[-1]
    profile = initial["profile"]
    if profile not in manifest["profiles"] or (args.initial_profile and profile != args.initial_profile):
        raise ValueError("initial profile differs from fixture plan")
    targets = manifest["profiles"][profile]
    counts = {key: sum(row["window_kinds"].values()) for key, row in manifest["workspaces"].items()}
    live = sum(counts[key] for key in counts if targets[key] != "parked")
    saved = sum(counts.values())
    if initial["states"] != targets or initial["saved"] != saved or initial["live"] != live:
        raise ValueError("initial inventory differs from fixture manifest")
    if (events[1]["profile"] != profile or complete["profile"] != profile or complete["release"] != args.expected_release
            or complete["live"] != live or complete["saved"] != saved or complete["relogin_cases"] != 1):
        raise ValueError("restored inventory, profile or immutable release differs from the plan")
    if any(complete.get(key) is not True for key in (
            "same_boot", "new_session", "new_shell_epoch", "new_restore_invocation", "checkpoint_timer_active")):
        raise ValueError("guest did not establish a fresh and healthy same-boot login")
    if events[-2]["autologin_restart"] is not restarted or complete["autologin_restart"] is not restarted:
        raise ValueError("guest autologin receipts disagree")
    return complete


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="run the guest integration test")
    parser.add_argument("--relogin", action="store_true", help="explicitly allow this disposable guest logout/login")
    parser.add_argument("--autologin", action="store_true", help="allow guest GDM restart if normal autologin needs it")
    parser.add_argument("--ssh-config", type=Path, required=True)
    parser.add_argument("--guest", required=True)
    parser.add_argument("--expect-hostname", required=True)
    parser.add_argument("--expect-user", required=True)
    parser.add_argument("--expected-inventory", type=Path, required=True)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--initial-profile")
    parser.add_argument("--command-timeout", type=int, default=300)
    parser.add_argument("--login-timeout", type=int, default=180)
    parser.add_argument("--restore-timeout", type=int, default=1700)
    parser.add_argument("--wall-timeout", type=int, default=2400)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if any(not GUEST_NAME.fullmatch(value) for value in (args.guest, args.expect_hostname, args.expect_user)):
            raise ValueError("invalid SSH alias or expected guest identity")
        if not re.fullmatch(r"r-[0-9a-f]{24}", args.expected_release):
            raise ValueError("invalid immutable guest revision")
        manifest = check_manifest(json.loads(args.expected_inventory.read_text()))
        if args.initial_profile and args.initial_profile not in manifest["profiles"]:
            raise ValueError("unknown requested initial profile")
        if min(args.command_timeout, args.login_timeout, args.restore_timeout, args.wall_timeout) < 1:
            raise ValueError("timeouts must be positive")
        if not args.run:
            print(json.dumps({"executed": False, "planned": {"relogin_cases": 1}}, indent=2))
            return 0
        if not args.relogin:
            raise ValueError("supply --relogin to authorize the real graphical session logout/login")
        if not args.ssh_config.is_file():
            raise ValueError("SSH config does not exist")
        source = source_text()
        exclusive_output(args.output)
    except (OSError, ValueError) as error:
        parser.error(str(error))

    log = args.output / "relogin-events.jsonl"
    transport = args.output / "relogin-transport.log"
    result = {"passed": False, "planned": {"relogin_cases": 1}}
    try:
        with log.open("x") as output, transport.open("x") as stderr:
            proc = subprocess.run(command(args, manifest), input=source, text=True, stdout=output,
                                  stderr=stderr, timeout=args.wall_timeout)
        events = read_events(log)
        if proc.returncode:
            raise ValueError(f"guest or SSH process exited {proc.returncode}")
        result.update(passed=True, completed=verify_events(events, args, manifest))
    except KeyboardInterrupt:
        result["error"] = "relogin interrupted; inspect guest state before another run"
    except subprocess.TimeoutExpired:
        result["error"] = "relogin wall timeout"
    except (OSError, ValueError, KeyError, TypeError) as error:
        result["error"] = str(error)
    if not result["passed"]:
        try:
            events = read_events(log)
            result["last_event"] = events[-1] if events else None
        except OSError:
            pass
    temporary = args.output / ".results.json.tmp"
    temporary.write_text(json.dumps(result, indent=2) + "\n")
    temporary.replace(args.output / "results.json")
    print(json.dumps(result, indent=2))
    return int(not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
