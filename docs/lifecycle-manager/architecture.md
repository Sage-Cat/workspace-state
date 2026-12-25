# Workspace Lifecycle Manager architecture

## Current-system audit

The existing wsctl has mature application-specific recipes, `workspace_switch.py` verified capture/close/restore with a durable per-name archive, browser markers and provider evidence, `desktop.py` stable monitor and placement checks, `checkpoint.py` versioned recipes, `operations.py` owner identities, and systemd login/shutdown coordination. Its ordinary restore and checkpoint still depend on a global recipe. Workspace Off currently removes slots, may close unsupported windows without recipes, and may terminate inferred app scopes. These are unsuitable defaults for the new lifecycle. A dangling VS Code pending reference has previously blocked final save. An enabled Activity Workspaces UI already uses nine static workspaces and independent activity IDs; competing dynamic slot removal is the wrong abstraction. On the examined installation AWSM 51 owns login GUI restoration, Kitty has native logout snapshots and scripts that open Agent Deck groups/position windows, VSCodium and Chrome have native restoration, Continuum/Resurrect owns tmux structural restore (latest observed disk snapshot is stale). wsctl startup/checkpoint inactive, final save only still active. This configuration is migration input, never modified during implementation tests.

## Target ownership and interfaces

| Layer | Owner | Contract |
|---|---|---|
| Workspace | GNOME WinCtl, optionally Activity Workspaces in managed mode | Stable configured ID → unique slot name mapping. Optional compact mode removes verified parked slots and recreates them in canonical order with Activity Workspaces disabled or its running managed mode verified. WinCtl owns placement and observes exact window identity, physical monitor intent, and deferred results. |
| Session | wsctl lifecycle coordinator | One desired state and one set of recipes per ID, one coordinated checkpoint/restore mechanism; native providers own content when possible. Serialize shared desktop/provider mutations while isolating failures in per-workspace state. |
| Runtime | systemd user manager + wsctl controller | Launch expressly configured programs in dedicated transient units under a per-workspace slice. Store invocation/boot/unit/control-group receipt. Default all existing/unverified programs to shared. Report measured state, no heuristic kill or arbitrary saved command execution. |

One restoration owner per category: wsctl coordinates Chrome companion (Chrome owns content, native per-window reopen first; constrain Chrome whole-session auto-replay); wsctl coordinates editor companion and editor Hot Exit (editor owns content, suppress whole-session auto-replay when it would revive parked projects); wsctl coordinates Nemo state and known desktop applications; Kitty native snapshot is retained only when it can be filtered/reconciled and cannot race the wsctl owner, otherwise explicitly manage dashboards via Agent Deck's own APIs and predictable launcher; tmux structural recipe is owned by one checkpoint provider with command replay disabled, never by both Resurrect and wsctl; Agent Deck owns session/conversation catalog, automatic agent execution prohibited by default. AWSM may remain useful for audit or manual unrelated use, but its startup restore must be disabled when lifecycle mode is active; no generic unfiltered startup restore. Explicit parking can close exactly identified unsupported windows while retaining the previous recovery recipe. Login migration must validate this ownership agreement before enabling lifecycle startup.

```mermaid
flowchart TD
    HUD[Login HUD / CLI] --> Controller[wsctl lifecycle]
    Activities[Activity Workspaces] -->|Managed navigation| Slots[GNOME workspace slots]
    Controller --> Slots
    Controller --> Store[(Per-workspace intent and checkpoints)]
    Controller --> Session[Scoped native application providers]
    Session --> WinCtl[GNOME WinCtl: placement and exact window identity]
    WinCtl --> Slots
    Controller --> Runtime[systemd user manager]
    Runtime --> Slices[Verified dedicated units and workspace slices]
    Session --> Shared[Shared application resources]
```

Placement uses captured physical display identities and the previous monitor
topology. A fingerprint shared by two captured connectors stays ambiguous when
one output disappears. Scoped providers carry that topology through their
restoration calls and pin the verified connected output for the native placement
request. A missing physical output pauses activation until reconnection or
explicit repair.

In compact mode, the coordinator commits the per-workspace parked state before
WinCtl removes its empty slot. Restoration commits opening intent before
inserting the slot in configured order. Native witnesses are verified against
the unique workspace name and current window identity, while GNOME's indices
can shift when an earlier slot changes. A failed topology edit leaves the
checkpoint and desired intent available for retry.

Activity Workspaces managed mode projects the current native slots into its existing
grouped overview without changing their count, names or order. The lifecycle
controller checks the running extension's D-Bus state before compact operations.
Explicit external application aliases exclude independent windows, such as VM
viewers, from the managed inventory. Parking requires their absence. An optional
per-workspace owner shutdown helper can stop an exact independent resource on
explicit parking. Its durable receipt records the target identity and outcome,
and the controller verifies viewer process and window absence before continuing.
Unknown, ambiguous or unresolved external effects fence subsequent parking.
Generic XWayland applications require an explicit close-safe application alias.
WinCtl refuses X11 closure when the same client has a window in another workspace.

## State and transitions

```mermaid
stateDiagram-v2
    [*] --> Active
    Active --> Background: set priority
    Background --> Active: restore priority
    Active --> Parking: persist intent + verified checkpoint
    Background --> Parking: persist intent + verified checkpoint
    Parking --> Parked: verify close and owned resources stopped
    Parking --> Partial: error / interrupted / still live
    Parked --> Opening: explicit activation or profile
    Opening --> Active: verify restored recipes + placement
    Opening --> Background: verify restored recipes + priority
    Opening --> Partial: error / interrupted / still missing
    Partial --> Parking: retry same intent
    Partial --> Opening: retry activation / recover closed windows
```

Separate desired state (`active`, `background`, `parked`) from observed state (`active`, `background`, `parked`, `partial`, `unknown`) and phase (`idle`, `parking`, `opening`, etc.). Record desired intent durably before any action. A workspace checkpoint and transition journal are private atomic JSON with schema, stable ID, generation, operation token, recipe, content integrity and runtime evidence. Keep last verified checkpoint separately; on failure keep the authoritative recipe. A parked intent or incomplete transition fences ordinary restoration from the time durable intent is recorded; a corrupted state is unknown/fail-closed for that workspace. An incomplete live capture may not silently turn missing recipes into successful absence. Startup reconciles only active/background workspace recipes, without resetting intentional parked state. Avoid global checkpoint dependency. Use existing scoped capture/verification and provider contracts, split legacy `_off`/`_on` orchestration into reusable safe functions rather than duplicate application logic. Existing `wsctl workspace` compatibility must not bypass a lifecycle fence; explicit migration can retain legacy data read-only. A crash after an external effect and before persistence requires observing identity/content/placement before deciding whether to retry. Explicit parking captures the best available recovery state, closes native windows in the selected workspace, and may escalate a confirmed exclusive process scope. A known foreign restore effect protects its temporary slot against checkpoint publication and parking. Unknown restore ownership fences checkpoint publication; explicit parking is allowed for an empty slot or a slot whose live windows are all covered by current-session native witnesses. Retry an interrupted forced parking operation before activation. An interrupted opening with live or unresolved effects remains fenced until its ownership and outcome can be verified.

Profiles use config ID → desired state mappings. Apply one operation at a time with per-workspace journal receipts; record each target desired state and verified or failed outcome. Capture and transition use a shared desktop mutation lock (browser native restore and compositor state are shared) with bounded acquisition, plus independently persisted workspace records. No per-workspace daemon or high-frequency polling; bounded state checks during operations. Use a timer/checkpoint on a bounded interval and a final bounded GNOME/logind save, checkpoint independently, skip writes while ending or transitioning; preserve last-good when a provider fails. Release a lock on process death; reconcile the durable journal before any external mutation.

A compact profile protects an existing workspace until at least one target
workspace has a current verified visible state. Partial slots do not count
as replacements on repeated attempts. A restore receipt with `not_started`
records a confirmed refusal before an external effect. It permits an explicit
retry after the cause is resolved. An uncertain request remains fenced until
its exact window is observed or a different boot is positively established.
After a compositor epoch change within the same boot, an outstanding original
window requires a verified close receipt before a replacement can be launched.
Explicit missing-slot reconciliation preserves its original absence checks
across retries, including a failed slot insertion.

## Login restore and profiles

`lifecycle login` and profile application share one restoration order. Slot
insertion, parking and recovery run one at a time, because they renumber slots.
A profile inserts every missing incoming slot before any window opens. The
unparked workspaces whose slot exists then restore at the same time. A new
window appears on the active workspace until GNOME moves it, so that workspace
restores alone first. Login restores the remaining workspaces afterwards, and
each profile workspace keeps its own outcome.

Within a workspace, provider groups (one Chrome profile, one desktop app,
otherwise the provider) restore at the same time, and the items of one group
stay in order. Provider lanes keep the old category workers' rule across all
workspaces: one window at a time per group. A lane is held until its window's
placement and content are verified, because a second launch of the same
provider could not be told apart from an unclaimed window. While several groups
restore, each observes only its own provider's windows; the final verification
observes the whole workspace. Exact Chrome capture can mark companion windows,
so Chrome restorations and Chrome captures take turns. If the user moves to a
restoring workspace, its observation looks again for up to 8 seconds while
another workspace's window may pass through; after an effect it only
re-observes and never relaunches, and such an observation failure blocks no
provider.

Restoration holds a gnome-winctl quiet-restore lease. Login holds one lease for
every workspace it restores. Opening a workspace outside login holds its own
lease, and concurrent openings hold separate ones. The lease names the
applications the recipes open: Chrome, Kitty, Nemo, VS Code or VSCodium,
Alacritty and the configured desktop apps. GNOME only silences the "is ready"
notifications of windows they open during the lease. Restored windows stay
visible and clickable, a staged window can briefly appear on the active
workspace before its handoff, and GNOME decides focus and the active
workspace. A background thread renews the lease every 20 seconds, and the lease
ends when the restore finishes. If wsctl dies, the lease lapses within a minute.
Restoration proceeds as before when the Shell lacks the capability or refuses
the lease.

A failed item does not stop the others. A
failed launch, or a Chrome refusal while that profile's companion is not
connected, blocks further launches of its provider group for the rest of the
login; other
refusals without an effect block nothing, and
existing windows can still be adopted. A lifecycle configuration or compositor
change still stops at once. While no Chrome companion is connected, restore
observation leaves native Chrome windows out and launches no Chrome item in a
workspace that has one. A cold Chrome without a background app quits after its
windowless start, so the visible bootstrap follows as soon as no Chrome process
remains. The bootstrap is a data page whose title carries the launch token,
because Chrome opens a command-line `about:blank#fragment` as a New Tab page.
That title, not the browser process environment, identifies the bootstrap
window: Chrome rewrites its process title over the environment block.
It is not treated as foreign, GNOME closes it after the first verified window
of that profile once the token titles exactly one native window, and it is
never saved in a checkpoint.

When the end of a session stopped a profile switch, the next login finishes
it: before the restore starts, every idle workspace that the switch had not
reached gets the requested state, and a parked one that the profile shows
opens as part of the login. A switch that failed on its own is not repeated.

After the first pass, failed workspaces are applied once more, after waiting up
to 90 seconds for a blocked Chrome profile's companion and, when VS Code is
blocked, for every VS Code companion to answer. Requested and failed
receipts stay fenced, so this launches only what was never attempted or not
started. A profile whose companion never connected stays blocked, and the
status names the manual step: reload the companion, then restart
`wsctl-lifecycle-restore.service`. Until the second pass decides, the HUD shows
a workspace that failed in the first pass as waiting, with the reason it will
retry; only a failure of the second pass is shown as failed.

The coordinator holding the operation lock publishes a startup status with one
stage per unparked workspace for the login HUD, adding one for a parked
workspace only if its verification fails; a refusal before the lock is
published as failed, and a killed or timed out service closes only its own
status. Abort is honored before a new restore request, between workspaces and
during the companion wait. The items already requested finish, nothing is closed and the
unfinished workspaces are shown as stopped. The end of the graphical session
also stops restoration: unfinished workspaces are shown as not restored instead
of failed.

## Runtime and safety

Cgroups are hierarchical; use `systemd-run --user` with an explicit unit and separate workspace slice for launched commands. Never place shared applications in a workspace-owned slice merely because their window is there. Explicit configuration plus observed invocation ID, cgroup path, boot/session witness and window/app mapping are required for ownership. For an owned application, require exact process and workspace ownership before stopping. Attempt normal window or unit closure first; unresolved recovery content does not prevent explicit parking. Shared or unverified processes remain protected. A process may fork outside its unit or forward its request to an existing singleton; never infer ownership from launcher success. Stop only the verified private unit, never the entire user slice; recheck the exact receipt immediately before requesting stop. Prefer graceful window/application close. Default escalation after refusal or timeout uses exact verified application scopes and pinned process identities. Record scope membership and boot before signaling. A surviving tray process may be stopped using the pre-close identity proof. Escalation succeeds only when the target windows are gone and the verified scope is empty. Background priority uses relative CPUWeight and IOWeight only when supported, no memory caps or GPU guarantees; restoring active priorities removes throttling. Measure cgroup memory/CPU/I/O counters and population where available, GPU/VRAM external metrics only with safe proven attribution. No cgroup freezing as a substitute for releasing memory. Dedicated units can be used for explicitly configured stateless tools or future adapters with fully verified ownership. Agent Deck/tmux may retain running tasks; never kill shared server or active agent process automatically. Report parked with residual shared resources explicitly or partial when exclusively owned work cannot be safely stopped.

## Migration

Validate legacy snapshots and archives without touching them. Import each unambiguous workspace projection with stable configured ID/name mapping, verify identity and checksums; preserve unassigned or ambiguous pending records for manual recovery. Legacy parked archives override stale global recipes for that workspace. Keep sources and a migration manifest; dry-run reports unsupported/ambiguous entries, never expands parked intent. Do not make old and new login restoration active together. Stage new release in isolation, validate configuration and disabled competing startup routes, explicitly schedule next-login activation only when authorized. Rollback disables new services, restores saved config/previous owner and retains new and old data separately. Test migration and rollback using disposable XDG directory and disposable GNOME sessions.

## Technical evidence and constraints

- `systemd.resource-control(5)` CPUWeight/IOWeight are relative within a slice and require cgroup controllers. `systemd-run(1)` transient units can target the user manager and slice. Unit lifetimes and PID identity are separate. Sources: https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html and https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html .
- Kernel cgroup v2 documents hierarchical controllers, `cgroup.events` populated state and memory/CPU/I/O accounting. Source: https://docs.kernel.org/admin-guide/cgroup-v2.html .
- GLib app launching can report success even though application startup fails; verify actual compositor window and app identity. Source: https://docs.gtk.org/gio/method.AppInfo.launch.html .
- On observed Ubuntu 24.04 systemd 255, cgroup2fs is available; cpu, memory, io controllers present at root. User-slice delegation and actual priority support need isolated tests. GNOME Shell 46, Wayland, three monitors.

## Review criteria and accepted refinements

Independent architecture review selected adapting the verified workspace-switch providers, with an independent state store and allowlisted restoration. The following refinements are mandatory before enabling login restoration: immutable checkpoint generations, fail-closed missing/corrupt intent, exact item receipts, exclusive login ownership, no inferred process termination, exact target-window identity even for unsupported providers, and compact slot removal only after verified parking. An incomplete capture preserves a prior generation. A deferred or uncertain launch stays partial and is reconciled before retry. Old global pending records and detached/ambiguous data are retained in a private migration manifest; they cannot enter the automatic restore queue. Generic desktop apps use provider-specific close approval when available and otherwise the verified native parking fallback. User-manager CPU control was verified in a disposable unit; its I/O controller was unavailable despite a reported property, so actual kernel capability must be checked. Activation is a separate migration operation after integration validation.
