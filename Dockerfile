# Cloud Run image for the existing Python/FastAPI + aiohttp + FFmpeg application.
# Build from the repository root: docker build -t nexora-studio .
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/tmp/nexora_data

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ffmpeg \
       fontconfig \
       fonts-noto-core \
       fonts-dejavu-core \
       ca-certificates \
       curl \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

COPY . .

# Cloud Run injects PORT. RENDER_EXTERNAL_URL must be set to the deployed
# service URL because the existing Telegram webhook lifecycle uses it.
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn bot:web_app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers"]
