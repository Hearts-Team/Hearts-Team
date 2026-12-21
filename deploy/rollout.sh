#!/usr/bin/env bash
# Run from the Compose directory. The caller pulls the candidate image first.
set -euo pipefail
candidate=${1:?expected a local API image}
exec 9>.deploy.lock
flock -n 9 || { echo 'Another deployment is running' >&2; exit 1; }

docker image inspect "$candidate" >/dev/null
docker compose --profile db up -d --no-recreate --wait --wait-timeout 90 db
previous=$(docker compose ps -a -q api)
if [[ -n $previous ]]; then
  previous=$(docker inspect "$previous" | jq -er '.[0].Config.Image')
fi

start_api() {
  API_IMAGE=$1 docker compose up -d --no-build --pull never --no-deps --wait --wait-timeout 60 api
}

if ! start_api "$candidate"; then
  if [[ -n $previous ]]; then
    echo 'API failed its health check. Restoring the previous image.' >&2
    start_api "$previous"
  else
    docker compose rm -sf api
  fi
  exit 1
fi
