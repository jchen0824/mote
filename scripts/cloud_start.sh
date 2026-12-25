#!/usr/bin/env bash
# Prepare a Claude Code cloud session for Mote: Docker, test PostgreSQL, dependencies.
# Does nothing outside a cloud session, so it is safe to call from a SessionStart hook.
# Claude projects' cloud threads don't run repository hooks: run it by hand there.
# Safe to run again; whatever is already running or downloaded is kept.
set -euo pipefail
[ "${CLAUDE_CODE_REMOTE:-}" = "true" ] || exit 0
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export UV_PYTHON=3.12 # the version CI uses
test_url=postgresql+asyncpg://personal_agent:testonly@localhost:55433/postgres
if [ -n "${CLAUDE_ENV_FILE:-}" ]; then
  echo "export UV_PYTHON=3.12 TEST_DATABASE_URL=$test_url" >>"$CLAUDE_ENV_FILE"
fi

if ! docker info >/dev/null 2>&1; then
  nohup dockerd >/tmp/dockerd.log 2>&1 &
  for _ in $(seq 30); do docker info >/dev/null 2>&1 && break; sleep 1; done
fi
docker info >/dev/null 2>&1 || { echo "Docker did not start; see /tmp/dockerd.log" >&2; exit 1; }

uv sync --locked --extra eval --quiet &
sync=$!
{ docker image inspect python:3.12-slim || docker pull -q python:3.12-slim; } >/dev/null 2>&1 &
pull=$!
if [ -z "$(docker ps -q --filter name='^personal-agent-tests$')" ]; then
  docker run --quiet --detach --rm --name personal-agent-tests \
    -e POSTGRES_USER=personal_agent -e POSTGRES_PASSWORD=testonly \
    -p 127.0.0.1:55433:5432 postgres:17 >/dev/null
fi
for _ in $(seq 30); do
  docker exec personal-agent-tests pg_isready -q -h 127.0.0.1 -U personal_agent -d postgres && break
  sleep 1
done
docker exec personal-agent-tests pg_isready -q -h 127.0.0.1 -U personal_agent -d postgres ||
  { echo "Test PostgreSQL did not become ready" >&2; exit 1; }
wait "$sync"
wait "$pull"
echo "Mote is ready: Docker, test PostgreSQL on port 55433, dependencies on Python 3.12."
if [ -z "${CLAUDE_ENV_FILE:-}" ]; then
  echo "For make check-integration, run: export TEST_DATABASE_URL=$test_url"
fi
