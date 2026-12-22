# Contrat HTTP de l'agent Windows HomeGofer

L'agent tourne **dans la session de l'utilisateur** (démarrage à l'ouverture de session), écoute sur
`0.0.0.0:8765`, et le pare-feu Windows n'autorise que **l'IP du serveur**, profil **Privé**.
Il n'est appelé que par le service `pcbridge` du serveur ; c'est le serveur qui applique les règles (lecture seule
directe, tout le reste après Confirmer dans Telegram). L'agent exécute ce qu'on lui demande, sans jugement.

## Authentification

Chaque requête porte `Authorization: Bearer <jeton>` ; sinon **401**. Le jeton (32 octets aléatoires, base64url)
s'obtient à l'installation par **appairage** : l'utilisateur tape `/pc appairer` dans Telegram et reçoit un code à
6 chiffres valable 10 min ; le script d'installation l'envoie au serveur :

```
POST http://<IP du serveur>:6083/pair
{"code": "123456", "hostname": "MON-PC", "mac": "aa:bb:cc:dd:ee:01,aa:bb:cc:dd:ee:02", "port": 8765}
-> 200 {"token": "<jeton>"}        (usage unique ; 403 si code faux ou expiré)
```

Le serveur retient l'IP d'où vient la requête ; `mac` accepte plusieurs adresses séparées par des virgules ; un nouvel
appairage remplace l'ancien jeton.

Le jeton est rangé côté PC dans `%ProgramData%\HomeGofer\token` (ACL : SYSTEM, Administrateurs, l'utilisateur),
jamais affiché ni journalisé.

## Points d'entrée (tous en JSON)

### GET /status
```
{"hostname": "MON-PC", "locked": false, "idle_seconds": 42, "screen": {"width": 1920, "height": 1080},
 "gpu": {"name": "<nom du GPU>", "util_percent": 3, "mem_used_mb": 800, "mem_total_mb": 8192},
 "whisper_running": true, "woken_by_homegofer": false, "agent_version": "1"}
```
`locked` : session verrouillée (LogonUI au premier plan / poste verrouillé). `idle_seconds` : depuis la dernière
entrée clavier/souris locale (GetLastInputInfo).

### POST /run
Entrée : `{"command": "<PowerShell>", "timeout_s": 60}` (max 120).
Exécute `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command <command>` dans la session
utilisateur, sans fenêtre visible. Tue le processus au délai dépassé.
Sortie : `{"exit_code": 0, "stdout": "...", "stderr": "...", "duration_s": 1.2, "truncated": false}`
(stdout et stderr décodés en UTF-8, tronqués à 16 000 caractères chacun ; `truncated` à true si coupé).
Délai dépassé : `exit_code` -1 et « délai dépassé » dans stderr. /run et /status marchent session verrouillée.

### POST /screenshot
Entrée : `{"max_width": 1366, "max_height": 768}`.
Capture de l'écran principal, **réduite** pour tenir dans max_width × max_height (proportions gardées, jamais
agrandie), PNG. L'agent mémorise l'échelle pour les clics suivants.
Sortie : `{"png_base64": "...", "width": 1366, "height": 768, "scale": 0.7115}` (`scale` = largeur capture /
largeur réelle). Session verrouillée : **423** `{"error": "session verrouillée"}`.

### POST /zoom
Entrée : `{"region": [x0, y0, x1, y1]}` en coordonnées de capture. Renvoie la zone en pleine résolution,
réduite pour tenir dans 1366×768, même format que /screenshot.

### POST /input
Entrée : une action du toolset « computer » d'Anthropic, coordonnées en **pixels de la dernière capture**
(l'agent divise par `scale` avant d'agir) :
```
{"action": "left_click" | "right_click" | "middle_click" | "double_click" | "triple_click" |
           "left_click_drag" | "mouse_move" | "left_mouse_down" | "left_mouse_up" | "cursor_position" |
           "scroll" | "type" | "key" | "hold_key" | "wait",
 "coordinate": [x, y], "start_coordinate": [x, y], "text": "...", "scroll_direction": "up|down|left|right",
 "scroll_amount": 3, "repeat": 1, "duration": 1.0}
```
- `text` pour les clics/scroll = modificateurs (`shift`, `ctrl`, `alt`, `super`, ou `ctrl+shift`).
- `key` : noms du type `Return`, `Tab`, `Escape`, `BackSpace`, `Delete`, `Up`, `Page_Down`, `F5`, combinaisons
  `ctrl+s`, `alt+Tab`, `super` ; `repeat` 1 à 100.
- `hold_key` / `wait` : `duration` en secondes (300 max). Sans `coordinate`, l'action se fait au curseur.
- `type` : tape le texte tel quel (Unicode).
- Coordonnée hors de la capture : **400**. Pause de 0,3 s après chaque action.
- Sécurité : pyautogui FAILSAFE actif (souris dans un coin = arrêt) -> **409** `{"error": "failsafe"}` ;
  session verrouillée -> **423**.
Sortie : `{"ok": true, "result": "OK"}` (pour `cursor_position` : `"X=512, Y=384"` en coordonnées de capture).

### POST /launch
Entrée : `{"target": "notepad" | "C:\\chemin\\app.exe" | "https://exemple.fr"}` -> `Start-Process`.
Sortie : `{"ok": true}`.

### POST /power
Entrée : `{"action": "sleep" | "shutdown" | "lock"}` ; répond `{"ok": true}` **puis** agit (2 s après).

### POST /mark_wake
Entrée : `{}`. Indique que HomeGofer a réveillé le PC. L'agent remet alors le PC en **veille** après 30 min sans
entrée locale (GetLastInputInfo) **et** sans requête de HomeGofer. Le drapeau s'efface dès que l'utilisateur
touche au PC (il ne sera jamais mis en veille sous ses yeux).

## Codes d'erreur
401 jeton absent/faux · 400 requête invalide · 409 failsafe · 423 session verrouillée · 500 erreur interne
(`{"error": "..."}` toujours, sans données sensibles).
