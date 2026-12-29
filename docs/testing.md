# Testing

Four kinds of tests, from the fastest: unit and process tests, native tests in a
temporary GNOME session, live checks of an installed CLI, and a complete upgrade,
power-off and boot in a disposable Ubuntu VM.

[Local checks](#local-checks) · [Window mover](#native-window-placement) ·
[Workspaces](#lifecycle-scenario) · [Real applications](#real-applications-scenario) ·
[HUD](#hud-startup) · [Virtual machine](#disposable-ubuntu-vm)

## Local checks

```sh
make check
```

This runs the Python tests, the JavaScript syntax and Chrome protocol checks and
the VS Code companion tests. It does not touch the working desktop.

The runner gives every run private `HOME`, `XDG_RUNTIME_DIR`,
`XDG_STATE_HOME`, `XDG_DATA_HOME`, `XDG_CONFIG_HOME` and `XDG_CACHE_HOME`
directories. It marks the run in `WSCTL_TEST_RUN`, which `util` reads once at
import, so a test that clears `os.environ` cannot fall back to the live
`/run/user/<uid>`: the runtime-directory helper raises instead. Tests that need
tmux start their own server on a private socket
([how the guard works](terminal-restoration.md#test-isolation)). Another test
checks that tracked files name no real home directory, drive, server or
workspace. Drive tests use `tests/synthetic_drives.py`, a synthetic `host.toml`.

One check needs the real Codex CLI and is not part of `make check`:

```sh
python3 scripts/test-codex-title-live.py --codex /path/to/native/codex
```

It creates a conversation and `/new` in a temporary CLI home behind a loopback
provider and checks that a save reads the UUID of the visible one.

## Native window placement

The headless runner starts a private GNOME Shell with three virtual monitors and
runs one scenario:

```sh
python3 tests/integration/run_headless.py --run --scenario placement --output /tmp/window-test
```

`placement` (the default) drives the window mover alone: restored windows are
held on a hidden workspace, a window opened during a restore goes home, no
restored window takes focus, every window lands with one move, a reconnected
monitor gets each displaced window back once while your own move stays, a window
is placed before its first size, and a window of a missing monitor opens on the
primary one. All scenarios need GNOME Shell 46 with headless Wayland support,
`gdbus`, `dbus-run-session`, `glib-compile-schemas`, Python GTK 3 bindings and a
`gnome-winctl` checkout (`--winctl-source`, by default the sibling one);
`--wsctl-source` selects the workspace-state checkout. The other scenarios also
need `gtk-launch`, `tmux` and `alacritty`. They use a private `HOME`, and
`private_session.py` answers the systemd calls inside the private session, so no
real unit is touched.

## Lifecycle scenario

```sh
python3 tests/integration/run_headless.py --run --scenario lifecycle --output /tmp/lifecycle-test
```

Thirty windows of ten apps in three compact workspaces go through power-off and
login, profile switches, parking, a window that does not open, the last of
several choices, an app that refuses to close, recovery of an older save,
power-off during a login and a missing monitor. It proves that every window
returns with one move, that the focus and the active workspace stay, and that a
problem is one yellow line.

## Real applications scenario

```sh
python3 tests/integration/run_headless.py --run --scenario apps --output /tmp/apps-test
```

Chrome, VSCodium, Nemo and Alacritty with tmux, with disposable profiles, go
through a power-off, a login and a switch. Chrome has windows with equal titles,
a popup and a page that never loads. It proves that content and place return,
that a parked workspace returns beside the open ones and that a power-off during
a login loses no content.

## HUD startup

```sh
python3 tests/integration/run_hud_headless.py --run --output /tmp/hud-test
```

Checks the startup presentation in a private Shell: finite progress through
resize and row reconstruction, accessible Abort and Run in background actions,
the status indicator, dismissal and reopening, abort receipts, a
backend-cancelled restoration, the lock-screen session boundary (hidden, no
grab) and disable/re-enable with a Gio load in flight (the old epoch is rejected
and the startup status reloads). The HUD has no shutdown interface: a status
document with `mode: "shutdown"` must be ignored, both with no prior status and
while a startup status is shown, and no modal grab is ever taken.
`--workspace-lifecycle` also exercises the Workspaces dialog against a private
synthetic `wsctl`. Requires sibling `login-hud` and `gnome-winctl` checkouts.

## Results and isolation

- Each native run uses its own session bus, XDG directories and Wayland socket.
- The `lifecycle` and `apps` scenarios use a private `HOME`; `placement`
  keeps `HOME`.
- Deadlines and process-group cleanup bound each run.
- `results.json` records checks and failures; logs stay in the output directory.
- Virtual monitors do not test physical GPU or hotplug behavior.

## Disposable Ubuntu VM

A release that changes units, the installer or the login is also tested in a
virtual machine with Ubuntu, GNOME on Wayland, the real applications and synthetic
data. Never run these steps on a working desktop and never copy real profiles into
the guest.

1. Install the previous release in the guest, configure several workspaces with
   different states and enable what the target computer has enabled, such as
   `wsctl-alerts.timer`.
2. Stage and schedule the new release and reboot. The release applies before the
   Shell starts, every workspace that is not parked opens, the HUD ends as ready
   and no user unit is failed.
3. Switch a profile, park and open a workspace, and run a save by hand.
4. Open one more window and power the guest off with `systemctl poweroff`. The
   journal of `wsctl-lifecycle-shutdown.service` has a finished final save. Start
   the guest cold: the new window is back too.
5. Schedule the previous release and reboot. It reads the same saves.

An account sign-in is not needed. A VM does not prove GPU, hotplug or physical
monitor behaviour.

## Workspace Lifecycle Manager

See [lifecycle validation evidence](lifecycle-manager/evidence.md) for the
independent checkpoint, permanent-slot, owned runtime and native adapter tests.
Use disposable GNOME sessions and a copy-on-write guest for any power-off or
owner-handover acceptance test. Never use the production desktop for these tests.

Use the headless lifecycle scenario and the lifecycle unit tests for
deterministic results, configuration errors and interrupted procedures. Actual
abrupt process termination, corrupted persistent state, power-off and monitor
detachment need their own isolated fixture and verification procedure.
