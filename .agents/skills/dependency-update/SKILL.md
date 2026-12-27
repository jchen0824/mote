---
name: dependency-update
description: Use when reviewing, ordering, merging, or verifying dependency update pull requests (Dependabot or manual), including SDK, HUD, tooling, and CI action bumps.
---

# Review, merge, and live-check dependency updates

Dependency updates are merged one at a time, each verified on current `main`,
and a runtime update is checked against a real model before it merges.
Merge a ready update without asking, then report what merged. Closing an update and
live runs that spend money still need the user's instruction.

An update is ready when it meets the merge conditions in
[AGENTS.md](../../../AGENTS.md#merging-your-own-pull-request) and, for a runtime
dependency, the live model check in section 4 passed on that exact commit. Put the proof
in a comment, because Dependabot rewrites its descriptions. Ask before merging an update
that also changes something on that section's ask-first list, such as a CI action bump,
which edits a workflow.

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
3. For a runtime dependency, run the live model check in section 4 on that head.
4. If it is ready, squash-merge, pinned to that head SHA.
5. Wait for `quality`, `integration` and `hud` to pass on the new `main` before
   the next merge.
6. Close the Linear issue. Dependabot PRs don't name the issue key, so Linear
   doesn't close it on merge.

## 4. Live model check

CI makes no paid model calls, so it cannot show the runtime still works with a
real model. Before any runtime dependency update merges (`openai-agents`, `hud`,
Docker or database drivers), run the live memory scenario once on its pull request.
Dev tools and CI actions don't need it.

It runs in a Claude Code cloud session, not on anyone's computer and not in GitHub
Actions:

1. Finish the review in step 1 first: the update's code runs beside the model key.
   Only check a branch of this repository, never a fork's.
2. Bring the pull request up to date with `main` and wait for its checks, so the
   commit you test has the same files as the squash merge.
3. Start a cloud session on this repository with the environment named **Mote**
   selected. It holds `OPENAI_API_KEY`; other environments don't. Its network
   settings must allow `api.openai.com`, PyPI and Docker Hub.
4. In that session, check out the pull request's head and run the check once, in
   the background, since it takes longer than a foreground command may:

   ```sh
   git fetch origin <head-branch> && git checkout --detach <head-sha>
   python3 scripts/live_check.py > /tmp/live-check.log 2>&1; echo "exit=$?" >> /tmp/live-check.log
   ```

   The script starts Docker, uses a throwaway PostgreSQL, installs the locked
   packages and runs `verify.py --live --scenario memory`: eight conversations plus
   memory consolidation, with one seed and no retry. Never print the environment.
5. Post the summary it prints, from `Live model check:` to the end, as a comment on
   the pull request. The session's disk is discarded, so that comment is the record.

| Result | Exit | What to do |
| --- | --- | --- |
| passed | 0 | Merge that exact commit. A new push needs a new check. |
| failed | 1 | Stop the remaining merges and report which update to fix or drop. |
| not run | 2 | Nothing was tested. Fix the named cause and run it again. |

Not run is never a pass, and neither is a missing comment. A missing key, a blocked
host or a Docker failure stops the script before any paid call, and it names the
cause. A run that finishes with `Failed to enqueue sandbox memory` in its log counts
as failed. `Custom tool failed` lines are counted in the summary but don't fail it.

## 5. Report

Give the user, per update: merged or not, the checks that passed, and anything
unverified. Then the live check result (passed, failed or not run) in a sentence,
with the commit it ran on and a link to its comment.
Never print credentials, and keep evaluation output out of git.
