FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# непривилегированный пользователь; /app/data — каталог базы SQLite
RUN useradd --create-home --uid 10001 bot \
    && mkdir -p /app/data && chown -R bot:bot /app
USER bot

# ВАЖНО: на хостинге подключите постоянный диск (volume) к /app/data,
# иначе при каждом переразвёртывании база (прогресс) будет теряться.
VOLUME ["/app/data"]

# Бот работает через long polling — входящие порты не нужны.
CMD ["python", "main.py"]
