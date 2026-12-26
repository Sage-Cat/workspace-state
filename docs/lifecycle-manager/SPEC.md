# Workspace Lifecycle Manager — specification

Status: target behaviour, written down on 25 December 2026 and revised on
26 December after an architecture review. Section 11 lists the owner's
decisions. It is not implemented yet. Today's code still follows the older rule
"verify every result, retry what failed and keep the last good state". Section 9
lists what has to change.

## 1. What the system is for

You work in several GNOME workspaces, for example Main, Work, Study and Games.
Each workspace holds its own windows: browser windows with their tabs, editor
windows with their projects, terminals, chat apps, a game launcher. The
Workspace Lifecycle Manager keeps these workspaces across power cycles and lets
you put away a whole workspace while you don't need it.

The system does five things:

1. It **saves** every open workspace: which apps run there, which documents or
   tabs they show, and where each window stands (workspace, monitor, size,
   maximized or not).
2. It **restores** the open workspaces after you power on, as they were at
   power-off.
3. It **parks** a workspace: it saves the workspace, then closes its windows, so
   the workspace costs nothing while you don't need it.
4. It **opens** a parked workspace again from its save.
5. It **switches profiles**. A profile names which workspaces are open, for
   example "work" or "games". Any other combination is called "custom".

A startup HUD shows the restore after power-on. The Workspaces dialog lets you
pick a profile or set each workspace by hand.

## 2. Terms

| Term | Meaning |
|---|---|
| Workspace state | **Active**: open, normal priority. **Background**: open, but its apps get a smaller CPU share while the processor is busy (section 7.6). **Parked**: saved and closed; its slot disappears from the workspace row. |
| Save | The stored description of one workspace's windows (also called a recipe). Older saves stay in a history. |
| Procedure | One complete job: the restore after login, opening or parking a workspace, a profile switch, a save. |
| Step | One action inside a procedure on one app or window: start an app, reopen a browser window, move a window, close a window, read a window for a save. |
| Provider | The part of wsctl that knows one kind of app: Chrome, VS Code or VSCodium, terminals, Kitty dashboards, chat apps, Steam, the file manager, other desktop apps. |
| Window mover | The GNOME Shell extension GNOME WinCtl. It lists windows and moves a window to a workspace, a monitor, a size and a state. |

## 3. The core rule: one way

On 25 December the restore after a reboot placed a VS Code window on the right
screen, then kept moving it and swapping it with other windows on that screen,
and the HUD still waited for more than 20 seconds before it reported a failure.
Later the Workspaces dialog refused to open a workspace because a reopened
browser tab had a slightly different address. In both cases the system did the
work, then distrusted the result, checked it, repeated it and finally gave up.
The one-way rule removes that loop.

A procedure works like a checklist that is read from top to bottom exactly
once:

1. Every procedure is a fixed list of steps. It runs from the first step to the
   last, unconditionally.
2. Every step is done once. Nothing is repeated, retried, re-checked or replaced
   by a "plan B". No repair or recovery pass runs afterwards.
3. When a step does not work, for example a window did not open, a window could
   not be moved or a browser reopened a page at a slightly different address,
   the system makes a note and goes on with the next step. Such a problem is
   never an error. It never stops a procedure and never fails it.
4. The system does not check the result of a step while it runs. It does not
   measure whether a window reached its size or its monitor. The only waiting it
   does is waiting that the next step needs in order to happen at all: a window
   can only be moved after its app has shown it. Every such wait has a fixed time
   limit.
5. Result checks exist only in the automated tests. The tests run the real
   components in temporary GNOME sessions and verify that windows land where
   they should.
6. Only a critical error stops a procedure. A critical error means the system
   itself does not respond:
   - GNOME Shell or the window mover does not answer;
   - wsctl crashes or exceeds the time limit of the whole procedure;
   - the saved state cannot be read or written.

Procedures never overlap. A request that arrives during another procedure
starts as soon as that procedure ends; it is not refused. The power-off save is
the one exception: it starts at once. A running procedure then begins no new
step, and the save does not wait for it (section 6.1).

![A procedure does each step once. A problem becomes a yellow note; only an unresponsive system stops it.](diagrams/one-way-procedure.svg)

## 4. What you see: results and colours

Every step ends in one of three ways.

- **Done.** This also covers every case where the system cannot tell. A step
  with an unknown result counts as done and is not shown. For example, the
  window was moved but nobody measured its final size.
- **Not done.** The system knows for sure that the step did not happen: the app
  is not installed, its window did not appear within the time limit, the app
  refused to reopen a window.
- **Critical.** The system itself stopped responding (section 3, rule 6).

The HUD and the Workspaces dialog turn these results into one colour:

| Result of the procedure | Colour | What is shown |
|---|---|---|
| Every step done or unknown | green | "Ready" |
| At least one step surely not done | yellow | one plain line per item, for example "Study: Viber did not open" |
| Critical error | red | the reason, for example "GNOME Shell does not respond" |

While a procedure runs, the HUD shows progress only. A window that is still
within its time limit is simply in progress. Red appears only for a critical
error. Yellow lines appear only for steps that have surely not happened.

wsctl measures the time limit of a procedure itself and writes the red result.
If wsctl crashes, systemd has the red result written after a login, and the
dialog that started wsctl shows it after a switch.

Examples:

| Situation | Shown |
|---|---|
| An editor window opened and was moved, but ended a little smaller than saved | nothing |
| A browser reopened a window and a mail site added `#inbox` to its address | nothing |
| You moved a window yourself while the restore was running | nothing; the system does not look |
| Two windows look the same, so the system cannot tell which is which | nothing; they take the two saved places in order |
| An app's window did not appear within its time limit | yellow: "Study: Viber did not open" |
| An app is not installed or its launcher is missing | yellow |
| GNOME Shell or the window mover does not answer | red |
| wsctl crashed or hung | red |
| The saved state cannot be read | red |

The Workspaces dialog follows the same rule. It applies every state you chose,
in one go, and never stops halfway. A message such as "Could not set Study to
Active. Restored 0/1 Chrome window(s); … Reopened Chrome window differs from
its archived tabs; window preserved. Remaining workspace choices were not
submitted." must never appear again. If some windows did not open, the dialog
shows the short yellow list after the switch.

Warnings that only express doubt disappear: "Recovery may be incomplete after
forced parking", "placement verification deadline elapsed", "Will retry".

## 5. Moving windows: the window mover

The window mover is a tool that moves windows. It does not inspect them.

- It takes one request: move this window to this workspace, this monitor, this
  size and this state (normal, maximized, fullscreen or minimized).
- It applies the request once, at the first moment GNOME can apply it, which is
  after the window has drawn its first frame. It answers "accepted" at once. A
  request that still waits for that moment is dropped when the window closes or
  when you move the window yourself.
- It never measures where the window ended up, never repeats a move and never
  reports a move as failed because the window ended somewhere else.
- It answers "not done" only when it cannot even start: the window no longer
  exists, or the requested workspace does not exist.
- A window goes straight to its own workspace. It is never shown first on the
  workspace you are looking at. Before an app starts, wsctl tells the mover
  which windows of that app to expect and on which workspaces. GNOME neither
  draws nor focuses a window that is on a hidden workspace before its first
  show, so the mover assigns the workspace just before GNOME shows a new window
  for the first time.
- Several windows of one app, for example of Chrome, look alike at that moment.
  Until the mover knows which saved window it has, it keeps the window on a
  hidden workspace that expects a window of this app. A window that belongs to
  the workspace you are looking at appears there once it is recognized, without
  taking the keyboard focus.
- If you open another window of the same app yourself during a restore, GNOME
  tells the mover so, and the window stays where you opened it. A few apps do not
  pass that on, for example Steam and some terminals. The mover holds their
  windows too.
  Once all expected windows of the app are recognized, it brings yours to the
  workspace where you opened it. If one of them never appears, your window stays
  on the hidden workspace.
- Some apps take their saved size only when their workspace is shown for the
  first time; they take it at that moment. That is still the same single move.
  While the screen is locked or off, moves wait the same way. Until a waiting
  move is applied, a save records its target and not the place where the window
  stands meanwhile.

![The provider asks the window mover for one move; the mover accepts at once and applies the move once after the first frame.](diagrams/window-mover.svg)

When a monitor wakes up or reconnects, GNOME moves its windows to the other
monitors. After the displays have settled, the window mover moves each of these
windows back once, without checks. If a restore or a switch is running, the
mover waits for its end first. If GNOME rearranges windows again afterwards,
they stay where GNOME put them until you move them.

A window whose saved monitor is missing during a restore counts as displaced in
the same way. It opens on its workspace on the primary monitor, one yellow line
names the missing monitor, and the window moves to its monitor when that one is
connected. Until then a save keeps the saved monitor, unless you move the window
yourself.

The automated tests keep every placement check that exists today and run them
against the window mover in temporary GNOME sessions.

## 6. Procedures

### 6.1 Saving

wsctl saves every open workspace every five minutes and once more at power-off.

- A save records every open workspace as it is at that moment, in one pass. It
  first reads everything and then writes all workspaces together.
- The power-off save starts at once, even during a restore or a switch. It gets
  20 seconds, or three seconds less than logind's power-off delay if that is
  shorter. Ubuntu allows 30 seconds as long as its package unattended-upgrades
  is installed; plain systemd allows only five, which is too short for a full
  save.
- wsctl keeps a list of the workspaces that are open in this session. A
  workspace joins it when its opening has ended and leaves it when parking has
  saved it. A save covers exactly the workspaces on this list. So if power-off
  interrupts a restore or a switch, a workspace that is being opened keeps the
  save it is being opened from, and a workspace that is being parked keeps the
  save made just before its windows were closed. The list is empty after a
  reboot.
- A save never depends on how the last restore or switch went. Today an
  unfinished restore of one workspace can stop the saves of other workspaces;
  that must not happen.
- Windows with identical titles, for example two browser windows on the same
  page, never block a save. A save tells windows apart by GNOME's window number,
  not by title.
- A save first takes GNOME's list of windows. The list decides which windows
  exist and where they stand; the apps add the content, such as tabs and
  projects.
- When an app does not answer or does not report one of its windows, for example
  because the Chrome companion is silent at power-off, the save keeps the content
  from the previous save. The save still runs once; it neither retries nor
  checks.
- Apps quit while the session ends. An app that has already quit when the
  power-off save takes the list keeps its windows from the previous save.
- A window without readable content and without a previous save is not saved.
- A yellow line reports each of these cases the next time the HUD or the
  Workspaces dialog opens. The lines are stored on disk, so they survive the
  reboot. If a save could not be written at all, that line is red.
- The profile you chose last is recorded when you press Apply (section 6.3), so
  the next login can finish a switch that power-off interrupted.
- The history of a workspace keeps the eight newest saves and also the saves
  that its last eight openings started from. So the last complete save outlives
  a restore that missed a window, although the autosave writes a new save every
  five minutes.

### 6.2 Restoring after power-on

1. After you log in, wsctl reads the saves of the workspaces that the current
   profile keeps open.
2. wsctl waits until the monitors named in the saves are connected, for at most
   ten seconds. Then it goes on with the monitors that are there.
3. All those workspaces restore at the same time. Inside a workspace, apps
   start side by side. Every window is independent: a page that is still loading,
   a refusal or a missing answer for one window never delays or stops another
   one, not even in the same browser.
4. A window that is already open is moved and not opened a second time.
5. Each window goes through three steps: open it (start the app, reopen the
   browser window with its tabs, open the editor project), wait for its window
   within the app's time limit, and move it once to its saved workspace,
   monitor, size and state.
6. The restore never takes keyboard focus, never switches your workspace and
   never shows "is ready" notifications. Restored windows react to the mouse and
   keyboard normally.
7. When every step has been tried, the HUD shows the result. There is no second
   pass.
8. Every restored workspace ends Active or Background, never "partial". A window
   that did not open is missing from the workspace. The next save records the
   workspace without it. The save this restore started from stays in the history
   (section 6.1), so you can still go back to it.

![Power-off: one final save. Power-on: all open workspaces restore at the same time, each window opened and moved once.](diagrams/power-cycle.svg)

### 6.3 Profile switches and the Workspaces dialog

1. You pick a profile or set each workspace by hand, then press Apply.
2. The new profile becomes the current profile at once. It stays current even
   if some windows did not open. After a reboot the dialog shows the profile
   you chose last, not "custom". If you press Apply again while a switch runs,
   the new choice is recorded at once and applied when that switch ends. For
   each workspace only your last choice counts. The same holds while the restore
   after login is still running.
3. The switch parks the workspaces that should close and opens the workspaces
   that should open.
4. Parking a workspace means saving it, then closing its windows. If a window
   does not close within its time limit, its app is ended, but only when all
   windows of that app belong to workspaces that are being parked. Otherwise the
   window stays open, its slot stays in the workspace row, and a yellow line
   names it. The workspace still counts as parked and is not saved again until
   you open it. VS Code and Chrome bring back most unsaved work themselves, but
   an app that has to be ended can lose its latest changes.
5. Opening a workspace is the restore of section 6.2 for that workspace.
6. Every chosen state is applied. The switch never stops halfway.
7. If power-off interrupts a switch, the next login finishes it: your last
   choice wins.

![Apply records the new profile, then parks and opens workspaces side by side and shows the result.](diagrams/profile-switch.svg)

### 6.4 Workspace states

A change of state always finishes. While it runs, the workspace is opening or
parking; afterwards it is in the state you asked for. No workspace stays
"partial", "opening" or "failed". Only a red result can leave a workspace
half-open. It is then not saved, and pressing Apply again opens what is missing.

![A workspace moves between Parked, Active and Background; every change finishes.](diagrams/workspace-states.svg)

## 7. Architecture

The system is built from three programs in three repositories, companions that
run inside the apps, and systemd user units that start the programs at the right
moments. The parent repository `desktop-workspace` pins the exact commit of each
component, tests them together and installs them as one desktop release.
Section 7.7 shows how all the repositories work together.
[architecture-overview.md](architecture-overview.md) shows only the general
diagrams, on one page.

The diagrams in this document are PlantUML files in [`diagrams/`](diagrams/).
After editing one, render the pictures again with
`plantuml -tsvg -nometadata docs/lifecycle-manager/diagrams/*.puml`.

### 7.1 The big picture

![The whole system: systemd units and the Workspaces dialog start wsctl; wsctl keeps the data, drives the providers and the window mover, and reports to the HUD; providers talk to the apps and their companions.](diagrams/system-overview.svg)

- You work with the **Login HUD**. After login it shows the restore. Its
  Workspaces button sits to the right of the workspace dots and opens the
  Workspaces dialog. Escape closes the HUD.
- **wsctl** does all the work. It runs as short commands, started by systemd or
  by the dialog, plus one long-running final-save client.
- Inside wsctl a **provider** handles each kind of app. Chrome, VS Code or
  VSCodium and the file manager have **companions** that report and reopen
  windows from inside the app.
- **GNOME WinCtl**, the window mover, lists, moves and closes windows and adds
  or removes workspace slots.
- Everything the system remembers lives in **files**: the configuration, a
  state file and a history of saves for each workspace, and the current profile.

### 7.2 Components

| Component | Repository | Runs as | Job | Changes in this specification |
|---|---|---|---|---|
| Lifecycle controller | workspace-state | short `wsctl lifecycle …` commands | Runs every procedure, one at a time. Keeps workspace states, saves, history and the current profile. Writes the HUD status. | Runs one way (section 3): no retry pass, no "partial" workspace, no workspace blocking another; waits for the monitors at login; Background also covers windowed apps (section 7.6) |
| Providers | workspace-state | part of wsctl | Read, open and close one kind of app: Chrome, VS Code or VSCodium, Alacritty with tmux, Kitty dashboards and Agent Deck, chat apps, Steam, the file manager, other desktop apps. | Each step once, without result checks (section 9) |
| Final-save client | workspace-state | one long-running process per session | Registers with GNOME's session manager, holds logind's power-off delay and runs the final save. | Starts at once and never waits for a restore or a switch (section 6.1) |
| Chrome companion | workspace-state | extension in Chrome, plus one native host per Chrome profile | Reports windows and tabs; reopens windows. | Reopened tabs are no longer compared with the save; one window never holds up another |
| VS Code and VSCodium companion | workspace-state | extension in every editor window | Reports and reopens editor windows and their projects. | unchanged |
| File manager bridge | workspace-state | extension inside Nemo | Reports and reopens file manager windows and tabs. | unchanged |
| Window mover | gnome-winctl | GNOME Shell extension and the `gnome-winctl` command | Lists windows and monitors; moves and closes windows; adds and removes workspace slots; keeps restored windows from taking focus. | Moves once, without checks; assigns the workspace of a restored window before GNOME shows it (section 5) |
| Login HUD | login-hud | GNOME Shell extension | Startup HUD, Workspaces button and Workspaces dialog. | Green, yellow or red only (section 4) |
| Activity Workspaces | separate, optional | GNOME Shell extension | Groups workspaces. Compact workspaces need its managed mode, or the extension turned off. | unchanged |
| systemd user units | workspace-state | units of the user session | Start the restore after login, the autosave and the final-save client; activate a scheduled release. End a restore that exceeds its time limit and have the red result written when wsctl crashed or hung. | The restore's time limit drops from 26 to three minutes |
| Installer | workspace-state | `wsctl deployment` and `scripts/desktop-release` | Stages, schedules and activates desktop releases. | unchanged |
| Parent repository | desktop-workspace | — | Pins the components, tests them together, builds the package. | unchanged |

### 7.3 How the parts talk

| From → to | Channel | What passes |
|---|---|---|
| Workspaces dialog → wsctl | runs `wsctl lifecycle list --json` and one `wsctl lifecycle apply` with all choices | the list of workspaces; your choices |
| wsctl → HUD | the status file `login-hud-status.json` in `$XDG_RUNTIME_DIR/workspace-state/`, replaced in one write | progress and result of the restore |
| data files → HUD | the HUD watches `lifecycle.toml`, `profile.json` and the `state.json` of every workspace | the rows of the dialog and the label of the Workspaces button |
| wsctl → window mover | the `gnome-winctl` command, which calls the D-Bus service `org.sagecat.GnomeWinCtl1` | window list, moves, closes, workspace slots, quiet restore with the windows to expect |
| wsctl ↔ Chrome | the native messaging host `org.sagecat.workspace_state`; wsctl reaches it through a socket in the runtime directory | windows, tabs, reopen requests |
| wsctl ↔ VS Code, VSCodium | one socket per editor instance in the runtime directory | editor windows, projects, unsaved editors |
| wsctl ↔ file manager | the D-Bus service `org.sagecat.WorkspaceState.Nemo1` | windows and tabs |
| wsctl → Activity Workspaces | the D-Bus interface `org.sagecat.ActivityWorkspaces1` in GNOME Shell | whether managed mode is on |
| session manager, logind → final-save client | a session manager client and a logind delay inhibitor | "the session is ending" |
| wsctl → apps | `systemd-run --user`: one transient unit `wsctl-app-…` per app | starting an app |

### 7.4 Where the data lives

| Data | File | Written by | Read by |
|---|---|---|---|
| Workspaces, profiles, CPU weights, compact slots | `$XDG_CONFIG_HOME/workspace-state/lifecycle.toml`; app lists in `desktop-apps.toml` and `kitty-dashboard.toml` | you | wsctl, HUD |
| State of a workspace: the state you chose, the current save, the saves of its last eight openings, and what its services and conversations need to come back | `$XDG_DATA_HOME/workspace-state/lifecycle/<id>/state.json` | wsctl | wsctl, HUD |
| Saves and history: unchangeable generations; the eight newest, those the last eight openings started from, and pinned ones | `…/lifecycle/<id>/checkpoints/<digest>.json` | wsctl | wsctl |
| Current profile and the last switch | `…/lifecycle/profile.json` | wsctl | wsctl, HUD |
| Result of the last save: its yellow lines, or why it could not be written | `…/lifecycle/last-save.json` | wsctl | wsctl, HUD |
| List of the workspaces open in this session | `$XDG_RUNTIME_DIR/workspace-state/open-workspaces.json` | wsctl | wsctl |
| HUD status and log | `$XDG_RUNTIME_DIR/workspace-state/login-hud-status.json` and `login-hud.log` | wsctl | HUD |
| Locks, companion sockets, launch markers, the "session is ending" marker | `$XDG_RUNTIME_DIR/workspace-state/` | wsctl, companions | wsctl |
| Installed releases | `$XDG_DATA_HOME/workspace-state/desktop-releases/`, with the links `current` and `previous` | installer | systemd, GNOME Shell |

### 7.5 What happens when

**Login.** systemd applies a scheduled release first, then starts GNOME Shell,
the final-save client, the autosave timer and the restore. The restore waits for
the monitors, adds all workspace slots and only then starts apps.

![Login: a scheduled release is applied, GNOME Shell and the final-save client start, then wsctl restores every open workspace at the same time and reports to the HUD.](diagrams/login-sequence.svg)

Today the login restores the active workspace alone first and the other
workspaces together afterwards, then runs a second pass for what failed. The
target restores every open workspace at once, without a second pass.

**Saving.** The autosave runs two minutes after login and then five minutes
after each save ends. The final save does not wait for a running procedure; its
time limit is in section 6.1.

![Saving: the autosave timer and the final-save client each start one pass that reads every open workspace once and writes the saves.](diagrams/save-sequence.svg)

**Profile switch.** The dialog sends one command. wsctl records the profile,
then parks and opens workspaces side by side.

![Profile switch: the dialog runs wsctl, which records the profile, parks and opens workspaces side by side and writes the outcome that the dialog shows.](diagrams/switch-sequence.svg)

**Time limits.** Each wait ends as soon as its condition is met, so a limit
costs time only when something is missing.

| Wait | What the next step needs | Limit |
|---|---|---|
| Monitors at login | the monitors named in the saves, unchanged for half a second | 10 seconds |
| Companion | an answer from Chrome, the editor or the file manager | 60 seconds |
| Window | the app has shown the window that is to be moved | 60 seconds |
| Closing | the window is gone | 10 seconds |
| Reading an app for a save | the list of its windows | 8 seconds |
| Whole restore or switch | — | 3 minutes, then red |
| Whole autosave | — | 1 minute, then it ends; the next one runs five minutes later |

The limit of a procedure starts when the procedure starts, not while it waits
for another one.

### 7.6 Workspace slots and priority

- With compact workspaces turned on, the workspace row shows only open
  workspaces. A procedure first asks the window mover to add all the slots it
  needs and removes the empty ones as its last step, so no slot moves while
  windows open or close. Slots follow the order of the configuration. Requests
  name a workspace by its name, never by its number.
- Active and Background set the CPU weight of the workspace's apps, 100 and 20
  by default. The weight applies to a whole app, because all windows of an app
  share one systemd unit, and one Chrome or one VS Code often serves several
  workspaces. So an app gets the higher weight of the workspaces it has windows
  on: an app whose windows are all on Background workspaces gets the smaller
  CPU share, an app with a window on an Active workspace keeps the normal one.
  The share matters only while the processor is busy. The rule covers every app
  in its own systemd unit, whether wsctl started it or you did.
- wsctl sets the weights once at the end of every restore, switch and change
  between Active and Background. An app started for a Background
  workspace starts with the smaller weight. Moving a window by hand changes
  nothing until the next change of state.
- Today only background services listed under `[applications]` in the
  configuration get these weights, through the workspace's systemd slice.
  Windowed apps run in their own `wsctl-app-…` units outside it, so Background
  does not reach them yet.

### 7.7 Repositories

![How the repositories work together: the parent pins every component and runs the joint tests and the installer of workspace-state; at run time login-hud uses workspace-state and gc-profiled, and workspace-state uses gnome-winctl and Activity Workspaces; the installer packs every pinned component into one desktop release.](diagrams/repositories.svg)

- **desktop-workspace**, the parent, pins one commit of each of its six
  components and runs all their checks. It is the only place where they are
  tested together: `make integration` runs the joint tests of workspace-state,
  which load the pinned gnome-winctl and login-hud into disposable GNOME
  sessions.
- **workspace-state** is the hub. Its release manifest lists the files of every
  component and what workspace-state needs from the others, such as the window
  mover's protocol and the lowest login-hud version. The parent's `make stage`
  and `make install` first check the pins and that every checkout is clean, then
  hand that manifest, limited to the public components, to the workspace-state
  installer. Run on its own, the installer packs the neighbouring checkouts as
  they are, uncommitted changes included.
- At run time the three lifecycle repositories use each other: the HUD runs
  wsctl and reads its files, and wsctl drives the window mover. The HUD also
  shows the status of gc-profiled. Activity Workspaces lives in its own
  repository outside the parent; wsctl only asks it whether managed mode is on.
- hide-suspend and input-source-popup-guard take no part at run time; the
  release only installs them. Before the installer deletes an old release, it
  asks every running part which build it runs and keeps the releases still in
  use.
- Each repository has its own CI. Every push to its main branch publishes a
  release `build-<commit>`; login-hud also publishes numbered releases from
  version tags.

### 7.8 Releases and installation

![Release path: a component change is tested and released by CI, pinned in the parent repository, checked together, staged as a desktop release and switched on at the next login.](diagrams/release-path.svg)

Installing never enables or restarts anything. A scheduled release is applied
at the next login and waits while a GNOME Shell of the old session still runs.
To roll back, schedule the previous release.

### 7.9 Outside this design

- The older coordinator `wsctl-gnome-session` and its units still exist.
  Lifecycle mode refuses to run while any of them is active.
- `wsctl alerts scan` runs every five minutes and checks the systems listed in
  its configuration; the HUD shows their alerts.
- The other components of the parent repository (hide-suspend,
  input-source-popup-guard, gc-profiled) and the optional host extras inside
  workspace-state, such as lg-edge-warp, take no part in saving or restoring.
  The HUD only shows the status of gc-profiled.

## 8. What stays as it is

- Apps own their content: Chrome keeps its tabs, VS Code keeps unsaved editors,
  tmux keeps terminal sessions. The system never replays old commands or agent
  turns.
- Before moving a window the system still finds out which saved window it is,
  by its tabs, project, title or launch marker. This decides which window to
  move; it does not check a result. If two windows cannot be told apart, they
  take the saved places in order.
- The tool keeps protecting itself: one procedure at a time, atomic writes,
  private file permissions, bounded logs and time limits.
- You can still restore an older save from the history on request.

## 9. What changes compared with the current version

These mechanisms leave the runtime code. Placement checks stay in the tests.

- **Window mover:** the 10-second check after every move, the automatic second
  move of a "stalled" window, and the failures "placement verification deadline
  elapsed" and "placement did not verify against the current desktop". The
  staged handoff, which sizes a window on the workspace you are looking at and
  moves it to its own workspace afterwards. After a display reconnect, the up to
  three checked passes shrink to one pass without checks.
- **Providers:** waiting until a move is confirmed; the VS Code "normal-frame
  repair"; VS Code moving a window up to two more times; chat apps moving their
  window again every second for up to 30 seconds, one likely cause of the
  swapping windows; the same checks for terminals, Kitty dashboards and the file
  manager.
- **Restore:** re-checking every window of a workspace afterwards, including
  windows you moved yourself ("Window is present but its saved physical
  placement has not been verified"); skipping the remaining windows of a
  workspace after one problem; the second pass at login ("Will retry") and the
  "waiting" state; refusals that leave a workspace half-open, such as "no new
  editor was launched".
- **Browser:** comparing reopened tabs with the save character by character
  ("Reopened Chrome window differs from its archived tabs") and refusing a
  window whose selected tab changed.
- **Saving:** a half-finished restore that blocks the saves of other workspaces,
  and the manual repair commands that exist only because of it.
- **HUD and dialog:** red for problems with single windows, treating "unknown"
  or "pending" as a failure, doubtful warnings, and error messages that stop a
  switch.

Four things are added: Background lowers the CPU share of windowed apps too
(section 7.6), the window mover assigns a workspace before a window is shown
(section 5), the restore waits for the monitors (section 6.2), and the history
keeps the saves that restores started from (section 6.1). Everything else is
removal, so the code gets smaller; [PLAN.md](PLAN.md) names the target.

## 10. Acceptance criteria

The work is done when the automated tests show all of the following:

1. A restore with many windows sends exactly one move per window to the window
   mover and does not wait for any placement result.
2. The runtime code of wsctl and the window mover contains no placement check,
   no second move and no retry pass. The integration tests still verify the
   placement of every restored window.
3. Each simulated step problem (app missing, window never appears, browser
   refuses to reopen a window, window closed before its move) produces one
   yellow line, the procedure continues, and the workspace ends in the state you
   chose. Every
   other window still opens, including the other windows of the same browser
   while one of its pages keeps loading.
4. Only simulated critical errors (window mover not answering, wsctl crash or
   timeout, unreadable state) produce red.
5. The Workspaces dialog applies every chosen state in one go, even when a
   window fails, and never shows a blocking error.
6. During a restore, your active workspace and keyboard focus stay as they
   were, and no restored window appears on your workspace first.
7. After a simulated power-off and power-on, every window returns to the
   workspace and monitor it had at power-off, and the dialog shows the profile
   chosen last.
8. Saves keep working after any outcome of a restore or switch.
9. A save that cannot read an app keeps that app's windows from the previous
   save and reports one yellow line.
10. After a simulated display reconnect, the window mover moves each displaced
    window back once and neither checks nor repeats the move.
11. After a workspace switches to Background, every app whose windows are all
    on Background workspaces runs with the smaller CPU weight, an app with a
    window on an Active workspace keeps the normal weight, and switching back
    to Active restores the normal weight.
12. A power-off during a restore or a switch starts the final save at once. The
    save ends within its limit, and no half-open workspace replaces its complete
    save. The next login opens what you chose last.
13. The save a restore started from is still in the history after more than eight
    later saves.
14. A yellow line of the power-off save appears after the next login.
15. A test restore of 30 windows on three monitors ends at most five seconds
    after the last app has shown its window. On the owner's computer a restore
    after a cold start takes at most 60 seconds.
16. Two different choices applied during a running switch end in the second one.
17. A restore without one of the saved monitors puts its windows on the primary
    monitor of their workspaces. A save made then still names the missing
    monitor, and connecting it moves the windows there once.

## 11. Decisions

Decided by the owner on 25 December 2026:

1. A save that cannot read an app keeps that app's windows from the previous
   save (section 6.1).
2. After a display reconnect, the window mover moves displaced windows back
   once, without checks (section 5).
3. The list of critical errors in section 3, rule 6 is complete.
4. Background lowers the CPU share of windowed apps too. Because the share
   applies to a whole app, an app keeps the normal share while it has a window
   on an Active workspace (section 7.6).

Decided by the owner on 26 December 2026:

5. Speed goal: a restore after a cold start takes at most 60 seconds
   (criterion 15). The last measured one took 105 seconds.
6. The history also keeps the saves that the last eight openings started from
   (section 6.1).
7. Of several choices applied during a running switch, only the last one counts
   (section 6.3).
8. A window that will not close and whose app also serves another workspace stays
   open, with a yellow line (section 6.3).
9. Windows that cannot be told apart take the saved places in order (section 8).
   Before, neither would have been moved.
10. Decision 1 in detail: windows you closed yourself are not kept, even when the
    app cannot be read, because GNOME's list shows that they are gone (section
    6.1).
11. Windows of a missing monitor open on the primary one and move when it is
    connected (section 5).

## Appendix: requirements this specification is built from

| # | Requirement | Section |
|---|---|---|
| R1 | Every procedure runs one way: no fallback, no retry, no recovery. | 3 |
| R2 | A window that does not open or cannot be moved is not an error; the procedure goes on. | 3, 4 |
| R3 | Only an unresponsive system is a critical error. | 3, 4 |
| R4 | The HUD shows in yellow what surely did not happen; an unknown result counts as done and is not shown. | 4 |
| R5 | No placement checks at runtime; the window mover only moves; checks live in the automated tests. | 5, 10 |
| R6 | The Workspaces dialog never shows blocking errors or stops halfway. | 4, 6.3 |
| R7 | Each window is moved once; the restore does not drag on and windows do not swap places. | 3, 5 |
| R8 | Power-off saves the very last state; power-on restores exactly that. | 6.1, 6.2 |
| R9 | Every window returns to the workspace and monitor it had at power-off. | 6.2, 10 |
| R10 | The restore is fast: workspaces and apps restore in parallel. | 6.2, 7.5, 10 |
| R11 | The restore does not disturb you: no focus change, no workspace change, no notifications, no windows passing through your workspace. | 5, 6.2 |
| R12 | Restored windows react to the mouse and keyboard normally. | 6.2 |
| R13 | A startup HUD shows the restore; Escape closes it; its button sits to the right of the workspace dots. | 7 |
| R14 | The HUD never turns red during a restore because of a window. | 4 |
| R15 | After a reboot the current profile is the one chosen last, not "custom". | 6.3 |
| R16 | A switch interrupted by power-off is finished at the next login. | 6.1, 6.3 |
| R17 | A window that does not close within its time limit may be ended when parking. | 6.3 |
| R18 | No workarounds: the system does only what it must. | 3, 9 |
| R19 | Windows with identical titles never block a save. | 6.1 |
| R20 | A save that cannot read an app keeps that app's windows from the previous save. | 6.1, 11 |
| R21 | After a display reconnect, displaced windows are moved back once, without checks. | 5, 11 |
| R22 | Critical errors are only: GNOME Shell or the window mover not answering, wsctl crashing or hanging, the saved state unreadable or unwritable. | 3, 11 |
| R23 | Background lowers the CPU share of the workspace's apps, windowed apps included; an app with a window on an Active workspace keeps the normal share. | 2, 7.6, 11 |
