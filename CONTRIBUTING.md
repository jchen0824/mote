# Contributing

People and coding agents use the same commands and review process. Read
[AGENTS.md](AGENTS.md) for architecture and the skill relevant to your change.

## Project and package names

**Mote** is the project and GitHub repository name. The bootstrap implementation
still uses the Python distribution name `personal-agent`, import namespace
`personal_agent`, and `personal-agent*` CLI commands. The public rename changed the
project title and repository, not the installed package or commands. Examples use
the current executable names so they remain runnable. A package/CLI migration
should be a separate change covering imports, entry points, packaging, tests, and
existing command compatibility.

## Setup and verification

Install Python 3.12+, uv, and Docker. Run `uv sync --locked` and `make check`.
This gate needs no `.env`, API key, PostgreSQL service, or HUD account.

For integration tests, start an isolated PostgreSQL instance and pull the sandbox image:

```sh
docker run --detach --rm --name personal-agent-tests \
  -e POSTGRES_USER=personal_agent -e POSTGRES_PASSWORD=testonly \
  -p 127.0.0.1:55433:5432 postgres:17
docker exec personal-agent-tests pg_isready -U personal_agent -d postgres
# Wait for pg_isready to report accepting connections before proceeding.
docker pull python:3.12-slim
TEST_DATABASE_URL=postgresql+asyncpg://personal_agent:testonly@localhost:55433/postgres make check-integration
docker stop personal-agent-tests
```

Point `TEST_DATABASE_URL` at the `postgres` maintenance database on the test
instance. The role needs `CREATEDB`. Each database-backed test creates a new
`mote_test_*` database, applies the Alembic revisions in
[src/personal_agent/migrations](src/personal_agent/migrations), and drops only the
database it created. Schema changes land as a new revision, so a test never calls
`create_all`. The integration gate
fails when tests skip. Ordinary CI runs deterministic tests with synthetic data;
model-based experiments need a separately configured model and budget.

## What the repository convention check enforces

`make check` runs [scripts/check_conventions.py](scripts/check_conventions.py) locally
and in CI. It makes a small set of repository rules executable:

- Keep `AGENTS.md`, the `CLAUDE.md` import, and the shared skill symlink consistent.
- Require skill names/descriptions and links from the agent instructions.
- Check that relative documentation links point to existing files.
- Parse imports with Python's AST and reject SDK, Docker, HUD, runtime, or CLI
  dependencies in the queue/control contracts and deterministic evaluation modules.
  Including `evaluation/memory` ensures the new fixture and grader stay independent
  of the execution provider, so they can be tested without a model call.
- Reject tracked environment files and private agent/evaluation directories, while
  allowing `.env.example`.

A violation prints its file and reason and exits nonzero, failing the CI job. This
checks direct imports and selected filenames; it is not full dependency analysis,
a general secret scanner, a runtime permission system, or branch protection.

## Pull requests

Create a branch such as `feat/event-policy` or `fix/memory-recovery`. Keep each PR
focused. Add regression tests for changed behavior, update affected documentation,
and include evidence and limitations in the PR template. The integration gate also
tries [random orders of job steps](docs/state-tests.md), new ones on every run, so it can
find an older bug on a PR that did not cause it; the failure prints the steps to replay.
Use Conventional Commits:
`type(scope): lower-case summary`, at most 72 characters, with no trailing period.
Scopes are optional; useful scopes include `runtime`, `memory`, `evals`, and `ci`.
CI checks the title and all non-merge commit subjects. Commits and PR
descriptions carry no AI attribution, such as a `Co-Authored-By` trailer for an AI
model or a "Generated with" footer, even when a coding agent wrote the change. Do
not bump the version or publish a release as part of ordinary feature work.

## Making CI a merge gate

The [main CI ruleset](.github/rulesets/main-ci.json) requires a pull request and
an up-to-date branch with passing quality, integration, HUD and commit checks.
The check contexts are bound to the GitHub Actions app. The ruleset permits a
solo maintainer to merge a passing PR without an additional human approval.
The existing `protect_main` ruleset separately prevents force pushes and deletion.

After merge, a repository administrator can import the JSON under **Settings →
Rules → Rulesets → New ruleset → Import a ruleset**. If `mote-main-ci` already
exists, edit it in place. Merging this file alone does not activate GitHub rules.
Before activation, verify all four jobs have reported on a PR. To inspect the
effective rules after activation, run:

```sh
gh api repos/jchen0824/mote/rules/branches/main \
  --jq '.[] | {type, parameters, ruleset_source}'
```

Confirm the pull request rule and all four required contexts above, strict
status checks, and the existing deletion and non-fast-forward rules. On a
disposable PR with a deliberately failing check, verify GitHub blocks merging
under an ordinary contributor account, then close the PR without merging.

## Research contributions

See [research direction](docs/research.md) for the first proposed benchmark and HUD
integration, and [evaluation commands](docs/evaluation.md) for implemented fixtures.
Run `make check-hud` for changes to the bridge or optional dependency. It installs
the pinned extra and tests meeting episodes and memory comparisons through the real
local HUD runtime without a model or HUD account. Memory checks assert both the
persistent success and reset control scores; see [memory evaluation](docs/memory-evaluation.md).
Keep scenarios and graders inspectable, synthetic, and reproducible.
Report results across trials, including failures and cost. Do not use private
personal data in shared fixtures or uploaded traces.
