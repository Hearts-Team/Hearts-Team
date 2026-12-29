FROM python:3.13-slim
WORKDIR /service
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright PYTHONDONTWRITEBYTECODE=1
# The service and its health checks share the base image's standard library.
RUN python -m compileall -q -x '/site-packages/' /usr/local/lib/python3.*
COPY pyproject.toml uv.lock ./
RUN python -m pip install --no-cache-dir uv==0.14.0 \
    && uv sync --frozen --no-dev --extra browser --no-cache --no-python-downloads --compile-bytecode \
    && python -m pip uninstall -y uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 fonts-noto-cjk \
    && .venv/bin/playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o 10001 -g 10001 /run/hearts-browser/ipc
# Same pinned sandbox profile as the isolated browser preview.
ADD --checksum=sha256:cc3e61cabda6bbc1e53e54d27ba4d55a9d3be829b6dd1a596f4a7b31b1cc7849 https://raw.githubusercontent.com/microsoft/playwright/v1.66.1/utils/docker/seccomp_profile.json /tmp/playwright.json
RUN python - <<'PY'
import json
profile = json.load(open("/tmp/playwright.json"))
profile["syscalls"].extend([
    {"names": ["chroot"], "action": "SCMP_ACT_ALLOW"},
    {"names": ["clone3"], "action": "SCMP_ACT_ERRNO", "errnoRet": 38},
])
with open("/service/chromium-v1.json", "w") as f:
    json.dump(profile, f)
PY

RUN install -d -m 0700 -o 10001 -g 10001 /var/lib/hearts-llm
COPY app/ ./app/
RUN .venv/bin/python -m compileall -q app
# Groups metrics by deployed PR. Declared last so that it never invalidates a cached layer.
ARG HEARTS_RELEASE=
ENV HEARTS_RELEASE=$HEARTS_RELEASE
USER 10001:10001
EXPOSE 8000
CMD ["/service/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
