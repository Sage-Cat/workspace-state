# Workspace Lifecycle Manager — specification

## Goals and boundaries

Manage persistent GNOME Wayland workspaces independently. Restore application context after session restart; allow users to activate, deprioritize, or park selected workspaces; switch persistent profiles containing desired states. Preserve unrelated work and stable workspace slots. Target GNOME 46, Python 3.11+, systemd user manager and cgroup v2. Retain native application state ownership and existing proven capture/restore/placement adapters.

- Workspace layer: Activity Workspaces organizes stable slots and activities; GNOME WinCtl supplies native inventory, placement, exact close, monitor identities and completion evidence. Shell UI requests operations asynchronously, renders status, and never runs expensive capture itself.
- Session layer: wsctl coordinates per-workspace recipes, capture/restore evidence, restart reconciliation and migration. A single restoration coordinator chooses which workspaces may restore, including when applications offer native recovery. Browser/editor/terminal content has exactly one selected owner per category.
- Runtime layer: explicit per-workspace launch ownership, conservative handling of shared processes, resource accounting and relative CPU/I/O priorities. Park releases resources where ownership and task safety are verified.

## Acceptance criteria

1. Stable workspace IDs, permanent slots by default and optional physical removal of verified parked slots, explicit desired and observed `active`, `background`, `parked` states, and transitional/partial status with retry/rollback.
2. Atomic, private independently recoverable workspace checkpoints, last-good fallback, versioned schema and non-destructive migration from valid legacy captures. A corrupt/incomplete capture cannot overwrite a good recipe or authorize a close. Parked recipes are excluded from normal login, restoration and checkpointing even during interrupted transitions. No unrelated workspace loses state when one provider fails.
3. An explicit profile operation selects a validated complete mapping of IDs to states. Applying and reapplying it is safe; a partial result identifies remaining work. Operations coordinate with login and capture, reject conflicting operations, and preserve state across worker termination.
4. Close only exactly identified recoverable windows with verified clean state. Never automatically stop shared, ambiguous, critical or active task processes. Verify exclusively controlled resources before and after stopping; report surviving/unmanaged resources and the limits of measurement. Do not infer ownership from a GNOME index, process name, PID alone, or window disappearance.
5. Reuse specialized Chrome, editor, Nemo, terminals, Agent Deck and generic desktop app mechanisms where applicable. Verify content and placement separately, never duplicate a receipt-confirmed window, support monitor absence and topology changes. VSCodium and Kitty must be treated according to their actually supported native interfaces. No automatic replay of old commands or agent turns.
6. Isolated tests for repeat, concurrency, interruptions, partial/corrupt state, ambiguous windows, shared processes, dirty documents/active agents, resource observations, native placement and session restart. Real isolated GNOME tests where available; report untested VM/hardware outcomes explicitly.
7. Migration and rollback must preserve live work and old data. Plan/stage changes in isolated environments. No live desktop manipulation, irreversible migration or reboot during development. Publication and installation are separate.

Priorities: data integrity, reliability, simplicity, performance, completeness. A feature is successful only when its observed result is verified; degraded capability and outstanding evidence must be visible.
