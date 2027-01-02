#!/usr/bin/env bash
set -euo pipefail
candidate=${1:?expected an API image}
incoming=${2:?expected a staged Compose file}
exec 9>>.deploy.lock
# flock may exit while its parent still holds the FD.
lock_holder() {
  local fd proc name
  for fd in /proc/[0-9]*/fd/*; do
    (( SECONDS < 60 )) || break
    [[ $fd -ef .deploy.lock ]] || continue
    proc=${fd%/fd/*}
    grep -q '^lock:.* FLOCK ' "$proc/fdinfo/${fd##*/}" || continue
    read -r name < "$proc/comm" || continue
    echo "pid=${proc##*/} comm=${name//[^a-zA-Z0-9_.-]/_}"
    return
  done
  echo 'pid=unknown comm=unknown'
}

SECONDS=0
mark() { at=${EPOCHREALTIME:-$SECONDS}; echo "DEPLOY_AT $1 $at"; }
mark start
rc=0
flock -n -E 75 9 || rc=$?
if (( rc == 75 )); then
  echo "DEPLOY_LOCK waiting $(lock_holder 2>/dev/null)" >&2
  left=$((60 - SECONDS))
  if (( left > 0 )); then
    rc=0
    flock -w "$left" -E 75 9 || rc=$?
  fi
fi
case $rc in
  0) state=acquired ;;
  75) state=timeout ;;
  *) state=error ;;
esac
echo "DEPLOY_LOCK $state wait_s=$SECONDS rc=$rc" >&2
(( rc == 0 )) || exit "$rc"
mark locked

stage=$(dirname "$incoming")
backup="$stage/previous.yml"
has_browser() { grep -q '^  browser:$' "$1"; }

previous=
previous_health=
if [[ -f docker-compose.yml ]]; then
  previous=$(docker compose ps -a -q api)
  if [[ -n $previous ]]; then
    info=$(docker inspect "$previous" | jq -er '.[0] | [.Config.Image, .State.Health.Status] | @tsv')
    IFS=$'\t' read -r previous previous_health <<< "$info"
  fi
  cp -p docker-compose.yml "$backup"
fi

# Keep pull progress out of SSM's limited stdout.
new_image=0
if [[ $# == 3 ]]; then
  source "$3"
  prepare_image >&2
fi
docker image inspect "$candidate" >/dev/null
mark image
if has_browser "$incoming"; then
  profile="$stage/chromium-v1.json"
  docker run --rm --pull never --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --entrypoint cat "$candidate" /service/chromium-v1.json > "$profile"
  echo "86590fc975e401a658beebd590ce31c1bf675f6a806c3775333a6d87c3e8fe34  $profile" | sha256sum -c -
  mv -f "$profile" chromium-v1.json
fi
API_IMAGE="$candidate" docker compose --project-directory "$PWD" -f "$incoming" --profile db --profile browser config --format json |
  jq -e --arg image "$candidate" '.services.api.image == $image and .services.db != null and
    (.services.browser == null or (.services.browser.image == $image and .services.browser.network_mode == "none"))' >/dev/null

start_services() {
  local services=(api) enabled=0
  if has_browser docker-compose.yml; then
    services+=(browser)
    enabled=1
  fi
  HEARTS_BROWSER="$enabled" API_IMAGE="$1" docker compose --profile browser up -d \
    --no-build --pull never --no-deps --wait --wait-timeout 90 "${services[@]}"
}

rollback() {
  echo 'Deployment failed. Restoring previous Compose configuration.' >&2
  if [[ $started == 1 ]]; then
    if has_browser docker-compose.yml && ! has_browser "$backup"; then
      docker compose --profile browser rm -sf browser || true
    fi
    if [[ -z $previous ]]; then
      docker compose rm -sf api || true
    fi
  fi
  if [[ -f $backup ]]; then
    mv -f "$backup" docker-compose.yml
  else
    rm -f docker-compose.yml
  fi
  if [[ -n $previous && $started == 1 ]]; then
    start_services "$previous"
  fi
  if [[ $new_image == 1 ]]; then discard_failed; fi
}

started=0
mv -f "$incoming" docker-compose.yml
trap rollback EXIT
mark compose
docker compose --profile db up -d --no-recreate --wait --wait-timeout 90 db
mark db
API_IMAGE="$candidate" docker compose run --rm -T --no-deps --pull never \
  api /service/.venv/bin/python -m app.deploy_check
mark stores
since=$at
started=1
start_services "$candidate"
mark services
if [[ -f $backup ]] && has_browser "$backup" && ! has_browser docker-compose.yml; then
  docker compose --project-directory "$PWD" -f "$backup" --profile browser rm -sf browser
fi
trap - EXIT
echo "$since $at" > "$stage/services.time" || :
if [[ $# == 3 ]]; then
  retain_releases >&2 || echo 'Warning: image retention incomplete, deployment remains healthy' >&2
fi
mark done
