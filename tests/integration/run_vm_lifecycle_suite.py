#!/usr/bin/env python3
"""Run the real lifecycle matrix and GNOME Manage scenarios in one demo VM."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parent
REQUIRED = {
    "ssh_config", "guest", "expect_hostname", "expect_user", "expected_inventory",
    "expected_release", "qmp_socket", "qmp_name",
}
OPTIONAL_FLAGS = {"relogin", "autologin", "all_direct_workspaces"}
OPTIONAL = OPTIONAL_FLAGS | {"drift"}


def read_config(path: Path) -> dict:
    config = json.loads(path.read_text())
    if not isinstance(config, dict) or not REQUIRED <= set(config) <= REQUIRED | OPTIONAL:
        raise ValueError(f"Expected configuration fields: {', '.join(sorted(REQUIRED))}")
    if any(not isinstance(config[key], str) or not config[key].strip() for key in REQUIRED):
        raise ValueError("Every connection and fixture field must be a nonempty string")
    if any(type(config.get(key, False)) is not bool for key in OPTIONAL_FLAGS):
        raise ValueError("Relogin configuration flags must be booleans")
    if config.get("autologin") and not config.get("relogin"):
        raise ValueError("Autologin requires the relogin test to be enabled")
    if "drift" in config:
        drift = config["drift"]
        if (not isinstance(drift, dict) or not {"workspace", "fixture_directory"} <= set(drift)
                <= {"workspace", "fixture_directory", "target_profile"}
                or any(not isinstance(value, str) or not value.strip() for value in drift.values())):
            raise ValueError("Drift configuration requires a workspace and synthetic guest fixture directory")
    for key in ("ssh_config", "expected_inventory", "qmp_socket"):
        value = Path(config[key]).expanduser()
        config[key] = str((path.parent / value).resolve())
    for key in ("ssh_config", "expected_inventory"):
        if not Path(config[key]).is_file():
            raise ValueError(f"Missing {key}")
    if not stat.S_ISSOCK(Path(config["qmp_socket"]).stat().st_mode):
        raise ValueError("qmp_socket must be a running disposable VM's Unix socket")
    return config


def commands(config: dict, output: Path, stage: str) -> list[tuple[str, list[str]]]:
    common = []
    for key in ("ssh_config", "guest", "expect_hostname", "expect_user",
                "expected_inventory", "expected_release"):
        common.extend((f"--{key.replace('_', '-')}", config[key]))
    matrix = [sys.executable, str(SCRIPTS / "run_vm_lifecycle_matrix.py"), "--run", *common]
    selected = [("preflight", [*matrix, "--mode", "preflight", "--output", str(output / "preflight")])]
    if stage in ("all", "gui"):
        selected.append(("gui", [
            sys.executable, str(SCRIPTS / "run_vm_lifecycle_hud.py"), "--run",
            *common, "--qmp-socket", config["qmp_socket"], "--qmp-name", config["qmp_name"],
            "--output", str(output / "gui"),
        ]))
    if stage in ("all", "matrix"):
        selected.append(("matrix", [
            *matrix, *(["--all-direct-workspaces"] if config.get("all_direct_workspaces") else []),
            "--output", str(output / "matrix"),
        ]))
    if stage == "drift" or (stage == "all" and "drift" in config):
        if "drift" not in config:
            raise ValueError("Specify the synthetic Nemo drift fixture in the VM configuration")
        drift = config["drift"]
        selected.append(("drift", [
            sys.executable, str(SCRIPTS / "run_vm_lifecycle_drift.py"), "--run",
            *common, "--drift-workspace", drift["workspace"], "--fixture-directory", drift["fixture_directory"],
            *(["--target-profile", drift["target_profile"]] if "target_profile" in drift else []),
            "--output", str(output / "drift"),
        ]))
    if stage == "relogin" or (stage == "all" and config.get("relogin")):
        if not config.get("relogin"):
            raise ValueError("Enable relogin in the disposable VM configuration")
        selected.append(("relogin", [
            sys.executable, str(SCRIPTS / "run_vm_lifecycle_relogin.py"), "--run", "--relogin",
            *(["--autologin"] if config.get("autologin") else []),
            *common, "--output", str(output / "relogin"),
        ]))
    return selected


def save_summary(output: Path, results: dict) -> None:
    temporary = output / "results.json.tmp"
    temporary.write_text(json.dumps(results, indent=2) + "\n")
    os.replace(temporary, output / "results.json")


def run_suite(config: dict, output: Path, stage: str) -> int:
    # Both stages operate on the same graphical login. Serialize suite runs
    # using the VM's socket directory, independently of their evidence paths.
    plan = commands(config, output, stage)
    socket_dir = Path(config["qmp_socket"]).parent
    lock_path = socket_dir / ".lifecycle-integration.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("The integration lock must be a private regular file owned by the runner")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another integration suite owns this test VM") from exc
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
        results = {"schema": 1, "status": "running", "stages": []}
        save_summary(output, results)
        current = None
        initial_profile = None
        try:
            for name, command in plan:
                current = {"id": name, "status": "running"}
                results["stages"].append(current)
                save_summary(output, results)
                start = time.monotonic()
                print(f"Running {name} tests in the disposable VM", flush=True)
                if name != "preflight":
                    profile_flag = "--initial-profile" if name in ("gui", "relogin") else "--start-profile"
                    command = [*command, profile_flag, initial_profile]
                with (output / f"{name}.log").open("w", encoding="utf-8") as log:
                    outcome = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL, check=False)
                confirmed = False
                if outcome.returncode == 0:
                    try:
                        receipt_name = "result.json" if name == "gui" else "results.json"
                        receipt = json.loads((output / name / receipt_name).read_text())
                        if name == "gui":
                            if (receipt.get("status") != "pass" or receipt["final"] != initial_profile or receipt["profile"] != initial_profile
                                    or receipt["release"] != config["expected_release"] or not receipt["cases"]):
                                raise ValueError("GUI did not confirm its checks and return to the initial profile")
                        else:
                            if receipt.get("passed") is not True:
                                raise ValueError("Child did not confirm its integration checks")
                            actual = receipt["completed"]
                            if actual["release"] != config["expected_release"]:
                                raise ValueError("Child confirmed the wrong immutable release")
                            if name == "preflight":
                                initial_profile = actual["profile"]
                                if not isinstance(initial_profile, str) or not initial_profile:
                                    raise ValueError("Preflight did not confirm a named baseline profile")
                            elif actual["profile"] != initial_profile:
                                raise ValueError("Guest stage left a different profile active")
                        confirmed = True
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        current["error"] = str(exc)
                current.update(status="pass" if confirmed else "fail", exit_code=outcome.returncode,
                               seconds=round(time.monotonic() - start, 1))
                print(f"{name}: {current['status']} ({current['seconds']} s)", flush=True)
                save_summary(output, results)
                if not confirmed:
                    results["status"] = "fail"
                    save_summary(output, results)
                    return 1
            results["status"] = "pass"
        except (KeyboardInterrupt, OSError):
            if current is not None and current["status"] == "running":
                current["status"] = "interrupted"
            results["status"] = "interrupted"
            save_summary(output, results)
            raise
        save_summary(output, results)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="explicitly authorize test operations in the fixture VM")
    parser.add_argument("--config", type=Path, required=True, help="private VM connection and fixture configuration")
    parser.add_argument("--output", type=Path, required=True, help="new private evidence directory")
    parser.add_argument("--stage", choices=("all", "gui", "matrix", "drift", "relogin"), default="all")
    args = parser.parse_args()
    if not args.run:
        parser.error("Supply --run to authorize the disposable VM test suite")
    os.umask(0o077)
    try:
        return run_suite(read_config(args.config.resolve()), args.output.resolve(), args.stage)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Integration suite blocked: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Integration suite interrupted; inspect its evidence and guest state", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
