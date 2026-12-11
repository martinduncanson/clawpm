---
baseline_ref: '8741247'
children:
- CLAWP-147-001
- CLAWP-147-002
- CLAWP-147-003
- CLAWP-147-004
- CLAWP-147-005
created: '2026-10-13'
id: CLAWP-147
priority: 4
updated: '2026-12-11'
---
# Handoff integrity: verified PR heads, landing transaction, worker write fence, cross-machine ids

Umbrella for the gaps behind 'shared checkouts, unverified handoffs, live loops writing into tracked files'. Spec: .project/notes/2026-10-13-handoff-integrity-spec.md (read it first).

## Acceptance Criteria

- [ ] (Add criteria here)

## Notes


## Decisions so far

- [D1: DECISION - cross-machine task-id allocation and state (reservation ledger is per portfolio root)](CLAWP-147-004): Decided by ADR-2026-12-11-cross-machine-id-allocation (per-id create-only git refs on the remote; Q1=no offline mint, Q2=no concurrent same-task work). Implementation tree: CLAWP-165 (7 leaves). 061 absorbed for ids, 052 stays parked.
