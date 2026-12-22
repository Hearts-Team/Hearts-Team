#!/bin/sh
# Switch only the two labeled preview containers. 'candidate/' must contain the full module.
set -eu
cd "$(dirname "$0")"
: "${PREVIEW_HOST:?}" "${PREVIEW_DIGEST:?}" "${PREVIEW_EXPIRES:?}" "${BEDROCK_PROJECT_ID:?}"
for f in __init__ agent api profiles transport worker; do test -s "candidate/$f.py"; done
ready() {
    for i in $(seq 1 45); do
        if [ -S sockets/worker.sock ] && [ -S sockets/egress.sock ] &&
           [ "$(docker inspect -f '{{.State.Running}}' hearts-cu-worker)" = true ] &&
           [ "$(curl --max-time 2 -s -o /dev/null -w '%{http_code}' "http://$PREVIEW_HOST:18081/preview/me")" = 401 ]; then
            return 0
        fi
        sleep 1
    done
    return 1
}
backup="previous-$(date -u '+%Y%m%d%H%M%S')"
test ! -e "$backup"
sh stop.sh
mv code "$backup"
mv candidate code
if sh start.sh && ready; then
    echo "Previous preview saved at $backup"
else
    sh stop.sh
    mv code candidate
    mv "$backup" code
    sh start.sh
    ready
    exit 1
fi
