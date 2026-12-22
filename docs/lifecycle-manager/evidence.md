# Technical feasibility evidence

Systemd resource control documentation states that CPU weights divide CPU time relative to siblings in a slice, requires unified cgroup controllers, and can be affected by ancestor delegation. See [systemd.resource-control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html). Transient services/scopes and their slice assignment are described in [systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html). Kernel [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html) documents controller delegation, `cgroup.events` population and accounting files. A successful [Gio.AppInfo launch](https://docs.gtk.org/gio/method.AppInfo.launch.html) does not establish that the intended application actually started.

Disposable local feasibility probe on Ubuntu 24.04 systemd 255 (one unique unit and a dedicated slice, a naturally expiring `sleep 4` process; only the empty test slice subsequently removed): user manager reported CPUWeight=35 and IOWeight=35; kernel cgroup contained `cpu.weight=35`, `cgroup.events` populated=1 and `memory.current=524288`. The I/O controller files `io.weight` and `io.stat` were absent despite the systemd property value. After the process naturally ended systemd reported inactive and its cgroup disappeared. These observations establish CPU weight and memory accounting, not throughput, latency, actual GPU/VRAM, or I/O enforcement on arbitrary hosts. Check effective cgroup files / controller availability and publish unsupported when unavailable.

The existing isolated headless GNOME 46 test uses private HOME, session bus, tmux socket, test-only extension, and three virtual monitors. Baseline source tests passed with umask 022; a test initially failed under inherited umask 077 because a requested 0755 fixture directory became 0700. Native legacy Off/On integration verified archive capture, exact-close refusal for stale epoch, restore suppression, checkpoint preservation, neighbor placement preservation and terminal client reattachment. It establishes baseline legacy behavior; the newer lifecycle cases below cover permanent slots and recovery.

Use the code, not the existence of a setting, to establish ownership. No arbitrary process termination, real desktop shutdown or live application migration is required for source testing.

The new runtime adapter was also exercised against a unique real user service running an explicitly stateless synthetic process (`sleep`), separately from the desktop. The adapter verified the launch invocation, observed a populated cgroup with 258048 bytes of accounted memory, verified both background and active CPU weights, reported I/O unsupported, and gracefully stopped the fixture. The service cgroup disappeared and was observed unpopulated. The empty synthetic slice was removed. This demonstrates measured resource release for an owned process only. GPU/VRAM and shared process attribution remain unverified.

The extended native GNOME fixture also verified the lifecycle's permanent slot list through Parked, explicit repark, checkpoint and fresh login-worker invocation, restored Calculator window/monitor/state with the same unrelated window and tmux pane process, and verified Background→Active without duplicate launch. The fixture uses an isolated mock systemd launch bridge; actual resource control evidence comes from the separate disposable service above.

## Integrated validation and current limits

- The private headless GNOME switch suite passed 12 cases, including two
  intentional process interruptions immediately after close and restore,
  a repeated checkpoint and park, and exact-once reconciliation. The placement
  suite passed six cases. The Login HUD suite passed 22 cases, with a gated
  asynchronous profile command and a measured D-Bus response during the wait.
- The extended switch suite passed 13 cases with compact mode. It verified
  physical removal and reinsertion of the middle GNOME slot, preserved the
  neighboring window identities and tmux pane, and restored Calculator on
  its saved monitor without duplication. Eleven isolated compact-controller
  tests cover retry, missing slots, login recovery and disjoint profiles.
- The native adapter fixture passed three cases on three virtual displays.
  Actual VSCodium refused dirty work, cold-restored a saved project and text
  editor, and verified placement. Actual Kitty with a synthetic Agent Deck
  native fixture required manual close, then restored the exact dashboard
  without duplication. The launch bridge is test-local.
- A separate real QEMU/KVM Ubuntu 24.04 guest on a copy-on-write disk validated
  immutable candidate installation, a real guest power-off with QMP SHUTDOWN
  and EOF, a different boot ID, and native graphical login restoration.
  The active fixture window returned maximized on its intended physical output;
  the parked fixture had neither window nor populated managed cgroup; the
  background fixture received a new running invocation and verified CPU weight.
  Two park/activate cycles preserved all nine slots and the unrelated native
  window identity. A genuine GNOME logout and new login on the same boot also
  restored the active window and retained the background invocation. The final
  checkpoint recorded a successful 0.7-second capture before cold boot.

Additional final candidate validation:

- The integrated parent checks passed 2,234 Workspace State Python tests,
  browser/editor protocol tests, 91 Login HUD tests and the other pinned
  component suites. Private GNOME placement (6), switch (12), startup HUD (17),
  extended HUD (22) and VSCodium/Kitty adapters (3) all passed.
- A real Chrome companion test passed two complete park/activate cycles with
  three synthetic tabs, tab/group and pinned state, native RecentlyClosed claim
  consumption, exact placement and a shared same-process sibling unchanged.
  Subsequent explicit set/reconcile/login did not duplicate the window.
- Removing a logical monitor in the guest initially exposed shared EDID
  ambiguity. The corrected candidate refused activation while that output was
  absent, then restored one window on its original output after reconnection.
  Concurrent activation requests returned success and a busy refusal with one
  restored window. Exact synthetic GUI process termination and unexpected owned
  unit stop were both reconciled without duplication.
- The corrected candidate installed at an actual new graphical login. Its
  notify-ready checkpoint client was active before login reconciliation. A
  second real guest power-off/cold boot retained the three desired states and
  exact active placement; final checkpoint rc=0 in 0.6 seconds. The idle
  checkpoint client accounted for roughly 24.7 MB memory and 0.405 s cumulative
  CPU at the post-login sample. These are point measurements, not full workload
  benchmarks.
- Migration plan/apply/reapply on a private legacy-source copy preserved source
  checksums and fenced uncertain rows. Rollback by scheduling the original
  immutable release, disabling only lifecycle enablement, and performing a new
  graphical login verified the previous package and unchanged bytes of both
  lifecycle and legacy checkpoint trees. The fixture left legacy restore owners
  disabled for the rollback oracle, then powered off the disposable guest.

Shared Chrome/browser, editor and terminal server processes remain running when
needed by other workspaces. A closed window does not prove GPU or memory
release for a shared app. Web form and authentication state are application-owned;
URL/tab recipes cannot verify arbitrary site-local drafts. Browser and editor
profile startup policy must be verified before opting into lifecycle. Kitty
requires manual dashboard closure. Uncertain same-boot provider launches are
fenced until exact observation or a new login resolves them; a missing monitor
requires reconnection or explicitly verified placement. If a checkpoint only
contains a connector-level monitor intent, future connector changes require
explicit verification rather than guessing physical identity. A new external
restoration owner or a same-user systemd mutation racing an operation cannot be
atomically excluded by the compositor or manager APIs. The controller checks
known owners, exact invocation IDs, cgroup membership, and immediate before/after
evidence and leaves uncertain effects partial. GPU/VRAM and I/O throughput
attribution, arbitrary browser site contents, real agent conversations and
full-workload latency remain unverified.

During scoped Chrome restoration, the controller first tries a background-only
profile launch. If no companion connects and a complete native inventory and
process scan show that Chrome is absent, it may open one unique neutral blank
window to start the selected profile. The launch receipt, Chrome window and tab
IDs, GNOME window and process IDs, and compositor epoch bind the temporary
window. Only after a distinct saved window's content and placement are verified
does the companion remove the unchanged blank tab. The controller verifies its
native disappearance before the workspace's final inventory comparison.

A pre-launch refusal can be retried after correcting the companion connection.
An ambiguous launch, lost connection, changed blank or unconfirmed cleanup after
the visible launch leaves the operation failed. Inspect Chrome manually, close
only unwanted temporary blank windows and complete or verify the saved window
before reconciliation. If no exact saved-window claim or live match exists, a
new boot may be necessary to resolve the interrupted attempt; it is unsafe to
blindly retry a window creation in that session. The companion checks current
tab identity and content immediately before removal, but Chrome's APIs have no
atomic compare-and-close operation. Tests cover preconditions, changed identity,
interrupted restoration, replacement verification and the final strict native
inventory. Real cold Chrome startup with this fallback is still unverified.

Scoped lifecycle restoration can finish when an assembled Chrome tab reaches
the root of the same HTTP(S) origin after the saved non-root URL was requested.
The companion records the exact ordered native tab IDs in the claimed window
before its ready marker. The controller rechecks that claim and the tab,
group, active-tab, and placement evidence before accepting the restored window.
The original checkpoint is pinned before completing activation, even if a
later successful capture records the site's currently displayed root. The
workspace reports an advisory. A redirect that has already happened before
the native session's archived tabs can be verified, missing claim evidence,
changed tab identities, another path or origin, or a root with query or
fragment remains an explicit failure. Ordinary window matching and legacy
workspace restore retain their existing exact content checks.


Profile-switch regression coverage includes all nine ordered pairs of
individual states and all 25 ordered pairs of five compact profiles. The
controller tests verify logical states, slot order, retained native identities
and exact provider call counts with simulated compositor and application
effects. Separate native GNOME tests exercise actual application and
placement providers.

A transitional Wayland window can temporarily report a zero-sized frame.
Desktop-app restoration waits for valid geometry before claiming or placing
the window. A temporary second candidate interrupts placement verification;
persistent ambiguity leaves the restore incomplete. When a combined capture
fails, affected workspaces get a bounded scoped retry and the accepted
inventories are revalidated before their checkpoints are returned.

In an isolated signed-out Viber 29.7.0.15 fixture, both compositor close
and the application's tray Exit action left the window open. This originally
required a manual exit after the durable checkpoint. A subsequent Viber-only
implementation verified the four-member Viber Snap scope, sent SIGKILL,
observed the scope empty, and completed Research-to-Gaming while retaining all four
Research recipes and the five common native windows. The generalized parking
policy now attempts normal close before verified exclusive-scope escalation.
Its separate native fallback preserves previous recipes when provider capture
is incomplete. Shared or unverified scopes remain protected.

An isolated Discord 1.0.175 process could start without mapping its main
window while the network was unavailable. The registered native Discord
tray item's Open Discord action mapped the main window without creating
another process. The scoped provider can request this action once for a single
saved window after validating the unique same-user process, exact menu and
fresh complete window inventory. An ambiguous or uncertain action remains incomplete.

The real five-profile fixture matrix verified all 25 directed transitions
after any explicitly recorded recovery. Twenty transitions succeeded
automatically, one required manual offline Discord updater recovery and
four required manual Viber fixture exit. The latter operations were
performed only on verified signed-out guest fixtures after durable
checkpointing. All nine individual state transitions passed with actual
applications and two dedicated runtime units; CPU priorities and empty
parked cgroups were verified, while I/O priority was unsupported.

A subsequent installation with the Discord adapter restored the entire Research
profile automatically, including six incoming windows and nine unchanged
common windows. The return through Personal, Development, Gaming and Work preserved
all 24 recipes. The Research departure still required a manual Viber test-fixture
exit. Gaming exposed just two native workspace slots and Work restored all
14 expected windows.

After a same-boot compositor restart, an interrupted activation can still
require explicit activation retry before parking if its original witnesses
belong to the previous epoch. This conservative recovery path preserves
the archive and avoids authorizing rollback without current absence evidence.

## Profile transition and editor recovery validation

- A disposable Ubuntu guest reproduced a folder editor's failed native resize.
  The editor had already opened on a different workspace, with its exact
  project and editor metadata intact. Retrying the same opening selected the
  recorded companion and native window. A bounded maximize and normal-frame
  cycle recovered the saved geometry without changing the other windows.
  Terminal placement status is now observed for the compositor's verification
  budget. Unresolved launches protect the affected workspace's checkpoint and
  forced parking journal.
- The final candidate passed 2,422 Python tests and both browser and editor
  protocol suites. The profile dialog passed 119 package tests and 31 isolated
  GNOME scenarios, including named membership, Custom controls, failed status
  refresh and the Overview dismissal barrier.
- The real disposable guest restored all 14 windows of the selected profile
  on a new graphical login. All 25 ordered pairs of five profiles and all
  nine ordered pairs of the three individual workspace states completed
  automatically on the same installed revision. Each edge checked the
  observed state and slot order, exact application content and display/frame
  placement, preservation of common window IDs and PIDs, and all 24 independent
  saved window recipes. Individual-state tests also checked populated owned
  units and the available kernel CPU weight.
- Two concurrent requests for the same profile resulted in one completed switch
  and one busy refusal. The selected workspace's two managed cgroups became
  absent, releasing approximately 138 MB of measured cgroup memory. The five
  retained native windows stayed unchanged. These fixture measurements do not
  attribute GPU or shared application memory to individual workspaces.
- The final guest's actual profile dialog was operated using its native pointer.
  Starting from Overview, opening Manage dismissed Overview before the
  operation. The selected five-workspace profile displayed precisely its
  members, including while Apply was running, without Custom controls.
  The completed transition retained five existing windows, restored ten
  and verified all 24 archived recipes and nine desired states. The final
  workspace list had the expected five native slots and no pending operation.
