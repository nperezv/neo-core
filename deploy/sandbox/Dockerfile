FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        gcc \
        git \
        golang-go \
        jq \
        libc6-dev \
        make \
        nodejs \
        npm \
        ripgrep \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --upgrade pip \
    && pip install pytest ruff pyyaml ansible-core ansible-lint

RUN groupadd -g 10001 sandbox \
    && useradd -u 10001 -g 10001 -m -s /bin/bash sandbox \
    && mkdir -p /workspace /run/neo-sandbox /opt/sandbox \
    && chown -R 10001:10001 /workspace /run/neo-sandbox /opt/sandbox \
    && chmod 0775 /workspace /run/neo-sandbox \
    && git config --system --add safe.directory '*'

COPY deploy/sandbox/runner.py /opt/sandbox/runner.py

USER 10001:10001
WORKDIR /workspace

CMD ["python3", "/opt/sandbox/runner.py"]
