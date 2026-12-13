---
name: dependency-update
description: Use when reviewing, ordering, merging, or verifying dependency update pull requests (Dependabot or manual), including SDK, HUD, tooling, and CI action bumps.
---

# Review, merge, and live-check dependency updates

Dependency updates are merged one at a time, each verified on current `main`,
and the runtime is checked against a real model before the batch counts as done.
Merging, closing, and live runs that spend money need the user's instruction.

## 1. Review each pull request

For every open update, record:

- What changes: package, old and new version, major/minor/patch, and whether it
  touches `pyproject.toml`, `uv.lock`, or workflows only.
- Release notes that touch Mote: for `openai-agents`, read sandbox, Docker,
  memory, session, MCP, and tool changes; for `hud`, read settings and telemetry.
- Check results, and the base they ran on. A green run on an old base is not
  evidence for current `main`.
- Conflicts: `git merge-tree --write-tree origin/main <head>` for each PR, and
  pairwise between PRs. Updates that both rewrite `uv.lock` often conflict.
- Local proof on current `main` for runtime and tooling bumps: merge the head into
  a throwaway worktree and run `make check`, plus `make check-hud` for `hud` or
  SDK changes. Run `make check-integration` when Docker and a test database exist.

A failing check is a blocker, not a merge-order detail. Name the file and line,
and track the code fix with the update.

## 2. Order the merges

Lowest risk first, so each later update is tested on top of the earlier ones:

1. CI actions (no lock file change).
2. Patch releases of dev tools (linters, stubs).
3. Runtime dependencies (`openai-agents`), then anything whose types depend on them.
4. Major versions of dev tools.
5. Updates that need code changes, after their fix.

Track the batch in Linear: one issue per update with risk, acceptance criteria,
the PR link, and its place in the order, under one umbrella issue. Link issues
that depend on a runtime version (for example, plans that rely on SDK behavior).

## 3. Merge one at a time

`main` requires up-to-date branches and the four checks (`quality`,
`integration`, `hud`, `conventional-commits`). For each update, in order:

1. Bring the branch up to date (Dependabot often rebases on its own; otherwise
   use GitHub's update-branch).
2. Wait for all four checks to pass on the new head. Read the head's title and
   diff again: Dependabot can re-bump to a newer version when it rebases, so the
   version you merge may not be the one you reviewed. Review the new version's
   notes before merging it.
3. Squash-merge, pinned to that head SHA.
4. Wait for `main`'s checks to pass before the next merge.
5. Close the Linear issue. Dependabot PRs don't name the issue key, so Linear
   doesn't close it on merge.

## 4. Live model check

CI makes no paid model calls, so it cannot show the runtime still works with a
real model. After any runtime dependency merges (`openai-agents`, `hud`,
Docker or database drivers), run the live memory scenario from
[verify-mote](../verify-mote/SKILL.md#live-scenario-validation) on a machine with
Docker and the user's model key, against the merged `main`:

- Use a fresh worktree at `origin/main`; leave other local work untouched.
- Confirm the installed version of the updated package before running.
- Run `.agents/skills/verify-mote/verify.py --live --scenario memory` once.

Record the commit, package versions, model name, exit code, both recall answers
(persistent and reset), HUD rewards, any `Failed to enqueue sandbox memory` or
`Custom tool failed` lines, and the evidence directory. A completed job with a
failed memory phase is a failure. If the run fails, stop the remaining merges and
report which update to revert or fix.

## 5. Report

Give the user, per update: merged or not, the checks that passed, and anything
unverified. Then the live check result in a sentence, with its evidence path.
Never print credentials, and keep evaluation output out of git.
