# Integration tests

Run from the workspace-state checkout. Headless tests use temporary state and a
separate GNOME session. Complete power-off tests belong only in the explicitly
guarded disposable VM.

| Check | Command |
| --- | --- |
| Regression suite and companion protocols | `make check` |
| Lifecycle processes | `PYTHONPATH=src python3 -m unittest discover -s tests -p test_lifecycle_integration.py -v` |
| Native placement | `python3 tests/integration/run_headless.py --run --output /tmp/window-test` |
| Native workspace switch and checkpoint | `python3 tests/integration/run_headless.py --run --workspace-switch --output /tmp/workspace-switch-test` |
| Installed application companions | `python3 tests/integration/run_headless.py --run --companions --output /tmp/companion-test` |
| Native lifecycle Chrome with shared-profile isolation | `python3 tests/integration/run_headless.py --run --lifecycle-chrome --output /tmp/chrome-lifecycle-test` |
| Native lifecycle editors and Kitty dashboards | `python3 tests/integration/run_headless.py --run --lifecycle-adapters --output "$HOME/local-test-evidence/native-adapters"` |
| Real HUD startup behavior in isolated GNOME | `python3 tests/integration/run_hud_headless.py --run --output /tmp/hud-test` |

The native Chrome lifecycle check uses a disposable profile and the real companion
through a private DevTools pipe and native messaging host. Two windows with
identical synthetic tabs share the browser process. Two complete park/activate
cycles verify native recently closed session markers, pinned and grouped tabs,
monitor placement, parked login/checkpoint fences, claim cleanup, duplicate
prevention and preservation of the sibling window. The private GNOME fixture
bridges the systemd session-readiness query and rejects unrelated graphical
launches.

The native lifecycle adapter check uses private HOME, XDG directories, D-Bus,
tmux socket directory and GNOME session. VSCodium opens only a synthetic
project with a disposable companion and tests dirty-state refusal, clean
closure, cold restoration and monitor placement. Kitty runs a synthetic native
dashboard that has no conversation or task execution capability. The test
checks the manual-close fence, restoration and duplicate prevention. It uses
a private process launcher for the systemd launch boundary. Provide the
installed Kitty binary via `--kitty-executable` if it is absent from PATH.
The output directory must be outside `/tmp` so the synthetic editor project
exercises the ordinary nonvolatile-project capture policy. No reboot or live
application profile is involved.

The Chrome case of `--companions` ends with a cold start: it stops the
disposable Chrome, replaces the release directory with a copy of the same
extension and launches Chrome with the production background arguments, or with
a visible blank window if it exits with code 0 (recorded as
`background_exit_code`; any other code fails the case). The companion must
connect within 30 seconds from its registered worker version. To check a staged
release, set `WSCTL_COMPANION_CANDIDATE` to its
`components/workspace-state/chrome-extension` directory; its bytes are used
without restamping and the in-place upgrade step is skipped. A skipped Chrome
case is not a pass.

Limits: Google Chrome allows automated loading of an unpacked extension only
through CDP `Extensions.loadUnpacked`, so registration differs from a host
install. A release that changes the worker URL is not tested, and a pass is not
evidence about a real host. A pass with `cold_start` set to
`visible_blank_window` does not prove the background path.

See [Testing](../../docs/testing.md) for prerequisites, isolation, exact checks,
evidence requirements, and the recorded validation results.

## Real lifecycle profile and Manage suite

Use an already provisioned, running disposable Ubuntu GNOME VM with immutable
Workspace State and Login HUD revisions and a diverse synthetic fixture. The
suite drives real applications in that guest using SSH and QMP. It verifies the
configured saved recipe inventory, native application content and placement,
retained window identities, compact slots, desired/observed state, profile
confirmation, and managed process population. No live user browser accounts,
agent conversations, or documents are required.

Create a private JSON configuration (keep it outside tracked source). Relative
paths are resolved relative to that configuration file.

```json
{
  "ssh_config": "ssh_config",
  "guest": "test-ubuntu",
  "expect_hostname": "test-ubuntu",
  "expect_user": "tester",
  "expected_inventory": "fixture-inventory.json",
  "expected_release": "r-000000000000000000000000",
  "qmp_socket": "/run/user/1000/test-vm/qmp.sock",
  "qmp_name": "test-vm",
  "all_direct_workspaces": true,
  "drift": {
    "workspace": "common",
    "fixture_directory": ".local/state/synthetic-fixtures/nemo",
    "target_profile": "secondary"
  },
  "relogin": true,
  "autologin": true
}
```

The SSH alias, hostname, user, release revision, and QMP socket must refer to
the same disposable VM. The expected fixture file enumerates exact workspace
IDs, names, window recipe categories, desktop app IDs, session counts, managed
runtime IDs, complete named profile targets, and optionally exact monitor
connector identities and topology (including scale and primary monitor); it also specifies the
workspace used to exercise individual lifecycle states. Keep actual fixture
configuration, credentials and captured state out of Git. Supply the immutable
revision being tested independently of the observed revision. The test fails
before performing transitions if the fixture or revision does not match.

```sh
make integration-vm-lifecycle VM_LIFECYCLE_CONFIG=/path/to/suite-config.json \
    EVIDENCE_DIR=/path/to/new-private-evidence
```

This is an opt-in, unattended suite. It exercises the native GUI through QMP,
then every directed named-profile pair (including self-transitions) and all
nine directed lifecycle state pairs and one concurrent operation/refusal case.
With `all_direct_workspaces` enabled it repeats all nine state pairs for every
configured workspace (81 cases for nine spaces). Enable this for the complete
fixture regression suite. Select a verified starting profile with at least two
unparked spaces so each individual park has another visible slot.
The matrix shares the production capture lock with periodic checkpoints. It
retries a transient capture failure only after verifying unchanged native
identities, saved recipes and profile receipts, without replaying the transition.
The optional `drift` test closes only an exactly witnessed Nemo window, whose
saved directory tabs are all under the provided synthetic fixture directory
in the guest. It checks checkpoint rejection, preservation of the remaining
windows through same/different profile transitions, explicit reconciliation,
and restoration of the complete fixture. Only configure this for a disposable
synthetic file-manager window and a common workspace. When omitted, no file
manager window is manually closed during the suite.
If the private configuration enables `relogin`, it also verifies a genuine
Wayland logout/login with the same fixture. When the manifest specifies
monitor topology, persist the corresponding logical layout in the test user's
`monitors.xml` and ensure the virtual display modes remain available after
login. The relogin test verifies the persisted layout before requesting logout.
The optional `autologin` permission
allows the runner to restart the display manager inside the identified test VM
after the old graphical session is gone, if the guest needs that to log in
automatically. It starts from a verified named profile
and returns to the initial profile on success. A failure stops the suite,
preserves separate evidence for each stage, and leaves the actual observed
guest state available for investigation. Start with the test VM free of
interactive use; the host desktop is outside the test target. The suite's
lock prevents two suite launches against the same VM socket. The evidence
directory must be new. Logs and screenshots are private and are written only
to the supplied evidence path.

Use `run_vm_lifecycle_suite.py --run --config FILE --output DIR --stage gui`
or `--stage matrix` for a targeted rerun. The standalone matrix driver also
accepts `--mode direct --direct-workspace ID` with the same guest identity,
release and fixture arguments to repeat exactly nine pairs for one workspace.
Use `--stage drift` for the synthetic
manual-close regression. Use `--stage relogin` only with the
explicit relogin configuration; it tests ordinary logout/login in the guest; close an open Manage dialog before
a standalone matrix run. The ordinary `make check` and remote CI still run
without needing SSH access to a particular local VM. Run this suite whenever
testing an immutable release in the prepared guest, before promoting it to
a working desktop. Runtime fault injection that can corrupt files or stop
the compositor belongs on a separately prepared disposable clone; the normal
profile suite deliberately preserves the fixture inventory.

## Disposable VM

- [Setup and scale fixture](../../docs/testing.md#disposable-ubuntu-vm-at-desktop-scale):
  `run_vm_scale.py`, synthetic browser data and conversation workers, real signed-out apps.
- [Layout-driven mirror](../../docs/testing.md#layout-driven-mirror-in-the-disposable-vm):
  `run_vm_mirror.py --layout FILE seed|history|verify`; a private layout of names, counts
  and placements, synthetic content only, a verdict of empty `failures` and exit code 0
  (unit tests: `tests/test_vm_mirror_verify.py`).
- [Real power-off and the bounded final save](../../docs/testing.md#real-power-off-and-the-bounded-final-save):
  `run_vm_poweroff.py --method M prepare`, `watch`, a real power-off, then
  `verify` after boot. Acceptance is three different clean methods (`gnome-menu`,
  `systemctl-poweroff`, `sudo-shutdown`) plus one `abrupt` cycle
  (`systemctl poweroff --force` or QMP `quit`). A clean cycle needs exactly one
  final save within its logind-derived budget and before the first application
  unit stop, no `CancelEndSession`, no new `shutdown-*.json`, and a restored
  snapshot with `source: "final-save"`. The abrupt cycle needs no final save and
  a recent periodic checkpoint run. Chrome tabs are not changed after the manual
  save unless `--mutate-chrome` is given.
- [Upgrade without manual save](../../docs/testing.md#retained-checkpoint-upgrade-without-manual-save):
  `run_vm_upgrade.py`, retained old recipe and exact newer native session.
- Slow pages: `run_vm_pending.py configure` arms next-boot loopback pages.
  Responses stay gated until the browsers stage has verified every placement;
  `verify` checks that all windows were Chrome's own, verified in every phase
  while the pages were still loading, and that a request really stayed gated.
  A short delay cannot pass this check.
- Ordinary next cycle: `run_vm_ordinary.py --disposable-guest prepare`, a real
  power-off watched by `run_vm_poweroff.py`, cold boot, then `verify`.
  This observer neither mutates the fixture nor writes the canonical checkpoint.
  For a planned normal release upgrade, bind `--expected-release r-…` during
  preparation; verification requires that exact predeclared release after boot.
- [Pending content followed by placement](../../docs/testing.md#delayed-content-and-placement-2026-10-05):
  `run_vm_pending.py`, responses gated until every Chrome window is placed.
- [Validated scenarios and limits](../../docs/testing.md#recorded-validation-2026-10-03):
  negative baseline, final cold boots and delayed HTTP (dated, from the retired
  shutdown transaction).

Do not run the VM setup or shutdown phases on a working desktop. They require
the harness's named KVM guest and explicit fixture consent. Keep runtime logs,
profiles and per-run identities outside Git. Missing dependencies are recorded
as skips, never as passing integration tests.

Explicit native lifecycle adapter and Chrome modes require their actual application
fixtures to execute. Missing prerequisites are recorded as skipped and produce a
nonzero exit; inspect the case results before treating a run as accepted.
