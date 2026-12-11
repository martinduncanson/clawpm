---
baseline_ref: 5656cb0
created: '2026-12-11'
id: CLAWP-164
predictions:
  approach: Wrap per-row parse in load_calibration_rows (reflect.py ~L1384 _calibration_row);
    on ValueError record (project, task_id, reason) in a skipped list returned/printed;
    scorecard continues over valid rows
  complexity: s
  duration_min: 90
  files_changed: 3
  files_scope:
  - src/clawpm/reflect.py
  - tests/test_reflect*.py
  - CHANGELOG.md
  filled_by: agent
  pitfalls: 'Silent skip would trade loud for silent: must emit a visible per-row
    warning plus a skipped-count in the scorecard output; check every caller of load_calibration_rows,
    not just scorecard'
  prediction_id: 32fb85abd2584edb9ef13478f18211c0
  success_criteria:
  - 'A task file whose success_criteria contains a one-key dict (YAML unquoted colon,
    e.g. ''On 429 response: x'') no longer makes ''clawpm reflect scorecard'' raise'
  - Scorecard output names each skipped task id and project with the reason, and reports
    a skipped-row count
  - New regression test reproduces the original ValueError on the pre-fix code and
    passes after; full tests/test_reflect*.py passes
  - CHANGELOG.md has one line under [Unreleased] citing the PR and task id
priority: 5
resolution: 'Scorecard skips unparseable rows and reports skipped ids with reasons;
  PR #139 (991946f)'
resolved_at: '2026-12-11'
updated: '2026-12-11'
---
# reflect scorecard: skip and warn on a malformed success_criterion row instead of crashing



## Acceptance Criteria

- [ ] (Add criteria here)

## Notes

