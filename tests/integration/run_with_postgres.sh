#!/usr/bin/env bash
# Roda o pytest com um PostgreSQL descartável, em primeiro plano.
set -euo pipefail
nome="okm-test-pg-$$"
PGPASSWORD=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
export PGPASSWORD
trap 'docker rm -f "$nome" >/dev/null 2>&1 || true' EXIT
docker run -d --rm --tmpfs /var/lib/postgresql/data --name "$nome" -e POSTGRES_PASSWORD="$PGPASSWORD" \
  -e POSTGRES_DB=orkmind_test -p 127.0.0.1::5432 pgvector/pgvector:pg17 >/dev/null
timeout 60 bash -c "until docker exec $nome pg_isready -q -h 127.0.0.1 -U postgres; do sleep 0.5; done"
porta=$(docker port "$nome" 5432/tcp | sed 's/.*://')
export ORKMIND_TEST_DATABASE_URL="postgresql://postgres@127.0.0.1:$porta/orkmind_test"
.venv/bin/python -m pytest -q -p no:cacheprovider -m integration "$@"
