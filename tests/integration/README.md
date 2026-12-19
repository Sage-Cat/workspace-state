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

See [Testing](../../docs/testing.md) for prerequisites, isolation, exact checks,
evidence requirements, and the recorded validation results.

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
