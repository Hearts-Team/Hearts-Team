#!/usr/bin/env bash
# Run in the Compose directory.
set -euo pipefail
umask 077
bucket=${1:?backup bucket}
region=${2:?AWS region}
export AWS_DEFAULT_REGION="$region" AWS_PAGER=""
db=$(docker compose --profile db ps -q db)
[[ -n $db && $(docker inspect -f '{{.State.Health.Status}}' "$db") == healthy ]]
image=$(docker inspect -f '{{.Image}}' "$db")
work=$(mktemp -d .pg-backup.XXXXXXXX)
probe=
cleanup() {
  if [[ -n $probe ]]; then docker rm -fv "$probe" >/dev/null || echo 'Probe cleanup failed' >&2; fi
  rm -f "$work/local.dump" "$work/remote.dump"
  rmdir "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

if [[ -n ${3:-} ]]; then
  key=$3
  [[ $key =~ ^agent/[a-zA-Z0-9-]+[.]dump$ ]]
else
  key="agent/$(date -u +%Y-%m-%dT%H%M%SZ)-${work##*.}.dump"
  # Do not restore approvals, notification recipients or disconnected accounts.
  docker exec "$db" pg_dump -U agent -d agent -Fc --lock-wait-timeout=10s --exclude-schema=runtime --exclude-table-data='public.proactivity_*' \
    --exclude-table-data='public.oauth_connections' \
    > "$work/local.dump"
  test -s "$work/local.dump"
  digest=$(openssl dgst -sha256 -binary "$work/local.dump" | openssl base64 -A)
  aws s3api put-object --bucket "$bucket" --key "$key" --body "$work/local.dump" \
    --if-none-match '*' --checksum-sha256 "$digest" --server-side-encryption AES256 >/dev/null
  echo "Uploaded s3://$bucket/$key"
fi
aws s3api get-object --bucket "$bucket" --key "$key" "$work/remote.dump" >/dev/null
if [[ -f $work/local.dump ]]; then cmp "$work/local.dump" "$work/remote.dump"; fi
echo "Checking s3://$bucket/$key"

# No host port or live credentials.
probe=$(docker run -d --network none --memory 256m --cpus 0.5 --log-driver none \
  --tmpfs /var/lib/postgresql/data:rw,size=128m \
  -e POSTGRES_USER=agent -e POSTGRES_DB=agent -e POSTGRES_HOST_AUTH_METHOD=trust \
  "$image" -c shared_buffers=16MB -c listen_addresses=localhost)
psql_probe() {
  docker exec -i "$probe" psql -X -qAt -v ON_ERROR_STOP=1 -U agent -d agent "$@"
}
# Only the ready DB listens on TCP.
for attempt in {1..60}; do
  if docker exec "$probe" pg_isready -q -h 127.0.0.1 -U agent -d agent; then break; fi
  sleep 1
done
psql_probe -c 'CREATE ROLE hearts_keys NOLOGIN; CREATE ROLE hearts_runtime NOLOGIN' </dev/null
# Keep restore data out of SSM logs.
docker exec -i "$probe" pg_restore -U agent -d agent --exit-on-error --single-transaction \
  < "$work/remote.dump" 2>/dev/null || { echo 'pg_restore failed' >&2; exit 1; }
psql_probe <<'SQL'
-- Reject restored runtime state.
CREATE SCHEMA runtime AUTHORIZATION hearts_runtime;
SET ROLE hearts_runtime;
CREATE TABLE runtime.restore_probe (id integer);
DROP TABLE runtime.restore_probe;
RESET ROLE;
-- Old dumps can contain push tokens.
DO $$
DECLARE
  t text;
  populated boolean;
BEGIN
  FOR t IN
    SELECT tablename FROM pg_tables
    WHERE schemaname = 'public'
      AND (starts_with(tablename, 'proactivity_') OR tablename = 'oauth_connections')
  LOOP
    EXECUTE format('SELECT EXISTS (SELECT FROM public.%I)', t) INTO populated;
    IF populated THEN RAISE EXCEPTION 'Unexpected data in %', t; END IF;
  END LOOP;
END $$;
SELECT 'schema=' || version_num FROM alembic_version;
SELECT 'keys=' || count(*) FROM developer_keys;
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM alembic_version)
     OR NOT has_table_privilege('hearts_keys','developer_keys','SELECT')
     OR NOT has_table_privilege('hearts_keys','developer_keys','INSERT')
     OR NOT has_column_privilege('hearts_keys','developer_keys','last_used_at','UPDATE')
     OR NOT has_column_privilege('hearts_keys','developer_keys','revoked_at','UPDATE')
     OR has_column_privilege('hearts_keys','developer_keys','digest','UPDATE')
     OR has_table_privilege('hearts_keys','developer_keys','DELETE')
  THEN RAISE EXCEPTION 'Unexpected migration or developer key grants'; END IF;
END $$;
SET ROLE hearts_keys;
SELECT 'active_keys=' || count(*) FROM developer_keys WHERE revoked_at IS NULL AND expires_at > now();
SQL
docker rm -fv "$probe" >/dev/null
probe=
echo 'Restore verified'
