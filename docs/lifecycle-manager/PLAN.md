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

These are the exact fields. A worker refers any change back to the lead.

### I1. Window mover and wsctl

The D-Bus service keeps its name and object. All arguments and answers are JSON
strings. The mover reports the capability `one_way_v1`; `placement_lifecycle_v2`,
`staged_placement_handoff`, `expect_window`, `expectation_status` and
`cancel_expectation` go, together with their methods.

**Announce: `QuietRestore(token, seconds, options)`.** The existing lease also
announces the windows. wsctl sends it once before the first app starts, with
`seconds` 200, a little above the procedure limit, and ends it with `seconds` 0.
It is never renewed. If wsctl dies, the lease lapses by itself.

```json
{"app_ids": ["google-chrome", "code"],
 "windows": [{"key": "study/window-1", "app_ids": ["google-chrome"], "workspace": "Study"}]}
```

An expected window ends when a `PlaceWindow` names its key, or with the lease.
While a lease lasts, a window that asks for attention stays silent, as before, and
the mover decides about every new window once:

- **When:** a Wayland window at its first `size-changed` or `position-changed`
  with a size, which is before GNOME shows it; an X11 window at
  `window-created`.
- **Which:** a window of type `NORMAL` without `transient_for`, because GNOME
  moves the parents of a dialog along with it. A window that emitted
  `notify::user-time` before that moment was activated, so you opened it
  yourself. It stays where it is and takes the focus as usual. This works for
  Wayland windows only: an X11 window gets its user time before the mover sees it,
  so it always counts as a restored one.
- **Where:** with the expected windows of its app that have not ended:
  - they name one workspace: that one;
  - they name several: the first of them that is not the active one, until a
    `PlaceWindow` names the window;
  - there are none: the window stays where GNOME put it.

The mover remembers the name of the workspace that was active when it held a
window. When the last expected window of an app has ended through `PlaceWindow`,
windows of the app that were held but never placed go to that workspace. When the
lease ends first, they stay.

**No focus.** Only a window that is first shown on the active workspace could
take the focus. So `focus-new-windows` is `strict` while at least one expected
window waits there for its first show: a new window that belongs to the active
workspace, and a held one that a `PlaceWindow` moves there. A window stops waiting
at its `shown` signal, when it is minimized and when it closes; the end of the
last lease ends every wait. All waiting windows share one loan, which takes 1 to
600 ms. Before the loan the mover writes your own value to
`$XDG_STATE_HOME/gnome-winctl/focus-new-windows`; when no window waits any more it
puts the value back and deletes the file. If the file exists when the mover is
enabled, it puts the value back first.

**Move: `PlaceWindow(selector, target)`.** The selector is `{"id": 17}`; `pid`,
`title` and `app_id` stay for use by hand.

```json
{"workspace": "Study", "monitor": {"connector": "DP-1", "vendor": "…", "product": "…", "serial": "…"},
 "geometry": {"x": 100, "y": 120, "width": 800, "height": 640},
 "state": "maximized", "key": "study/window-1"}
```

`geometry` is the normal rectangle, relative to the monitor. `workspace` is a
name; a number is accepted from the command line only. `monitor`, `geometry`,
`state` and `key` are optional, and the mover leaves alone what is missing: a
window without a saved place gets `{"workspace", "key"}`. The answer comes at
once: `{"status": …, "message": …}`.

| Status | Meaning |
|---|---|
| `applied` | the calls were issued |
| `deferred` | GNOME can take them only later: the window is new and has no content yet, or the screen is locked. They are issued once at that moment |
| `displaced` | the monitor is not connected; this answer goes before `deferred`. The window goes to its workspace on the primary monitor, and to its own monitor in the reconnect pass (M1) |
| `failed` | no window or more than one matches, or the workspace does not exist |

A window that has already been shown is moved at once. A new window can be moved
once it has content and GNOME has given it its own first place. The mover sees
that after a `size-changed` or `position-changed` signal: two `CALC_SHOWING` steps
later the window's actor has a texture. A move issued earlier is overwritten by
GNOME (experiment X3).

The calls for one placement, in this order:

| Saved state | Calls |
|---|---|
| normal | leave minimized, fullscreen or maximized if the window is in it, `change_workspace`, `move_to_monitor`, `move_resize_frame` |
| maximized | as normal with the whole work area, then `maximize`; a window that has to grow first draws its full size |
| fullscreen | as normal with the saved normal rectangle, then `make_fullscreen` |
| minimized | as normal, then `minimize` |

They are issued in one turn, also for a window on a hidden workspace. Only a
growing window gets its `maximize` later, when its app has drawn the full size. No call activates, raises or focuses a window.

**Pending target.** A window on a hidden workspace often takes its size only
when it is first shown. So the mover keeps the target of a move until the window
has been visible for one second (up to ten if it does not take its size), and
until its monitor connects if it was `displaced`. The target is a note for the
saves; it causes no second move. A newer `PlaceWindow`, a move by you and the
end of the window drop it. A move by you is a grab with the mouse, a drag in the
overview, or a `workspace-changed` or `monitor-changed` that neither the mover
nor a change of the monitors caused. The window list reports the target as
`"target": {"workspace", "monitor", "geometry", "state"}` next to the current
place, and a save records the target. Every listed window also carries
`workspace_name`. The mover stores workspaces by name, because an edit of the
slots shifts their numbers.

**Slots: `EditWorkspaces(request)`** replaces `InsertWorkspace` and
`RemoveWorkspace`.

```json
{"insert": ["Study", "Games"], "remove": ["Work"], "order": ["Main", "Work", "Study", "Games"]}
```

It adds the missing names at the place that `order` gives them, removes the named
empty slots, and answers `{"workspaces": […], "refused": [{"name", "reason"}]}`.
The reasons are `workspace_blocked`, `last_workspace` and `dynamic_workspaces`.

**Close: `CloseWindow`** names its workspace by `workspace_name` only.

**Command.** wsctl reaches the mover only through `gnome-winctl`:

```text
gnome-winctl --json state
gnome-winctl --json quiet --token T --seconds 200 --app-id ID … --windows-json '[{"key", "app_ids", "workspace"}]'
gnome-winctl --json quiet --token T --seconds 0
gnome-winctl --json place --selector-json '{"id": 17}' --target-json '{…}'
gnome-winctl --json workspaces-edit --epoch E --request-json '{"insert", "remove", "order"}'
gnome-winctl --json close ID --pid P --epoch E --workspace-name NAME [--allow-x11] [--allow-transient]
```

Every answer of the mover, also `failed` and `refused`, is JSON on stdout with
exit code 0. Exit code 2 means that the mover did not answer or that the
arguments are wrong; stdout then has `{"ok": false, "error": …}`. `state` keeps
all its fields (among them `enable_epoch`, `screen_unavailable`, `workspaces` with
`blocking_windows`, `windows`, `other_windows`, `monitors`), adds
`workspace_name` and `target` to a window, and drops the fields about staged and
verified placements. The other capabilities keep their names: `edit_workspaces`,
`close_window`, `quiet_restore`. `expect`, `expectation`, `cancel`,
`workspace-insert`, `workspace-remove` and `place --wait` go.

**Chrome.** The companion never asks for `focused: true`. It brings back the window
that Chrome closed with the same tabs, or creates one unfocused. The marker page is
its active tab beside the saved ones, and the answer with the window id does not wait
for a page. The marker title tells wsctl which GNOME window it is. Then wsctl sends the companion
`finish_window`: it selects the saved tab and closes the marker tab. wsctl sends
it also when no GNOME window appeared within the time limit. The marker tab that
is added to a window that is already open goes from the restore, because it
activates that window. This part lies between wsctl and its companion (M2).

### I2. wsctl and the HUD

One row describes one workspace, in both status files and in the answer of a
command:

```json
{"id": "study", "label": "Study", "state": "degraded", "message": "4 of 5 windows",
 "current": 4, "total": 5, "notes": ["Viber did not open"]}
```

| `state` | Meaning | Colour |
|---|---|---|
| `running` | steps are still in progress | none |
| `ready` | every step was done or has an unknown result | green |
| `degraded` | at least one step surely did not happen; `notes` names each one | yellow |
| `failed` | critical; `message` gives the reason | red |
| `skipped` | not part of the procedure | none |

Both programs used these state names before; only `notes` is new.
There is no `pending` and no `waiting`: a row that has not started is `running`.
`notes` has at most 20 sentences of at most 200 characters; if there are more, the
last one counts the rest. The overall state is
`running` until the procedure ends, whatever its rows say. Then it is the worst
row, in the order `failed`, `degraded`, `ready`; `skipped` does not count, and
without any other row the result is `ready`. Times are ISO 8601 with a zone and
whole seconds, as before.

- **Restore:** `login-hud-status.json` keeps its document and its rows
  (`stages`). wsctl writes it before any other work, so a crash always leaves
  something to turn red. If the last save left lines, a row `last-save` with the
  label "Last save" shows them: `degraded` with its lines as `notes`, or `failed`
  if the save could not be written at all.
- **Switch:** `switch-status.json` in the same directory:
  `{"version": 1, "state", "message", "profile", "started_at", "updated_at", "rows"}`.
  Only the command that holds the procedure lock writes it.
- **`wsctl lifecycle apply (--profile ID | ID=STATE …)`** takes either a profile or
  one or more workspaces with `active`, `background` or `parked`; workspaces that
  are not named stay as they were chosen. It records the choices, waits for the
  procedure lock, compares the recorded choices with the list of open workspaces,
  and opens and parks the difference. If another command has already done that, it
  reports the result of that switch. It prints the content of
  `switch-status.json`. The exit code is 0 for `ready`, 3 for `degraded` and 1 for
  `failed`. `set` and `profile` become short forms of it.
- **`wsctl lifecycle list --json`** has version 2:

  ```json
  {"version": 2, "enabled": true, "busy": false, "compact_workspaces": true,
   "profiles": ["semester"], "profile_workspaces": {"semester": ["main", "study"]},
   "current_profile": "semester",
   "last_save": {"at": "2026-12-26T22:45:00+02:00", "notes": ["Viber did not answer"], "error": null},
   "workspaces": [{"id": "study", "name": "Study", "desired": "active", "open": true,
                   "windows": 5, "runtime": [{"id": "notes-server", "state": "running"}],
                   "checkpoint": true}]}
  ```

  `desired` is `active`, `background` or `parked`, the state chosen last. `open`
  says whether the workspace is on the list of open workspaces. A `runtime` item is
  `running`, `stopped` or `unknown`; wsctl decides that, so `measured` goes.
  `current_profile` is the one chosen last, `null` for custom; `last_save` is `null`
  before the first save. `observed`, `phase` and `detail` go.
- **Dialog:** it sends only what you changed: the profile, or the workspaces whose
  slider you moved. While its command runs it shows `switch-status.json` once the
  file's `started_at` is not older than its own start, cut to whole seconds; until
  then it says that a running procedure has to end first. The answer of the command replaces that
  view. Any exit code other than 0 and 3 counts as critical. The dialog gives the
  command four minutes beyond the procedure limit, because it may first wait for a
  running procedure, and shows `notes` from the answer.

wsctl ends a procedure at its own limit and writes `failed`.

### I3. Inside wsctl

A step ends as done, which includes unknown results, or as not done with one
sentence. Identity and content information still decide which window a step acts
on. Placement information only says that a move was requested or not done.

A provider answers a save with its complete list of windows or with
`unavailable`; there is no partial list. It opens windows independently: each
request has its own id and deadline, and a request that has no answer yet does
not make the app busy for the next one.

A row's identifier is also the key that the mover gets for its window, so
`steps.restore` takes no `key` argument. The older commands announce their
windows to the mover too (`steps.announced`).

## Experiments

They ran on 26 December 2026 in temporary GNOME 46 sessions with three monitors
of different sizes, with Chrome, VSCodium, Alacritty and small GTK 3, GTK 4 and
X11 programs. X5 was read from the journal of real power-offs.

| # | Question | Result |
|---|---|---|
| X1 | When can a new window get a hidden workspace, so that it is never drawn on the active one? How does the mover tell a window that you open yourself? | **At its first size, for every app.** GNOME shows the window only afterwards; no restored window was drawn on the active workspace or took the focus, whether it was started plainly or with `gtk-launch`. A window that you open from the dock or with the app's own shortcut (Ctrl+N) has by then emitted `notify::user-time`; it stayed on the active workspace and got the focus. Held at the app name instead, it took the view to the hidden workspace. Alacritty, VSCodium from the dock and X11 programs do not redeem the launch token in time, so GNOME cannot tell and they are held; the view does not change |
| X2 | Can a restored window appear on the active workspace without taking the focus? | **Yes, with `focus-new-windows` set to `strict`** from just before its first show until its `shown` signal, 1 to 600 ms. If it stays `strict` for longer, apps started from the dock get no focus either |
| X3 | Does a window on a hidden workspace take its size before it is first shown? | **Chrome and VSCodium often, the others only when shown.** The request can be issued at once either way; every window was right when its workspace was shown. It has to wait until GNOME has placed the window itself: a move at the first size change was overwritten for every app |
| X4 | Do the four call sequences work on every monitor? Is a wait needed before `maximize`? Does automatic maximizing interfere? | **They work without a wait,** for all apps, on both other monitors, for windows on hidden workspaces and on the active one. A large normal window stays normal. Later finding: an app without hardware acceleration that has just started and has to grow keeps the clickable area of its old size, so `maximize` follows its first full-size drawing |
| X5 | Do GNOME Shell and the companions still answer when the session ends, which apps have quit, how long does a save take? | **Everything still answers and no app has quit.** The save starts at GNOME's query, before anything is stopped. On 25 December it saved six workspaces completely in 1.0 s; earlier ones took 0.2 to 2.3 s |

## Milestones

| Milestone | Outcome | Checks | Depends on |
|---|---|---|---|
| M0 Experiments, interfaces, test list | answers to X1–X5; I1–I3 with exact fields; a list of new and changed tests per acceptance criterion; the module list below checked against all callers | independent review of this plan against SPEC | — |
| M1 Window mover moves once | a restored window gets its workspace before its first show; every move applied once; staged handoff, verification loop, stall reapplication and checked reconnect passes removed | `make test` in gnome-winctl | M0 |
| M2 Providers act once | every provider opens, waits for and moves each window once; refusals become notes | `make check` in workspace-state | M0 |
| M3 Coordinator runs one pass | every procedure is one pass that always finishes; the final save starts at once; saves never blocked; the history keeps restore inputs; the second login pass removed; Background reaches windowed apps | `make check` in workspace-state | M2 |
| M4 HUD and dialog | green, yellow and red as in SPEC section 4; the dialog applies all choices and never stops halfway | `make test` in login-hud | M0 |
| M5 Integration and release | acceptance tests in temporary GNOME sessions; pins, CI, releases; staged release scheduled for the next login | parent `make check` and `make integration`; CI and `build-<SHA>` releases | M1–M4 |

### M1. Window mover moves once (gnome-winctl)

- `quietRestore.js`, `extension.js`: the lease takes the expected windows, holds
  new ones as I1 describes and lends `focus-new-windows` for the moment of the
  first show. `ExpectWindow`, `ExpectationStatus` and `CancelExpectation` go. The
  window list reports pending targets.
- `extension.js`: `_applyPlacement` issues the call sequence of I1 once, when the
  window has content, and answers at once. Remove `_verifyPlacement`, the
  `VERIFY_*` constants, the stall reapplication and the staged handoff with
  `_resumeStagedHandoff`.
- Display reconnect: one pass after the displays settle, over the windows of all
  workspaces, without the verification passes (`RECOVERY_VERIFY_MS`,
  `RECOVERY_MAX_PASSES`), the pass at each workspace change and the moves back
  after an unexpected monitor change (`_queueUnexpectedRestore`). It waits while a
  lease is active. A `displaced` window gets its target in this pass and nowhere
  else, so it moves once.
- Workspace slots: `EditWorkspaces`, so wsctl no longer reads the row before and
  after each edit.
- `placementRequests.js` goes; `placementVerified` moves to the tests.
- `bin/gnome-winctl` and its Python helpers: `place` returns the answer at once.
- Tests: the Node and Python tests assert one move per request and the new
  answers; placement checks stay in the tests.

### M2. Providers act once (workspace-state)

- `desktop.py`: a move returns the I1 answer. Remove
  `wait_for_scoped_handoff`, `expect_window`, `expected_window_status`,
  `cancel_expected_window` and `repair_normal_placement`.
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
- `extension.js` (Workspaces dialog): submit the changes with one `apply`
  command (I2); Apply stays available while a switch or the restore runs; after Apply,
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

## Test list

"Joint" tests run in temporary GNOME sessions with real apps
(`tests/integration`); the others are unit tests of the named repository.

| Criterion | Test |
|---|---|
| 1, 15 | joint: 30 windows on three monitors; the mover's log has one move per window; the restore ends at most 5 s after the last window appeared |
| 2 | gnome-winctl: the capability list has no verification, and each saved state is one call sequence that nothing follows; review of the runtime code; joint: the placement suite checks every landing |
| 3, 5 | workspace-state: app missing, window never appears, Chrome refuses a window, window closed before its move, **one page that never finishes loading**; each gives one note, every other window opens, the workspace ends as chosen. login-hud: `apply` with notes closes the switch and shows the yellow list; no text says that choices were not submitted |
| 4 | workspace-state: mover silent, wsctl killed, time limit, unreadable state give `failed`; login-hud: only `failed` is red |
| 6 | joint: during the restore of criterion 1 a user window keeps the focus, the workspace does not change, and no restored window is drawn on it first; a Wayland window that the user opens from the dock or with Ctrl+N meanwhile stays there and gets the focus; `focus-new-windows` has the user's value afterwards, also after the mover was disabled halfway |
| 7, 12, 14 | workspace-state: a final save in the middle of a switch; joint: save at a simulated session end, also in the middle of a restore; empty runtime directory; restore; windows, profile and the lines of the last save are back |
| 8, 9, 13 | workspace-state: saves after each outcome; an app that does not answer; more than eight saves after an opening |
| 10, 17 | joint: a monitor goes and returns; one is missing during a restore; one move each, the save names the missing monitor |
| 11 | workspace-state: weights from windows and workspace states; joint: the unit's `CPUWeight` after a switch |
| 16 | workspace-state: two choices during a running switch |

## Code that goes

workspace-state had 34,683 lines of Python. The target was under 30,000
after M3, and every repository ends smaller than at its base commit. The callers
of each module were checked: the older commands share the providers, so they get
the same single move and see it as done.

| Module | Lines | Plan |
|---|---|---|
| `browser_reconciliation.py` | 958 | Delete the comparison of reopened tabs; keep only what tells windows apart |
| `lifecycle_force_park.py` | 421 | Delete; ordinary parking ends apps by the rule in SPEC section 6.3, with the ownership check of `lifecycle_force.py` |
| `provider_progress.py`, `stage_state.py`, `startup_failure.py`, `placement_guard.py`, `browser_carry.py`, `pending.py` | 1,784 | Lifecycle mode does not use them; only the older commands `wsctl save`, `wsctl restore` and `wsctl-gnome-session` do. Remove what waits for placements or repairs them; the rest goes with the older coordinator |
| `lifecycle.py`, `lifecycle_session.py` | 4,010 | Shrink: retries, re-verification, repair commands |
| `browser.py`, `vscode.py`, `social_apps.py`, `file_manager.py`, `lifecycle_kitty.py`, `desktop.py` | 6,413 | Shrink: waiting for placements, second moves, refusals |

The older coordinator `wsctl-gnome-session` was not part of this plan. The owner
decided on its removal later: the older commands and their units went on
2026-12-29, and `wsctl lifecycle migrate` stayed.

## Reviews

Each of M1–M4 gets an independent review of its full diff against SPEC and the
acceptance criteria before integration. M5 gets a final review of the combined
change.

## Risks

- An app that does not redeem its launch token (Alacritty, VSCodium from the dock,
  X11 programs such as Steam) looks like a restored one. If you open another window of such an app while it is
  being restored, that window appears late or stays on a hidden workspace (SPEC
  section 5).
- An app that you start in the moment in which a restored window is first shown on
  your workspace may open without the keyboard focus.
- Chrome popup windows were recognized by focusing them. A restore may not
  do that, so a popup that its title does not identify gets a yellow line.
- With systemd's default power-off delay of five seconds the final save has two
  seconds, and most apps keep the windows of the last autosave.
- Some apps take their saved size only when their workspace is shown for the
  first time (accepted in SPEC section 5).
- Many existing tests assert refusals and retries. They are rewritten to assert
  notes; their placement checks move into the integration tests.
- Parking may lose unsaved changes in apps without their own recovery (SPEC
  section 6.3).
- CPU weight applies per app, so an app shared with an Active workspace is not
  slowed down (SPEC section 7.6).
