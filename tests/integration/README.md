# Integration tests

Run from the workspace-state checkout. Headless tests use temporary state and a
separate GNOME session. Complete power-off tests belong only in the explicitly
guarded disposable VM.

| Check | Command |
| --- | --- |
| Regression suite and companion protocols | `make check` |
| Lifecycle processes | `PYTHONPATH=src python3 -m unittest discover -s tests -p test_lifecycle_integration.py -v` |
| Window mover | `python3 tests/integration/run_headless.py --run --scenario placement --output /tmp/window-test` |
| Lifecycle power-off, login and switches | `python3 tests/integration/run_headless.py --run --scenario lifecycle --output /tmp/lifecycle-test` |
| Real applications | `python3 tests/integration/run_headless.py --run --scenario apps --output /tmp/apps-test` |
| Older workspace off and on | `python3 tests/integration/run_headless.py --run --scenario switch --output /tmp/workspace-switch-test` |
| HUD startup in isolated GNOME | `python3 tests/integration/run_hud_headless.py --run --output /tmp/hud-test` |

Add `--winctl-source DIR` when the `gnome-winctl` checkout is not the sibling one.

See [Testing](../../docs/testing.md) for prerequisites, isolation, exact checks,
evidence requirements, and the recorded validation results.

## Disposable VM

The guest tools compare window places with `placement.py`; copy it beside them.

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
  Responses stay gated until the browsers stage has ended; `verify` checks that
  at least three Chrome windows opened while their pages were still loading and
  that a request really stayed gated. A short delay cannot pass this check.
- Ordinary next cycle: `run_vm_ordinary.py --disposable-guest prepare`, a real
  power-off watched by `run_vm_poweroff.py`, cold boot, then `verify`.
  This observer neither mutates the fixture nor writes the canonical checkpoint.
  For a planned normal release upgrade, bind `--expected-release r-…` during
  preparation; verification requires that exact predeclared release after boot.
- [Validated scenarios and limits](../../docs/testing.md#recorded-validation-2026-10-03):
  negative baseline, final cold boots and delayed HTTP (dated, from the retired
  shutdown transaction).

Do not run the VM setup or shutdown phases on a working desktop. They require
the harness's named KVM guest and explicit fixture consent. Keep runtime logs,
profiles and per-run identities outside Git. Missing dependencies are recorded
as skips, never as passing integration tests.
