# Manga Tracker

Application de suivi de mangas/manhwas/manhwas adultes, pensée pour compléter une
bibliothèque [Suwayomi](https://github.com/Suwayomi/Suwayomi-Server) + [Komga](https://komga.org/).

- Suwayomi fait foi pour la liste des mangas suivis : la synchronisation (manuelle ou
  automatique toutes les 24h) importe tout nouveau titre de la bibliothèque, met à jour le
  nombre de chapitres téléchargés, et copie les catégories Suwayomi (tes propres groupes
  "À suivre"/"Terminé"/...) sur chaque manga.
- Import initial (ou complémentaire) du fichier Excel de suivi (colonnes `Libraries`,
  `Titre Anglais`, `Titre Dossier Serveur`, `MangaUpdates.com (URL)`, `Last Scan`, `Statut
  du Manga`) — non-destructif, utile surtout pour le premier peuplement.
- Synchronisation automatique avec [MangaUpdates](https://www.mangaupdates.com/) (statut,
  auteur/artiste, genres, titres alternatifs, couverture, dernier chapitre) via son API
  publique — pas de clé requise. Le lien MangaUpdates est éditable à tout moment sur la
  fiche d'un manga (utile si le rattachement automatique s'est trompé, ou pour un titre
  fraîchement importé depuis Suwayomi qui n'en a pas encore).
- Si MangaUpdates ne trouve rien d'unique, la fiche manga tente ensuite [MangaDex](https://mangadex.org/)
  puis [AniList](https://anilist.co/) (même mécanique — lien direct ou recherche par
  titre avec confirmation manuelle si ambigu). Les trois sources sont affichées côte à côte
  avec leur propre lien et leur propre "dernier chapitre" ; MangaUpdates reste la source par
  défaut pour le calcul du retard (MangaDex peut être choisi manuellement à la place) ; AniList
  n'y participe jamais, son décompte de chapitres n'étant fiable qu'une fois la série
  terminée, mais reste utile en enrichissement (couverture, titres alternatifs).
- Intégration [Komga](https://komga.org/) (la bibliothèque de lecture) : récupère la vraie
  progression de lecture (chapitres lus vs juste téléchargés), pousse vers Komga les infos
  MangaUpdates qu'il n'a pas encore (résumé, genres, titres alternatifs — uniquement quand
  Komga n'a rien à cet endroit, jamais en écrasant), garde le lien MangaUpdates aligné des deux
  côtés, et affiche une box "Komga" sur chaque fiche (ID de série, titre, bibliothèque, dossier,
  lien MangaUpdates côté Komga vs ici, dernière synchro).
- Interface web simple (FastAPI + Jinja2 + HTMX, SQLite), packagée en image Docker. Le
  tableau de bord distingue le **Type** (Manga/Pornhwa, propre à cette appli) des
  **Catégories Suwayomi** (tes groupes de bibliothèque) comme deux filtres séparés.

## Lancer en local (développement)

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt   # ou .venv/bin/pip sous Linux/Mac
.venv/Scripts/python -m uvicorn app.main:app --reload
```

Ouvrir http://127.0.0.1:8000, puis "Import Excel" pour charger le fichier de suivi.

Lancer les tests : `.venv/Scripts/python -m pytest`

## Configuration

Copier `.env.example` en `.env` (ou définir les variables d'environnement directement,
par exemple dans `docker-compose.yml` ou le template Unraid) :

| Variable | Description | Défaut |
|---|---|---|
| `SUWAYOMI_URL` | URL de base de ton instance Suwayomi (sans `/api/graphql`) | vide (sync Suwayomi désactivée) |
| `SUWAYOMI_USERNAME` / `SUWAYOMI_PASSWORD` | Si Basic Auth activé sur Suwayomi | vide |
| `KOMGA_URL` | URL de base de ton instance Komga | vide (intégration Komga désactivée) |
| `KOMGA_API_KEY` | Clé API Komga (Settings > API Keys, compte ADMIN requis pour l'écriture) | vide |
| `SYNC_INTERVAL_HOURS` | Fréquence de sync MangaUpdates (+ MangaDex/AniList en repli) | 24 |
| `SUWAYOMI_SYNC_INTERVAL_HOURS` | Fréquence de réconciliation/import Suwayomi (voir ci-dessous) | 0.25 (15 min) |
| `KOMGA_SYNC_INTERVAL_HOURS` | Fréquence de la synchro Komga complète (liaison + progression + métadonnées) | 1 |
| `KOMGA_NEW_SERIES_INTERVAL_HOURS` | Fréquence de la liaison rapide des nouvelles séries Komga | 0.25 (15 min) |
| `LIBRARY_SYNC_INTERVAL_HOURS` | Fréquence de synchro des "Dossiers serveur" (voir la page Configuration) | 24 |
| `DISPLAY_TIMEZONE` | Fuseau horaire d'affichage des exécutions de tâches | `Europe/Paris` |
| `ENABLE_SCHEDULER` | Désactive les jobs automatiques (sync manuelle uniquement) | true |

Les variables `*_INTERVAL_HOURS` ne sont que des valeurs par défaut : la page **Configuration →
Planification de tâches** liste toutes les tâches planifiées (dernière/prochaine exécution,
avancement, bouton « Lancer ») et permet de changer leur fréquence (de 15 min à hebdomadaire,
ou désactivée). Ce choix est enregistré en base et prime sur la variable d'environnement.
| `LIBRARY_ROOT` | Chemin (côté conteneur) du partage NAS monté en lecture seule | `/library` |

### Komga

La correspondance entre un manga suivi et sa fiche Komga se fait, dans l'ordre : par l'ID de
série Komga déjà mémorisé sur la fiche (le seul lien vraiment stable), puis par lien
MangaUpdates commun, puis par nom de dossier exact (même NAS, même convention de nommage que
Komga), puis par titre approché. Une série Komga ne peut être reliée qu'à un seul manga. Seules
les bibliothèques Komga nommées `Manga` et `Pornhwa` sont parcourues, comme pour le partage NAS.

La box "Komga" de la fiche d'un manga permet aussi de saisir l'ID (ou de coller le lien
`http://…/series/<id>`) de la bonne série à la main : l'ID est vérifié dans Komga avant d'être
enregistré, puis **épinglé** — la synchro automatique ne le remplacera plus jamais par une
autre série (même hors des bibliothèques `Manga`/`Pornhwa`). Laisser le champ vide délie le
manga.

La synchro Komga a deux tâches planifiées : une passe rapide (toutes les 15 min par défaut)
qui ne relie que les séries Komga pas encore associées à un manga, et une synchro complète
(toutes les heures par défaut) qui rafraîchit aussi la progression de lecture et les
métadonnées. Toutes deux demandent d'abord à Komga de rescanner ses bibliothèques avant de
récupérer les séries, pour ne pas dépendre du scan interne de Komga. Suwayomi reste le point d'entrée pour ajouter/télécharger un manga —
une fois ajouté là-bas, MangaTracker le récupère puis le relie à Komga automatiquement, sans
action manuelle.

Le push de métadonnées vers Komga lors de la synchro planifiée/manuelle est strictement
non-destructif : un champ n'est envoyé que s'il est **vide et non verrouillé** côté Komga
(jamais s'il a déjà une valeur, qu'elle vienne de toi, d'un scan ComicInfo.xml, ou d'un autre
outil comme komf). Vérifié en direct sur une vraie bibliothèque (plus de 300 séries) : liens
MangaUpdates ajoutés sans toucher les liens déjà présents, résumé/genres/titres alternatifs
remplis seulement là où ils étaient réellement absents.

Seule exception, le lien MangaUpdates : c'est lui qui identifie la série des deux côtés, donc
si Komga pointe vers une **autre** série MangaUpdates que MangaTracker (lien périmé, posé par
komf avant une correction ici…), il est remplacé par le nôtre — les autres liens ne sont pas
touchés, et un champ "Liens" verrouillé dans Komga reste protégé (la box Komga le signale).
Corriger le lien MangaUpdates sur une fiche le pousse aussi tout de suite vers Komga.

### Identifier (remplace komf)

Le bouton "Identifier" sur la fiche d'un manga cherche son titre sur les 3 sources déjà
intégrées (MangaUpdates, MangaDex, AniList) en une seule requête, exactement le rôle que
jouait komf directement sur Komga — sauf que MangaTracker devient ici la source de vérité :
un résultat choisi met d'abord à jour la fiche locale (mêmes champs que le match manuel par
source), puis, si le manga est déjà lié à une série Komga, **écrase** ce que Komga a pour les
champs concernés (résumé, genres, titres alternatifs, lien MangaUpdates, tags Suwayomi,
couverture, auteur/dessinateur) — contrairement au push non-destructif ci-dessus. Un champ
verrouillé côté Komga (y compris au niveau d'un tome pour les auteurs) reste protégé dans
les deux cas ; le verrou existe pour ça.

Komga ne stocke pas d'auteur/dessinateur au niveau de la série (seulement par tome), donc ce
push-là parcourt tous les tomes de la série pour y remplacer les rôles "writer"/"penciller" —
les autres rôles déjà présents sur un tome (traducteur, lettreur, ...) sont laissés intacts.
La couverture est simplement re-téléchargée depuis l'URL de la source choisie et envoyée à
Komga comme nouvelle miniature sélectionnée. Ces deux endpoints Komga (upload de miniature,
metadata par tome) sont implémentés d'après la spec OpenAPI publique de Komga, mais n'ont pas
pu être vérifiés en direct sur une vraie instance comme le reste de ce module — à surveiller
au premier vrai test.

### Partage NAS ("Dossier serveur")

Pour que le champ "Dossier serveur" d'une fiche manga propose une vraie liste des dossiers
existants sur ton NAS (au lieu d'une simple saisie libre), et pour que les téléchargements
Suwayomi soient rangés automatiquement, monte le partage **en lecture/écriture** dans le
conteneur — il doit contenir les sous-dossiers `Manga`, `Pornhwa` et `Suwayomi/mangas` :

```yaml
volumes:
  - /mnt/remotes/192.168.1.41_Komga:/library
```

Sur Unraid (template natif, pas docker-compose) : édite le conteneur, **Add another Path**
avec Container Path `/library`, Host Path `/mnt/remotes/192.168.1.41_Komga`, Access Mode
"Read/Write".

### Rangement des téléchargements Suwayomi

Reprise du script Unraid `Suwayomi-Manga_Auto` : chaque CBZ de `/library/Suwayomi/mangas/<Source>/<Manga>/`
est renommé (`Ch_0005.cbz`, `Vol_0012.cbz`) puis déplacé dans `/library/Manga/<dossier>` ou
`/library/Pornhwa/<dossier>` selon le **type validé dans le menu Suwayomi** (plus de listes de
sources codées en dur). Ça se déclenche au clic sur « Valider » pour le manga concerné, et
régulièrement via la tâche « 📦 Rangement des téléchargements Suwayomi » (toutes les 30 min par
défaut, modifiable dans Planification de tâches). Règles :

- seuls les dossiers qui correspondent exactement à un manga suivi **et validé** sont touchés ;
- un CBZ modifié depuis moins de 2 min ou pas encore lisible (téléchargement en cours) attend le passage suivant ;
- un chapitre déjà présent n'est remplacé que si le nouveau a plus de pages, ou autant de pages et pèse plus ;
  sinon le nouveau va dans `/library/_Suwayomi_Conflicts/` (un doublon identique est simplement supprimé) ;
- chaque rangement est tracé dans l'Historique (source « 📦 Rangement ») ; le bouton « Simuler » du menu
  Suwayomi écrit le plan dans l'Historique sans rien déplacer. Sans ce montage, le champ reste un simple texte libre — la fonctionnalité est
entièrement optionnelle.

Si ta version de Suwayomi expose des noms de champs GraphQL différents de ceux utilisés
dans `app/services/suwayomi_client.py` (vérifié contre le code source du projet, pas contre
une instance réelle), une introspection GraphQL rapide contre ton serveur (`{ __schema { types { name } } }`
ou simplement l'explorateur GraphQL intégré à Suwayomi) permettra d'ajuster la requête.

## Déploiement sur Unraid

1. Le repo GitHub construit et publie l'image sur `ghcr.io/<toi>/manga_tracker` à chaque
   push sur `main` (voir `.github/workflows/docker-publish.yml`).
2. Sur Unraid, via le plugin **Docker Compose Manager** (ou manuellement) :
   - Copier `docker-compose.yml` dans un dossier de ton appdata (ex: `/mnt/user/appdata/manga-tracker/`).
   - Remplacer `build: .` par `image: ghcr.io/<toi>/manga_tracker:latest` si tu ne veux pas
     builder localement.
   - Ajuster `SUWAYOMI_URL` et `KOMGA_URL`/`KOMGA_API_KEY` avec les infos de tes instances.
   - `docker compose up -d`.
3. Le volume `./data` contient la base SQLite — à sauvegarder comme le reste de ton appdata.
4. Peuplement initial : soit importer l'Excel existant (`/import`), soit directement lancer
   une synchronisation Suwayomi (`/suwayomi`, bouton "Synchroniser maintenant") qui importe
   tout depuis la bibliothèque — les deux sont non-destructifs et peuvent se combiner.

## Attribution

Les données de statut/auteur/genres proviennent de [MangaUpdates](https://www.mangaupdates.com/)
et [AniList](https://anilist.co/) via leurs API publiques respectives. Cette application ne
republie pas leur contenu publiquement — usage strictement personnel/privé.

## Architecture

```
app/
├── main.py                  # FastAPI app, lifespan (DB + scheduler)
├── config.py                # Settings (variables d'env)
├── database.py               # Engine/session SQLite (SQLModel)
├── models.py                  # Manga, SyncLog
├── routers/pages.py            # Toutes les routes (pages + actions)
├── services/
│   ├── mangaupdates_client.py  # Décodage URL -> series_id, fetch, search fallback
│   ├── anilist_client.py        # Résolution (id/recherche) + enrichissement complémentaire
│   ├── mangadex_client.py        # Résolution (id/recherche) + dernier chapitre (fallback)
│   ├── suwayomi_client.py         # GraphQL: bibliothèque, genres, catégories, chapitres
│   ├── komga_client.py             # REST: séries, progression de lecture, push metadata
│   ├── library_client.py            # Liste les vrais dossiers du partage NAS monté
│   ├── excel_importer.py             # Import non-destructif de l'Excel
│   ├── matching.py                    # Normalisation + fuzzy match (rapidfuzz)
│   ├── sync_service.py                 # Orchestration : reconciliation/auto-import Suwayomi,
│   │                                     cascade MangaUpdates -> MangaDex -> AniList, sync Komga
│   └── scheduler.py                     # Jobs périodiques (APScheduler)
├── templates/                       # Jinja2 + HTMX + Pico.css (vendored, pas de CDN)
└── static/
```
