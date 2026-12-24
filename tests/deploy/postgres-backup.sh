#!/usr/bin/env bash
# Local PostgreSQL integration test. Stub S3 only. No AWS credentials or real DB.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
export COMPOSE_PROJECT_NAME="hearts-backup-test-$$" COMPOSE_FILE="$tmp/compose.yaml"
unset COMPOSE_ENV_FILES DOCKER_HOST
cat > "$COMPOSE_FILE" <<'YAML'
services:
  db:
    image: postgres:16-alpine
    network_mode: none
    environment:
      POSTGRES_USER: agent
      POSTGRES_DB: agent
      POSTGRES_HOST_AUTH_METHOD: trust
    tmpfs:
      - /var/lib/postgresql/data
    healthcheck:
      test: ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "agent"]
      interval: 1s
      retries: 40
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
docker compose up --wait -d db
{
  python -m alembic upgrade head --sql
  cat <<'SQL'
CREATE ROLE hearts_runtime NOLOGIN;
CREATE SCHEMA runtime AUTHORIZATION hearts_runtime;
CREATE TABLE runtime.store (value text);
CREATE ROLE hearts_keys NOLOGIN;
GRANT SELECT, INSERT, UPDATE (last_used_at, revoked_at) ON developer_keys TO hearts_keys;
INSERT INTO developer_keys VALUES (gen_random_uuid(), 'demo', repeat('0',64), now(), now()+interval '1 day');
SQL
} | docker compose exec -T db psql -U agent -d agent -v ON_ERROR_STOP=1 -q
cd "$tmp"
export PATH="$tmp:$PATH"
bash "$root/deploy/postgres-backup.sh" mock ap-northeast-2 | grep -Fx 'active_keys=1'
archive=$(docker compose exec -T db pg_restore --list < saved.dump)
grep -Fq ' TABLE public developer_keys ' <<< "$archive"
if grep -Eq ' SCHEMA - runtime | TABLE (DATA )?runtime ' <<< "$archive"; then
  echo 'Unexpected runtime data in backup' >&2
  exit 1
fi
if CORRUPT=yes bash "$root/deploy/postgres-backup.sh" mock ap-northeast-2; then
  echo 'Unexpected success on corrupt download' >&2
  exit 1
fi
test -z "$(find . -name '.pg-backup.*' -print)"
