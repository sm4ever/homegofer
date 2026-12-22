#!/bin/sh
# Écran virtuel + gestionnaire de fenêtres minimal + VNC (local au conteneur) + noVNC (port 6080) + contrôleur.
set -e
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &   # résolution modérée : moins de pixels à dessiner et à envoyer
sleep 1
fluxbox >/dev/null 2>&1 &
# VNC seulement en local ; mot de passe lu dans le secret (VNC n'en utilise que les 8 premiers caractères).
# Latence réduite : extension XDAMAGE utilisée (ne renvoie que les zones modifiées), attente courte entre images.
x11vnc -display :99 -localhost -forever -shared -rfbport 5900 -passwdfile /run/secrets/browser_vnc_password \
       -quiet -wait 5 -defer 5 -nonap >/tmp/x11vnc.log 2>&1 &
websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/websockify.log 2>&1 &
exec python /srv/server.py
