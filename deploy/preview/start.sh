#!/bin/sh
set -eu
cd "$(dirname "$0")"
: "${PREVIEW_HOST:?}" "${PREVIEW_DIGEST:?}" "${PREVIEW_EXPIRES:?}" "${BEDROCK_PROJECT_ID:?}"
test "$(df -Pm / | awk 'NR==2 {print $4}')" -gt 800
test "$(awk '/MemAvailable:/ {print $2}' /proc/meminfo)" -gt 930000
case "${1:-all}" in
    all) names="hearts-cu-api hearts-cu-worker" ;;
    worker) names="hearts-cu-worker" ;;
    *) exit 2 ;;
esac
for name in $names; do
    if docker container inspect "$name" >/dev/null 2>&1; then
        echo "Preview already running. Stop only the existing preview before replacing it."
        exit 1
    fi
done

install -d -o 10001 -g 10001 -m 0700 sockets
chmod 755 code
chmod 644 code/*.py
export PREVIEW_DIGEST PREVIEW_EXPIRES BEDROCK_PROJECT_ID
launch() {
    name=$1
    shift
    docker run -d --name "$name" --label hearts.preview=ahndokr \
        --user 10001:10001 --init --cap-drop ALL --security-opt no-new-privileges \
        --read-only --tmpfs /tmp:rw,nosuid,nodev,size=96m,mode=1777 \
        --log-opt max-size=1m --log-opt max-file=2 --pids-limit 160 \
        -v "$PWD/code:/service/app/interaction/computer_use:ro" \
        -v "$PWD/sockets:/run/hearts-browser" "$@"
}
launch hearts-cu-worker --network none --security-opt "seccomp=$PWD/seccomp.chromium.json" \
    --memory 512m --memory-swap 512m --cpus 0.65 --shm-size 128m \
    hearts-cu-browser:local /service/.venv/bin/python -m app.interaction.computer_use.worker
[ "${1:-all}" = worker ] && exit 0
launch hearts-cu-api --network host --memory 320m --memory-swap 320m --cpus 0.45 \
    -e PREVIEW_DIGEST -e PREVIEW_EXPIRES -e BEDROCK_PROJECT_ID -e AWS_REGION=ap-northeast-2 \
    hearts-cu-browser:local /service/.venv/bin/uvicorn app.interaction.computer_use.api:from_env \
    --factory --host "$PREVIEW_HOST" --port 18081 --no-access-log --no-proxy-headers
