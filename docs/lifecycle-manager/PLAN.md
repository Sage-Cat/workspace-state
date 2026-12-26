# Implementation plan: one-way lifecycle

This plan implements [SPEC.md](SPEC.md). The owner approved both on 26 December
2026. Installing the result needs a separate approval.

Base commits: workspace-state `bdd9b2a`, gnome-winctl `fd44458`, login-hud
`d3e88b9`, parent desktop-workspace `b06663b`.

## Chosen approach

The current structure stays: short `wsctl` commands, the final-save client, one
directory per workspace, and three repositories. The work removes checks and
states from it and adds four small things (SPEC section 9).

The alternative was one resident coordinator process with a new storage format.
It is cleaner on paper, but it needs a migration of the saves, a second process
that watches the first one, and a rewrite of parts that work. The problems it
would solve have smaller answers here:

| Problem | Answer in the current structure |
|---|---|
| The final save waits for a running procedure | The final-save client is already resident. It stops waiting for the procedure lock and saves the workspaces on the list of open ones (M3). |
| Several choices during one switch | Every command records its choice first and then waits. Whoever gets the lock applies the newest choice; a command that finds nothing left to do ends. |
| wsctl crashes or hangs | wsctl gets a time limit of its own. For a crash, systemd already runs `lifecycle_hud --finalize` after the restore, and the dialog sees how its command ended. |
| Half-finished states on disk | `state.json` loses the observed state and the phase. Progress and the list of open workspaces live in the runtime directory. |

## Completion condition

The work is complete when every acceptance criterion in SPEC section 10 has an
automated test that passes, all repository checks and the parent
`make integration` pass, the release is staged and scheduled for the next login,
and the owner confirms after that login that the restore behaves as specified.

## Who does what

The lead runs the experiments and fixes the interfaces (M0), implements
workspace-state (M2, M3) and integrates everything (M5). After M0, two workers
run in parallel with the lead: one implements the window mover (M1, gnome-winctl), one the HUD and the
Workspaces dialog (M4, login-hud). Each worker gets its own worktree and branch,
commits verified work on that branch and refers any change of an interface back
to the lead. The lead integrates one branch at a time and runs the full checks
after each.

## Interfaces

M0 fixes the exact field names against the current code and records them here
before the workers start.

**I1. Window mover and wsctl.** wsctl announces the windows, then places each
one once.

*Expect.* The existing `ExpectWindow` call registers one expected window: its app
id, its workspace name and a time limit. It is made once per window before the
app starts and does not depend on the quiet-restore lease, which wsctl renews.
A Wayland window has no app id yet when `window-created` fires (Mutter 46 creates
it before the client sends `set_app_id`), so the mover acts on the first
`notify::wm-class`. That comes before the first buffer, and without a buffer
GNOME shows nothing. Today's handler looks only every 50 ms, which is too late.
The mover then assigns the workspace:

- all open expectations of the app name one workspace: that workspace;
- they name several: a hidden one of them, until a `place` request names the
  window.

An expectation ends with its `place` request or at its time limit. When every
expectation of an app has ended with a `place` request, a window that is still
held is not a restored one and goes to the workspace that was active when it was
created. When one ended at its limit, held windows stay where they are.

*Place.* A request names the window, the workspace by name, the monitor by its
identity, the normal rectangle and the state. It is issued once and answered at
once:

- `applied`: the calls were issued;
- `deferred`: GNOME can take them only later, or the screen is locked. The
  request is dropped when the window closes, when you move the window or when a
  newer request arrives. Until then the window list reports the target of the
  request next to the current place, and a save records the target;
- `displaced`: the monitor is not connected. The window goes to its workspace on
  the primary monitor and keeps its target like a deferred one; the reconnect
  pass moves it;
- `failed`, with a message: only when the window or the workspace does not exist.

The calls for one placement, in this order:

| Saved state | Calls |
|---|---|
| normal | leave fullscreen or maximized if the window is in it, `change_workspace`, `move_to_monitor`, `move_resize_frame` |
| maximized | as normal with the saved normal rectangle, then `maximize` |
| fullscreen | as normal with the saved normal rectangle, then `make_fullscreen` |
| minimized | as normal, then `minimize` |

No call activates or focuses a window, and the companions never ask for
`focused: true`. A restored Chrome window is created with the marker page as its
first tab, unfocused, so its title tells the mover which window it is. The marker
tab that is added to an existing window goes from the restore, because it
activates that window and can switch the workspace. Today the maximize call sits
inside the check that M1 removes, so it has to move into this sequence.

There is no `verified` answer, no expectation of a result, no handoff API and no
staged handoff. `gnome-winctl place` prints the same answer and no longer waits.

**I2. wsctl and the HUD.** The restore status and the workspace switch status
carry one row per workspace with a state and a list of notes:

- `running`: steps are still in progress;
- `done`: every step was done or has an unknown result;
- `notes`: at least one step surely did not happen; each note is one short
  sentence such as "Viber did not open";
- `critical`: the system stopped responding; the note says why;
- `skipped`: the workspace was not part of the procedure.

The restore writes its status before any other work, so that a crash always
leaves something to turn red. wsctl ends a procedure at its own limit and writes
`critical`; the dialog treats an exit code other than success or "with notes" as
`critical` and runs wsctl with a limit one minute above that. Yellow lines of the
last save come from `last-save.json`. `state.json` loses the observed state and
the phase, so the dialog reads progress from the switch status only.

The dialog sends all choices with one new command,
`wsctl lifecycle apply [--profile ID] [ID=STATE …]`. It records them, waits for
the procedure lock, compares the recorded choices with the list of open
workspaces, and opens and parks the difference. If another command has already
done that, it reports the result of that switch. `set` and `profile` become
short forms of it.

The overall state is the worst row. The HUD shows `done` in green, `notes` in
yellow with the list, `critical` in red and `running` without a colour.

**I3. Inside wsctl.** A step ends as `done`, which includes unknown results, or
`not_done` with a sentence. Identity and content information still decide
which window a step acts on. Placement information only says that a move was
requested or not done.

A provider answers a save with its complete list of windows or with
`unavailable`; there is no partial list. It opens windows independently: each
request has its own id and deadline, and a request that has no answer yet does
not make the app busy for the next one.

## Experiments

M0 answers these questions in temporary GNOME 46 sessions, before the interfaces
are fixed. They decide details of M1 and M3.

| # | Question | If the answer is no |
|---|---|---|
| X1 | Is the app id known before the first buffer, for Chrome, VS Code, an Electron app and a terminal? Does a window that gets a hidden workspace then stay undrawn and unfocused? Does the active workspace stay when a second launch into a running app activates its new window? | Recognize the app by its process id at `window-created`. If that fails too, criterion 6 cannot be met this way; back to the owner. |
| X2 | Can a window appear on the active workspace without taking the focus? Candidate: the mover sets `focus-new-windows` to `strict` while the lease lasts. | The first restored window on the active workspace may take the focus; the owner decides. |
| X3 | Does a window on a hidden workspace take its size before the workspace is first shown? | The request stays `deferred` until then, as SPEC section 5 allows. |
| X4 | Do the four call sequences give the right result on every monitor? Is a wait for the size change needed before `maximize`? Does GNOME's automatic maximizing interfere? | Add one wait of at most one second between the calls. |
| X5 | Do GNOME Shell and the companions still answer after the session-ending signal, which apps have quit by then, and how long does a save of 30 windows take? | The final save keeps the previous windows of the apps that no longer answer. |

## Milestones

| Milestone | Outcome | Checks | Depends on |
|---|---|---|---|
| M0 Experiments, interfaces, test list | answers to X1–X5; I1–I3 with exact fields; a list of new and changed tests per acceptance criterion; the module list below checked against all callers | independent review of this plan against SPEC | — |
| M1 Window mover moves once | workspace assigned at creation; every move applied once; staged handoff, verification loop, stall reapplication and checked reconnect passes removed | `make test` in gnome-winctl | M0 |
| M2 Providers act once | every provider opens, waits for and moves each window once; refusals become notes | `make check` in workspace-state | M0 |
| M3 Coordinator runs one pass | every procedure is one pass that always finishes; the final save starts at once; saves never blocked; the history keeps restore inputs; the second login pass removed; Background reaches windowed apps | `make check` in workspace-state | M2 |
| M4 HUD and dialog | green, yellow and red as in SPEC section 4; the dialog applies all choices and never stops halfway | `make test` in login-hud | M0 |
| M5 Integration and release | acceptance tests in temporary GNOME sessions; pins, CI, releases; staged release scheduled for the next login | parent `make check` and `make integration`; CI and `build-<SHA>` releases | M1–M4 |

### M1. Window mover moves once (gnome-winctl)

- `extension.js`: `ExpectWindow` holds a window and assigns its workspace on the
  first `notify::wm-class`; `ExpectationStatus` goes. The window list reports
  pending targets.
- `extension.js`: `_applyPlacement` issues the call sequence of I1 once, after
  the window's first frame, and answers `applied` or `deferred`. Remove `_verifyPlacement`,
  the `VERIFY_*` constants, the stall reapplication and the staged handoff
  with `_resumeStagedHandoff`.
- Display reconnect: one pass after the displays settle, without the
  verification passes (`RECOVERY_VERIFY_MS`, `RECOVERY_MAX_PASSES`). It waits
  while a lease is active.
- Workspace slots: insert and remove by name in one Shell call, so wsctl no
  longer reads the row before and after each edit.
- `placementRequests.js`: drop the `verified` state. `placementVerified` moves
  to the tests.
- `bin/gnome-winctl` and its Python helpers: `place` returns the answer at once.
- Tests: the Node and Python tests assert one move per request and the new
  answers; placement checks stay in the tests.

### M2. Providers act once (workspace-state)

- `desktop.py`: a move returns the I1 answer. Remove
  `wait_for_scoped_handoff`, the waiting part of `expected_window_status` and
  `repair_normal_placement`.
- `social_apps.py`: wait for the window within its time limit, then move it
  once; remove the loop that moves the window again every second. Steam picks
  its window by process and title, not by frame.
- `vscode.py`: `_place` moves once; remove `_keep_placements` and the repair. A
  missing window from an earlier attempt is opened once instead of refused.
- `browser.py` and `chrome-extension/service-worker.js`: reopen a window once
  and accept its tabs as they come back; remove the exact tab comparison and
  the selected-tab refusal; move once. The companion creates a window and
  answers with its id before the pages load, and takes the next request at once.
- `file_manager.py`, `restore.py`, `cli.py` (terminals), `lifecycle_kitty.py`:
  move once, without read-back.
- `provider_results.py`, `stage_state.py`, `provider_progress.py`,
  `placement_guard.py`, `login_status.py`: an unknown or pending placement no
  longer becomes a failure; outcomes follow I3.

### M3. Coordinator runs one pass (workspace-state)

- `lifecycle_session.py`: remove `_verify_item` and the final re-verification;
  a problem in one item no longer stops the rest of its workspace; windows that
  moved are not refused.
- `lifecycle.py`: remove `_retry_failed` and the "waiting" state; a transition
  always ends in the requested state, with notes as yellow lines; a profile
  switch applies every target; unfinished restores no longer fence saves. All
  slots are added before the first window opens and removed after the last one
  closed.
  Saves keep the previous windows of an app they cannot read (SPEC decision 1)
  but never refuse a whole workspace. `reconcile` and `adopt` remain only where
  migration needs them.
- `lifecycle.py`, `gnome_session.py`: the final save does not wait for the
  procedure lock (`FINAL_LOCK_SECONDS` goes). It reads the list of open
  workspaces once and saves those. A procedure that sees the session ending
  starts no new step and no longer changes the list. Parking writes its save and
  takes the workspace off the list before it closes the first window.
- The capture lock stays, because a capture marks editor and file manager windows
  for a moment. A procedure that is capturing when the session ends gives it up.
- `lifecycle_store.py`: every change of `state.json` reads and writes it under
  one short lock, because the final save and a stopping procedure can meet there.
  The file keeps the chosen state, the current save, the saves of the last eight
  openings, the receipts of managed services and the retained conversations.
  `last-save.json` holds the yellow lines, because an unchanged save writes no
  new generation that could carry them.
- Login: write the HUD status, then wait for the monitors of the saves, then open.
  wsctl stops itself after three minutes; the restore unit gets
  `TimeoutStartSec=4min` in case it cannot.
- `workspace_switch.py`: per-window problems never raise `SwitchPartial`.
- `lifecycle_runtime.py`, `util.py`: an app started for a workspace starts with
  that workspace's CPU weight. At the end of every restore, switch and change
  between Active and Background, each app in its own systemd unit gets the higher
  weight of the workspaces it has windows on (SPEC decision 4).
- `startup_failure.py`, `startup_control.py`: critical errors only.

### M4. HUD and dialog (login-hud)

- `reports.js`, `hudView.js`: read the I2 rows; green, yellow with the list, red
  only for critical; no red or "waiting" for windows during progress.
- `extension.js` (Workspaces dialog): submit all choices with one `apply`
  command; Apply stays available while a switch or the restore runs; after Apply,
  show the yellow list instead of an error; remove "Last verified apply".
- `stylesheet.css`: a yellow row style. Tests and the preview fixtures follow
  the new rows.

### M5. Integration and release (parent repository)

- `tests/integration`: keep the placement suite's landing checks and add tests
  for SPEC section 10: one move per window, unchanged focus and workspace, a
  simulated power cycle, a display reconnect, step problems that give yellow,
  critical errors that give red, and CPU weights after a Background switch.
- Publish each child change with its CI and release, then pin it in the parent;
  run `make check` and `make integration`; stage and schedule the release for
  the next login.

## Code that goes

workspace-state has 34,683 lines of Python today. The target is under 30,000
after M3, and every repository ends smaller than at its base commit. M0 checks
the callers of each module first, because some also serve the older commands
`wsctl save` and `wsctl restore`.

| Module | Lines | Plan |
|---|---|---|
| `browser_reconciliation.py` | 958 | Delete the comparison of reopened tabs; keep only what tells windows apart |
| `lifecycle_force_park.py` | 421 | Delete; ordinary parking ends apps by the rule in SPEC section 6.3, with the ownership check of `lifecycle_force.py` |
| `provider_progress.py`, `stage_state.py`, `startup_failure.py`, `placement_guard.py`, `browser_carry.py` | 1,012 | Delete where only checks and retries use them |
| `pending.py` | 772 | Delete the items carried over to a later attempt |
| `lifecycle.py`, `lifecycle_session.py` | 4,010 | Shrink: retries, re-verification, repair commands |
| `browser.py`, `vscode.py`, `social_apps.py`, `file_manager.py`, `lifecycle_kitty.py`, `desktop.py` | 6,413 | Shrink: waiting for placements, second moves, refusals |

The older coordinator `wsctl-gnome-session` is not part of this plan. Removing
it is a separate decision of the owner after the new version has proven itself.

## Reviews

Each of M1–M4 gets an independent review of its full diff against SPEC and the
acceptance criteria before integration. M5 gets a final review of the combined
change.

## Risks

- The whole quiet restore rests on X1. If it fails, windows still land on their
  workspaces, but they can flash on the active one first.
- A window you open yourself during a restore, from an app that is being
  restored, appears late or stays on a hidden workspace (SPEC section 5).
- Chrome popup windows are recognized today by focusing them. A restore may not
  do that, so a popup that its title does not identify gets a yellow line.
- With systemd's default power-off delay of five seconds the final save has two
  seconds, and most apps keep the windows of the last autosave.
- Some apps take their saved size only when their workspace is shown for the
  first time (accepted in SPEC section 5).
- Without the staged handoff, a window that opens on a hidden workspace first
  gets GNOME's own placement; the mover applies the saved one after the first
  frame.
- Many existing tests assert refusals and retries. They are rewritten to assert
  notes; their placement checks move into the integration tests.
- Parking may lose unsaved changes in apps without their own recovery (SPEC
  section 6.3).
- CPU weight applies per app, so an app shared with an Active workspace is not
  slowed down (SPEC section 7.6).
