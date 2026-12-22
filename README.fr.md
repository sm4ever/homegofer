# HomeGofer

*[English version](README.md)*

Un assistant personnel auto-hébergé, à qui l'on parle sur Telegram. En anglais, un « gofer » est la personne qui fait les
courses et les démarches pour vous : celui-ci lit vos mails, suit votre agenda, navigue sur le web, commande la maison,
imprime, et demande votre accord avant toute action importante.

Il tourne sur votre propre serveur avec Docker et utilise Claude comme modèle.

> **⚠️ À lire avant d'installer.** HomeGofer peut lire vos mails et votre agenda, piloter un navigateur connecté à vos comptes,
> commander votre maison et exécuter des commandes sur un PC Windows. Un modèle d'IA peut se tromper, et une page web ou un
> mail peut chercher à le manipuler (injection de prompt). Les boutons Confirmer, les listes blanches et les secrets isolés
> réduisent ce risque, ils ne l'annulent pas. N'exposez jamais ses ports sur Internet, et lisez d'abord
> [docs/security.md](docs/security.md) (en anglais).
>
> Projet personnel publié tel quel, sans garantie ni support.

## Ce qu'il fait

- **Conversation :** texte, messages vocaux, photos et documents, avec une mémoire à long terme
- **Web :** recherche, navigateur isolé, et un second navigateur connecté à vos comptes, dont vous pouvez prendre la main
- **Google :** Agenda, Contacts et Gmail (chaque mail ne part qu'après un appui sur Confirmer)
- **Planification :** rappels, tâches récurrentes, briefing du matin, missions longues
- **Vie pratique :** colis, abonnements, voyages, budget, coffre de documents, PDF à remplir et à signer
- **Maison :** Home Assistant, imprimante IPP, PC Windows (réveil à distance, commandes, écran)
- **Médias :** Jellyseerr, Sonarr, Radarr, SABnzbd et qBittorrent

Le bot parle français.

## Installation

Il faut un serveur Linux avec Docker Compose, un token de bot Telegram et une clé API Claude. Ollama est nécessaire pour la
mémoire. Suivez [docs/installation.md](docs/installation.md).

Les guides détaillés sont en anglais : [utilisation](docs/usage.md), [architecture](docs/architecture.md),
[sécurité](docs/security.md), [sauvegarde et restauration](docs/backup-and-restore.md).

L'agent pour PC Windows n'est pas fourni, seulement son [contrat HTTP](windows/pc-agent/API.md). Sans agent qui le respecte,
le pilotage du PC ne fonctionne pas.

## Licence

MIT, voir [LICENSE](LICENSE).
