# VS Code workspaces

`wsctl save` captures VS Code windows through the optional workspace-state
bridge. The `vscode` checkpoint is provider-tagged and contains only validated
window/workspace records; an unavailable bridge is reported as a partial
capture and never replaces an existing good checkpoint.

Use `wsctl restore vscode --dry-run` to validate a checkpoint, or
`wsctl restore vscode` to reconcile it. Startup restoration is idempotent and
storage-backed workspaces are deferred (the stage waits with no results) until
configured cloud mounts are available and the login finalizer restores them. A missing legacy `vscode` category produces no action.

Shutdown-safe saves fail closed when live Code is present but the bridge cannot
produce a complete record and no previous VS Code checkpoint exists. With a
previous checkpoint, that checkpoint is retained and the shutdown HUD reports
the degraded capture.

## Installation and operation

```
make install-vscode
wsctl restore vscode --dry-run
wsctl restore vscode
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

Automatic startup uses the existing bounded category worker pool. Code is
started only when there are saved windows, and existing matching windows are
reused. Native windows can appear before the companion's `onStartupFinished`
activation. Restore waits for all open Code windows to acknowledge readiness
within the existing 30-second category deadline, including already-running
windows; native recovery must then settle before another window is launched.
It no longer declares the companion missing after a fixed eight-second wait.
A short socket response timeout is also retryable inside that full readiness
budget, including the acknowledgement after opening a missing project; it does
not trigger another project launch or bypass the wait while extensions activate.
After a project launch, the wait for its new window skips companions that are
busy, so one extension host held by another extension cannot hide the new window.
A selected window is placed as soon as its companion confirms the exact project,
before the storage and editor checks. If its companion is busy during any of
these requests, the window is retried after the other windows within the same
30-second deadline. A window still busy at the deadline ends as a retryable
failure: an identified one keeps its placement, an unidentified one is not
moved. Nothing observes VS Code content later, so waiting would only delay
login finalization. A companion that never becomes ready fails without
launching duplicate windows; permission, protocol and identity errors still
fail immediately. Readiness waits are shown in the HUD. Folder/display
availability failures remain category-local; other applications and cloud-drive
initialization can finish.
Drive-backed projects defer until the post-workspace mount phase to avoid a
startup dependency cycle. Filesystem probes and companion requests are bounded.

A closing window takes requests until its extension host exits, then drops
them. A capture, including the one before each window that a workspace switch
closes, asks again for up to six seconds until that companion is gone. A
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
Later checkpoints reuse that proof within the same GNOME enable epoch, reading
fresh editor state from the companion without opening any identification tabs.
A new companion instance, changed PID or new GNOME epoch requires identification
again. An unresponsive companion still cannot supply a checkpoint.
Custom `window.title` settings that omit the active editor can hide the marker;
this produces an explicit identification failure, never title/PID guessing.
Only Code marker identification is serialized with other Code identification.
Other applications can submit placement while Code or Chrome is waiting for its
companion. Normal Chrome restore markers also preserve desktop focus; popup
identification keeps its separate content-safe focus strategy. The adapter submits one final target to GNOME, which owns resize
staging, the configure queue and the saved-workspace handoff. A locked screen or
an unmapped new window leaves that native request pending. The HUD observes its
receipt after unlock, even when the original caller has finished; Ready still
requires verified project identity, content and native placement.

VS Code owns its editor layout, tabs, extensions and Hot Exit buffer backups.
wsctl never runs Save All, overwrites unsaved edits, rewrites Code's databases,
or claims that a fresh blank window recovered missing data. Unsaved edits with
disabled or unknown Hot Exit recovery block the shutdown checkpoint even when
a previous project recipe exists. Remote projects must also acknowledge actual
filesystem availability; authentication/trust prompts are never bypassed.

Empty editor windows with files/unsaved buffers and unsaved multi-folder
workspaces use native Code session recovery. If their exact identity is not
recovered, the job reports failure rather than synthesizing a different empty
window or workspace. Deleted projects, missing/renamed profiles, ambiguous
profile identities and unavailable saved displays likewise remain visible.
The adapter supports the installed stable `code` and `codium` applications on
the local GNOME desktop.

## Verification

`make test` includes adapter, capture/save/startup wiring, socket/extension and
VSIX packaging tests. Node protocol checks use a private temporary runtime.

`scripts/test-vscode-live.py --root /tmp/wsctl-vscode-live.<fixture>` is an opt-in
live harness: first launch disposable Code project windows using the fixture's
separate `data` and `extensions` directories. It limits ownership by both the
native process's exact user-data argument and the companion's user-data record.
It tests saved placement and a repeated restore that must not launch duplicates.
`--restore-saved` replays the fixture recipe after a separate test process exit;
`--minimize-first` also exercises minimized inactive-workspace placement.
The harness never starts/stops the OS or writes the production checkpoint.

Live verification on 2026-09-15 used three disposable windows: two different
folders both named `demo`, and a saved multi-folder workspace. Capture, placement
across physical displays/workspaces, normal/maximized/minimized states, process
exit/reopen and repeated duplicate-free restoration passed. Existing production
windows stayed open. This was not a full OS shutdown/reboot test, nor a live
Remote SSH/unsaved-buffer recovery test.

## Switching a workspace off

The companion reports the `switch_policy` capability and a `switch_blockers`
list. The protocol version stays 1; clients that do not know the field keep
using `unsupported_editors`, which still counts every non-text tab. Turning a
workspace off is blocked only by unsaved tabs, untitled tabs with content and
terminals with a running command. `editor_uris` keeps its original meaning
(it still lists diff operands and untitled tabs). The plain text files that can
be reopened by URI (`file` and `vscode-remote` schemes) are the separate
`text_editor_uris`; only those are compared and reopened when a workspace is
turned on, so diff and preview editors are never reopened as text.

Terminal commands are tracked with `window.onDidStartTerminalShellExecution`
and `onDidEndTerminalShellExecution` (VS Code 1.93 and later; the extension
still loads on 1.85 without them). The process tree is always read for a local
terminal through `/proc/<pid>/comm` and `/proc/<pid>/task/<pid>/children`: a
root process that is not zsh, bash, fish, sh or dash blocks, and so does any
child process of the shell, including a background or stopped job, or a running
shell integration command. A process named exactly `tmux` or `tmux: client`, as the root or a child,
does not block unless a shell integration command is running; a tmux server
(`tmux -D`) or any other name does.
Terminals of a remote window always block, as do terminals without a process ID
and unreadable processes; the message names the terminal.

Running windows pick up an updated companion after **Developer: Reload Window**.
