FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/app/data/bot.db

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

RUN groupadd --gid 10001 bot && \
    useradd --uid 10001 --gid bot --no-create-home bot && \
    install -d -m 0750 -o bot -g bot /app/data /app/live /app/research

COPY bot/ ./bot/

USER 10001:10001
CMD ["python", "-m", "bot.worker"]
