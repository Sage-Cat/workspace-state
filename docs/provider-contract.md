# Provider contract

The opt-in [Workspace Lifecycle Manager](lifecycle-manager/architecture.md) reuses these result contracts and adds independent durable intent, operation receipts and exact per-workspace ownership.

## Rows

A provider turns its saved record into one row per window:

```python
rows(record, *, workspace=None) -> list[steps.Row]
```

`chrome`, `vscode`, `file-manager`, social apps and terminals all use it. A row
holds an `identifier`, a `label`, the `app_ids` of its window, the saved
`placement` and `open(desk)`, which returns the GNOME window ID.

`steps.restore(row, desk)` opens the window and asks the mover once for its saved
place, with the row identifier as the key. `steps.announced(rows)` tells the
mover which windows are coming, so that it holds them. `steps.restore_rows`
does both for the commands that restore one kind of app (`wsctl restore`,
`wsctl startup`) and counts the windows.

Each step runs once. A window that is already open is taken. A window that does
not appear, or that the mover refuses to move, ends as not done with one
sentence, and the other rows continue. Nothing checks afterwards where the
window landed or what it shows. A failure of the desktop itself stops the whole
procedure. A window that waits for an absent display is a note.

## Evidence

The older commands report through `provider_results.py`. Each item has identity,
content and placement phases: `unknown`, `verified`, `failed` or `skipped`.
`verified` means that the step was done; content is `skipped`. `ProviderCount`
retains integer compatibility and carries `.results`; `ProviderRestoreError`
carries the same per-item evidence.

Advisory attention (text starting `Advisory: `) never makes an item unsuccessful
and never counts as an error. A retained Chrome recipe whose last good capture
was more than 30 minutes older than the moment the snapshot was published is
reported at restore as the item `recipe-age`, so the status and HUD show
`degraded`. A night between a logout and the next login does not count. The first
successful periodic capture replaces the recipe. `wsctl show` prints a `STALE`
line.

## Identifying windows

**Chrome.** A saved window and an open one are the same when more than half of
the tabs of both agree. Capture matches Chrome windows to GNOME windows by
title, by pairs proven earlier in the login and by opening order, without
touching them. Restore finds a window that it creates by its marker title. See
[browser integration](reference.md#browser-and-desktop-integration).

**Desktop apps.** A window is the saved one by its app, and for Steam by its
title (`steam_title`, or the main window) or for Trilium by its notebook. The
size never decides. Snaps wait at most 15 s for a running refresh before the one
launch. Steam installs a pending update in a window of its own process
(`-child-update-ui`), also titled Steam. That window never counts as a saved
Steam window. GNOME gives a game that Steam started Steam's application
identity, so a Steam window must be drawn by one of Steam's configured
executables.

Agent Deck supplies conversation identity through its private registry. Exact
restore pins the profile, record ID, native UUID, tool, account and group. The
CLI must atomically validate those fields before launching. CLI acceptance starts
verification. A matching positive observation binds the record to a live native
foreground client on the correct tmux socket and pane. An idle status, registry
record or dashboard alone cannot verify a conversation. The startup continuation
can retry only exact bindings still pending in the original startup operation.

For installations without Agent Deck, terminal session identity prioritizes a uniquely owned rollout. Multiple owned rollouts are
ambiguous and fail closed. Only the explicit positional UUID in `codex resume
[--no-alt-screen] UUID ...` is accepted as argv fallback; prompt UUIDs and unknown
option grammars are not evidence. A shell command name does not prove an empty
input buffer. Reconciliation never types a resume command into an existing shell;
new owned panes launch the resume wrapper as their process command.
Claude uses the exact UUID in a `SessionStart` hook receipt bound to the live
foreground client and tmux pane. `SessionEnd` retires that receipt. A transcript
file proves durable storage, but its path or modification time does not assign a
conversation to a pane. `claude --resume UUID` restores that exact conversation;
`--continue`, names and titles cannot replace the saved UUID.
The startup receipt records the actual tmux session name and server start identity.
Verification follows immutable pane IDs and provider-qualified conversation identities rather
than reusing saved tab numbers. If all saved identities already exist uniquely in
the intended session, restoration preserves its current layout. Partial or
ambiguous matches are reported without launching duplicates.

Supported fresh native clients can also provide a launch-configured thread-ID
title, uniquely matched to a loaded UUID and its exact creation record. Process,
terminal and title are revalidated; timestamps never select an identity. Unknown
saved panes are counted and named as attention in the HUD. Naming reconciliation
requires a current server/pane identity, exact unique UUID or an owned creation
anchor. Index/count matches alone cannot repaint a replaced pane.
See [terminal restoration](terminal-restoration.md) for configuration and limits.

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
