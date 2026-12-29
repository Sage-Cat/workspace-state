# Provider contract

A provider knows one kind of app: how to describe its open windows for a save and
how to open the saved ones. The [Workspace Lifecycle Manager](lifecycle-manager/architecture.md)
runs them side by side.

## Rows

A provider turns its saved record into one row per window:

```python
rows(record) -> list[steps.Row]
```

`chrome`, `vscode`, `file-manager`, social apps and terminals all use it. A row
holds an `identifier`, a `label`, the `app_ids` of its window, the saved
`placement` and `open(desk)`, which returns the GNOME window ID.

`steps.restore(row, desk)` opens the window and asks the mover once for its saved
place, with the row identifier as the key. `steps.announced(rows)` tells the
mover which windows are coming, so that it holds them.

Each step runs once. A window that is already open is taken. A window that does
not appear, or that the mover refuses to move, ends as not done with one
sentence, and the other rows continue. Nothing checks afterwards where the
window landed or what it shows. A failure of the desktop itself stops the whole
procedure. A window that waits for an absent display is a note.

## Captures

`capture_vscode`, `capture_file_manager`, `capture_social_apps`, `capture_browser`
and `lifecycle_kitty.capture` get one GNOME window list and, except for Chrome,
the windows to describe. Each app is asked once. It answers for the windows that
it knows; a window without an answer keeps its content from the previous save.
Terminals are read from tmux and `/proc`.

## Identifying windows

**Chrome.** A saved window and an open one are the same when more than half of
the tabs of both agree. Capture matches Chrome windows to GNOME windows by
title and then by opening order, without touching them. Restore finds a window that it creates by its marker title. See
[browser integration](reference.md#browser-and-desktop-integration).

**Desktop apps.** A window is the saved one by its app, and for Steam by its
title (`steam_title`, or the main window) or for Trilium by its notebook. The
size never decides. Snaps wait at most 15 s for a running refresh before the one
launch. Steam installs a pending update in a window of its own process
(`-child-update-ui`), also titled Steam. That window never counts as a saved
Steam window. GNOME gives a game that Steam started Steam's application
identity, so a Steam window must be drawn by one of Steam's configured
executables.

**Terminals.** A saved terminal takes an Alacritty window whose client shows the
saved tmux session. See [terminals and conversations](terminal-restoration.md).

VS Code restore takes an open window with the saved project identity, or checks
the saved profile and resources, starts the editor once and launches the project
once. A file that did not come back is asked for once. A folder or workspace that
is open on another open workspace is not opened twice. Editor contents belong to
native Hot Exit. Social app content is application-owned too.

The Chrome native host has one request per local client. Client reads, request
waits, writes, native-output writes, connection counts, and output queues are
bounded. All client and native-output writes are nonblocking. Socket cleanup
compares the original filesystem pathname device/inode and preserves a
replacement socket. A stalled peer cannot block other local clients indefinitely.
