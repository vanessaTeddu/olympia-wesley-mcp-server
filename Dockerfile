FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    MCP_AUTH=token \
    APP_HOST=0.0.0.0 \
    APP_PORT=8100

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && mkdir logs \
    && chown 10001:10001 logs

COPY bundle_mcp ./bundle_mcp
COPY bundle_app ./bundle_app
COPY bundles ./bundles
COPY client ./client
COPY portal ./portal
COPY mcp_common.py ./mcp_common.py
COPY reports_mcp ./reports_mcp
COPY alerts_mcp ./alerts_mcp

USER 10001:10001
EXPOSE 8000 8100
CMD ["python", "-m", "bundle_mcp.server"]
