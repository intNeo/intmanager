FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ENV_FILE=/app/config/.env \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY --from=node /usr/local/bin/node /usr/local/bin/node

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tzdata \
        ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install \
    --no-cache-dir \
    --no-compile \
    --only-binary=:all: \
    -r requirements.txt

COPY . .

CMD ["python", "bot.py"]