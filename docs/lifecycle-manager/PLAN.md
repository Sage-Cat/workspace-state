# Implementation plan

Base: workspace-state main at `0c21a2561825f4b585e2ed7a0327e9602929933e`. Related repositories: GNOME WinCtl, Login HUD, Activity Workspaces/terminal configuration. Use existing isolated GNOME integration harness and normal project checks.

| Milestone | Output | Acceptance |
|---|---|---|
| 1. Audit/design | SPEC, proposed architecture, ownership/migration boundaries | Independent WF architecture/system review and technical evidence; confirm safe restore and runtime contracts before code |
| 2. Persistence/transition | workspace registry, independent checkpoints, lifecycle states, scoped validation/recovery, profiles | concurrency, transition crash, corruption, migration, pending regression tests; review actual diff |
| 3. Session/runtime | proven adapters, suppression, independent checkpoint/restore, owned unit receipts, background priorities, release verification | idempotence, ambiguous/shared/dirty/active task negative tests and resource evidence; security/concurrency/performance reviews |
| 4. Integration | login orchestration, application restoration ownership, GNOME UI, diagnostics | isolated GNOME placement/monitor and startup/parking tests; regression and interface review |
| 5. Migration/acceptance | deployment and rollback procedures, documentation, release verification | comprehensive source and integration tests, independent implementation/documentation review; exact residual limitations |

Perform corrections and regression checks before advancing from each milestone. Use independent WF presets on real code and diffs. Keep operational evidence and workflow receipts in the private implementation status record. No active-desktop installation or destructive testing.
