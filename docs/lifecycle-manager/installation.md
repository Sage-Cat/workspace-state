# Workspace Lifecycle Manager installation and recovery

Lifecycle mode is opt-in. Use the staging, migration and authorized next-login
cutover in that order. Development and acceptance tests use disposable profiles,
GNOME sessions and state directories. Installing source and activating the
graphical session are separate operations.

## Ownership agreement

A workspace ID permanently identifies an explicitly named static GNOME workspace. In optional compact mode, its physical slot exists when active or in the background and can be removed after verified parking.
Activity Workspaces provides navigation in managed mode and GNOME WinCtl provides native
observations and placement. Managed mode preserves the grouped selector while
letting the lifecycle controller own the visible slot order and count. The lifecycle controller chooses which workspace
recipes may restore. In lifecycle mode it must be the only restoration
coordinator.

Before activation, review and record every independently configured restore
route.

| Route | Required handoff |
| --- | --- |
| Another Window Session Manager (AWSM) | Disable automatic previous-session restore, its generated XDG autostart and its Shell extension. Preserve saved data. |
| Previous wsctl | Disable the old GNOME restore, checkpoint timer, login finalizer, tmux shutdown and any separately configured shutdown-save service. Preserve legacy snapshots and archives. |
| Chrome | Configure every managed profile to start without replaying the previous session. Verify the companion's installed and running version and profile identity. Scoped cold launches use the companion and a no-startup-window launch. |
| VS Code or VSCodium | Install the companion for the actual product and profile. The application-scoped user setting `window.restoreWindows` must explicitly be `none` for a verified scoped cold launch. Preserve native Hot Exit data. Save unsaved work before parking. |
| Kitty | Preserve layouts and logout snapshots. Disable the automatic Kitty restore prepare/place services and any launcher or autostart that opens a saved Kitty desktop. The native dashboard adapter checkpoints verified Agent Deck profile/group scope. Parking attempts native closure; verified exclusive scopes can escalate if necessary. Uncapturable windows retain the previous recovery recipe. A Kitty window that runs only idle shells, such as one reopened from a logout snapshot, is an ordinary terminal: it is never saved, restored or closed and blocks no dashboard. |
| tmux | Disable automatic Resurrect/Continuum restore and save hooks that own the same structure. Preserve their snapshots and existing server/panes. One provider owns structural restoration, with arbitrary command replay disabled. |
| Agent Deck | Retain the registry and conversation identities. Existing native conversations can be resumed manually by exact identity, without startup replay or a new agent turn. |
| Other launchers | Disable any application or desktop autostart that would recreate parked windows. Services and applications outside lifecycle ownership remain independent. |

Changing a browser startup preference preserves its native profile data. Review
managed policies and companion behavior so an unfiltered alternative launcher
cannot recreate a parked window. For the editor, use the product's normal
settings and companion. Credentials, native application backups and profile
data stay in their original locations.

The controller checks specifically known competing wsctl and Kitty units and
AWSM routes before making lifecycle changes. At login it waits up to 20 seconds
for a check that the Shell cannot answer yet, such as its extension list; a
competing owner still refuses at once. This check cannot discover every
third-party autostart, custom launcher or forced application policy. Inspect
user and system XDG autostart directories and local shell/tmux configuration,
including profile-specific startup scripts. Activate only after the full
ownership agreement is satisfied.

## Stage without changing the installed desktop

After integration, use the parent Desktop Workspace repository's verified
component revisions and its `make check`, `make integration` and `make stage`
route. See [deployment](../deployment.md) for immutable release staging,
verification and next-login activation. The release manifest already inventories
the Python source and `systemd/*` files and installs unit files under the user's
systemd configuration directory. Installing files alone does not enable services.

A staging-only example from the integrated parent checkout uses disposable
locations:

```sh
umask 077
fixture=$(mktemp -d)
for directory in home data config state runtime cache; do
    mkdir -p "$fixture/$directory"
done
chmod 0700 "$fixture/runtime"
env HOME="$fixture/home" \
    XDG_DATA_HOME="$fixture/data" XDG_CONFIG_HOME="$fixture/config" \
    XDG_STATE_HOME="$fixture/state" XDG_RUNTIME_DIR="$fixture/runtime" \
    XDG_CACHE_HOME="$fixture/cache" \
    workspace-state/scripts/desktop-release \
    --manifest workspace-state/config/desktop-release.toml \
    --source-root . stage
```

Staging does not switch the installed release pointer or enable services.
For a filesystem-install proof, `tests/test_lifecycle_services.py` exercises
the production workspace-state component manifest and installs it into
disposable locations, verifying the unit bindings and absence of enablement
links. The test also verifies ordering in an isolated systemd unit search path.

Later real installation requires authorization and the established release
schedule mechanism. Keep lifecycle mode disabled for the installation login.
Verify the installed files before preparing a separate lifecycle activation at
a subsequent graphical login.

## Preserve the migration input

Migration accepts legacy checkpoints and archives without replacing them. Use
a private copy of the source to make the dry run and subsequent import
reproducible, especially when an old periodic save is still possible. Take the
copy from a consistent checkpoint with an old save completed in the authorized
maintenance window.

The default legacy root is `$XDG_DATA_HOME/workspace-state` (normally
`~/.local/share/workspace-state`). The relevant files are
`snapshots/current.json`, the last-good and history files under `recovery/`, and
archives and workspace order under `workspaces/`.

Preserve the paths and private permissions. A backup into a private directory
on the same machine can be made as follows:

```sh
umask 077
legacy_root=${XDG_DATA_HOME:-$HOME/.local/share}/workspace-state
backup_root=${XDG_STATE_HOME:-$HOME/.local/state}/workspace-state/lifecycle-migration
install -d -m 0700 "$backup_root"
backup=$(mktemp -d "$backup_root/backup.XXXXXX")
chmod 0700 "$backup"
mkdir -m 0700 "$backup/legacy"
for component in snapshots recovery workspaces; do
    if [ -d "$legacy_root/$component" ]; then
        cp -a -- "$legacy_root/$component" "$backup/legacy/"
    fi
done
```

Record content digests and the exact input directory used for both migration
commands. These files may contain private file names, URLs and conversation
identities. Retain them privately outside Git and public release archives.

Before an authorized cutover, record the previous release revision, user unit
enablement/mask status, enabled Shell extensions, relevant startup launcher
configuration, static workspace IDs/names/order and native restore preferences
of each managed browser/editor profile. Record Kitty and tmux startup and save
configuration, including the exact commands or services responsible for
recreating the desktop. Preserve the original settings for rollback. Keep
logins, credentials, cookies, conversation contents and unrelated application
profiles outside the migration artifact.

## Configure and inspect migration while disabled

Create the private `workspace-state/lifecycle.toml` under
`$XDG_CONFIG_HOME` (normally `~/.config`). If the existing static slots are
named Writing and Study, for example:

```toml
version = 1
enabled = false

[workspaces.writing]
name = "Writing"
background_cpu_weight = 20
active_cpu_weight = 100

[workspaces.study]
name = "Study"
background_cpu_weight = 20
active_cpu_weight = 100

[profiles.writing]
writing = "active"
study = "parked"
```

Use unique stable configured IDs and the exact existing name of every managed
slot. A profile must specify a desired state for every configured ID.
A GNOME index is a runtime observation. The default configuration manages no
arbitrary commands and has no approved generic stateless close operations.
`close_safe_apps` selects the normal provider-specific checkpoint and close path.
Explicit parking can close exact windows even with incomplete recovery evidence.
A verified dedicated application scope is eligible for SIGKILL when normal
closure fails; unsaved changes may be lost.
Runtime-owned applications need explicit arguments and a known
ownership contract. Shared apps remain shared even when their windows are on
one workspace.

With the candidate installed and the mode still disabled:

```sh
wsctl lifecycle migrate --source "$backup/legacy"
```

The migration plan classifies valid recipes by stable configured name/ID,
respects parked archives over stale global recipes, and flags ambiguous,
incomplete and orphaned items. Review the plan before applying. A valid older
archive may describe a partially closed workspace rather than the current live
desktop. Retain its missing items. A corrupt pending reference or an ambiguous
shared resource must result in explicit attention or quarantine.

Only after reviewing the same immutable input and obtaining authorization:

```sh
wsctl lifecycle migrate --source "$backup/legacy" --apply
```

The new state is under `$XDG_DATA_HOME/workspace-state/lifecycle/` (normally
`~/.local/share/workspace-state/lifecycle/`). Its per-workspace recipes and
private migration manifest are separate from the legacy sources. An interrupted
import or ambiguous migration needs resolution before enabling automatic
restoration. Review every imported workspace, its desired state, recipe and
outstanding items. A missing or unverified recipe must not start applications
by default.

For independently initialized live checkpoints, refresh the captured state
before the owner handoff while lifecycle mode is still disabled.

```sh
wsctl lifecycle checkpoint --prepare
```

Review every workspace outcome. The preparation uses the ordinary complete
capture and preserves earlier recipes if any saved window is missing. After
verifying an intentional close, restrict acceptance to that workspace.

```sh
wsctl lifecycle checkpoint --prepare --workspace writing --accept-closed
```

The accepted preparation pins the previous verified checkpoint for recovery.
It can run only on existing initialized records in disabled mode and uses the
normal capture locks. It neither initiates restoration nor changes ownership.

## Authorized next-login activation

Perform the owner handoff between graphical sessions, after the user's work
has been saved and the previous session's services have finished. The following
procedure is for a later authorized change.

1. Install and verify the candidate release, retaining the previous immutable
   release and configuration. Keep `enabled = false` until migration is
   accepted and competing routes are disabled. Verify that the native visible slot
   order agrees with the configuration for compact mode. If Activity Workspaces
   is present, verify its running managed mode. Independent external windows
   can be recorded with `external_app_ids`; parking waits until they are moved
   or closed independently, or until an explicitly configured owner shutdown
   helper confirms their resource stopped and the exact viewer is gone.
2. Disable only observed old restore owners and their automatic enablement
   links, including `wsctl-gnome-session.service`,
   `wsctl-checkpoint.timer`, `wsctl-login-finalize.service`,
   `wsctl-shutdown-save.service` if present, `wsctl-tmux-shutdown.service`,
   `kitty-restore-prepare.service` and `kitty-restore-place.service` if
   present, and the AWSM routes above. Leave live old coordinators and tmux
   processes intact until their session ends. Follow each application's
   procedure for disabling independent native replay.

   For immutable Desktop Workspace installs, keep every canonical package-owned
   unit symlink recorded in `desktop-releases/installation.json`. On systemd 255,
   `systemctl --user disable` can remove both the enablement link and the linked
   unit file itself. Future installation verifies the canonical binding and will
   refuse a missing file. Remove only enablement symlinks under
   `*.target.wants/` or `*.target.requires/` that match the old restore units,
   then reload the user manager. If a prior disable removed a canonical link,
   restore its exact target using the verified installation receipt before
   scheduling another release. A canonical link with `UnitFileState=linked`
   and `ActiveState=inactive` is compatible with the ownership check.

   This was verified on a disposable real Ubuntu guest: a removed linked unit
   caused activation to fail closed, restoring the exact recorded links and
   repeating the scheduled login installed the candidate successfully.
3. Inspect `wsctl lifecycle doctor`, the GNOME WinCtl slot inventory, saved
   recipes, exact owner configuration and installed unit fragments. Confirm
   that previous restore routes will remain inactive at the new login.
   Resolve any conflict or unknown owner before activation.
4. Set `enabled = true` in the reviewed configuration, then enable only the
   lifecycle restore service for the next graphical session:

   ```sh
   systemctl --user enable wsctl-lifecycle-restore.service
   ```

   For an immutable release installation, check that the generated enablement
   link resolves through the canonical user unit rather than a specific old
   release. If it points to that release's unit file, replace only the verified
   enablement link with a relative `../wsctl-lifecycle-restore.service` link
   under `graphical-session.target.wants/` and reload the user manager. This
   keeps activation valid when older immutable releases are pruned. The
   canonical unit binding must continue to point through `current`.

   The unit is installed by the release. Its wants start the checkpoint timer
   and the checkpoint-only GNOME session client when the next graphical session
   starts.
5. At the next graphical login, inspect the ownership check and actual startup
   with `wsctl lifecycle list`, `wsctl lifecycle doctor`, user unit state and
   the journal. Confirm active, background, parked and partial workspace states.
   Compare the actual native application inventory and monitor placement to
   the saved intent. An enabled unit or installed release alone cannot
   establish restoration.

| Unit | Role |
| --- | --- |
| `wsctl-lifecycle-restore.service` | One reconciliation after the graphical Wayland session has started. Only this unit has an enablement target. |
| `wsctl-lifecycle-checkpoint.timer` | First checkpoint after two minutes, then every five minutes after the preceding run completes. |
| `wsctl-lifecycle-checkpoint.service` | Bounded `wsctl lifecycle checkpoint --auto`, private file modes and reduced CPU priority. |
| `wsctl-lifecycle-shutdown.service` | GNOME/logind client registers before startup reconciliation and signals readiness, one bounded `wsctl lifecycle checkpoint --auto --final` at session end. |

The services have a read-only execution condition. Disabled or conflicted
mode prevents their work. The timer ends with the graphical session. If the
restore service remains enabled while the mode is disabled, its timer may
reach the condition, but it does not perform capture.

The shutdown client holds the legacy coordinator's process-held lock.
It registers for GNOME end-session and logind shutdown signals and delegates
the final save to the existing bounded process-group handling. Its budget is
at most 20 seconds, adjusted to logind's delay window. A timeout terminates
the checkpoint's worker group and releases the delay inhibitor. GNOME receives
an affirmative end-session response. A workspace transition or login restore
still running at that moment stops at its next effect, and the final save
waits up to 12 seconds of its budget for it. The periodic checkpoint provides
the baseline when final save is skipped, incomplete or timed out. The shutdown
client does not park a workspace, close apps or start login restoration.

After login, explicit operations such as `wsctl lifecycle set study parked`,
`wsctl lifecycle set study active` and `wsctl lifecycle profile writing` apply
the recorded transitions. Actual resource observations and phase evidence
determine completion. Shared runtime processes, unsupported applications,
unresolved native state and missing displays can leave a partial result.
Preserve recipes and resolve these conditions before declaring completion.

## Rollback

Rollback is a planned owner change. Before scheduling it, save current work
and make a verified private copy of the lifecycle data, including pending
recipes and migration/transition receipts. The legacy checkpoint and new
lifecycle checkpoints are independent. The new manager does not write
updates back to the old global snapshot. A rollback must account for work
changed since migration, including parked workspaces with no running windows.
Older lifecycle releases may not recognize pinned recovery checkpoints when
pruning history. Keep the complete private backup when downgrading.

Identify the previous configuration and verified release revision. At an
authorized offline graphical-session boundary, disable the new restore
service:

```sh
systemctl --user disable wsctl-lifecycle-restore.service
```

Set lifecycle mode back to `enabled = false`. Verify that the previous
graphical session and the lifecycle shutdown client/timer have ended.
Re-enable only the exact previous owner routes and application preferences
recorded before migration. If a release rollback is required, schedule the
verified previous immutable revision through the established deployment
procedure. Retain both the old checkpoint archives and the new lifecycle
directory. There is no automatic reverse migration of the new per-workspace
work into the old canonical recipe. Explicitly recover affected recipes before
allowing an unfiltered legacy startup.

Before activating the previous route, verify that the lifecycle login service
cannot run and that only the selected previous route will restore
applications. Restore native configuration from its private backup. If an old
snapshot would recreate deliberately parked workspaces or duplicate live
work, leave automatic restore disabled until the saved inputs have been
reconciled.

## Acceptance evidence

Migration and rollback acceptance requires a disposable graphical environment
and temporary HOME/XDG roots, synthetic application data, a private tmux socket
and fixture versions of the native companions. Record the following evidence.

- Staged and installed unit inventory with matching loaded build IDs. Disabled,
  invalid or conflicted mode prevents work. The previously installed owner and
  its data are intact.
- Migration dry run and authorized apply with identical input digests,
  independent valid checkpoint recipes, preserved legacy source bytes and
  explicit quarantine/partial results for ambiguous or corrupt items.
- Genuine VM reboot or power-off with a different boot ID, real cold GNOME
  login and independently verified application content and placement. A
  profile with parked workspaces keeps their slots and archives available,
  without another owner replaying their windows.
- Intent before external effects, interrupted close/restore, per-item receipt
  recovery, independently preserved recipes and no duplicate confirmed
  window across retries. Verify actual owned-unit invocation identities,
  shared-process safety and resource measurements.
- One bounded final checkpoint, actual shutdown completion, recovery of the
  last verified checkpoint following timeout or incomplete save, and no
  user-manager stop timeout caused by the lifecycle client.
- Rollback owner handoff with only the chosen previous route active at the next
  graphical login and both sets of checkpoint data still accessible.

Source tests and isolated systemd verification establish the unit graph, guard,
final-save command and staging binding. A separate VM test is needed to
establish a complete reboot/rollback outcome on a particular machine. Record
its findings and any untested hardware, native product or ownership behavior.
