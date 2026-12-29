# Workspace Lifecycle Manager architecture

This page summarizes what the code does. The [specification](SPEC.md) gives the
rules and the [configuration guide](configuration.md) the settings and commands.

## Ownership

| Layer | Owner | Job |
|---|---|---|
| Workspace | GNOME WinCtl, optionally with Activity Workspaces in managed mode | A stable configured ID maps to one workspace name. Compact mode removes the slots of parked workspaces and adds them again in configured order. WinCtl lists, places and closes windows. |
| Session | `wsctl lifecycle` | One chosen state and one history of saves for each workspace. Providers read, open and close the apps; native apps own their content. |
| Runtime | systemd user manager | Configured background services run in one slice per workspace. CPU weights apply to each app's unit. |

Lifecycle mode is the only restoration owner. It refuses to change anything
while a known competing restore route is active.

![Ownership: the HUD and CLI drive wsctl lifecycle, which keeps per-workspace intent and checkpoints, drives scoped providers and GNOME WinCtl, and runs dedicated units through the systemd user manager.](diagrams/current-ownership.svg)

[PlantUML source](diagrams/current-ownership.puml).

## Procedures

One procedure runs at a time under one lock, in one pass. Nothing is retried.

1. **Choose.** `apply` records the chosen states and the profile at once, then
   waits for the lock. Only the last choice of each workspace counts.
2. **Save and leave.** Each workspace to park is saved. One that cannot be saved
   keeps its windows.
3. **Add slots.** Every missing workspace slot is added before anything opens.
4. **Close and open.** All windows of all workspaces are closed and opened at the
   same time, each as its own step. The window mover is told which windows to
   expect.
5. **Finish.** wsctl sets the CPU weights, removes empty parked slots in compact
   mode and reports the result.

`lifecycle login` waits for the Shell (up to 60 s) and for the saved monitors
(up to 10 s), then runs the same pass for every workspace that is not parked. A
window that is already open is taken. A login also finishes a switch that
power-off interrupted, because the chosen states are already recorded. A
procedure ends after three minutes at the latest.

A step that surely did not happen is a note on its workspace (yellow). An
unresponsive Shell or window mover or the time limit ends the procedure as
failed (red). A workspace whose saved state cannot be read is
failed, and the others go on. Exit status is 0 for ready, 3 for degraded
and 1 for failed. After a login the HUD reads `login-hud-status.json`; after a
switch the dialog reads `switch-status.json`.

**Abort restoration** begins no further step. Every workspace of that login then
counts as open with the windows it has, and later saves cover those. Its complete
save stays in the history; `wsctl lifecycle recover` brings it back.

While the session ends, no step begins either. If you cancel the log-out, the
restore goes on.

## States and saves

![A workspace moves between Parked, Active and Background; every change finishes.](diagrams/workspace-states.svg)

[PlantUML source](diagrams/workspace-states.puml).

A workspace is `active`, `background` or `parked`. `state.json` holds the chosen
state, the current save and the saves of the last openings. A list in the runtime
directory says which workspaces are open in this session. A save covers exactly
those, so an interrupted opening keeps the save it started from. Parking such a
workspace closes its windows without a save, and a note says so.

A save reads GNOME's window list and then asks each app once for at most 8 s.
An app that does not answer, or a window that it does not report, keeps the
content of the previous save, and a note says so. The final save at power-off
does not wait for a running procedure.

## Closing and safety

Parking saves the workspace and then asks GNOME to close each of its windows.
A window that GNOME shows on all workspaces stays, and so does one that GNOME
refuses to close, for example because you have just moved it to another
workspace; a note names it. A window that is not gone after 10 s makes wsctl end its
app with SIGTERM and, 5 s later, SIGKILL, only if none of that app's windows is
needed elsewhere. The desktop, the session services, tmux, Kitty and Agent Deck
are never ended this way. Otherwise the window stays open and a note names it.
Unsaved changes of an ended app can be lost.

Configured background services run through `systemd-run --user` in a slice of
their workspace, and parking stops that slice. An app gets the higher CPU weight
of the workspaces it has windows on. There are no memory caps and no freezing.

## Migration

`migrate` reads the state that the removed commands `wsctl save` and `wsctl
workspace` left and reports what it would
import. `--apply` imports it while lifecycle mode is disabled and only for
workspaces that have no state yet. A workspace with an unfinished switch starts
parked. The sources are not changed.

## Technical evidence and constraints

- `systemd.resource-control(5)` CPUWeight/IOWeight are relative within a slice and require cgroup controllers. `systemd-run(1)` transient units can target the user manager and slice. Unit lifetimes and PID identity are separate. Sources: https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html and https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html .
- Kernel cgroup v2 documents hierarchical controllers, `cgroup.events` populated state and memory/CPU/I/O accounting. Source: https://docs.kernel.org/admin-guide/cgroup-v2.html .
- GLib app launching can report success even though application startup fails; verify actual compositor window and app identity. Source: https://docs.gtk.org/gio/method.AppInfo.launch.html .
- On observed Ubuntu 24.04 systemd 255, cgroup2fs is available; cpu, memory, io controllers present at root. User-slice delegation and actual priority support need isolated tests. GNOME Shell 46, Wayland, three monitors.
