FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir "aiohttp>=3.14,<4" && useradd -u 1002 -M google
WORKDIR /app
COPY server.py .
USER 1002:1002
CMD ["python", "server.py"]
