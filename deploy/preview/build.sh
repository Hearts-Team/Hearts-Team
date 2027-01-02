#!/bin/sh
# Run in an isolated directory with only the preview files. No compose or team writes.
set -eu
cd "$(dirname "$0")"
test "$(uname -m)" = x86_64
test "$(df -Pm / | awk 'NR==2 {print $4}')" -gt 1750
test "$(awk '/MemAvailable:/ {print $2}' /proc/meminfo)" -gt 800000
mkdir -p build
cp Dockerfile browser-requirements.txt build/
curl --fail --silent --show-error --max-time 30 --location \
  https://raw.githubusercontent.com/microsoft/playwright/v1.66.1/utils/docker/seccomp_profile.json \
  -o seccomp.json
echo "cc3e61cabda6bbc1e53e54d27ba4d55a9d3be829b6dd1a596f4a7b31b1cc7849  seccomp.json" | sha256sum -c -
docker tag "$(docker inspect hearts-api-1 --format '{{.Image}}')" hearts-cu-base:local
docker build --pull=false -t hearts-cu-browser:local build
df -Pm /
python3 - <<'PY'
import json
profile=json.load(open("seccomp.json"))
# Keep the container's capabilities empty. Chromium must chroot its child user namespace.
profile["syscalls"].append({"names":["chroot"],"action":"SCMP_ACT_ALLOW"})
# Match Docker's ENOSYS fallback for glibc without allowing clone3.
profile["syscalls"].append({"names":["clone3"],"action":"SCMP_ACT_ERRNO","errnoRet":38})
with open("seccomp.chromium.json","w") as f: json.dump(profile,f)
PY
