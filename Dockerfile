FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && mkdir logs \
    && chown 10001:10001 logs

COPY bundle_mcp ./bundle_mcp
COPY bundles ./bundles
COPY client ./client
COPY inventory ./inventory

USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "bundle_mcp.server"]
