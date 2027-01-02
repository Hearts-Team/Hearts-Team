# Use a separate tag pointing to the already deployed, immutable dev image.
ARG BASE_IMAGE=hearts-cu-base:local
FROM ${BASE_IMAGE}
USER root
WORKDIR /service
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
# Only the additional Linux x86_64 Python 3.13 wheels from uv.lock are needed.
COPY browser-requirements.txt /tmp/browser-requirements.txt
RUN uv pip install --no-cache --require-hashes --only-binary :all: \
        --python /service/.venv/bin/python -r /tmp/browser-requirements.txt \
    && apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 fonts-noto-cjk \
    && /service/.venv/bin/playwright install --with-deps --only-shell chromium \
    && apt-get clean && rm -rf /var/lib/apt/lists/* /tmp/browser-requirements.txt
USER 10001:10001
