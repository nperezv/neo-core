FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY sql ./sql

ARG NEO_FAMILY_VOICE=0
RUN pip install --upgrade pip && \
    if [ "$NEO_FAMILY_VOICE" = "1" ]; then pip install '.[family]'; else pip install .; fi

EXPOSE 8080

CMD ["uvicorn", "neo_core.main:app", "--host", "0.0.0.0", "--port", "8080"]
