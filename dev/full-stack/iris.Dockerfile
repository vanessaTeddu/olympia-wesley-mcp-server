# IRIS's backend for this machine only. IRIS's own image does not build on Apple chips (three packages must be compiled
# there) and also carries the bots' browser, which is not needed here. Build context: the IRIS checkout.
FROM python:3.13-slim-trixie

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc libc6-dev curl libgl1 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY docker/requirements.lock /tmp/
RUN pip install --require-hashes --no-deps -r /tmp/requirements.lock
COPY app/ /iris/app/
# A small model on this machine needs longer than IRIS's 30 seconds just to read a question with all the tools.
RUN sed -i 's/^LM_TIMEOUT_S = 30\.0$/LM_TIMEOUT_S = 300.0/' /iris/app/backend/app/shared/ai/gateway.py \
    && grep -qx 'LM_TIMEOUT_S = 300.0' /iris/app/backend/app/shared/ai/gateway.py
RUN mkdir -p /iris/app/backend/data
WORKDIR /iris/app/backend
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
