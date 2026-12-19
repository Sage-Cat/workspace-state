# Workspace State

Save and restore a GNOME Wayland desktop: application windows, workspaces,
monitors, browser tabs and terminal layouts. Requires Python 3.11+ and GNOME 46.

![Restoration progress](docs/screenshots/restoration.png)

Native HUD screenshot with example data. [More screenshots](docs/visual-guide.md).

- Restore Chrome, Alacritty/tmux, VS Code, Nemo and supported social apps.
- Restore Agent Deck dashboards and their saved Claude Code and Codex conversations.
- Checkpoint every five minutes, plus one bounded final save at power-off; shutdown is never blocked or cancelled.
- Keep the last good checkpoint when a new capture is incomplete.
- Show restoration progress and reported application problems in Login HUD.

## Workspace Lifecycle Manager

The opt-in lifecycle mode keeps stable workspace identities and independent
workspace checkpoints. It supports permanent slots or removing verified parked
slots from GNOME, Active, Background and Parked states,
profiles, explicit resource ownership, and a Login HUD management panel.
Providers verify content and window placement before reporting success. Shared
processes and applications with unverified or unsaved work require manual
resolution. The lifecycle owner restores layouts without replaying agent tasks.

- [Architecture and ownership](docs/lifecycle-manager/architecture.md)
- [Configuration, lifecycle commands and recovery](docs/lifecycle-manager/configuration.md)
- [Installation, migration, ownership handover and rollback](docs/lifecycle-manager/installation.md)
- [Validation and limitations](docs/lifecycle-manager/evidence.md)

Existing deployments retain the legacy behavior described below until they
explicitly migrate and enable lifecycle mode. Do not enable both restore owners.

## Install

Use [Desktop Workspace](https://github.com/Sage-Cat/desktop-workspace) for a
recursive clone of the tested component versions. Separate sibling checkouts
remain supported by [the release manifest](config/desktop-release.toml).
Review [setup requirements](docs/reference.md#install) before installing;
optional host integrations need local configuration.

```sh
make check
make install
```

Installation is scheduled for the next graphical login. Chrome also needs its
[companion extension in each managed profile](docs/reference.md#install).

## Use

```sh
wsctl save                 # replace the saved desktop state
wsctl show --details       # inspect it, including pending items
wsctl forget KEY           # drop a pending item that should not be restored
wsctl restore --dry-run    # preview restoration
wsctl restore              # restore saved applications and placement
wsctl deployment doctor   # compare source, installed and running versions
```

Save records the currently observed desktop. A saved item that is absent from
a complete capture disappears from the next checkpoint once this login has seen
it live; until then it stays pending, so an unrestored session, conversation or
window is never lost. `wsctl forget` drops one deliberately. When a provider reports an
incomplete capture, an explicitly allowed partial save keeps that provider's
last-good data. With Agent Deck configured, wsctl restores its dashboard scopes
and asks Agent Deck to resume open conversations by exact UUID. Missing,
ambiguous and changed records stay pending. See
[Agent Deck requirements and migration](docs/terminal-restoration.md#agent-deck).
Chrome reuse requires an exact, complete catalog with matching placement.

A waiting placement is not a completed restore. Check the HUD details before
retrying or replacing a saved checkpoint.

During login restoration, **Run in background** hides the HUD while work
continues. Reopen it from the top-bar status indicator. Tab and Enter navigate
the bounded panel without grabbing the desktop.

**Abort restoration** requests a cooperative stop for the current startup.
Already restored applications and the saved checkpoint stay intact. Chrome
acknowledges the exact startup context; pending native placements and queued
conversation launches stop, while already running clients remain open. The
HUD reports a stopped, partial restoration rather than completion. Items it
did not restore stay pending in later checkpoints.

Chrome returns window claims promptly and verifies tab URLs and groups
asynchronously from one native sample. Identification leases keep temporary
mapping markers isolated from content verification and competing activation.
Read-only observations remain available for later checkpoint and shutdown work.

## Turn a workspace off or on

Open **Workspaces** in the GNOME top panel. Turn off a named workspace to save
its supported windows (Alacritty with tmux and Agent Deck, Chrome, VS Code,
Nemo, configured desktop apps and Trilium Desktop) and request their normal
close; any other application on it is closed without being restored. The
workspace then leaves GNOME. Turn it on again to bring it back at its place in
the order, with its windows on their displays. Off workspaces stay parked
across logins and checkpoints and are not created at login.

The same controls are available from the terminal:

```sh
wsctl workspace list --json
wsctl workspace off -- "Writing"
wsctl workspace on -- "Writing"
wsctl workspace forget --yes -- "Writing"   # discard its archive
```

A partial operation keeps its archive. Finish any application save prompt and
retry from the menu, or choose **Keep … on and restore closed windows** to undo
an interrupted close. See [workspace switches](docs/workspace-switches.md) for
supported windows and browser recovery.

## Repositories

![Repository dependencies](docs/repository-dependencies.svg)

Solid arrows show runtime integration; dotted arrows show packaging only.
[PlantUML source](docs/repository-dependencies.puml) · [Checkout layout](docs/repositories.md)

## Documentation

- [Usage and screenshots](docs/visual-guide.md)
- [Configuration and commands](docs/reference.md)
- [Terminal names and conversation recovery](docs/terminal-restoration.md)
- [Deployment and rollback](docs/deployment.md)
- [Report problems to the HUD](docs/owned-system-alerts.md)
- [Architecture](docs/architecture.svg) · [PlantUML](docs/architecture.puml)
- [Shutdown sequence](docs/shutdown-flow.svg) · [PlantUML](docs/shutdown-flow.puml)
- [Testing method and results](docs/testing.md) · [Test commands](tests/integration/README.md)
- [Releases](docs/publication.md)
