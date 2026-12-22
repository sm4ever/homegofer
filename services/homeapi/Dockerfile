FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
RUN pip install --no-cache-dir "aiohttp>=3.14,<4"
COPY server.py .
USER 1002:1002
EXPOSE 8080
CMD ["python", "server.py"]
