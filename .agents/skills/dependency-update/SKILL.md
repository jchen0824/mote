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
- Conflicts: `git merge-tree --write-tree origin/main <head>` for each PR. To
  check the planned order, merge the heads one after another in that order in a
  throwaway worktree at `origin/main` (`git merge --no-edit <head>`) and note the
  first one that conflicts. Don't merge-tree two PR heads against each other:
  heads opened on different bases report `uv.lock` conflicts that the real order
  never hits. Dependabot rebases a conflicting PR after each merge.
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

`main` requires up-to-date branches and four checks on the PR (`quality`,
`integration`, `hud`, `conventional-commits`). On `main` itself only `quality`,
`integration` and `hud` run; `conventional-commits` runs on pull requests and
shows as skipped. For each update, in order:

1. Bring the branch up to date (Dependabot often rebases on its own; otherwise
   use GitHub's update-branch).
2. Wait for all four checks to pass on the new head. Read the head's title and
   diff again: Dependabot can re-bump to a newer version when it rebases, so the
   version you merge may not be the one you reviewed. Review the new version's
   notes before merging it.
3. Squash-merge, pinned to that head SHA.
4. Wait for `quality`, `integration` and `hud` to pass on the new `main` before
   the next merge.
5. Close the Linear issue. Dependabot PRs don't name the issue key, so Linear
   doesn't close it on merge.

## 4. Live model check

CI makes no paid model calls, so it cannot show the runtime still works with a
real model. After any runtime dependency merges (`openai-agents`, `hud`,
Docker or database drivers), run the live memory scenario from
[verify-mote](../verify-mote/SKILL.md#live-scenario-validation) on a machine with
Docker and the user's model key, against the merged `main`:

1. In the user's checkout (`<checkout>`), start the database as verify-mote
   describes: `docker compose up -d --wait postgres`, `createdb` once, and
   `docker pull python:3.12-slim`. Compose names its project after the folder,
   so start it from the checkout, not from the worktree.
2. Make a worktree at `origin/main` beside the checkout so other local work stays
   untouched: `git -C <checkout> worktree add --detach <worktree> origin/main`.
3. In the worktree, install the CLIs with the eval extra:
   `uv sync --locked --extra eval`. A plain `uv sync --locked` leaves out `hud`,
   and the run then fails with `ModuleNotFoundError`.
4. Load the user's settings into the shell without copying the file:
   `set -a; . <checkout>/.env; set +a`, then export `EVAL_DATABASE_URL` as
   verify-mote shows. A worktree outside the checkout doesn't find its `.env`.
   Never print these values.
5. Confirm the installed version of the updated package, for example
   `uv pip show openai-agents hud`.
6. Run `.agents/skills/verify-mote/verify.py --live --scenario memory` once.
7. Copy the printed `eval-results/verify-mote-*` directory into
   `<checkout>/eval-results/` before removing the worktree.
   `git worktree remove` deletes it, because `eval-results/` is ignored.

If a step before 6 fails, it is a setup failure: fix it and rerun. Don't count
it against the update.

Record the commit, package versions, model name, exit code, both recall answers
(persistent and reset), HUD rewards, any `Failed to enqueue sandbox memory` or
`Custom tool failed` lines, and the evidence directory. A completed job with a
failed memory phase is a failure. If the run fails, stop the remaining merges and
report which update to revert or fix.

## 5. Report

Give the user, per update: merged or not, the checks that passed, and anything
unverified. Then the live check result in a sentence, with its evidence path.
Never print credentials, and keep evaluation output out of git.
