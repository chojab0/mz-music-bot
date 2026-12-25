FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Discord 음성 전송용 ffmpeg + opus + libsodium 설치
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
    libsodium23 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY bot.py .

# Render / Koyeb 무료 웹 티어 헬스체크용 포트 (환경변수 PORT 자동 사용)
CMD ["python", "bot.py"]
