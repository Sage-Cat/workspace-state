# Setup and application reference

[Overview](../README.md) · [Settings and commands](lifecycle-manager/configuration.md) · [What the code does](lifecycle-manager/architecture.md)

## Install

```sh
make install
```

Nemo integration needs Ubuntu packages `nemo-python` and `gir1.2-nemo-3.0`.
`make install-file-manager` installs only that integration without restarting
Nemo or GNOME. See [file manager restoration](file-manager.md)
for behavior, safety checks and isolated verification.

`make install` stages one immutable production release from the current sibling
repositories and schedules its installation **before the next graphical login**.
It leaves this session's helper paths and the loaded HUD together until logout.
The next-login activation unit switches all owned paths transactionally; a failed installation retains the previous release and does not block the desktop.
Only systemd unit definitions are reloaded when scheduling; no applications,
cleanup services, extensions, or desktop sessions are restarted or enabled.
Inspect source/installed/scheduled/running versions with `wsctl deployment doctor`.
See [deployment and rollback](deployment.md).

Python 3.11 or newer is required. Production `make install` rejects a nondefault
`PREFIX` before writing anything; isolated tests/install roots use the documented
`deployment.Locations` API. `make install-dev` explicitly retains the former
mutable-source setup and host/service activation. Component-specific legacy
install targets, including `install-session`, are explicit development/host helpers.
Keep GNOME on Wayland; enable any first-time GNOME extensions explicitly.

Branded Google Chrome does not permit command-line installation of unpacked
extensions. Install the companion once in every Chrome profile that wsctl should
manage:

1. Open `chrome://extensions` and enable **Developer mode**.
2. Choose **Load unpacked** and select
   `~/.local/share/workspace-state/chrome-extension`.
3. Open the extension options, keep the profile label unique, and enter its
   Chrome profile directory. The supported browser app ID is `google-chrome`.
4. Restart Chrome once so its service worker connects to the native host. After
   applying a scheduled release, use **Reload** on `chrome://extensions` (or
   restart Chrome) so the running service worker uses the new protocol. For a
   signed-in profile, the native host can resolve its real Chrome directory (for
   example `Default` or `Profile 1`) automatically; the options remain the
   fallback for unsigned profiles.

If Chrome currently registered the checkout directory, re-register **Load unpacked**
from the stable managed directory after the scheduled installation, using the
unchanged key/ID and checking the profile mapping. Reloading the checkout path
cannot activate the immutable release. Doctor flags this mismatch; preferences
are never rewritten automatically.

The fixed unpacked-extension ID is `gnccboicpdhhhpdcogeleiegokieocmn`.

Restore leaves the tab groups of an open Chrome window as they are. A window that
Chrome remembers as closed comes back with its own groups. A window that wsctl
creates again gets its saved groups. Chrome keeps each of them as one more saved
group, because its extension API cannot reopen a saved group from the bookmarks bar.
A group that Chrome refuses is left out and its tabs stay.
See the Chrome APIs for [tab groups](https://developer.chrome.com/docs/extensions/reference/api/tabGroups)
and [closed windows](https://developer.chrome.com/docs/extensions/reference/api/sessions).

`make install` also installs the Alacritty wrappers. The desktop launcher and the
GNOME terminal shortcut start no restore. A terminal opened from them without
arguments gets a temporary tmux session named after its workspace, never the name
of a saved session; it ends with the terminal. A Kitty terminal needs no wrapper.

## Units

| Unit | What it does |
| --- | --- |
| `wsctl-lifecycle-restore.service` | restores the open workspaces once per login; the only unit you enable |
| `wsctl-lifecycle-checkpoint.timer` | saves two minutes after login and then every five minutes |
| `wsctl-lifecycle-shutdown.service` | holds a logind delay lock and runs the final save |
| `wsctl-alerts.timer` | [scans your own programs](owned-system-alerts.md) every five minutes |
| `cloud-drives-warmup.timer` | reads the folder lists of the [configured drives](deployment.md#private-host-configuration) |

## Final save

wsctl never cancels, blocks or delays a power-off beyond logind's delay window,
and a plain `sudo shutdown now` is treated like the menu.

- On GNOME `QueryEndSession`, logind `PrepareForShutdown(true)` or GNOME
  `EndSession`, whichever comes first, the shutdown client starts
  `wsctl lifecycle checkpoint --auto --final` in its own process group. GNOME
  sends `QueryEndSession` before its dialog, while applications are still open.
  It is answered at once, and `EndSession` after the save ended or timed out,
  always with `True`. `CancelEndSession` and `PrepareForShutdown(false)` re-arm
  the client.
- The budget is `min(20 s, InhibitDelayMaxSec - 3 s)`, at least 1 s
  (`InhibitDelayMaxSec` is read from logind, 5 s if unreadable). At the deadline
  the group gets `SIGTERM`, one second later `SIGKILL`, and the lock is released.
- The first signal writes `$XDG_RUNTIME_DIR/workspace-state/session-ending.json`
  (boot ID, client PID and start time). While it is valid, no timed save runs and
  no restore begins another step. A marker of a dead process or another boot is
  ignored.
- The journal of `wsctl-lifecycle-shutdown.service` has these lines:
  `wsctl: final save started; trigger=<query-end-session|prepare-for-shutdown|end-session>; budget=<N.N>s`,
  `wsctl: final save finished; rc=<n>; elapsed=<N.N>s`,
  `wsctl: final save stopped at deadline; elapsed=<N.N>s`,
  `wsctl: logind delay lock released` and `wsctl: GNOME <signal>`.

A privileged forced power-off can override the delay window; only the last timed
save covers it. Opt-in corrections of the stop order of other Ubuntu services are
in [the shutdown compatibility guide](shutdown-compatibility.md).

## Desktop apps

Slack, Discord, Telegram, Viber, Trilium and the apps that you register are saved
with their windows. A save also records whether an app was running
without a window, such as in the tray; the restore does not start such an app.

The restore uses the installed desktop launchers. It takes an open window of the
app or starts the app once, waits up to 60 s for the window and asks the mover
for one move. A snap that is being refreshed is waited for up to 15 s. Discord
that started in the tray is asked once to show its window. Steam's update window,
also titled Steam, never counts as its main window. A single-window app that is
open on another open workspace is not moved. An app that does not open is a note
and does not stop the others. wsctl never sends messages.

Additional desktop apps can be registered in the private file
`~/.config/workspace-state/desktop-apps.toml` (`XDG_CONFIG_HOME` is respected):

```toml
[[apps]]
id = "notes"
label = "Notes"
aliases = ["org.example.notes"]
desktop_ids = ["org.example.Notes"]
executables = ["notes"]
```

Use the app IDs reported by `gnome-winctl windows`. Desktop IDs name installed
`.desktop` launchers without the suffix; executable names identify background
processes. IDs must be unique and must not overlap a built-in app. No commands
or application credentials belong in this file.

**Trilium Desktop** is registered by default (window class `trilium`, launcher
`trilium.desktop`, executable `trilium`), so it needs no entry. Each saved window
takes an open window of its notebook or gets one launch of its own; launches of
one notebook go one after another. A window on another open workspace is never
taken, moved or closed.
The save takes the notebook from the database the process holds open
(`DIR/.trilium/data/document.db`; databases of two notebooks name none), since
Chromium overwrites the process's environment area with its title; only then
does it read `TRILIUM_DATA_DIR`, ending in `/.trilium/data`, and nothing else of
the environment. The directory DIR is kept, and the restore starts
`~/.local/bin/trilium-repo DIR` for it. Without a notebook the launcher
starts a plain Trilium, which decides which notes it opens, unless one without
a notebook already runs. A further window of a running notebook is launched
with `--new-window` (`TRILIUM_ELECTRON_FLAGS`), since Trilium only focuses the
running one otherwise. Its launch unit stops gracefully at logout.

Adding an entry alone does not launch the app; the next save records its windows.
If you remove the entry of an app that a save still holds, its windows are notes.
Content and sign-in stay with the app. Disable an app's own autostart if its
windows should follow the saves.

Chromium apps keep a lock in their profile that names a process only by its number.
After a power-off that number can belong to another program, which the app then
kills. Therefore the login first removes `SingletonLock` of Chrome and ChatGPT
(`google-chrome` and `Codex` in `~/.config`) if it is older than this boot.

## Browser and desktop integration

Chrome communicates through a native-messaging host and a private Unix socket
under `$XDG_RUNTIME_DIR/workspace-state/`; wsctl does not parse Chrome's private
session files.

**Restore.** A profile that is not connected is started once with its
`--profile-directory`, `--hide-crash-restore-bubble` and one marker window. When
the first saved window is there, the marker window goes, with the pinned tabs that
Chrome added to it from its last run. The companion must connect within 60 s and
report protocol version 3 with `list_windows`, `restore_window`, `finish_window`
and `exact_capture_identity`.

A saved window and an open one are the same when more than half of the tabs of
both agree. An open window is taken as it is: restore does not navigate, regroup
or close it. A saved window with no open one is opened once. `restore_window`
looks among the windows that Chrome remembers as closed, at most 25 with the closed
tabs. One with the same addresses and pinned tabs in the same order comes back as
Chrome's own window: with the history of its tabs and the saved tab groups it had. A
tab in a group opens at the address that its group kept, so a tab whose address
differs is sent to the saved one. If there is no such window, `restore_window` makes
an unfocused one with the saved tabs and groups. Chrome does not remember a tab whose
page never answered, so a window made just before a power-off is made once more.
Either window gets a marker page, and the
answer does not wait for the pages. wsctl finds the GNOME window by the marker
title, and `finish_window` selects the saved tab and removes the marker. Then the
mover gets one move. Restore does not compare tabs afterwards. An incognito
window, a window type other than normal or popup, and a window without tabs
cannot be reopened; each window that fails is a note of its own.

**Capture.** Every connected profile is asked once, side by side. A window that
still shows a marker page is skipped. Each Chrome window is matched to a GNOME
window without touching either:

1. A title that only one window shows tells the pair.
2. Windows with the same title are paired in the order in which they opened.
3. The rest, whose titles just changed, are paired in the same order if none is
   missing.

A window without a GNOME window is left out, and the save keeps the previous
content of the workspace's Chrome windows with a note.

`gnome-winctl` exports window capture and one-shot placement at
`org.sagecat.GnomeWinCtl1`; wsctl needs its `one_way_v1` capability. `wsctl` uses
its JSON CLI as the integration boundary so the placement service remains
independently useful to other tools.
