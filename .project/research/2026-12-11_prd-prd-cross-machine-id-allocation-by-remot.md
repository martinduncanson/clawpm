---
created: '2026-12-11'
id: clawpm-research-prd-prd-cross-machine-id-allocation-by-remot
linked_task_tree: CLAWP-165
status: open
tags:
- prd
- planner
- multi-machine
- clawp-147-004
type: decision
---
# PRD: cross-machine id allocation by remote ref CAS

## Objective
Two or more machines can mint task ids against one remote without ever minting the same id. Operator answers: Q1=NO offline minting (CAS reserve on the remote at mint time; offline fails loudly), Q2=NO concurrent same-task work across machines (leases stay machine-local; detect and fail loudly).

## Decision
See `docs/design/ADR-2026-12-11-cross-machine-id-allocation.md`. Per-id create-only refs `refs/clawpm/ids/<project>/<ID>`, unique claim commits, winner confirmed by `ls-remote` sha, never `--force`, seeded from scan + ledger + remote main stems + remote id refs, opt-in via `id_authority = "git-ref"`.

## Evidence
`.project/notes/2026-12-11-ref-cas-experiment-results.md`: 32/32 and 12/12 duplicate-free parallel mints on a local bare remote and GitHub; force overwrites (cooperative CAS); same-commit replay returns success; offline fails with rc=128.

## Out of scope
Remote-arbitrated leases, offline id blocks, agenticq, inbox transport, research-entry id changes, ref pruning.

## Known limits
Force is not blocked by git. Q2 detection sees only pushed state. A drop during a push is unverified: a simulated test is planned in leaf CLAWP-165-001, and no real drop has been observed.
