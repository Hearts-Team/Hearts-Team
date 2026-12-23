#!/usr/bin/env bash
# Exercise the shared API in the exact image that will be pushed. No real key or DB required.
set -euo pipefail
image=${1:?expected a tested API image}
proxy=$(openssl rand -hex 32)
container=$(docker run -d --rm -p 127.0.0.1::8000 \
  -e PLAYGROUND_MODE=shared -e PLAYGROUND_HOST=192.0.2.10 -e PLAYGROUND_PROXY_KEY="$proxy" \
  -e DEVELOPER_KEYS_DATABASE_URL=postgresql+psycopg://localhost/unused "$image")
trap 'docker stop -t 3 "$container" >/dev/null || true' EXIT
port=$(docker port "$container" 8000/tcp | cut -d: -f2)
curl --silent --fail --retry 8 --retry-all-errors --retry-delay 1 --max-time 5 \
  -H 'Host: 192.0.2.10' -H 'X-Forwarded-Proto: https' -H "X-Hearts-Proxy-Key: $proxy" \
  "http://127.0.0.1:$port/_hearts/openapi.json" |
  jq -ceS '
    select(.security == [{"HeartsKey":[]}]
      and .components.securitySchemes.HeartsKey.name == "X-API-Key"
      and .paths["/api/runs"].post
      and (.paths | keys | all(startswith("/api/"))))'
