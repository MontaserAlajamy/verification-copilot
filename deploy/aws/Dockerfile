# Same as the repo Dockerfile plus the `aws` extra (boto3 for S3). Build from the app root: docker build -f deploy/aws/Dockerfile .
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra pdf --extra aws --no-install-project
COPY src ./src
COPY data ./data
RUN uv sync --frozen --no-dev --extra pdf --extra aws
RUN useradd -m app && mkdir -p /app/storage && chown app /app/storage
ENV STORAGE_DIR=/app/storage
USER app
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/healthz')"
CMD ["/app/.venv/bin/uvicorn", "--factory", "eduverify.api:app_factory", "--host", "0.0.0.0", "--port", "8000"]
