FROM python:3.11-slim

ENV HOME=/root \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates fonts-noto-cjk libatomic1 tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && CHROME_BIN=$(ls -d /root/.cache/ms-playwright/chromium-*/chrome-linux*/chrome | head -n 1) \
    && ln -sf "$CHROME_BIN" /usr/local/bin/playwright-chrome

COPY . .

RUN mkdir -p /app/data

EXPOSE 8080

CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8080", "--log-level", "info"]
