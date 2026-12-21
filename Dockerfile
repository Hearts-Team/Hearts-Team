FROM python:3.13-slim
WORKDIR /service

RUN python -m pip install --no-cache-dir uv==0.14.0
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache --no-python-downloads

COPY app/ ./app/
USER 10001:10001
EXPOSE 8000
CMD ["/service/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
