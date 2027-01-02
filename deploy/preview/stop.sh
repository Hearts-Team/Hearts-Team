#!/bin/sh
set -eu
for name in hearts-cu-api hearts-cu-worker; do
    if [ "$(docker inspect "$name" --format '{{index .Config.Labels "hearts.preview"}}' 2>/dev/null || true)" = ahndokr ]; then
        docker stop --timeout 15 "$name"
        docker rm "$name"
    fi
done
