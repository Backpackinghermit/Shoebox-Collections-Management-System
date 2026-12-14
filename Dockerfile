# Ephemeral Public Demo Dockerfile (ready for Hugging Face Spaces, Render, Koyeb, Fly.io)
FROM python:3.12-slim

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini run.py ./

# Ephemeral data directory in /tmp (wipes automatically on container restart)
ENV COLLECTIONS_DEMO_MODE=true \
    COLLECTIONS_DATA_DIR=/tmp/collections_demo_data \
    COLLECTIONS_HOST=0.0.0.0 \
    PORT=7860

EXPOSE 7860

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
