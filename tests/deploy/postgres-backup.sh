#!/usr/bin/env bash
# Local PostgreSQL integration test. Stub S3 only. No AWS credentials or real DB.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
export COMPOSE_PROJECT_NAME="hearts-backup-test-$$" COMPOSE_FILE="$tmp/compose.yaml"
unset COMPOSE_ENV_FILES DOCKER_HOST
POSTGRES_PASSWORD=$(openssl rand -hex 24)
export POSTGRES_PASSWORD
cat > "$COMPOSE_FILE" <<'YAML'
x-postgres: &postgres
  image: postgres:16-alpine
  environment:
    POSTGRES_USER: agent
    POSTGRES_DB: agent
    POSTGRES_PASSWORD:
  tmpfs:
    - /var/lib/postgresql/data
  healthcheck:
    test: ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "agent"]
    interval: 1s
    retries: 40
services:
  db:
    <<: *postgres
    network_mode: none
  restore:
    <<: *postgres
    ports: ["127.0.0.1::5432"]
YAML
cleanup() {
  docker compose down -v
  rm -f "$COMPOSE_FILE" "$tmp/aws" "$tmp/saved.dump"
  rmdir "$tmp"
}
trap cleanup EXIT
cat > "$tmp/aws" <<'STUB'
#!/usr/bin/env bash
set -eu
case "$2" in
  put-object) cp "$8" saved.dump ;;
  get-object)
    cp saved.dump "$7"
    if [[ ${CORRUPT:-} == yes ]]; then printf 'bad' >> "$7"; fi ;;
  *) exit 1 ;;
esac
STUB
chmod +x "$tmp/aws"
docker compose up --wait -d db restore
{
  echo 'CREATE ROLE hearts_runtime NOLOGIN;'
  python -m alembic upgrade 0004_booking_delivery --sql
  echo "INSERT INTO proactivity_device_acceptance VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'result', gen_random_uuid(), 1, now() + interval '1 hour');"
  python -m alembic upgrade 0004_booking_delivery:0005_device_claims --sql
  python -m alembic downgrade 0005_device_claims:0004_booking_delivery --sql
  python -m alembic upgrade 0004_booking_delivery:head --sql
  cat <<'SQL'
INSERT INTO proactivity_devices VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'ios', 'test-only');
INSERT INTO proactivity_device_claims VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(),
    'result', gen_random_uuid(), 1, gen_random_uuid(), now() + interval '30 seconds');
INSERT INTO oauth_connections VALUES (gen_random_uuid(), gen_random_uuid(), 'gmail', 'oauth-canary', 'test-only');
CREATE SCHEMA runtime AUTHORIZATION hearts_runtime;
CREATE TABLE runtime.store (prefix text, value jsonb);
INSERT INTO runtime.store VALUES
  ('runs', '{"approval":"old-approval"}'),
  ('memories.' || gen_random_uuid() || '.' || gen_random_uuid() || '.none',
   '{"text":"private-memory-canary","source":"synthetic"}');
CREATE ROLE hearts_keys NOLOGIN;
GRANT SELECT, INSERT, UPDATE (last_used_at, revoked_at) ON developer_keys TO hearts_keys;
INSERT INTO developer_keys VALUES (gen_random_uuid(), 'demo',
  encode(sha256(('hearts_dev_' || repeat('x',43))::bytea),'hex'), now(), now()+interval '1 day');
SQL
} | docker compose exec -T db psql -U agent -d agent -v ON_ERROR_STOP=1 -q
test "$(docker compose exec -T db psql -U agent -d agent -qAt -c 'SELECT count(*) FROM proactivity_device_acceptance')" = 1
cd "$tmp"
export PATH="$tmp:$PATH"
output=$(bash "$root/deploy/postgres-backup.sh" mock ap-northeast-2)
grep -Fx 'active_keys=1' <<< "$output"
grep -Fx 'Restore verified' <<< "$output"
archive=$(docker compose exec -T db pg_restore --list < saved.dump)
grep -Fq ' TABLE public developer_keys ' <<< "$archive"
if grep -Eq ' SCHEMA - runtime | TABLE (DATA )?runtime | TABLE DATA public (proactivity_|oauth_connections)' <<< "$archive"; then
  echo 'Unexpected runtime data in backup' >&2
  exit 1
fi
# A copy outside runtime would pass the schema check and survive a clean install.
data=$(docker compose exec -T db pg_restore --data-only --file=- < saved.dump)
if grep -Eq 'old-approval|private-memory-canary' <<< "$data"; then
  echo 'Unexpected approval or memory in backup data' >&2
  exit 1
fi

# Rehearse a clean install using restricted logins and only the synthetic archive.
keys_password=$(openssl rand -hex 24)
runtime_password=$(openssl rand -hex 24)
target=(docker compose exec -T restore)
sql=("${target[@]}" psql -X -U agent -d agent -v ON_ERROR_STOP=1 -qAt)
"${sql[@]}" <<SQL
CREATE ROLE hearts_keys LOGIN PASSWORD '$keys_password';
CREATE ROLE hearts_runtime LOGIN PASSWORD '$runtime_password';
SQL
"${target[@]}" pg_restore -U agent -d agent --exit-on-error --single-transaction < saved.dump
"${sql[@]}" -c 'CREATE SCHEMA runtime AUTHORIZATION hearts_runtime'
addr=$(docker compose port restore 5432)
[[ $addr =~ ^127\.0\.0\.1:[0-9]+$ ]]
env -i PATH="$PATH" PYTHONPATH="$root" PLAYGROUND_MODE=shared PLAYGROUND_HOST=127.0.0.1 \
  PLAYGROUND_PROXY_KEY="$(openssl rand -hex 32)" \
  DEVELOPER_KEYS_DATABASE_URL="postgresql+psycopg://hearts_keys:$keys_password@$addr/agent" \
  RUNTIME_DATABASE_URL="postgresql://hearts_runtime:$runtime_password@$addr/agent" \
  python - <<'PY'
import os
from fastapi.testclient import TestClient
from app.main import app

with TestClient(app, base_url="https://127.0.0.1") as client:
    assert client.get("/health").json() == {"status": "ok"}
    headers = {
        "X-Forwarded-Proto": "https",
        "X-Hearts-Proxy-Key": os.environ["PLAYGROUND_PROXY_KEY"],
        "X-API-Key": "hearts_dev_" + "x" * 43,
    }
    assert client.get("/api/config", headers=headers).status_code == 200
    assert client.get("/api/proposals", headers=headers).json() == []
PY
# A successful /health alone could also mean the in-memory fallback was used.
test "$("${sql[@]}" -c 'SELECT count(*) FROM developer_keys WHERE last_used_at IS NOT NULL')" = 1
test "$("${sql[@]}" -c 'SELECT count(*) FROM runtime.store')" = 0
test "$("${sql[@]}" -c 'SELECT count(*) FROM runtime.checkpoints')" = 0
test "$("${sql[@]}" -c 'SELECT count(*) FROM proactivity_device_claims')" = 0
test "$("${sql[@]}" -c 'SET ROLE hearts_runtime' -c 'SELECT count(*) FROM oauth_connections' | tail -1)" = 0
echo 'Restored API startup and key authentication verified'

if CORRUPT=yes bash "$root/deploy/postgres-backup.sh" mock ap-northeast-2; then
  echo 'Unexpected success on corrupt download' >&2
  exit 1
fi
# Previous exports excluded runtime but still contained device tokens.
docker compose exec -T db pg_dump -U agent -d agent -Fc --exclude-schema=runtime > saved.dump
if output=$(bash "$root/deploy/postgres-backup.sh" mock ap-northeast-2 agent/devices.dump 2>&1); then
  echo 'Unexpected success restoring old notifications' >&2
  exit 1
fi
grep -Eq 'Unexpected data in (proactivity_|oauth_connections)' <<< "$output"
echo 'Legacy notification archive rejected'
# An archive that only leaks connected accounts must be rejected too.
docker compose exec -T db pg_dump -U agent -d agent -Fc --exclude-schema=runtime --exclude-table-data='public.proactivity_*' > saved.dump
if output=$(bash "$root/deploy/postgres-backup.sh" mock ap-northeast-2 agent/accounts.dump 2>&1); then
  echo 'Unexpected success restoring connected accounts' >&2
  exit 1
fi
grep -Fq 'Unexpected data in oauth_connections' <<< "$output"
echo 'Archive with connected accounts rejected'
# A legacy dump with runtime must never reach the API startup step.
docker compose exec -T db pg_dump -U agent -d agent -Fc > saved.dump
if output=$(bash "$root/deploy/postgres-backup.sh" mock ap-northeast-2 agent/legacy.dump 2>&1); then
  echo 'Unexpected success restoring old run state' >&2
  exit 1
fi
grep -Fq 'schema "runtime" already exists' <<< "$output"
echo 'Legacy runtime archive rejected'
test -z "$(find . -name '.pg-backup.*' -print)"
