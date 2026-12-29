# Default file manager (Nemo)

A save stores each Nemo window's ordered folder URIs, active tab, named workspace,
physical display, frame geometry and normal/maximized/fullscreen/minimized state.
A save without Nemo windows launches nothing.

## Installation

On Ubuntu install `nemo-python` and `gir1.2-nemo-3.0`, then:

```sh
make install-file-manager
```

The target checks the dependencies and installs the provider at
`~/.local/share/nemo-python/extensions/wsctl_nemo_bridge.py` (under `PREFIX`
when overridden). Normal `make install` includes this target. The provider loads
inside Nemo at its next launch; an already running Nemo must be closed/reopened
normally to load an update. The installer never closes user windows, changes the
default file manager, restarts GNOME or installs a persistent background service.

## Exact capture, not title guessing

Nemo's Python LocationWidgetProvider receives actual folder URIs. Invisible
provider widgets identify the URI belonging to each Gtk notebook tab. A small
session-bus bridge at `org.sagecat.WorkspaceState.Nemo1` exposes that state.
During capture a random title lease correlates a GTK window with its exact
GNOME ID and Nemo PID. Titles are restored in `finally`, or after three seconds
if the caller disappears; navigation/title changes are never overwritten.

Restoration takes an existing window with the same ordered folder list, claims
each window at most once, and starts Nemo only for a missing window. It waits up
to 60 seconds for the window, selects the saved tab and asks the window mover
for one move. It does not check where the window landed. A window that does not
open or cannot be moved is one note. Repeating restoration does not duplicate
open windows.

The category is currently Nemo-specific. If the default directory handler has
changed, the windows are notes; no other file manager is launched. Split-pane
views or incompletely loaded tabs fail capture explicitly; their folder paths are
never guessed. URI validation rejects embedded passwords,
control characters, non-directory launch targets and unsupported schemes.

Paths under the directory of a configured drive (`host.toml`, see
[deployment](deployment.md#private-host-configuration)) require both the matching
active service and an actual mountpoint before any directory probe or launch; the
restore waits for them up to 60 seconds. A window with an unavailable folder is a
note, not an empty local directory.

## Verification

Automated tests cover validation, duplicate-window matching, bridge
lifetime/leases, mount gates and partial errors. The
[real applications scenario](testing.md#real-applications-scenario) uses Nemo.
