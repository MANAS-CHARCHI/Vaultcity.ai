FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    g++ \
    libpq-dev \
    python3-dev \
    curl \
    tesseract-ocr \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && curl -sSLf https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/main/eng.traineddata -o /usr/share/tesseract-ocr/5/tessdata/eng.traineddata || true

ENV TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata \
    FASTEMBED_CACHE_PATH=/opt/fastembed_cache

RUN pip install --no-cache-dir uv

COPY requirements.txt pyproject.toml ./
RUN uv pip install --system --no-cache -r requirements.txt && \
    mkdir -p /opt/fastembed_cache && \
    python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='BAAI/bge-small-en-v1.5', cache_dir='/opt/fastembed_cache')"

COPY . .

RUN useradd -m -u 1000 appuser && \
    chmod +x /app/entrypoint.sh && \
    chown -R appuser:appuser /app /opt/fastembed_cache

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/api/v1/health || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
