FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv

WORKDIR /app
COPY pyproject.toml /app/pyproject.toml
COPY shared /app/shared
COPY text-to-speech /app/text-to-speech
COPY voice-studio /app/voice-studio

WORKDIR /app/voice-studio
RUN uv sync --frozen --no-dev

ENV HOME=/tmp
CMD [".venv/bin/uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
