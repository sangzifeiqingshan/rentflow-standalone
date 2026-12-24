FROM node:24-alpine AS frontend-build
WORKDIR /frontend
RUN corepack enable && corepack prepare pnpm@11.25.0 --activate
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm run build

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8000

WORKDIR /app
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
       postgresql-client redis-tools tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim antiword \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --retries 5 --timeout 60 -r requirements.txt \
    && python -m pip check
COPY . .
COPY --from=frontend-build /frontend/dist /app/frontend/dist
RUN groupadd --gid 10001 mailpilot && useradd --uid 10001 --gid 10001 --no-create-home mailpilot \
    && mkdir -p /app/instance && chown -R mailpilot:mailpilot /app/instance
VOLUME ["/app/instance"]
EXPOSE 8000
USER mailpilot
CMD ["python", "app.py"]
