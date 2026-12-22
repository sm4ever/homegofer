FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# ghostscript : conversion PDF -> format de l'imprimante si elle n'accepte pas le PDF tel quel
RUN apt-get update && apt-get install -y --no-install-recommends ghostscript && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
RUN pip install --no-cache-dir "aiohttp>=3.14,<4" "pillow>=11,<13"
COPY server.py .
USER 1002:1002
EXPOSE 8080
CMD ["python", "server.py"]
