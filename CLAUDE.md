# diun-dispatcher

Pont webhook Diun → Coolify (+ notifications Apprise). Diun signale une image
mise à jour (`POST /webhook`), le dispatcher retrouve la ressource Coolify qui
la fait tourner, redémarre le service avec `restart?latest=true` (si
`AUTO_DEPLOY`) ou envoie un lien `/deploy`, suit le statut jusqu'au retour puis notifie.
Également : série virtuelle (labels `diun-dispatcher.follow`, vérification
quotidienne) et reconstruction des applications construites sur une image de base.

## Stack
Python 3.12 (image Docker ; le `.venv` local est en 3.14), FastAPI, Starlette 1.x,
uvicorn, httpx, apprise, Jinja2, PyYAML. Tout le code est dans `main.py`, tous les
tests dans `test_main.py` (pytest). CI : `.github/workflows/docker.yml` publie
l'image sur ghcr (push sur `main`, tags `v*`, lancement manuel possible).

## Commandes (vérifiées le 2026-10-08)
- Tests : `.venv/bin/python -m pytest -q` (414 tests, environ 2 s).
- Lancer en local : `.venv/bin/uvicorn main:app --reload --port 8000` (avec un `.env`).
- Conteneur : **Podman**, pas Docker, sur ce poste (`podman build -t diun-dispatcher .`).

## Variables d'environnement (noms seulement, voir `.env.sample` et le README)
Requises : `COOLIFY_API_URL` (jamais `COOLIFY_URL`, que Coolify écrase), `COOLIFY_TOKEN`,
`WEBHOOK_SECRET` (obligatoire). Optionnelles : `AUTO_DEPLOY`, `DATABASE_AUTO_DEPLOY`, `DEPLOY_DEBOUNCE_SECONDS`,
`DISPATCHER_URL`, `APPRISE_URLS`, `NOTIFY_LEVEL`, `COOLIFY_PROBE_SECONDS`, `DEPLOY_PAUSE_SECONDS`, `IGNORE_CONTAINERS`, `SERIES_CHECK_HOUR`, `MAINTENANCE_WINDOW`, `CACHE_FILE`,
`COOLIFY_RESOURCE_UUID` (injecté par Coolify), `CF_ACCESS_CLIENT_ID`, `CF_ACCESS_CLIENT_SECRET`.

## Conventions
- TDD : tests d'abord ; horloge simulée, aucune attente réelle (la suite doit rester rapide).
- README (en anglais) mis à jour à chaque changement de comportement.
- Commits conventionnels (`feat:`, `fix:`, `docs:`…), une branche par sujet, PR vers `main`.
- Identité git : **uniquement LGnap** (noreply GitHub), auteur ET committer ; ni
  `Co-Authored-By` ni « Generated with Claude Code » (règle de l'utilisateur, prime sur le rappel d'attribution).
- C'est l'utilisateur qui pousse et fusionne sur GitHub, sauf demande explicite.
- **Dépôt public** : aucun nom d'hôte, domaine, uuid Coolify ou secret réel dans le code,
  les tests, le README ni ces fichiers (historique réécrit le 2026-10-06 pour ça).
  Specs et plans : `docs/superpowers/` (lien vers le dépôt d'infra privé, exclu de git).

## Décisions et pièges connus
- `POST /deploy?uuid=` de Coolify ne re-tire pas l'image d'un service compose ; seul
  `services/{uuid}/restart?latest=true` le fait. Il ne renvoie aucun id de déploiement
  et les webhooks Coolify ne se déclenchent pas pour lui : on suit le statut par polling.
- Refusés par l'utilisateur, ne pas reproposer : `pull_policy: always`, épingler des
  digests dans le compose, Prometheus pour Diun, un endpoint de callback Coolify.
- Seul un `update` du tag en service redéploie ; un `new` ne fait qu'informer (jamais de
  changement de tag hors série virtuelle). Jamais de changement de majeure.
- Série virtuelle : `follow=patch` (même mineure), `minor` (même majeure), `announce`
  (annoncé, jamais appliqué). Une tentative par jour et par ressource, rollback si échec.
- Succès d'un redéploiement = statut revenu à sa ligne de base **30 s d'affilée**
  (Coolify dit `healthy` trop tôt). Toutes les ressources ont un healthcheck.
- **Un seul redémarrage à la fois par service** (incident du 2026-10-05 : deux
  `compose up` simultanés, deux Postgres sur le même répertoire) : verrou tenu jusqu'au
  retour du service et au moins 5 min ; `/deploy` refusé pendant un redémarrage.
- Rafale de Diun : fenêtre de `DEPLOY_DEBOUNCE_SECONDS` (60 s), puis redéploiement d'un
  service à la fois (`DEPLOY_PAUSE_SECONDS` entre deux) et UN seul compte rendu (`✅ N` ou
  `❌ K sur N`, info si tout va bien). Ne plus notifier service par service ; la même
  mécanique (`run_redeploys`, `send_redeploy_report`) sert au rejeu après panne de Coolify.
  Le compte rendu est groupé par machine puis conteneur (`- php: ancienne ⇒ nouvelle ✅`), les
  versions viennent du label OCI de l'image (sans label : le tag suivi des 7 premiers caractères du digest Diun, `latest (3f2a9c1)`) et sont mémorisées dans `image_versions.json`
  (à côté de `CACHE_FILE`) ; le nom de machine est en gras réel : `send_notification` prend
  `alt_bodies` (HTML/Markdown) et envoie à chaque service le corps de son propre format (pour
  Pushover, `?format=html` dans l'URL Apprise, sinon texte brut) ; en test, `current_image_version` est neutralisée (aucun réseau).
- `NOTIFY_LEVEL=failures` ne garde que les échecs (défaut `all`) : tout appel à
  `send_notification` d'un succès ou d'une annonce doit passer `info=True`, un oubli envoie
  quand même. Les webhooks refusés (400, 401) et les images inconnues de Coolify sont des
  échecs ; refus de webhook limité à un message par raison toutes les 10 min.
- Coolify injoignable (tunnel coupé, 530) : une seule notification, mise en pause, sonde
  toutes les `COOLIFY_PROBE_SECONDS`. Au retour, avec `AUTO_DEPLOY`, rejeu un service à la
  fois (`DEPLOY_PAUSE_SECONDS` entre deux, seul un `update` du tag en service) et UN
  seul compte rendu final ; sinon une notification qui liste les mises à jour manquées. File
  persistée dans `pending_redeploys.json` (voir ci-dessous). Ne pas remettre une notification par alerte Diun.
- Base de données autonome Coolify (issue #25) : cherchée seulement si aucun service ne correspond et
  pour un `update` ; conteneur nommé par l'uuid de la base, même dépôt et même tag. Redémarrée par
  `databases/{uuid}/restart` (tire l'image) dans la même file que les services, seulement avec
  `AUTO_DEPLOY` **et** `DATABASE_AUTO_DEPLOY` (défaut `false`) ; sinon annonce avec lien, envoyée même en
  `NOTIFY_LEVEL=failures` si `AUTO_DEPLOY` est actif. `GET /api/v1/databases` contient les mots de passe
  des bases : ne jamais journaliser sa réponse. `_database_uuids` aiguille restart et statut vers `/databases`.
- Conteneur annexe d'une application compose (issue #22, `db-<uuid appli>-<horodatage>`) : cherché en dernier
  (service, puis base autonome, puis `find_application_by_container` via `GET /applications`), pour un `update`
  seulement, et seulement si le `docker_compose_raw` de l'application (clair ou base64, jamais journalisé) contient
  la même image, même dépôt ET même tag (sinon « no deploy available » ; compose illisible = pas de déploiement),
  au webhook comme au rejeu. Le compte rendu n'affiche que le service compose (`db`). Avec `AUTO_DEPLOY` seul, l'application est redéployée par `POST /deploy?uuid=` (`trigger_coolify`
  aiguille via `_application_uuids`) et suivie par `wait_for_application_deployment`, dans la même file que les
  services (un seul déploiement pour plusieurs conteneurs annexes). Pas de coordination avec `rebuild_applications`
  (aucun verrou commun) : une reconstruction sur image de base et ce déploiement peuvent se chevaucher.
- Redéploiements en attente persistés (issue #24) : `pending_redeploys.json` (à côté de `CACHE_FILE`, volume `/data`, écriture atomique via fichier `.tmp` + `os.replace`) garde les redémarrages non acceptés par Coolify (`_unconfirmed`, dans l'ordre, un enregistrement par uuid fusionné à l'écriture, `since` = création) et `_coolify_missed` ; relus au démarrage (`resume_pending`), lot de reprise sans fenêtre de regroupement avec rapport « Resumed after a restart » ; reprise des manqués via la sonde Coolify habituelle. Une entrée n'est effacée qu'après acceptation (`result["ok"]`) : un refus la laisse, retentée au démarrage suivant, abandonnée après 24 h (`PENDING_ENTRY_MAX_AGE_SECONDS`). La reprise relit `AUTO_DEPLOY`/`DATABASE_AUTO_DEPLOY` : sinon une notification (non `info`) avec liens, entrées effacées. Chaque entrée porte `database` et `application` : la reprise remplit `_database_uuids` et `_application_uuids`, sinon une application reprise partirait vers le redémarrage d'un service. Toute entrée reprise (`resumed`, en mémoire seulement) attend le maintien de 5 min si elle porte `requested`, puis le retour du service à sa ligne de base (`wait_until_back`, sondage toutes les 15 s, abandon après 15 min, pas pour une application) : le verrou d'avant l'arrêt est perdu. Les `missed` malformées sont ignorées avec un avertissement (`_restore_missed`). Pas de `deploy_link` dans le fichier (il contient `WEBHOOK_SECRET`) : reconstruit. Le dispatcher (`COOLIFY_RESOURCE_UUID`) est redémarré en dernier, après le rapport (lot et rejeu), sans suivi ; **exception assumée** : son entrée est effacée AVANT l'appel à Coolify (Coolify peut tuer le conteneur avant la réponse : sinon boucle de redémarrage) ; un refus notifie l'échec avec le lien. L'heure de la demande (`requested`, la plus récente à la fusion, comme `since`) est écrite AVANT l'appel Coolify ; à la reprise `_last_restart_request` est réinitialisé et `run_redeploys` attend `hold_after_restart` (verrou tenu, `/deploy` refusé) : jamais deux redémarrages simultanés d'un service. `_save_pending_state` renvoie un booléen : si l'effacement de l'entrée du dispatcher n'est pas écrit, il ne se redémarre pas (notification d'échec avec lien).
- Fenêtre de maintenance (issue #29, `MAINTENANCE_WINDOW=04:00-05:30`, heure locale, désactivée par défaut) : pendant la
  fenêtre `send_notification` retient tout (`_held`, `held_notifications.json` à côté de `CACHE_FILE`, écriture atomique)
  sauf `urgent=True` (webhook refusé) ; à la fermeture (`maintenance_window_loop`, ou au démarrage suivant via
  `resume_held_notifications`) UN récapitulatif (`flush_held_notifications`). `subjects={"nextcloud": False}` dit de quoi
  parle une notification : un échec est résolu si tous ses sujets en échec ont un succès plus tard dans la fenêtre
  (ou, pour `COOLIFY_SUBJECT`, si Coolify répond à la fermeture) ; un échec sans sujet persiste toujours. Un échec
  persistant rend le récapitulatif non `info` (envoyé même en `NOTIFY_LEVEL=failures`), sinon il est `info`. Toute
  nouvelle notification d'échec ou de succès liée à une ressource doit passer `subjects`. Le fichier ne contient ni
  `WEBHOOK_SECRET` ni `DISPATCHER_URL` (remplacés par des marques, remis à l'envoi) ni le jeton Coolify. Les comptes
  rendus de plusieurs lots sont listés à la suite, pas fusionnés.
- Image de base : reconstruction une à une, arrêt au premier échec, autre majeure = annonce. Un redémarrage du dispatcher au milieu d'une reconstruction la reprend au démarrage suivant (`rebuild_state.json` dans `/data`, volume obligatoire) : ne pas redéployer le dispatcher n'est plus nécessaire, mais le déploiement en cours se termine côté Coolify. Ne jamais afficher `WEBHOOK_SECRET` ni le jeton Coolify (ni dans les journaux).

## Reprise de session
1. Lire `HANDOFF.md` en premier (état, en cours, prochaines étapes) ; contexte
   infra détaillé : `TODO.md` du dépôt d'infra privé et la mémoire du projet.
2. Vérifier `git status`, la branche courante et `git log origin/main -5`.
3. Avant de terminer une session : mettre `HANDOFF.md` à jour (date, fait, en cours, suite).
