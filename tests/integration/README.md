# Integration tests

Run from the workspace-state checkout. Headless tests use temporary state and a
separate GNOME session. Power-off tests belong only in a
[disposable VM](../../docs/testing.md#disposable-ubuntu-vm).

| Check | Command |
| --- | --- |
| Regression suite and companion protocols | `make check` |
| Window mover | `python3 tests/integration/run_headless.py --run --scenario placement --output /tmp/window-test` |
| Lifecycle power-off, login and switches | `python3 tests/integration/run_headless.py --run --scenario lifecycle --output /tmp/lifecycle-test` |
| Real applications | `python3 tests/integration/run_headless.py --run --scenario apps --output /tmp/apps-test` |
| HUD startup in isolated GNOME | `python3 tests/integration/run_hud_headless.py --run --output /tmp/hud-test` |

Add `--winctl-source DIR` when the `gnome-winctl` checkout is not the sibling one.

See [Testing](../../docs/testing.md) for prerequisites, isolation and what each
scenario proves.

Missing dependencies are recorded as skips, never as passing integration tests.
