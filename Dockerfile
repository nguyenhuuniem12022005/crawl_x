# syntax=docker/dockerfile:1
FROM python:3.12-slim

# Bien moi truong mac dinh
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    TWS_TELEMETRY=0 \
    DO_NOT_TRACK=1 \
    TWS_LOG_LEVEL=WARNING

WORKDIR /app

# Cai dependencies truoc de tan dung Docker cache
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code
COPY src/ ./src/
COPY .env.example .

# Tao thu muc data (se duoc mount bang volume)
RUN mkdir -p data

# Port UI
EXPOSE 8765

# Mac dinh: chay Web UI lang nghe tren tat ca interface
CMD ["python", "-m", "src.x_crawl_ui", "--host", "0.0.0.0", "--port", "8765"]
