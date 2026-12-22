# Desktop releases

The opt-in Workspace Lifecycle Manager requires a separate [ownership handoff, migration and rollback procedure](lifecycle-manager/installation.md) after installation.

For pinned public components, use [Desktop Workspace](https://github.com/Sage-Cat/desktop-workspace).
Its `make stage` and `make install` first verify the submodule commits and clean
worktrees, then pass a public-component manifest to this installer. The standalone
commands below retain their existing sibling-checkout behavior.

`wsctl deployment` packages the current files in the sibling desktop repositories,
including uncommitted changes. It does not require commits, move a checkout, or
collect application profiles, logs, snapshots, `.git`, or `node_modules`.
`config/desktop-release.toml` is the explicit component/file/install inventory.
Optional components can use absolute source directories for maintained host code.

```
make install                    # stage and schedule one production release
wsctl deployment stage          # stage only; no installation change
wsctl deployment schedule r-<24 hexadecimal digits>
wsctl deployment doctor
wsctl deployment doctor --summary   # one line; exit 0 healthy, 1 warning, 2 error
```

Scheduling does not switch this session's installed helper paths. For existing
immutable installations that keeps the old release coherent. During the initial
migration, legacy source-linked helpers already see checkout edits; scheduling
cannot undo that exposure. Use a normal logout and login for this first
activation. Receipts and `shutdown-*` files left by earlier versions are ignored
and never promoted into authorization.

A private `pending-install.json` receipt binds the release, optional
host profile and installation roots. The immutable staged helper runs from
`wsctl-release-activate.service` before the next Shell/coordinator starts. Shell
and coordinator drop-ins use `Wants` plus ordering, so installer failure cannot
prevent graphical login. There is no `RemainAfterExit`: another login on the same
boot can apply a later schedule. Failure preserves the prior release, retains
retry diagnostics, and lets the desktop start. A live old Shell/coordinator causes
deferral; `activating` with `MainPID=0` is permitted before startup. A live-desktop
deferral emits `state: waiting` and `deferred: true` with a clean exit, so the
activation unit does not fail; the scheduled release remains pending and is not
installed by that invocation.

After publishing a release, the helper performs a bounded user-manager
`daemon-reload` before marking the receipt applied. A reload failure is reported
as `installed-pending-reload`; its retry only reloads definitions and preserves the
previous rollback release. Doctor distinguishes scheduled, installed and running
builds. Schedule the doctor-reported previous revision to roll back safely at the
next login. Immediate CLI `install`/`rollback` reject a live desktop/coordinator;
the Python filesystem APIs remain available for explicitly isolated/offline roots.

Production `make install` requires the default `PREFIX`; a nondefault prefix is
rejected before any writes. `make install-dev` is the explicit legacy source-link
and host-activation workflow. Component-specific legacy Make targets remain
explicit development/host helpers, not part of the production release switch.

The source-checkout entry point is `scripts/desktop-release`; it accepts the same
subcommands without the `deployment` prefix. `--manifest PATH` and `--source-root
PATH` precede the subcommand. Staging checks the source twice and rejects a mixed
generation. It records each component's Git HEAD, actual file digests, executable
bits, minimum protocol/capabilities, and import-time build stamp. A dirty checkout
therefore produces a different release even when HEAD did not change.

Releases live at `$XDG_DATA_HOME/workspace-state/desktop-releases/r-…` (default
`~/.local/share`). They are sealed read-only and checked against their file
inventory before installation. `current` and `previous` are atomic symlinks.
Normal executable/extension links resolve through `current`. Chrome uses a real
stable unpacked directory containing per-file release links, so its registered
path survives a release switch. An existing directory symlink is backed up without
moving or modifying its source checkout. The final pointer
switch publishes the packaged components together. No source checkout is needed
for installed execution. Original owned paths are retained in a transaction
backup directory, with the path mapping in `installation.json`. A user replacement
of a previously managed link stops installation rather than overwriting it.
Exceptions roll back changed paths and both release pointers.
A pre-existing user-owned read-only directory is moved to its backup with
its original permissions. If installation fails after restoring an original
read-only directory, the failed transaction's copy is retained in the
private backup directory while the previous binding is restored.

The filesystem installer only updates owned user files and links. Scheduling and
pre-login application reload systemd unit definitions, without enabling or starting
services. No step runs gsettings, the cleaner, application commands, Shell Eval,
extension reloads, or session restarts. Existing processes keep their loaded build until explicitly
reloaded or the next login. Chrome can retain a cached extension service worker even
after browser restart; changing its unpacked manifest version does not establish
that the installed code is running. If Chrome registered the checkout directory, use
**Load unpacked** to re-register the companion at
`~/.local/share/workspace-state/chrome-extension` (or its XDG equivalent) with
the unchanged manifest key/extension ID, and verify its profile mapping. Merely
reloading the old checkout registration cannot activate a staged release. Doctor
reports this exact registration mismatch. Preferences are never edited automatically.

The companion advertises `exact_url_pending` separately from exact URL restoration.
A cached older worker without this capability is rejected before restore mutations,
so an absent pending flag cannot turn an ongoing saved navigation into a terminal
failure. New companions also support `installed_build_activation`: native-host hello
reports the managed directory's `build-info.json` revision, separately from its own
loaded revision. A mismatched companion attempts one extension reload per installed
revision, with its attempt recorded in local storage to survive reload. It preserves
all active mutations, restore ownership records and identification tabs by deferring
activation whenever any exist; its `activation_pending` ping flag remains true and
new mutations are refused. It does not close browser windows or tabs. Doctor must
still observe the installed revision and required capabilities before activation is
considered complete.

Startup places Chrome's own restored windows and never creates, closes or
navigates one. A window that cannot be paired with a saved window fails only its
own item; `wsctl browser reopen` is the explicit way to open a missing regular
window, and a grouped window is never reopened automatically. Companion 0.7.0 no
longer has `repair_restored_tabs`, `inspect_original_window`,
`recover_original_window` and `close_restored_window`. An older companion keeps
working with this CLI, which does not call them; reload it to drop them.

Each staged release generates a self-contained worker named with the release
revision, embeds the build identity in those same bytes, and changes the packaged
manifest's worker URL and numeric version. The source manifest keeps its semantic
version; packaged `version_name` includes it and the release revision. Chrome
has a fresh worker entrypoint on the next browser start, including migration
from legacy workers which cannot perform the activation handshake. A manifest version
bump alone, or reloading unchanged URLs through per-file symlinks, can retain stale
worker bytes; the distinct URL, version and inline identity are all required.

Chrome can also retain its previous worker registration across a browser restart.
The managed unpacked directory retains up to 64 historical worker URLs as links
to the current sealed worker. Installation and rollback update these links along
with the other managed bindings; the sealed release and its verified inventory
remain unchanged. The most recently installed and registered worker URLs take
priority. For an older missing URL, the installer can recover its alias when
Chrome's registered version and cached manifest identify the same exact generated
filename, or when the version matches one unique verified retained release. It
reads profile registration metadata without editing it and preserves
unowned files and links. A registration whose old URL cannot be recovered during
migration (for example, its metadata contains only a truncated build version)
may still require one manual reload. Doctor reports a stale registered version
and the recovery action separately from the connected worker's runtime identity.

Keep developer mode enabled for the unpacked companion. If doctor still reports
old code or activation is deferred, use **Reload** in `chrome://extensions` only
when restoration is idle. [Chrome storage lifecycle](https://developer.chrome.com/docs/extensions/reference/api/storage)
explains why extension reload clears session ownership and the reload guard uses
local storage. Installation itself never reloads a live extension.

VS Code's unpacked companion lives in its normal
extension directory; profiles which have disabled that companion still require
explicit enablement in VS Code. Native messaging points at the stable installed
host. Doctor reports unknown or old runtime identity rather than calling these
processes updated.

`install … --host-integration` opts into the maintained LG edge extension and
KMS recovery script/service/90 drop-in. It does not edit
`50-nvidia-kms-compat.conf`, GPU settings, or arm a recovery trial. The cleaner is
staged for provenance only and has no default install mappings. GC-profiled code
can be installed, but neither its service nor cleanup profiles are enabled.
Existing unrelated configuration remains untouched.

## Installation receipt and retention

`installation.json` is the installation receipt. It names the installed
revision, `applied_at` (UTC, set when the next-login helper finished or when a
direct `install` returned) and the `boot_id` of that boot. Doctor reports it as
`receipt` and compares it with the `current` pointer and each component's
running build, so the installed, the active and the running release can be told
apart.

After a successful apply or direct install the installer deletes old staged
releases. It always keeps `current`, `previous`, a release that is still
scheduled, every release an installed binding points into, the release of every
running component, and the three newest. If the running builds or the
installation state cannot be read, nothing is deleted. Only real
`r-<24 hexadecimal digits>` directories are removed; `backups/` is never
touched and keeps growing, because installed originals refer to it. Doctor
shows `stored_releases` and `backup_directories`.

`doctor --summary` prints one line: `ok`, `warning` or `error`, the current
release, when it was applied and how many releases are stored, then the
reasons. Warnings: nothing installed, an installation or release still waiting
for the next login, a component that runs an older build, mixed running
builds, an unreadable source. Errors: a damaged installed release, changed
installed paths, unreadable diagnostics, an incompatible running component, an
invalid `host.toml`. Without `--summary` the JSON report is unchanged and the
exit code is 0.

## Private host configuration

Drive units, their mountpoints and the shutdown unmount are specific to one
machine and are not in this repository. They live in
`${XDG_CONFIG_HOME:-~/.config}/workspace-state/host.toml`, outside Git:

```toml
[[drives]]
stage = "drive-a"                       # HUD stage id: lower case, digits, dashes
label = "Drive A"                       # text shown in the HUD
unit = "example-drive-a.service"        # user service that mounts it
mountpoint = "/home/user/Drives/drive-a"
# start = false                         # gate on it, but never start it at login
```

- No file: no drives. The login has no drive or warm-up stage, no drop-ins are
  installed, `cloud-drives-warmup` exits 0, and nothing reports an error.
- An invalid file (syntax, unknown key, duplicate or invalid value): no drives,
  one failed "Cloud drive configuration" stage with the exact reason, and an
  error in doctor. It never stops the login.
- The file feeds the login finalizer, the file-manager and VS Code mount gates,
  the Codex directory check and `bin/cloud-drives-warmup`. The directories that
  contain the configured mountpoints are treated as storage roots; a path below
  one of them that no drive covers is refused as unmanaged.
- `make install-session` writes `50-workspace-restore.conf` (the restore gate)
  and `60-shutdown-unmount.conf` (from `systemd/drive-shutdown.conf.in`) for each
  started drive through `python3 -m workspace_state.host_config install-dropins`.
  `make uninstall` removes drop-ins with those two file names from every unit
  directory, with or without `host.toml`.
- `schedule`, `install` and therefore the next-login apply step refuse to run
  while `*.service.d/50-workspace-restore.conf` or
  `*.service.d/60-shutdown-unmount.conf` exist under `~/.config/systemd/user`
  and `host.toml` does not. The message lists the drop-ins. Create `host.toml`
  with one `[[drives]]` table for each of those units, or remove the drop-ins.

Public identifiers are kept deliberately: the `org.sagecat.*` D-Bus and
native-host names, the `*@sagecat.local` extension UUIDs, the VS Code publisher
and the `Sage-Cat` GitHub owner are a public handle and protocol identity, not
private data.

The alerts inventory is created only if absent. Its migration updates only the
known first-party `input-source-popup-guard` v1 UUID and its exact built-in
`~/.local/share/gnome-shell/extensions/input-source-popup-guard@sagecat.local`
source path to v2, including entries whose UUID was already migrated. Custom
source paths, comments, fields and other entries are preserved. When the
inventory already lists first-party `wsctl-*` units but not
`wsctl-checkpoint.service`, the migration appends the `workspace-checkpoint`
source (the original is kept as `….before-checkpoint-source`). Explicit
migration is idempotent:

```
wsctl deployment migrate-inventory --path ~/.config/workspace-state/alerts.d/owned-systems.toml
```

`dev-link` is a separate, explicit mutable-checkout mode. It uses the same owned
path backups but links source directories, and doctor does not claim an immutable
installed build for it. Return to an ordinary release with `install REVISION`.

Doctor is read-only. It compares source, staged/installed, and loaded runtime
identity, capabilities and protocol separately; checks managed link drift; and
reports current operation identity and checkpoint schema from the data directory.
Runtime probes have an eight-second shared budget and at most two seconds per
component, including all companion endpoints. GNOME probes call only
each component's scoped `GetState`. Chrome/VS Code use their existing read-only
metadata RPCs, and Nemo exposes its scoped `GetState`. Runtime fingerprints are
loaded once with each module. An installed pointer or manifest is never evidence
that a running process loaded that build. `wsctl deployment fingerprint` and
Python `deployment.build_fingerprint()` expose the calling Python process's loaded
build. This is separate from the running coordinator: it publishes a private
receipt at registration, and doctor trusts it only while boot ID, PID and process
start tick all still match. Missing or legacy coordinator receipts mean unknown.

Public Python API: `stage(manifest_path, source_root, locations)`,
`install(revision, locations, profiles=(), development=False, activation='pending')`,
`prune_releases(locations, keep=3, runtime_reader=…)`, `summarize(report)`, `rollback(locations)`,
`schedule(revision, locations, profiles=(), reload_manager=False)`,
`apply_pending(locations, blocker_reader=…, reload_manager=False)`,
`doctor(manifest_path, source_root, locations, runtime_reader=…)`,
`migrate_inventory(path)`, `build_fingerprint()`, and `add_parser(subparsers)`.
`record_coordinator_build(login_key)` publishes that coordinator receipt.
`Locations` allows isolated tests/alternate user roots. Python 3.11 or newer is
checked before staging imports and by legacy Makefile install prerequisites. Installation is serialized
with a filesystem lock; staging and rollback never activate runtime components.

The CLI sets `reload_manager=True` for scheduling/application; API defaults keep
isolated tests free of host calls. Runtime observer test seams accept fake readers.
Chrome ping reports queued/running mutations and identification markers; capture
refuses either.

## Installation status versus running code

`wsctl deployment doctor` reports `installation_activation` separately from
`installation_activation_recorded`. An applied next-login receipt counts only
when its revision, roots, profiles, current pointer and installed bindings match.
An older successful installation may still have recorded `pending` metadata;
the normal activation path repairs that receipt idempotently.

This does not prove that an existing process loaded the new code. Check the
coordinator and companion running revisions independently, including browser
activation-pending state. A scheduled release is not an active release, and
an applied installation is not permission to restart current applications.

Existing exact `/dev/null` masks of recorded canonical user systemd units are
preserved during installation and rollback. Doctor reports them separately from
modified installed paths; the receipt records the intended canonical unit link
for later manual recovery. An unrecorded mask or other changed binding still
requires review before installation.

A VSCodium diagnostic ignores only disappeared or connection-refused socket
endpoints from earlier editor processes. It still requires a live companion
response and reports other diagnostic failures and mixed running builds.
