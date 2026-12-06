FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
LABEL io.hass.version="0.0.5" io.hass.arch="amd64" io.hass.type="app" io.hass.name="Premier Energy Moldova" org.opencontainers.image.source="https://github.com/RomeoRG/premier-energy-md"
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN python -m playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache/pip
COPY main.py .
CMD ["python", "-u", "/app/main.py"]
