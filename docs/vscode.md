# VS Code workspaces

The workspace-state companion tells wsctl which projects and files the windows of
VS Code or VSCodium show. A window whose companion does not answer keeps the
content of the previous save, and a note says so.

## Installation

```sh
make install-vscode
```

The narrow installer builds a local VSIX using only Python's standard library
and installs `sagecat.workspace-state-companion` with the official Code CLI.
It updates the default profile and verified existing named profiles; it never
creates profiles, changes workspace/user settings, or restarts an editor. New
installations can activate in an already-open window. If Code requires a reload
after an extension upgrade, reload that window when convenient; wsctl does not
force it. No GNOME extension update is required: HUD rows are data-driven.

`scripts/install-vscode-extension.py` also accepts `--user-data-dir`,
`--extensions-dir`, `--profile`, `--force`, and `--package-only` for explicit
isolated installations. Named profiles must exist in the local registry.

## Restore

The editor is started only when there are saved windows, and existing matching
windows are taken. A missing window needs one start of the editor, which brings
back its own windows, and one launch of the project. The restore waits up to 60
seconds for the editor and for each window and then asks the window mover for one
move. A text file that VS Code did not bring back is asked for once. Nothing
observes VS Code content afterwards. A window that does not open is one note; the
other windows and applications continue. A project on a
configured cloud drive that is not mounted yet is a note.

A closing window takes requests until its extension host exits, then drops
them. A capture asks again for up to six seconds until that companion is gone. A
companion that keeps failing to answer still fails the capture: its window may
be open.

## What is saved

Each window records its full folder URIs or `.code-workspace` URI, ordered
workspace folders, local/remote identity, verified Code profile, user-data
directory, and native placement. Native placement uses GNOME workspace names
and physical display identities, plus geometry and normal/maximized/minimized/
fullscreen state. Window IDs and process IDs are runtime-only, not durable keys.

The companion runs in the local UI extension host, including for Remote SSH
projects. It publishes metadata over a private per-window Unix socket, not a
network listener. The client verifies socket permissions, peer UID/PID, protocol
version, and window instance. It does not collect document contents, passwords,
authentication tokens, or editor databases.

To identify a window precisely, the companion briefly opens a read-only,
script-disabled webview with a random title. The adapter matches that unique
title to a GNOME window, then disposes only that temporary panel. Focus is
preserved; a three-second lease also cleans up after an interrupted client.
Once identified, the companion instance and its authenticated process ID are
bound to the GNOME stable window ID and native PID in a private runtime cache.
Later saves reuse that proof within the same GNOME enable epoch, reading
fresh editor state from the companion without opening any identification tabs.
A new companion instance, changed PID or new GNOME epoch requires identification
again. A window whose companion does not answer keeps the content of the previous save.
Custom `window.title` settings that omit the active editor can hide the marker;
this produces an explicit identification failure, never title/PID guessing.
A locked screen leaves the move to the window mover.

VS Code owns its editor layout, tabs, extensions and Hot Exit buffer backups.
wsctl never runs Save All, overwrites unsaved edits, rewrites Code's databases,
or claims that a fresh blank window recovered missing data. While a window has
unsaved edits and Hot Exit is off or unknown, the editor windows keep the content
of the previous save. Authentication and trust prompts are never bypassed.

Empty editor windows with files/unsaved buffers and unsaved multi-folder
workspaces use native Code session recovery. If the editor does not bring one
back, it is a note, and so is a deleted project or a missing profile. The adapter supports the installed stable `code` and `codium` applications on
the local GNOME desktop.

## Parking a workspace

Parking closes the editor windows of the workspace after the save. The setting
`window.restoreWindows` must be `none`, otherwise the editor brings parked
projects back by itself. A diff, a preview or a webview is closed with its window.
A window that stays open, for example because it asks to save, ends as described
in [closing and safety](lifecycle-manager/architecture.md#closing-and-safety).
Only plain text files (`file` and `vscode-remote`) are asked for again.

The companion also reports `switch_blockers`: unsaved tabs, untitled tabs with
content and terminals with a running command. wsctl keeps them in the save for
older releases and does not act on them.

Running windows pick up an updated companion after **Developer: Reload Window**.

## Verification

`make check` includes the adapter, capture, restore, socket, extension and VSIX
packaging tests. The [real applications scenario](testing.md#real-applications-scenario)
uses VSCodium with a disposable profile.
