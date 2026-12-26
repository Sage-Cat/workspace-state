# Workspace switches

This page describes the legacy Off/On route available with lifecycle mode disabled. For permanent slots, Active/Background/Parked and desktop profiles, see [Workspace Lifecycle Manager](lifecycle-manager/configuration.md).

**Workspaces** in the GNOME panel lists the unique, explicitly named slots in
a static workspace configuration, in the canonical order, including the ones
that are off. The same list is `wsctl workspace list --json`; switching is
`wsctl workspace on|off -- NAME`.

A workspace that is off is removed from GNOME: it disappears from the
overview, from `num-workspaces` and from `workspace-names`. The canonical order
of the names (for example Alpha, Bravo, Charlie, Delta, Echo) is kept in `workspaces/workspace-order.json` beside the archives. It
starts from the names GNOME has and puts a new name after its predecessor in
GNOME. Turning on inserts the workspace where the order puts it: at the index
that equals the number of present names that come before it. Only
workspaces the user named (`named: true`) enter the order; GNOME's own
"Workspace N" never does. The first named workspace of the order is the primary one: it is always on, `wsctl workspace
off` refuses it before any change ("NAME is the primary workspace and always
stays on"), `list --json` marks its row with `"primary": true`, and no cleanup
ever removes it. The last workspace cannot be switched off either. Login does not create the workspaces that are
off. Windows of other workspaces are bound by their workspace name, so the
index shifts of a removal or insertion change nothing for them, also while
another workspace has an unfinished switch.

Removal and insertion need the `edit_workspaces` capability of gnome-winctl.
Without it a switched-off workspace stays in GNOME, as before. An older
release left switched-off workspaces in GNOME: repeating `off` removes such an
empty workspace, and so does any other Off or On while it holds its
locks. The end of the next login does so for all of them: it waits up to 30
seconds for the locks and writes a diagnostic for everything it skips. Each
edit is asked for once; when GNOME refuses it, repeat the command. The cleanup
runs once in every run of the login finalizer and never changes the login
result. `wsctl workspace forget --yes`
of a removed workspace puts an empty one back first.

Turning off captures the workspace, checks that every known window has a
recovery recipe, then requests each exact window to close. Shared browser
processes and tmux servers can continue serving other workspaces. A terminal
client detaches from its saved tmux session. Background processes can continue
running after their last window closes. Sticky windows remain available to all
workspaces.

## Known and other applications

Only known applications are archived and restored: Alacritty (with tmux and
Agent Deck dashboards), Chrome, VS Code, Nemo, the desktop apps from
`desktop-apps.toml` and Trilium Desktop. A known window that cannot be captured
or verified blocks turning off; a known program is never closed in silence.
A known program running as an X11 client (Alacritty, Chrome, VS Code, Nemo)
blocks as well.

Every other window is closed without a recipe and is not restored. That
includes any X11 client, also a configured app such as Steam, because an X11
window can be neither archived nor identified safely, and a dialog of such a
window. With `close_x11_window` gnome-winctl closes an X11 window on request
(`--allow-x11`) and refuses when the same client shows a window on another
workspace, because Mutter's close can fall back to killing the client. A
dialog is told by its `transient_for` parent, not by process, and is not asked
to close separately: with the `close_transient` capability one request with
`allow_transient` goes to the root of each family and GNOME closes the whole
family; a family with any window of a known application is never closed and
blocks turning off. A new gnome-winctl also lists `other_windows` (dialogs and other windows its
normal list lacks) and the `blockers` of each workspace: they are named with
their kind and title and count for the occupation of an application's scope.
The extension refuses to close on a workspace with such a window (a dialog of
a type other than normal), so each one blocks turning off before any change
and has to be closed by you first. Without the capability, or when GNOME refuses a member
(for example a dialog-type window), turning off fails naming the window. Closing runs first,
with a fresh check of each window before its request. If one stays open (it
may be asking to save), turning off fails with the window named, no scope is
signalled and no known window has been closed yet. A dialog that such a window
opens on the same workspace makes GNOME refuse every further close there, so
turning off waits up to 10 seconds for your answer before its next request.

Only when no window of the application is left anywhere (nor one GNOME cannot
list), its own scope is ended, for an application that has left tray processes
behind (Steam stays in the tray). The scope is sent SIGTERM, and only when all
of these hold: it is an `app-*.scope`, a
`snap.*.scope` or wsctl's own `wsctl-app-social-<app>-*.service` launch unit of a
configured app, in the user manager (never another service, a session scope,
GNOME Shell, D-Bus or another wsctl unit such as an Alacritty window); a family with a window on another workspace (Mutter puts an unattached child on the active one) blocks too, naming the window and its workspace; no window on any other workspace and no known
window belongs to a process of the same cgroup; no tmux server runs in it; and
it still has processes. There is no SIGKILL and no `systemctl stop`. The
archive keeps the list of the closed applications for reference only.

Trilium Desktop is known, and each of its windows is a separate recipe that
remembers the notebook directory of its process (from the open
`.trilium/data/document.db`, else `TRILIUM_DATA_DIR`, the only variable read).
Turning on takes an open window of the saved notebook or starts
`trilium-repo DIR` once, or the plain launcher when no directory was saved.
Windows of one notebook are started one after another, and a further window of a
running notebook is started with `--new-window`, because Trilium otherwise only
focuses the running one. A window on another workspace is never taken or moved.
The launch unit stops gracefully at logout (SIGTERM to the whole group, SIGKILL
only after 30 seconds). A Trilium that cannot be restored is a note, never a
workspace left in `opening`.

Any other known desktop app (Telegram, Viber, Slack) has one main window. When
that window is already open on another workspace, turning on leaves it there,
says so and does not restore the archived one.

Without `close_x11_window` (an older gnome-winctl) turning off behaves as
before: an X11 window blocks and the message asks for the update.

When something blocks turning off, the message lists every cause, naming the
workspace and the window (VS Code folder or title) plus the tab or terminal.
It is cut at 240 characters and ends with `+N more` for the rest. Causes are:

- a window GNOME cannot close or archive: a dialog of a known window, a
  minimized window with no recipe, a known window that cannot be captured, or
  an ambiguous one;
- windows GNOME cannot list (counted, for example dialogs);
- a modal dialog;
- a VS Code window with unsaved tabs, an untitled tab with content, or a
  terminal with a running command (see below);
- Chrome tabs that cannot be reopened by URL.

Save or cancel application prompts yourself.

Archives live in the user's private Workspace State data directory. The
five-minute checkpoint, ordinary login and final shutdown capture preserve
parked workspaces. An unreadable archive pauses only its own workspace: `list`
shows it as `partial` with the workspace name, ordinary login leaves that
workspace's windows alone, and every other workspace keeps working.
The archive does not say which Chrome profiles or VS Code data directories its
windows used, so for a workspace paused this way those are not protected from
native session replay: Chrome or VS Code can bring its parked windows back on
login. Turning on is not possible for an unreadable archive, so close such
windows yourself; `forget` ends the pause but does not prevent a replay.
`wsctl workspace forget --yes -- NAME` discards the archive. `on` can no longer
reopen the windows saved in it, and items the ordinary checkpoint still lists as
pending are no longer hidden, so they return at the next login unless dropped
with `wsctl forget KEY`. Without `--yes` the command only says what it would
discard. An interrupted or blocked Off retains the archive and its retry
direction. Save or cancel application prompts yourself. To reverse an
interrupted close, choose **Keep … on and restore closed windows**. When the
screen is unlocked, monitor recovery continues to use the existing GNOME
window controller.

When an archived workspace shares a Chrome profile or VS Code data directory
with an active workspace, cold startup opens only the active recipes. For
Chrome, the profile starts with its own session restore, which holds only the
windows of workspaces that are on, and Workspace State moves those windows to
their saved workspace and display instead of rebuilding them from URLs. A
profile that has no window of an enabled workspace, or whose switch did not
finish, starts without a startup window so Chrome cannot replay a closed
window; its windows stay in the archive. If VS Code's `window.restoreWindows`
is `preserve`, it can reopen parked projects on its own.

## Turning on

Each archived window is opened once: an open window is taken, a missing one is
started, and the window mover gets one move for it. Nothing is verified
afterwards. A window that does not open is a note, and the workspace is on. A
window that an interrupted Off left open stays where it is. A single-window app
that is open on another workspace stays there.

## VS Code

Turning off is blocked only by unsaved tabs, an untitled tab with content, and
a terminal with a running command. Diff and preview editors, settings, chat and
other webviews do not block; they are closed with the window and VS Code is
free to restore them or not.

Turning on takes an open window with the same project, or starts the editor
once with `--user-data-dir`, `--profile` when it is not the default, and
`--new-window --folder-uri <folder>`, so VS Code restores that window's own
editors (webview state may be lost). A folder or workspace that is already open
on another workspace is not launched, because `code` would focus that window.
Plain text files that VS Code did not restore are asked for once. A window
without a folder is started with a marker file that is closed afterwards.

A local terminal blocks when its root process is not an interactive shell
(`ssh`, `python`, a task), when a shell integration command is running, or when
the shell has any child process, including a background or stopped job. A tmux
client (a process named exactly `tmux` or `tmux: client`), as the root process
or under the shell, does not block, because the session lives in the tmux
server; a tmux server run in the terminal, or a running shell integration
command, still blocks. Without shell integration the process checks decide alone.
Terminals of a remote window stay conservative: they always block and the
message names the terminal, as does a terminal without a process ID or one
that cannot be inspected. A helper process of the prompt can
cause a false block; close or detach that terminal.

The window must run the current companion. After updating it, reload each open
VS Code window with **Developer: Reload Window**; until then the old companion
keeps its stricter rule (any unsaved edit or non-file editor blocks).

## Chrome

The companion captures each selected window's tabs and groups, and GNOME closes
the window. Turning on takes an open window that shows more than half of the
saved tabs, or creates a new window with the saved URLs, order, pinning,
selected tab and groups (names, colors and collapsed state). Page history, form
state and in-page application memory are not part of the URL archive. Group IDs
may change. Private windows are not reopened. Turning on does not check the
pages afterwards.

Turning off needs every tab to be reopenable by its URL: `http:`, `https:`,
`file:`, `about:blank` and `chrome://` pages (settings, extensions, history and
the like) qualify. `data:`, `blob:`, `devtools:`, `view-source:`,
`chrome-extension:` and similar pages, and `chrome://` pages that act on the
browser (`crash`, `kill`, `quit`, `restart`, `hang`), do not; the message names
their schemes so you can close those tabs first.
