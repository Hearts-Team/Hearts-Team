#!/usr/bin/env bash
# Run from the project directory. Stage the verified file on the same filesystem.
set -euo pipefail
candidate=${1:?expected a local API image}
incoming=${2:?expected a staged Compose file}
exec 9>.deploy.lock
flock -n 9 || { echo 'Another deployment is running' >&2; exit 1; }

docker image inspect "$candidate" >/dev/null
# Resolve variables from the project directory without printing the server's secrets.
API_IMAGE="$candidate" docker compose --project-directory "$PWD" -f "$incoming" --profile db config --format json |
  jq -e --arg image "$candidate" '.services.api.image == $image and .services.db != null' >/dev/null

previous=
backup="$(dirname "$incoming")/previous.yml"
if [[ -f docker-compose.yml ]]; then
  previous=$(docker compose ps -a -q api)
  if [[ -n $previous ]]; then
    previous=$(docker inspect "$previous" | jq -er '.[0].Config.Image')
  fi
  cp -p docker-compose.yml "$backup"
fi

start_api() {
  API_IMAGE=$1 docker compose up -d --no-build --pull never --no-deps --wait --wait-timeout 60 api
}

rollback() {
  echo 'Deployment failed. Restoring previous Compose configuration.' >&2
  if [[ -f $backup ]]; then
    mv -f "$backup" docker-compose.yml
  else
    rm -f docker-compose.yml
  fi
  if [[ -n $previous && $api_started == 1 ]]; then
    start_api "$previous"
  fi
}

api_started=0
mv -f "$incoming" docker-compose.yml
trap rollback EXIT
docker compose --profile db up -d --no-recreate --wait --wait-timeout 90 db
api_started=1
if ! start_api "$candidate"; then
  if [[ -z $previous ]]; then
    docker compose rm -sf api
  fi
  exit 1
fi
trap - EXIT
