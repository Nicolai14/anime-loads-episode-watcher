FROM python:3.11-slim

WORKDIR /app

# Abhaengigkeiten fuer den Chromium von Playwright
RUN apt-get update && apt-get install -y --no-install-recommends \
    libxss1 libnss3 libnspr4 \
    libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
    libdbus-1-3 libxkbcommon0 libxcomposite1 libxdamage1 \
    libxfixes3 libxrandr2 libgbm1 libasound2 libatspi2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY monitor.py api.py ./

RUN mkdir -p /app/output && \
    useradd -m -u 1000 monitor && \
    chown -R monitor:monitor /app

USER monitor

# Browser als der User installieren, der ihn spaeter startet
RUN playwright install chromium

EXPOSE 8099

CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8099"]
