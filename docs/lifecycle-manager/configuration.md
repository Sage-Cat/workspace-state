# Configuration and diagnostics

Lifecycle mode is opt-in and uses `~/.config/workspace-state/lifecycle.toml` (or the corresponding XDG configuration directory). Copy `config/lifecycle.example.toml` and replace the fictional names with the actual static GNOME workspace names. The keys are stable IDs; ambiguous names block transitions. Names cannot be changed behind an existing checkpoint without explicit review. `enabled=false` allows migration and initialization; activation requires exclusive restoration ownership and a separately validated deployment.

Set `compact_workspaces = true` at the top level to remove parked spaces from the GNOME overview and workspace switcher. The configuration's workspace declaration order is the canonical restoration order. Initialize the checkpoints before enabling this option, and verify that the visible slots follow configuration order. Use Activity Workspaces with its running managed mode enabled, or disable the extension for compact mode. WinCtl removes a slot only after successful parking, verifies the resulting topology, and reinserts it before activation. A refused edit is reported as partial and can be retried. GNOME must retain at least one slot. Every compact profile must retain at least one workspace, and a direct request to park the last visible slot is refused. For a gaming profile, set the IDs for Main and Gaming to `active` and the remaining IDs to `parked`.

- Each profile must specify `active`, `background` or `parked` for every configured ID. Applying a profile normally parks requested workspaces first, one at a time, then inserts the missing slots and restores the others at the same time, recording each outcome independently. A compact profile with no visible target workspace activates its target before parking the remaining slots.
- Optional `[singleton_owners]` names built-in desktop applications, such as `discord`, that keep one window per native application profile, each with the workspace ID that owns it first. Use it when several profiles share such an application. Like any other window, its window belongs to the workspace it is on: that workspace saves and restores it, and parking that workspace closes it with its other windows. While the application is closed, the workspace whose current checkpoint saved its window most recently owns it, and before any checkpoint saved it, the configured workspace does. A placement saved in another workspace is not reopened there, and once the new workspace has saved the window it is not reported as missing in the old one. A checkpoint saves the workspace holding the window first, so a moved window changes owner in one pass. A window shown on every workspace, or outside the configured workspaces, still blocks its owner and the workspace it is on; move it to one workspace before retrying. The manager never moves the window itself and never starts a second application process against the same user data.
- `wsctl lifecycle list --json` exposes `profiles` in configuration order and `profile_workspaces`, a mapping from each profile name to its active and background workspace IDs in canonical workspace order. The membership describes the requested configuration, independently of the observed state or any interrupted transition.
- `current_profile` is the profile name whose configured target states match all desired and observed lifecycle states when every workspace is idle and no switch is running. Identical configurations are disambiguated only by the last fully verified profile receipt matching the current states. A disabled, busy, incomplete, unmatched or ambiguous state without such a receipt returns `null`. Clients can display Custom workspaces when no named profile is confirmed.
- `last_requested_profile` and `last_verified_profile` describe separate historical operations. They do not assert that the current desktop matches either profile. A migration-fenced workspace cannot verify a profile. Before publishing a completed profile receipt, the controller rechecks successful workspace outcomes against the final native topology and owned runtimes.
- `profile_progress: 1` advertises optional request-correlated progress. Run `wsctl lifecycle profile NAME --request-id HEX_UUID` with a lowercase 32-digit UUID to expose bounded progress in `profile.json` while the existing single locked operation runs. Login HUD observes this file asynchronously and checks the request ID. Its completed count includes failed and blocked attempts; a completed bar does not establish success. The final stdout and completed receipt retain their outcome format, with exit code 3 for failed or blocked workspaces.
- An unresolved editor placement can be retried against its recorded native window and companion instance in the same session without launching another editor. If GNOME reports a terminal normal-frame resize failure for that exact mapped window, one bounded maximize and normal-frame placement cycle can reset the native configure. Activation requires the saved workspace, display, frame and application content to verify afterward.
- A window from an unfinished opening may temporarily be present in another workspace. Its native restore receipt or exact editor launch record protects that workspace from checkpoint contamination and accidental closure. Checkpoints remain fenced wherever the ownership of an unfinished same-session launch cannot be established. Parking can proceed for an empty workspace, one containing only already witnessed windows, or one whose other windows positively belong to applications that no unresolved launch could have opened. Any other unaccounted window requires resolving the original opening; the refusal names the reason and the `reconcile` command. A receipt refused before any effect owns no window.
- `active_cpu_weight` defaults to 100 and `background_cpu_weight` to 20. Optional I/O weights have effect only when the kernel exposes them in the dedicated workspace slice. Existing shared or unverified processes are protected; verified exclusive application scopes can be stopped on parking. An explicitly configured `applications` entry has an absolute executable and argv, one workspace ID, an explicit `headless=true` declaration and a `stateless` flag (false by default). Parking may stop a verified owned service with `stateless=false`; it must be explicitly launched again when needed. `restart_on_failure` must be false because a new invocation requires a new ownership receipt. `stateless=true` authorizes automatic relaunch. Only a confirmed dedicated invocation with no live GUI window may be stopped. Avoid shell wrappers, singleton applications, services that dispatch to another unit, or tasks that escape the cgroup for managed launches. No saved command line is executed.
- `close_safe_apps` identifies applications for the normal provider-specific checkpoint and close path. Explicit parking prioritizes completion and preserves the best available recipe even when a new checkpoint is incomplete. If a native close fails or times out, a verified target-exclusive application scope may receive SIGKILL. Shared applications are closed per window. A configured desktop app started by another application can live in that application's scope; if its window will not close, only that window's process and descendants receive SIGTERM and then SIGKILL. This requires the process to run a configured executable of the app, not to be the scope's main or oldest process, and to own no window outside those being closed. The scope itself is never signalled. Any other still-open shared window leaves parking incomplete. Unsaved changes in forcibly stopped applications may be lost.
- `external_app_ids` lists exact identities of independently managed applications whose windows are excluded from capture and restoration. An external window anywhere in a workspace prevents parking unless its configured owner helper successfully stops the resource and its viewer disappears. Use these identities for an independent VM viewer or a terminal quick-access window. Aliases overlapping managed providers are rejected.
- Explicitly listing a generic XWayland application in `close_safe_apps` permits normal native capture and window closure. Shared X11 client processes across workspaces are protected. A managed browser, editor or other provider still uses its own capture contract.

### Independent external applications

An optional per-workspace `external_stop_argv` table names an owner-operated
shutdown helper for an exact alias already listed in `external_app_ids`.
For example, a research workspace might use the following private configuration.

```toml
[workspaces.research]
name = "Research"
external_app_ids = ["example.vm-viewer", "example.quick-access"]

[workspaces.research.external_stop_argv]
"example.vm-viewer" = ["/example/bin/stop-owned-vm", "research-vm"]
```

Only explicit parking or profile application can request the helper, from a
verified active or background workspace. The quick-access window in this
example still blocks parking until it is moved or closed independently. Every
external window must have an unambiguous local helper, one exact native viewer
per alias and one native window per viewer process. A viewer moved to another
workspace without its own configured helper blocks parking there.

The helper receives the configured absolute argv and the following environment
values for the observed native target. Verify the actual external resource and
its ownership independently using these values before requesting its shutdown.

| Variable | Evidence |
| --- | --- |
| `WSCTL_EXTERNAL_APP_ID` | Configured exact normalized alias |
| `WSCTL_EXTERNAL_WINDOW_ID`, `WSCTL_EXTERNAL_WINDOW_PID`, `WSCTL_EXTERNAL_START_TICKS` | Viewer native window, process and Linux start identity |
| `WSCTL_EXTERNAL_EXECUTABLE_DEVICE`, `WSCTL_EXTERNAL_EXECUTABLE_INODE`, `WSCTL_EXTERNAL_CGROUP` | Viewer executable and cgroup identity |
| `WSCTL_EXTERNAL_WORKSPACE_ID`, `WSCTL_EXTERNAL_WORKSPACE_NAME` | Authorized workspace |
| `WSCTL_EXTERNAL_BOOT_ID`, `WSCTL_EXTERNAL_EPOCH` | Current boot and compositor session |

The helper should operate synchronously, confirm the stopped resource and
return zero only after its viewer has exited. It has a 120-second execution
budget. Workspace State rechecks the pinned viewer process and exact native
window absence before managed parking continues. The helper is never called
from login, checkpointing, background transitions or restoration.

An interrupted or timed-out request remains durably unresolved for that boot.
A completed helper failure permits explicit retry only while its original
viewer identity is still verified. If the viewer disappears after a failure,
the underlying resource state is unverified and parking stays fenced. Recipe
recovery and live adoption preserve these receipts. Review the independent
resource through its owner tool. The current interface has no verification-only
acknowledgment for unresolved external requests in the same boot, so they remain
fenced until a new boot invalidates the old local process identity.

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
not serialize arbitrary Kitty panes or replay agent commands. Parking attempts native closure. If a dashboard or non-dashboard window cannot be captured completely, the previous recipe is retained and the exact target-window fallback may close it. A shared or unverified Kitty/tmux process scope remains protected. Independently verified native Kitty descendant windows are excluded from the parent dashboard capture. Parking refuses to close their parent while any such window remains, and force escalation protects Kitty, Agent Deck and tmux processes.

## CLI

```sh
wsctl lifecycle doctor
wsctl lifecycle list --json
wsctl lifecycle migrate                       # report only
wsctl lifecycle checkpoint --initialize       # explicit complete live captures
wsctl lifecycle checkpoint --prepare          # refresh existing checkpoints while disabled
wsctl lifecycle set professional background
wsctl lifecycle set professional parked
wsctl lifecycle set professional active
wsctl lifecycle profile gaming
wsctl lifecycle reconcile professional
wsctl lifecycle launch professional stateless-helper
wsctl lifecycle retire-runtime professional stateless-helper  # only verified absent units
wsctl lifecycle history professional
wsctl lifecycle recover professional CHECKPOINT_DIGEST
wsctl lifecycle adopt professional             # explicitly adopt current verified live windows after review
wsctl lifecycle checkpoint --workspace professional --accept-closed
```

`list` reports desired and observed lifecycle states, phase, window count, attention and managed-unit observations. Changes to the live window inventory and failed checkpoint captures are separate session diagnostics for a working Active or Background workspace. A missing/corrupt state cannot authorize a restore. Windows without a recovery provider are never saved, restored or closed by checkpoint and restore: they do not block either, are named in attention and are not counted. Parking and `adopt` still refuse them. A new window that its provider could not capture, such as a window of a Chrome profile without the companion, is treated the same way; a saved window that cannot be captured again keeps the last-good recipe. A saved window that GNOME no longer has in this desktop session was closed: a checkpoint or park saves the workspace without it, and the earlier generation stays in `history`. While its application has a window open that no provider captured, it counts as missing instead, because that window may replace it after a crash or restart. Because applications quit around the final save, it takes such a window as closed only if the window was already gone when the save started and its process still runs. A checkpoint that misses windows saved in an earlier session reports their number and the `checkpoint --accept-closed --workspace ID` command; until it is run, a later restore may bring those windows back. A window moved to another workspace is not missing once that workspace has saved it in the same desktop session and still holds it. A checkpoint saves the workspace a window moved into first, so both recipes follow the move in one pass. Windows that swapped workspaces between two checkpoints still need `--accept-closed`. A capture that differs from the current generation only in its creation time adds no new generation. A verified activation drops an earlier request to close a Kitty dashboard manually. `history` verifies available immutable generations and identifies older pinned checkpoints. Explicit `recover` always preserves a parked intent; damaged records are copied to private recovery evidence, and a damaged intent remains migration-fenced until review. `adopt` is an explicit replacement with complete live state after review, with the old migration manifest retained. `--accept-closed` is appropriate only for a verified intentional close on a non-transitioning workspace. In disabled mode it requires explicit `--prepare`, which pins the previous verified recipe when earlier windows are missing. A crashed application's windows are therefore dropped from the next checkpoint like closed ones; recover them from `history`. `set active` reconciles a complete saved recipe on a new login or state transition. A repeated verified state is idempotent; `reconcile` explicitly restores missing windows. A transition from a verified background state only changes resource priorities.

Applying a named profile verifies retained spaces without replaying, closing or capturing their windows, and changes only the affected lifecycle states. Active spaces shared by profiles retain their current windows. Explicitly parking a same-session verified space through Custom workspaces, the CLI, or a profile saves its complete current live inventory before closing its safe windows. If a previous window is absent, the older checkpoint is pinned for explicit recovery; later activation uses the current saved inventory. A blocked or incomplete capture still prevents parking. If an opening of this boot stopped partial with no launch in flight and the workspace still has windows, parking first restores the missing saved items as `reconcile` does, then saves and closes. If that fails, nothing is closed and the message names the unrestored items. A profile handles unfinished openings first within its parking and opening groups. Automatic and final checkpoints continue to preserve the previous recipe when a window is missing. Profile operations record partial outcomes and continue independent operations.

A window outside the saved workspace blocks a launch only when it belongs to the same provider (the same desktop app or Chrome profile, or VS Code, Files or a terminal) as the missing item; other windows stay open and are reported as attention. A request that encounters such a window, an ambiguous recipe, a lost display, changed edited content or an unresolved same-boot launch is partial. A stopped managed unit is reported as partial in an unparked workspace. Use explicit `reconcile` or the safe `launch` command after reviewing ownership. A launch confirms the unit; repeat `reconcile` or the interrupted priority transition to verify the workspace. When an idle workspace is partial in the same login, profile application requires explicit reconciliation or a reviewed checkpoint so that it cannot implicitly replay deliberately closed windows. Fix the specific identity/state condition before retrying. A window this login's restoration already verified remains its saved item after you edit it, so it blocks no other launch. After review, `checkpoint --accept-closed --workspace ID` also ends an opening of this boot that stopped partial with no launch in flight: the live inventory replaces its recipe. Closes and stops that an earlier boot verified, such as those of the forced parking the opening followed, do not prevent this. An interrupted parking can be recovered by activating its stored recipe. An interrupted opening can return to Parked with its original recipe when its slot is empty or absent, owned runtime is stopped, and all previous effects are resolved. Completed restorations require verified window absence across the entire native inventory before their receipts can be retired. Uncertain launch or placement receipts remain fenced for explicit reconciliation or recovery. After a damaged checkpoint, explicit `recover` can select a verified generation and retain the interrupted journal, with a parked migration fence until review. `retire-runtime` removes a recorded unit only when its absence and any known same-boot cgroup are verified; it sends no signal. Retry an interrupted profile by reapplying that profile after reviewing independent outcomes.

JSON output is a single structured document; provider diagnostics go to stderr. Exit status 3 represents a partially fulfilled multi-workspace operation. Single-workspace errors have nonzero status and a durable partial journal if effects began. Check the current status rather than assuming a zero exit proved all resource controls are supported.

## Durable storage

Under `XDG_DATA_HOME/workspace-state/lifecycle/` each configured ID has its own `state.json` and immutable checksummed `checkpoints/` generations. Files are private; updates are atomic, state revisions reject stale writes, and a checkpoint cannot change the desired intent of another workspace. Last-good is a reference in the state record, never an authority to replace a corrupted intent. Up to eight recent generations are retained plus protected references, including `recovery_checkpoints` pinned when a profile departure completes a new live capture with absent historical windows. They remain available through explicit history and recovery; automatic restoration uses the current checkpoint. The `migration.json` manifest preserves uncertain legacy source data; do not publish it. `profile.json` records the last profile request, target states and independent outcomes. Legacy global checkpoints and archives are retained separately, and their write/restore paths are fenced when lifecycle mode is enabled.

For a correlated profile operation, the temporary `progress` member has version 1, `request_id`, `workspace`, `phase`, `completed`, `total`, nullable `current`/`count` and `elapsed_seconds`. The counts represent observed phase boundaries and completed workspace attempts. The final receipt removes this member; a surviving intermediate record after interruption remains historical evidence. The private `profile-last-verified.json` retains the last fully verified profile receipt for diagnostics and matching identical profile configurations. It does not authorize restoration.

An interrupted forced park can return to Active or Background only when the same-session checkpoint witnesses cover the complete original window inventory, every surviving original retains its identity and original workspace, and close receipts establish the status of absent originals. The controller normalizes occurrence IDs before the provider resumes. An unresolved earlier signal, missing recipe, different boot/epoch, unexpected window or unidentified resource remains fenced. A verified native close and verified resource release are separate outcomes. A previously exclusive scope that acquires a verified foreign window may remain shared; the receipt retains that observation without authorizing another process signal. The parked resource report distinguishes verified native scopes released, observed shared scopes retained and other unattributed resources.

After a positively identified later boot, an interrupted parking record can settle to Parked without replaying any close action, provided its target slot is absent or empty, the complete native inventory is verified, owned runtime units are stopped, and outstanding receipts belong to the earlier boot and compositor epoch. Login may then remove the empty slot. An explicit later activation uses the preserved recipe and recovery references. A busy editor companion also cannot prevent a scoped checkpoint of other workspaces when every requested native editor window has an independently matched companion and unchanged native identity. The incomplete editor scope retains its preceding checkpoint.

Managed Kitty dashboards restored through the dedicated trusted launcher have an independent user service and no OS-window confirmation prompt for that launch. Before closing, the current native inventory, launch marker, executable and single-dashboard process tree must still prove ownership. Ordinary or legacy Kitty windows retain their configured confirmation behavior. A refusal on a shared scope stays unresolved until the target can be closed without affecting its other windows.

External stop helpers may opt into the version 1 result protocol using `WSCTL_EXTERNAL_RESULT_VERSION=1`. A JSON `started` record denotes entry into the protocol before admission checks; the final result is `verified`, `blocked` with an allowlisted pre-effect reason, or `uncertain` after an unverified outcome. Outputs are bounded and private. Arbitrary helper diagnostics are not copied into the UI. A verified owner result still requires the viewer process and exact native window to disappear. Interrupted or unverified effects retain the requested journal and cannot be replayed automatically.

Do not use the old `wsctl workspace off|on` commands while lifecycle mode is selected. With `compact_workspaces = false` the mode keeps the existing GNOME slots permanently, independent of their lifecycle state. When compact mode is enabled, parked workspaces remain in the management panel for later activation. The old commands remain available for deployments that have explicitly disabled lifecycle mode. A missing configuration with existing lifecycle data fences the legacy owner. Keep the disabled configuration in place during a deliberate rollback.

### Schema version 1

| Record | Essential fields and invariant |
|---|---|
| Workspace state | `id`, `name`, `version`, `revision`, `desired`, `observed`, `phase`; revision advances on atomic replacement. Optional `checkpoint_attention` records capture diagnostics separately; `recovery_checkpoints` protects earlier immutable generations. Missing or invalid intent cannot authorize restoration. |
| Recipe generation | `id`, `version`, `digest`, `snapshot`; filename and content digest must match, with the provider snapshot schema migrated and validated when read. `checkpoint` and `last_good` reference verified generations. |
| Transition | Operation `token`, compositor `epoch`, `boot_id`, original window witnesses, approved close scope and action receipts; an incomplete operation retains the original recipe. |
| Runtime receipt | `workspace`, `application`, `boot_id`, unit/slice, argv-policy digest, `invocation_id`, `control_group`, `state`, measured population and available accounting. Only a matching live invocation can be stopped. |
| Profile | Profile ID and token, complete targets, outcome per workspace including its desired state; retry a partial application explicitly. |
| Migration | Immutable `source_digests`, mapped workspaces, unassigned records, warnings; ambiguous or incomplete entries remain fenced. Keep legacy data and migration evidence private. |

The lifecycle envelope starts at schema 1. The existing provider checkpoint
schema migrations continue to apply; unsupported future envelopes are fenced.
