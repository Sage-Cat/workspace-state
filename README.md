# Workspace State

Save and restore a GNOME Wayland desktop, one workspace at a time: application
windows, monitors, browser tabs and terminal layouts. Requires Python 3.11+ and
GNOME 46.

![Restoration progress](docs/screenshots/restoration.png)

Native HUD screenshot with example data.

- Restore Chrome, Alacritty with tmux, VS Code, Nemo, Kitty dashboards of Agent
  Deck, Trilium and configured desktop apps.
- Keep each workspace open, open in the background or parked, and switch several
  at once with a profile.
- Save every open workspace every five minutes and once more at power-off;
  shutdown is never blocked or cancelled.
- Show the restoration and what was not done in Login HUD.

Each procedure runs once. A window that does not open or cannot be moved is a
yellow note on its workspace; a failure of the desktop itself stops the
procedure in red. Agent tasks and terminal commands are never replayed.

- [Overview in diagrams](docs/lifecycle-manager/architecture-overview.md)
- [What the code does](docs/lifecycle-manager/architecture.md)
- [Settings and commands](docs/lifecycle-manager/configuration.md)
- [Installation, migration and rollback](docs/lifecycle-manager/installation.md)
- [Validation and limitations](docs/lifecycle-manager/evidence.md)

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
Nothing is saved or restored until you
[configure and enable the lifecycle mode](docs/lifecycle-manager/installation.md).

A release with the older commands (`wsctl save`, `restore`, `show`, `forget`,
`workspace`, `startup` and `tmux`) needs a look at
[what to do before the upgrade](docs/lifecycle-manager/installation.md#upgrade-from-a-release-with-the-older-commands).

## Use

```sh
wsctl lifecycle list                   # the workspaces and their states
wsctl lifecycle set writing parked     # save and close one workspace
wsctl lifecycle set writing active     # open it again
wsctl lifecycle profile gaming         # switch several workspaces at once
wsctl lifecycle checkpoint             # save the open workspaces now
wsctl lifecycle windows                # the windows that the saves hold
wsctl lifecycle history writing        # older saves, for `wsctl lifecycle recover`
wsctl deployment doctor                # compare source, installed and running versions
```

**Workspaces** in the GNOME top panel does the same with buttons. During the
restoration after login, **Run in background** hides the HUD while work
continues; reopen it from the top-bar status indicator. **Abort restoration**
begins no further step; what is open stays open, and the complete save stays in
the history.

## Repositories

![Repository dependencies](docs/repository-dependencies.svg)

Solid arrows show runtime integration; dotted arrows show packaging only.
[PlantUML source](docs/repository-dependencies.puml) · [Checkout layout](docs/repositories.md)

## Documentation

- [Setup and application reference](docs/reference.md)
- [Terminals and conversations](docs/terminal-restoration.md) · [Editor](docs/vscode.md) · [File manager](docs/file-manager.md)
- [How applications are restored](docs/provider-contract.md)
- [Deployment and rollback](docs/deployment.md) · [Shutdown compatibility](docs/shutdown-compatibility.md)
- [Report problems to the HUD](docs/owned-system-alerts.md)
- [Testing](docs/testing.md) · [Test commands](tests/integration/README.md)
- [Releases](docs/publication.md)
