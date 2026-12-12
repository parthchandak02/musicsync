FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MUSICSYNC_DATA_DIR=/data UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable && useradd --system --uid 10001 --home /data musicsync \
    && mkdir -p /data && chown musicsync /data
USER musicsync
VOLUME /data
EXPOSE 8821
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8821/api/health')"
CMD ["/app/.venv/bin/musicsync", "serve", "--host", "0.0.0.0", "--port", "8821"]
