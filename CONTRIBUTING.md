# Contributing

`workspace-state` targets native GNOME Wayland. Keep desktop placement in
`gnome-winctl`, rendering in Login HUD, and orchestration in `wsctl`. Every
procedure runs once, without retries or checks of its own result; a problem with
a window is a note ([the rules](docs/lifecycle-manager/SPEC.md)).

Run the standalone checks before submitting a change:

```sh
make check
```

When the sibling `gnome-winctl` and `login-hud` repositories are available, run
the complete local integration suite:

```sh
make test
```

New persisted checkpoint semantics bump `CURRENT_VERSION` in
`src/workspace_state/checkpoint.py` with an explicit migration from the previous
version. Never give an existing version a new meaning: older releases refuse a
newer schema only when its version number says so.

A power-off must never wait for more than the bounded final save, and nothing in
wsctl may cancel or block it. Never add cloud-drive, GPU, or GNOME teardown.
