# Navigateur connecté : Chromium VISIBLE (écran virtuel) que l'utilisateur peut prendre en main via noVNC,
# avec un profil persistant. Piloté par server.py (Playwright) ; aucun secret ici hormis le mot de passe VNC.
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble
ENV PYTHONUNBUFFERED=1 DISPLAY=:99
RUN apt-get update && apt-get install -y --no-install-recommends xvfb x11vnc novnc websockify fluxbox \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
RUN pip install --no-cache-dir "aiohttp>=3.14,<4" "playwright==1.66.0"
COPY server.py start.sh ./
RUN chmod 755 start.sh
USER pwuser
EXPOSE 6080 8000
CMD ["/srv/start.sh"]
