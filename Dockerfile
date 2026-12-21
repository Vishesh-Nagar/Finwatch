FROM python:3.12-slim

# Prevent Python from writing .pyc and buffer stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install system dependencies if required
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code
COPY bot/ ./bot/

# Run as non-root user
RUN useradd -m appuser && chown -R appuser /app
USER appuser

# Expose port for health check
EXPOSE 10000

# Run bot (webhook mode when WEBHOOK_URL/RENDER_EXTERNAL_URL is set, else polling)
CMD ["python", "-m", "bot.main"]
