"""Guest-side protocol for real HUD validation. Loaded by the SSH driver."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

# Matrix, guest_guard and require are supplied by the embedded shared matrix
# witness, so recipes and native process identities never leave this process.


def overview(value=None):
    command = ["gdbus", "call", "--session", "--dest", "org.gnome.Shell",
               "--object-path", "/org/gnome/Shell", "--method"]
    if value is not None:
        subprocess.run(command + ["org.freedesktop.DBus.Properties.Set", "org.gnome.Shell",
                                  "OverviewActive", "<true>" if value else "<false>"],
                       check=True, capture_output=True, timeout=5)
    result = subprocess.check_output(command + ["org.freedesktop.DBus.Properties.Get",
                                                "org.gnome.Shell", "OverviewActive"], text=True, timeout=5)
    return "true" in result


def hud_witness():
    args = argparse.Namespace(**json.loads(sys.argv[1]))
    manifest = json.loads(sys.argv[2])
    os.umask(0o077)
    release = guest_guard(args)
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    require(runtime.stat().st_uid == os.getuid(), "invalid guest runtime directory")
    lock = os.open(runtime / "workspace-lifecycle-matrix.lock",
                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(lock)
        import stat
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "invalid integration lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        matrix = Matrix(manifest, args.command_timeout, release=release)
        initial = matrix.preflight(args.initial_profile)
        print(json.dumps({"reply": {"profile": initial, "release": release}}), flush=True)
        witness = None
        for line in sys.stdin:
            try:
                request = json.loads(line)
                action = request["action"]
                if action == "status":
                    report, rows = matrix.report()
                    ledger = matrix.ledger()
                    shell = matrix.desktop.capture_shell()
                    result = {"profile": report["current_profile"], "busy": report["busy"],
                              "rows": {key: {field: row[field] for field in ("desired", "observed", "phase", "windows")}
                                       for key, row in rows.items()},
                              "token": ledger.get("token"), "ledger": ledger.get("id"),
                              "outcomes": {key: val["state"] for key, val in ledger.get("outcomes", {}).items()},
                              "active": next(row["name"] for row in shell["workspaces"]
                                             if row["index"] == shell["active_workspace"]),
                              "monitors": [{key: row[key] for key in ("x", "y", "width", "height", "connector")}
                                           for row in shell["monitors"]],
                              "overview": overview()}
                elif action == "overview":
                    result = overview(request["visible"])
                elif action == "before":
                    source, previous = matrix.state_targets()
                    profile = request.get("profile")
                    workspace = request.get("workspace")
                    target = request.get("target")
                    if profile is not None:
                        require(profile in manifest["profiles"] and workspace is None, "invalid requested profile")
                        desired = manifest["profiles"][profile]
                    else:
                        require(workspace == manifest["direct_workspace"] and target in STATES, "invalid direct target")
                        desired = {**previous, workspace: target}
                    archives, live, native, _ = matrix.observe(previous, profile=source)
                    old_ledger = matrix.ledger()
                    matrix.check_config()
                    witness = (previous, desired, archives, live, native, old_ledger, profile)
                    result = {"source": source, "desired": desired, "token": old_ledger.get("token")}
                elif action == "after":
                    require(witness is not None, "missing pre-Apply witness")
                    result = matrix.verify_transition(*witness[:6], profile=witness[6])
                    witness = None
                elif action == "external":
                    require(witness is not None and witness[6] is not None, "missing external profile witness")
                    matrix.check_config()
                    result = subprocess.run(["wsctl", "lifecycle", "profile", witness[6]], capture_output=True,
                                            text=True, timeout=args.command_timeout).returncode
                    require(result == 0, f"external profile exit {result}")
                elif action == "finish":
                    profile, targets = matrix.state_targets()
                    require(profile == request["profile"], "unexpected final profile")
                    matrix.validate_states(targets, profile=profile)
                    print(json.dumps({"reply": {"profile": profile, "release": release,
                                                "unsupported_priorities": sorted(matrix.unsupported_priorities)}}), flush=True)
                    return
                else:
                    raise ValueError("unknown witness action")
                print(json.dumps({"reply": result}), flush=True)
            except MatrixFailure as exc:
                print(json.dumps({"failure": str(exc)}), flush=True)
                return
            except Exception as exc:
                # Provider exceptions can contain recipe contents.
                print(json.dumps({"failure": type(exc).__name__}), flush=True)
                return
    finally:
        os.close(lock)


hud_witness()
