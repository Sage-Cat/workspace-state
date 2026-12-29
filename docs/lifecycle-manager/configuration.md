# Configuration and diagnostics

Lifecycle mode is opt-in and uses `~/.config/workspace-state/lifecycle.toml` (or the corresponding XDG configuration directory). Copy `config/lifecycle.example.toml` and replace the fictional names with the actual static GNOME workspace names. The keys are stable IDs; workspace names must be unique. Activation requires exclusive restoration ownership and a separately validated deployment. `enabled=false` allows migration.

Set `compact_workspaces = true` at the top level to remove parked spaces from the GNOME overview and workspace switcher. The configuration's workspace declaration order is the order of the slots. Use Activity Workspaces with its running managed mode enabled, or disable the extension for compact mode. GNOME keeps a slot that still has a window. Every compact profile must retain at least one workspace.

With several monitors, turn on **Workspaces on all displays** in GNOME Settings, Multitasking. Otherwise GNOME shows the windows of the other monitors on every workspace, and the manager neither saves nor closes them.

- Each profile must specify `active`, `background` or `parked` for every configured ID.
- `active_cpu_weight` defaults to 100 and `background_cpu_weight` to 20. Optional `active_io_weight` and `background_io_weight` have effect only when the kernel exposes them in the workspace slice.
- An `applications` entry is a background service: an absolute executable with its argument array, one workspace ID, an explicit `headless=true` and a `stateless` flag (false by default). `restart_on_failure` must be false. `wsctl lifecycle launch` starts it; opening the workspace starts a `stateless=true` one again if it was started before. Parking stops the workspace's slice. Avoid shell wrappers, singleton applications and tasks that leave the cgroup. No saved command line is executed.
- `external_app_ids` lists exact identities of applications whose windows are left out of saves and restores, such as an independent VM viewer or a quick-access terminal. Parking runs the stop helper of such a window. Without one it leaves the window open, keeps its slot and names it in a note.

`wsctl lifecycle list --json` returns `version` 2 with `enabled`, `busy`, `compact_workspaces`, `profiles` in configuration order, `profile_workspaces` (the active and background workspace IDs of each profile), `current_profile`, `last_save` and `workspaces`. `current_profile` is the profile chosen last if its states match the chosen states, else the only profile that matches them, else `null`. It describes the choice, not what is on the screen.

### Independent external applications

An optional per-workspace `external_stop_argv` table names an owner-operated
stop helper for an exact alias already listed in `external_app_ids`.

```toml
[workspaces.research]
name = "Research"
external_app_ids = ["example.vm-viewer", "example.quick-access"]

[workspaces.research.external_stop_argv]
"example.vm-viewer" = ["/example/bin/stop-owned-vm", "research-vm"]
```

Parking runs the helper once instead of closing the window. It receives the
argument array and these environment values for the window. Verify the external
resource and its ownership yourself before stopping it.

| Variable | Evidence |
| --- | --- |
| `WSCTL_EXTERNAL_APP_ID` | Configured exact normalized alias |
| `WSCTL_EXTERNAL_WINDOW_ID`, `WSCTL_EXTERNAL_WINDOW_PID`, `WSCTL_EXTERNAL_START_TICKS` | Viewer window, process and Linux start identity |
| `WSCTL_EXTERNAL_EXECUTABLE_DEVICE`, `WSCTL_EXTERNAL_EXECUTABLE_INODE`, `WSCTL_EXTERNAL_CGROUP` | Viewer executable and cgroup identity |
| `WSCTL_EXTERNAL_WORKSPACE_ID`, `WSCTL_EXTERNAL_WORKSPACE_NAME` | Workspace being parked |
| `WSCTL_EXTERNAL_BOOT_ID`, `WSCTL_EXTERNAL_EPOCH` | Current boot and compositor session |

The helper has 120 s. A last output line of JSON
`{"outcome": "blocked", "reason": "busy"}` reports that the resource is still in
use. A blocked answer, a nonzero exit or a timeout leaves a note on the
workspace. `WSCTL_EXTERNAL_RESULT_VERSION` is `1`.

### Kitty and Agent Deck

Use the optional private `workspace-state/kitty-dashboard.toml` when the real
native executables are outside PATH, or Kitty needs a specific config directory:

```toml
version = 1
kitty_executable = "/opt/kitty/bin/kitty"
agent_deck_executable = "/opt/agent-deck/bin/agent-deck"
kitty_config_directory = "/example/kitty-config"
```

Configure only verified installed binaries. The adapter saves a dashboard's
Agent Deck profile/group, exact native identity and physical placement. It does
not serialize arbitrary Kitty panes or replay agent commands. A Kitty window
that runs only idle shells is not saved.

## CLI

```sh
wsctl lifecycle doctor                        # programs that also restore windows
wsctl lifecycle list --json
wsctl lifecycle apply --profile gaming
wsctl lifecycle apply professional=parked research=active
wsctl lifecycle set professional background
wsctl lifecycle profile gaming                # the same as apply --profile
wsctl lifecycle checkpoint                    # save the open workspaces now
wsctl lifecycle checkpoint --workspace professional
wsctl lifecycle windows                       # the windows that the saves hold
wsctl lifecycle windows professional --json
wsctl lifecycle history professional
wsctl lifecycle recover professional CHECKPOINT_DIGEST
wsctl lifecycle launch professional stateless-helper
wsctl lifecycle migrate                       # report only
wsctl lifecycle login                         # what the restore unit runs
```

`checkpoint --auto` skips the save while a restore or a switch runs; `--final`
saves at once when the session ends. A save prints its `notes` and `error`.

`history` lists the kept saves with `digest`, `current`, `opened_from`, `pinned`,
`valid` and `created_at`. `recover` makes an older save current and opens what is
missing if the workspace is not parked. A damaged state is put aside as
`damaged-*.json`.

`windows` prints one line for each saved window: its name as on the HUD, its
monitor, its state and the number of browser tabs. It reads the saves only, so it
also works without a graphical session, and it changes nothing. It shows the
current save of every workspace, or of one, and with a digest from `history` an
older one. A save that is missing or damaged is named, and the exit code is 1.
With `--json` each window has these fields; `version` is 1:

| Field | Content |
|---|---|
| `id` | `WORKSPACE/APP/NUMBER`, its position in this save; another save may use it for another window |
| `app`, `label` | the app, and the name that a yellow line would use |
| `place` | `monitor`, `geometry` relative to the monitor and `state`, as the window mover gets them |
| `content` | everything else that the save holds for the app, such as tabs, folders or the dashboard |

The output holds page addresses and paths; do not publish it.

JSON output is one document; diagnostics go to stderr. A procedure exits 0 when
ready, 3 when a step was not done and 1 when it failed. Its result holds `state`,
`message` and one row for each workspace with `notes`.

## Durable storage

Under `XDG_DATA_HOME/workspace-state/lifecycle/` each configured ID has its own `state.json` and immutable checksummed `checkpoints/`. Files are private and updates are atomic. The eight newest saves are retained, and also the saves that the last eight openings started from. `profile.json` records the chosen profile and states, `last-save.json` the result of the last save, and `migration.json` the imported legacy data; do not publish it. The older global checkpoints and archives stay separate, and their write and restore paths are refused while lifecycle mode is enabled.

Do not use the old `wsctl workspace off|on` commands while lifecycle mode is selected. A missing configuration with existing lifecycle data also refuses the older owner. Keep the disabled configuration in place during a deliberate rollback.

### Schema version 1

| Record | Essential fields |
|---|---|
| Workspace state | `version`, `id`, `name`, `revision`, `desired`, `checkpoint`, `saved_at`, `openings`, `services` |
| Save | `version`, `id`, `snapshot`; the file name is the digest of the snapshot |
| Profile | `version`, `id`, `token`, `targets` |
| Last save | `version`, `at`, `notes`, `error` |

The files also carry fields that only an older release reads after a rollback.
