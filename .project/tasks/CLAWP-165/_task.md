---
baseline_ref: 5656cb0
children:
- CLAWP-165-001
- CLAWP-165-002
- CLAWP-165-003
- CLAWP-165-004
- CLAWP-165-005
- CLAWP-165-006
- CLAWP-165-007
created: '2026-12-11'
id: CLAWP-165
prd_ref: clawpm-research-prd-prd-cross-machine-id-allocation-by-remot
predictions:
  approach: Per-id create-only git refs as the remote CAS reserve, opt-in per project,
    seeded from four sources. Grounded by direct read of tasks.py (_next_root_ordinal,
    _remote_main_task_stems), id_reservations.py, leases.py and by the 2026-12-11
    CAS experiment on a local bare remote and GitHub. No code graph consulted.
  complexity: l
  confidence: 3
  duration_min: 900
  filled_by: agent
  pre_mortem: 'Most likely failure: the claim works in tests but a real second machine
    or a GitHub ruleset behaves differently (force allowed, refs pruned, rate limits).
    Second: seeding misses one source for an existing project and re-mints a taken
    id.'
  prediction_id: 962ef8bd6cac4e1ba3972fc70b42b611
priority: 5
updated: '2026-12-11'
---
# Cross-machine multiple-writer id allocation (ADR-2026-12-11)

## Notes

