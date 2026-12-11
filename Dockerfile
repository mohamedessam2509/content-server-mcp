# syntax=docker/dockerfile:1
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install the project first, on its own layer, so a code change does not
# re-resolve dependencies.
COPY pyproject.toml README.md ./
COPY content_server_mcp ./content_server_mcp
RUN pip install --no-cache-dir . && \
    useradd --create-home --uid 10001 connector && \
    mkdir -p /data/renditions && chown -R connector:connector /data

USER connector
ENV CSM_DB_PATH=/data/mirror.db \
    CSM_RENDITION_CACHE_DIR=/data/renditions

# stdio is what an MCP client launches; the port is only used when the operator
# chooses the streamable-http transport.
ENTRYPOINT ["content-server-mcp"]
CMD ["serve", "--transport", "stdio"]
