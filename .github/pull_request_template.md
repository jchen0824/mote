## Behavior

What problem does this solve? Describe the resulting behavior.

## Evidence

- `make check`:
- `make check-integration` (when runtime/storage/dependencies change):
- For agent-policy or grader changes: before/after results, scenario version, model,
  seeds, budget, and failures. Mark model evaluations not run when applicable.

## Limits

What remains unverified? Explain intentional changes to gates, graders, or permissions.

## Architecture

If job ownership, persistence, tools or retries changed, run `make docs-architecture`
with test PostgreSQL. Which reschedule outcomes or explanations in
`docs/architecture/README.md` need updating?
