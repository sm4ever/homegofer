# Image officielle Playwright : Chromium et ses dépendances déjà installés.
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble
ENV PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "playwright==1.66.0"
COPY server.py .
# Utilisateur non-root fourni par l'image.
USER pwuser
EXPOSE 8000
CMD ["python", "server.py"]
