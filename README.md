# diun-dispatcher

> Webhook bridge between [Diun](https://crazymax.dev/diun/) and [Coolify](https://coolify.io/) — automatically redeploy containers when a new image is available, with notifications via [Apprise](https://github.com/caronc/apprise).

Receives image update notifications from Diun, automatically triggers redeployment in Coolify by matching container images, and sends notifications to your preferred channels (Pushover, ntfy, Telegram, Discord, Slack, etc.).

## How it works

```
Diun (multiple servers)
           ↓
      POST /webhook
           ↓
  diun-dispatcher
      ↙         ↘
Coolify API   Apprise
  (deploy)   (notify)
      ↓
 poll status
 until it is back
      ↓
   Apprise
```

1. **Diun** detects a new container image and sends a POST webhook
2. **diun-dispatcher** queries Coolify API to find the service using that image
3. **Coolify** redeploys the service with the new image
4. **Apprise** sends a notification with deployment status and manual deploy link

By default the dispatcher only *notifies*, with a one-click deploy link. Set
[`AUTO_DEPLOY=true`](#automatic-deployments) and it redeploys by itself, then tells
you once Coolify reports the deployment as finished.

## Quick start

### Docker

```bash
docker run -d \
  --name diun-dispatcher \
  -p 8000:8000 \
  -e COOLIFY_API_URL="https://coolify.example.com" \
  -e COOLIFY_TOKEN="your-coolify-api-token" \
  -e APPRISE_URLS="ntfy://ntfy.example.com/topic" \
  -e WEBHOOK_SECRET="your-secret-key" \
  ghcr.io/lgnap/diun-dispatcher:latest
```

### Docker Compose

See [`docker-compose.yml`](docker-compose.yml) for a complete example.

## Configuration

### Required environment variables

| Variable        | Description |
|-----------------|-------------|
| `COOLIFY_API_URL` | Base URL of your Coolify instance (e.g., `https://coolify.example.com`). **Not** `COOLIFY_URL` — Coolify reserves the `COOLIFY_*` namespace and would override it with the app's own FQDN. |
| `COOLIFY_TOKEN` | Coolify API token (generate in Settings → API): `read` + `deploy`, plus `read:sensitive` + `write` for the [virtual series](#virtual-series-follow-patches-without-a-series-tag) |

### Optional environment variables

| Variable              | Default | Description |
|-----------------------|---------|-------------|
| `AUTO_DEPLOY`         | `false` | Redeploy matched images automatically instead of only sending a deploy link (`true`/`1`/`yes`/`on`). See [Automatic deployments](#automatic-deployments) |
| `DATABASE_AUTO_DEPLOY` | `false` | With `AUTO_DEPLOY`, also restart [standalone databases](#standalone-databases) by itself (`true`/`1`/`yes`/`on`). Off: a notification with a deploy link |
| `DEPLOY_DEBOUNCE_SECONDS` | `60` | The batch window: the first automatic redeploy waits this long for the other updates of the same Diun burst; they are then redeployed one service at a time and reported in one message. See [Bursts](#bursts-one-window-one-service-at-a-time-one-report) |
| `DEPLOY_PAUSE_SECONDS` | `20` | Pause between two services redeployed one after the other (a burst, or the replay after a Coolify outage) |
| `WEBHOOK_SECRET`      | (none)  | Shared secret for webhook validation (validates `X-Diun-Secret` header) |
| `DISPATCHER_URL`      | (none)  | Your dispatcher URL for manual deploy links in notifications (e.g., `https://dispatcher.example.com`) |
| `APPRISE_URLS`        | (none)  | Comma-separated Apprise notification URLs (see examples below) |
| `NOTIFY_LEVEL`        | `all`   | `all` sends every notification; `failures` keeps only what went wrong (failed or stalled redeploy, failed rebuild or series upgrade, rejected webhook, image unknown to Coolify) and drops successes and announcements. See [Notification format](#notification-format) |
| `COOLIFY_PROBE_SECONDS` | `120` | While Coolify is unreachable, how often the dispatcher retries it. See [When Coolify is unreachable](#when-coolify-is-unreachable) |
| `IGNORE_CONTAINERS`   | (none)  | Comma-separated container names to skip (e.g., `test-app,staging-db`) |
| `SERIES_CHECK_HOUR`   | `5`     | Hour of the day (0-23, container time zone) of the daily virtual series check |
| `MAINTENANCE_WINDOW`  | *(unset)* | `HH:MM-HH:MM` (container time zone), for instance `04:00-05:30`: notifications raised in that window are held and one summary is sent when it closes. See [Maintenance window](#maintenance-window-one-summary-instead-of-a-night-of-notifications) |
| `CACHE_FILE`          | `/data/uuid_cache.json` | Path for UUID cache file. The other state files (`image_versions.json`, `rebuild_state.json`, `pending_redeploys.json`) live next to it, so `/data` must be a volume |
| `COOLIFY_RESOURCE_UUID` | (set by Coolify) | The Coolify uuid of the dispatcher's own service, injected into the container by Coolify. Used to restart the dispatcher last. See [Restarts and the dispatcher's own update](#restarts-and-the-dispatchers-own-update) |
| `CF_ACCESS_CLIENT_ID` | (none)  | Cloudflare Access client ID (if behind Cloudflare Access) |
| `CF_ACCESS_CLIENT_SECRET` | (none) | Cloudflare Access client secret |

### Apprise notification URLs

The dispatcher supports any Apprise notification service:

| Service   | URL format                           | Notes |
|-----------|--------------------------------------|-------|
| ntfy      | `ntfy://ntfy.example.com/topic`      | Self-hosted or ntfy.sh |
| Pushover  | `pover://USER_KEY@APP_TOKEN`         | Mobile notifications |
| Telegram  | `tgram://BOT_TOKEN/CHAT_ID`          | Bot must be in chat |
| Discord   | `discord://webhook_id/webhook_token` | Use webhook URL |
| Gotify    | `gotify://host/token`                | Self-hosted |
| Slack     | `slack://token-a/token-b/token-c`   | Using webhook |
| Email     | `mailto://user:pass@gmail.com`       | SMTP credentials |

**Full list:** https://github.com/caronc/apprise/wiki

Example with multiple services:
```bash
APPRISE_URLS="ntfy://ntfy.example.com/deployments,discord://webhook_id/token,slack://webhook"
```

## Setting up Diun

In each Diun instance, configure the webhook to point to your dispatcher:

```yaml
services:
  diun:
    image: crazymax/diun:latest
    hostname: production-server      # Fallback server name in notifications
    command: serve
    volumes:
      - "./data:/data"
      - "/var/run/docker.sock:/var/run/docker.sock"
    environment:
      - TZ=Europe/Paris
      - DIUN_WATCH_SCHEDULE=0 */6 * * *
      - DIUN_PROVIDERS_DOCKER=true
      - DIUN_PROVIDERS_DOCKER_WATCHBYDEFAULT=true
      - DIUN_NOTIF_WEBHOOK_ENDPOINT=https://dispatcher.example.com/webhook
      - DIUN_NOTIF_WEBHOOK_METHOD=POST
      - DIUN_NOTIF_WEBHOOK_HEADERS_X-Diun-Secret=your-secret-key
    restart: unless-stopped
```

### Key points

- **`hostname`** is a *fallback* server name for notifications. When the image matches a Coolify resource, the dispatcher uses the real server name Coolify reports instead; `hostname` is only shown when there is no match (otherwise Diun defaults it to the container id). Still worth setting a meaningful value (e.g., `production-server`).
- **`X-Diun-Secret`** header must match `WEBHOOK_SECRET` in dispatcher if validation is enabled
- **`DIUN_WATCH_SCHEDULE`** controls how often Diun checks for new images (cron format)

## How image matching works

When Diun sends a webhook with a container image (e.g., `ghcr.io/music-assistant/server:latest`):

1. **dispatcher queries** Coolify API to list all services and databases
2. **Compares** the image name against all deployed containers
3. **Finds matching service** by normalized image name
4. **Triggers redeploy** if found, pulling the image now published under the tag

### Image normalization

- `docker.io/my-app:latest` → `my-app`
- `ghcr.io/user/app:v1.0.0` → `user/app`
- `registry.example.com/app:tag` → `registry.example.com/app`

The dispatcher handles these automatically — no manual mapping needed.

## Automatic deployments

With `AUTO_DEPLOY=true`, a Diun **`update`** event that matches a Coolify service
triggers the redeploy by itself — no click needed — after a short wait
(`DEPLOY_DEBOUNCE_SECONDS`, see [Bursts](#bursts-one-window-one-service-at-a-time-one-report)). `IGNORE_CONTAINERS` still wins: an
ignored container is never deployed automatically.

### Standalone databases

A database created in Coolify as a resource of its own (not inside a service) is found
when no service runs the image: Diun reports its container under the **uuid of the
database**, and the database must run the very image reported (same repository, same
tag). Only an `update` is looked up; the tag is never changed.

- `AUTO_DEPLOY=true` and `DATABASE_AUTO_DEPLOY=true`: the database is restarted
  (`POST /api/v1/databases/{uuid}/restart`, which pulls the image), through the same
  queue as the services: same window, one resource at a time, one restart for several
  updates, same lock, followed until its status is back, one line in the common report
  (`- mariadb-main: 11.8.3 ⇒ 11.8.4 ✅`). A database that does not come back is a failure.
- otherwise: one notification with a deploy link, and nothing is restarted. With
  `AUTO_DEPLOY` on, it is sent even with `NOTIFY_LEVEL=failures`, since everything else
  redeploys by itself and this one waits for you.

`DATABASE_AUTO_DEPLOY` is off by default because a restart cuts every site that uses the
database for about 30 s. The Coolify token must be allowed to list and restart databases.
The `/deploy` link works for a standalone database too.

### Side containers of compose applications

A Coolify application built from a compose file (build pack `dockercompose`) can carry
side containers on a public image (`mysql:8.4`, `redis:7-alpine`). Coolify names them
`<service>-<application uuid>-<timestamp>`; when an `update` matches no service and no
database, the uuid in that name is looked up among the applications. If one matches **and
its compose file runs this very image** (same repository, same tag: `mysql:8.0` republished
while the compose uses `mysql:8.4` deploys nothing; an application whose compose file is
missing or unreadable is not deployed either), the **application is redeployed** (`POST /api/v1/deploy?uuid=`, which pulls the images), only
with `AUTO_DEPLOY=true` (no other flag), through the same queue, window and lock as the
services. Several side containers of one application in the same window make a single
deployment, followed until Coolify reports it finished, with one line per container in the
common report. A `new` event never deploys. Without `AUTO_DEPLOY`, a notification carries a
deploy link. The `/deploy?uuid=` link now deploys any application Coolify knows (still
protected by the secret). The report names a side container by its compose service (`db`).
A container whose name carries no known application uuid is reported as before ("no deploy
available"). The same checks apply when updates are replayed after a Coolify outage. The Coolify token
must be allowed to list and deploy applications.

### `update` deploys, `new` only informs

A redeploy always pulls the tag the Coolify resource is **configured** with; it never
changes that tag. So the two Diun statuses are handled differently:

| Diun status | Meaning | What the dispatcher does |
|---|---|---|
| `update` | the tag in service was republished (new digest) | redeploy (`AUTO_DEPLOY`), or notify with a deploy link |
| `update`, another tag | a republished series other than the one in service (listed by `watch_repo`) | nothing — resources are matched by repository, this would restart them for nothing |
| `new`, same tag as the resource | Diun recording an image it had not seen (fresh database, new container) | nothing — this used to redeploy every resource at once after a Diun reset |
| `new`, inside the series in service | a `1.27.4` for a resource pinned on `1.27` | nothing — it arrives by itself as an `update` of `1.27` |
| `new`, older tag | an earlier series listed by `watch_repo` | nothing |
| `new`, resource on a moving tag (`latest`, `stable`, `trixie`…) | any release | nothing — it reaches the resource as an `update` of that tag |
| `new`, no Coolify resource runs the repository | Coolify's own database, buildkit… | nothing — it cannot be upgraded from here, and every tag would look new |
| `new`, newer tag | a newer series is out | notify only, **never deploy**: change the tag in Coolify when you are ready |

This gives *patches automatically, majors on request*: pin each resource to a series
tag (`gitea/gitea:1.27`, `postgres:18-alpine`, `lycheeorg/lychee:v6`) rather than
`latest`, and let Diun also list the repository's series tags:

```
DIUN_DEFAULTS_WATCHREPO=true
DIUN_DEFAULTS_INCLUDETAGS=^v?\d+(\.\d+){0,2}$
DIUN_DEFAULTS_SORTTAGS=semver
DIUN_DEFAULTS_MAXTAGS=5
```

A republished `1.27` (a patch release) arrives as `update` and is deployed; a `1.28`
appearing arrives as `new` and is only announced. Including full versions (`x.y.z`)
also announces new releases for resources pinned on an exact version (`n8n:2.40.5` →
`2.40.6`), while releases inside a pinned series (`1.27.4` for `1.27`) stay silent. Tags are compared by their leading
numbers (`v1.27` → 1.27, `11.8-noble` → 11.8); a tag that does not start with a number
(`latest`, `alpine`) cannot be ordered and is always announced.

Outside the [virtual series](#virtual-series-follow-patches-without-a-series-tag) opt-in,
your compose files are left untouched: nothing is pinned or rewritten, and the image
pull is requested explicitly for that one deployment. An ordinary restart — from
Coolify's UI, or because the container came back up on its own — still deploys the
same content as before, so nothing updates behind your back.

To tell you when the deployment is **finished** — not merely started — the dispatcher
watches the resource: it notes the service's status before redeploying, then polls
`GET /api/v1/services/{uuid}` — every second for the first minute, where a restart
shows up as `starting`, then every 15 seconds — until the status leaves that baseline
and comes back to it **for 30 seconds in a row**. Coolify can report
`running:healthy` while the new container is still starting, and a version that
crashes a few seconds later must not count as deployed. A service that restarts faster than that may never show a
different status; after 60 seconds at its baseline the dispatcher concludes the
deployment succeeded and says the restart was too quick to observe.

The baseline is also how the dispatcher knows what "back" means. A service that
reported `running:healthy` has a healthcheck, so it must report healthy again; one
that reported `running:unhealthy` has none, and returning to `running` is all that can
be asked of it. Add a healthcheck to a service and the dispatcher automatically becomes
stricter about it — no configuration to change.

Coolify's webhook notifications are **not** used, and there is nothing to configure on
that side. Its documented triggers are a *deployment* completing, or a container that
"stops unexpectedly, restarts automatically, or reaches its automatic restart limit" —
none of which covers the restart the dispatcher requests.

What you get:

| Situation | Notification |
|-----------|--------------|
| The service came back to its baseline status | `✅ <container> … deployed`, with the status it came back with |
| The status never moved (restart finished between two polls) | the same line, 60 s after the redeploy, saying the restart was too quick to observe |
| Coolify refused the redeploy request | `❌ <container> … auto-deploy could not be triggered`, with a manual deploy link |
| The service never came back within 15 minutes | `❌ <container> … never came back (last status: …)`, with a manual deploy link |

These lines are not sent one by one: they are the lines of the single report that closes
the batch (below), titled `✅ N redeployed` or `❌ K of N redeploys failed`.

### Bursts: one window, one service at a time, one report

Several Diun instances usually report within seconds of each other. The first automatic
redeploy opens a window of `DEPLOY_DEBOUNCE_SECONDS` (default 60); every update arriving
meanwhile joins it. The services are then redeployed **one at a time**, each followed by
the wait until it is back, `DEPLOY_PAUSE_SECONDS` (default 20) apart, and **one report**
closes the batch, grouped by machine then by container (the Coolify service id is removed
from the name), with the version that was running and the one now deployed:

```
✅ 3 redeployed

**music-assistant**
 - meshmonitor: 4.2.0 ⇒ 4.2.1 ✅
 - redis: 7.4.1 ⇒ 7.4.2 ✅
**boum**
 - diun: 4.28.0 ⇒ 4.29.0 ❌ never came back (last status: exited)
```

The machine name is real **bold**, not `**asterisks**`: each notification service gets the
body in its own format. A service whose Apprise URL says `?format=html` (or `markdown`)
receives bold machine names; the others receive plain text. For Pushover, which is plain
text by default, write the URL as `pover://USER@TOKEN?format=html`.

A failed line carries the reason and the manual deploy link. Versions come from the
`org.opencontainers.image.version` label of the image published under its tag, or the tag
itself when the image has no such label, followed by the first 7 characters of the digest Diun
reported (`latest (3f2a9c1)`) so that a redeploy of the same tag still shows a change. The previous version is the last one the
dispatcher deployed, remembered in `image_versions.json` next to `CACHE_FILE` (`?` the
first time). A failure does not stop the next services. With `NOTIFY_LEVEL=failures`, the
report is only sent if something failed.

### One restart at a time per service

Coolify does not queue service restarts: two restart requests for one service run two
`docker compose up` at the same time, and they can trip over each other while
recreating the containers — down to two database containers left running on the same
data directory. Diun reports every image of a pass within a second or so, so a service
with several watched images (an `nginx` and a `php` built together, say) would be
restarted once per image, all at once.

So every restart the dispatcher requests holds a per-service lock, from the request
until the service is back (or given up on), and **at least 5 minutes** after the
request in any case: with `latest=true` Coolify first pulls the images while the old
containers still report healthy, so the service can look "back" before it was even
recreated — and a request that timed out on our side may still have been accepted:

- **automatic redeploys** wait `DEPLOY_DEBOUNCE_SECONDS` after the first update of a
  service; the other updates of that service arriving meanwhile, or while it waits for
  the lock, **join the same restart** (the webhook answers `auto-deploy-merged`, and the
  notification lists every container and image). An update arriving once the restart
  was requested schedules another one, run after the first is over: its image may have
  been published after the first restart pulled;
- **virtual series upgrades** (and their rollback) run under the same lock;
- **`/deploy`** does nothing while the service is being restarted, and says so on the
  page; otherwise it holds the lock until the service is back.

Only restarts requested through the dispatcher are coordinated: one started from
Coolify's UI at the same moment is not.

### Restarts and the dispatcher's own update

Diun reports an `update` only once, so a restart the dispatcher forgets would leave the service
outdated for good. The restarts waiting in the window or in the queue, and the updates missed
while Coolify was unreachable, are therefore kept in `pending_redeploys.json` next to
`CACHE_FILE` (so `/data` must be a volume). An entry is erased only once Coolify has accepted
its restart: a stop in the middle of a batch resumes at the right service, and a restart Coolify
refused or did not answer (for instance because the host just rebooted and Coolify is not up
yet) is reported as a failure but stays in the file and is tried again at the next start. An
entry older than 24 hours is abandoned at the start, with a warning in the log, so that a
restart that is always refused is not retried forever. At the next start the pending restarts
run as a batch of their own (no grouping window), closed by one report titled
`Resumed after a restart`; missed updates are replayed as soon as Coolify answers (the first
probe comes `COOLIFY_PROBE_SECONDS` after the start). `AUTO_DEPLOY` is read again at that
moment (changing a variable in Coolify restarts the dispatcher): without it, nothing is
restarted, one notification lists the pending resources with their deploy links, and they are
erased from the file; a standalone database also needs `DATABASE_AUTO_DEPLOY`. A missing,
unreadable or partly malformed file only logs a warning: the valid entries, pending restarts
and missed updates alike, are still resumed, and the malformed ones are dropped from the file.
The file holds no secret: deploy links are rebuilt on resume.

The time of each restart request is written to the file **before** the call to Coolify. A request
that got no answer (timeout, or the dispatcher stopped during the call) may nevertheless have been
accepted: the entry is kept, and at the next start the service is not restarted again until the
5-minute hold has elapsed since that original request (the service stays locked meanwhile, so
`/deploy` refuses it). Then, for every resumed entry, requested or not, the dispatcher waits until
the service is back at the status it had before (polled every 15 s, lock held): the lock that kept
its restarts apart lived in memory, so a restart accepted just before the stop, or a manual
`/deploy`, may still be running after the hold. A service already back restarts immediately; one
that is not back after 15 minutes is restarted anyway, with a warning in the log, since the update
may be what repairs it. An application is not waited for: Coolify queues its deployments.

When the dispatcher's own service (`COOLIFY_RESOURCE_UUID`, which Coolify injects into the
container) is part of a batch, it is restarted **last**: after the other services and after the
report, which says that the dispatcher restarts itself. That restart is not followed (the
process is replaced), so there is no outcome for it; if Coolify refuses it, a failure is
notified. This is the one exception to "erased once accepted": the dispatcher's entry is erased
just **before** the request, because Coolify may stop the container before the answer is
handled and the new container would otherwise restart itself again, in a loop. A refused
restart is therefore not retried at the next start: the failure notification carries the
deploy link. If the state file cannot be written (disk full, read-only `/data`), the dispatcher does **not** restart itself (it would restart at every start for 24 hours): a failure notification with the deploy link is sent instead. The same order applies when the updates are replayed after a Coolify outage. Without `COOLIFY_RESOURCE_UUID` the order is unchanged.

## Virtual series: follow patches without a series tag

Pinning on a series tag only works when the publisher publishes one. Some don't:
lychee (`v6.10.1`, no `v6` nor `v6.10`), mealie (`v3.21.0`), n8n (`2.40.5`). Pinned
on an exact version, they never receive anything. For those, add a label to the
service **in the compose Coolify holds**, and the dispatcher moves the tag itself,
within a limit:

| Label | Follows | From `v6.10.1` |
|---|---|---|
| `diun-dispatcher.follow=patch` | same major and minor | → `v6.10.4`, never `v6.11.0` |
| `diun-dispatcher.follow=minor` | same major | → `v6.11.0`, never `v7.0.0` |
| `diun-dispatcher.follow=announce` | same major, **announced, never applied** | `🆕 lychee v6.10.1 → v6.11.0 available`, with an apply link |
| (none) | nothing | current behaviour: announce only |

```yaml
services:
  lychee:
    image: lycheeorg/lychee:v6.10.1
    labels:
      - diun-dispatcher.follow=patch
```

Once a day (`SERIES_CHECK_HOUR`), for each labelled service, the dispatcher:

1. lists the tags the registry publishes (Docker Hub, ghcr.io and other public
   registries; private registries are not supported);
2. keeps those the policy allows, **of the same form** as the tag in service: same
   `v` prefix, as many numbers, same suffix — `-rc1`, `-beta`, `-amd64`, `-pc`
   tags are left out;
3. if the highest is newer: rewrites the **`image:` line only** of that service
   (`PATCH /api/v1/services/{uuid}`), reads the compose back to check nothing else
   changed (quotes Coolify adds do not count), restarts with
   `restart?latest=true` and watches the service as for an auto-deploy;
4. notifies `✅ lychee v6.10.1 → v6.10.4 applied`, or `❌ … failed` — in which case
   the original compose is put back (and restarted, if the new version had already
   been deployed).

`announce` is for a resource you want to hear about without handing over its
upgrades, whatever `AUTO_DEPLOY` says. Diun alone cannot do it: with
`diun.max_tags=1` it only reports the highest tag of the repository, so once a v7
is out, the patches of the v6 in service are never announced. Each new tag is
announced once (per dispatcher run); the link in the notification applies it
exactly as a `minor` policy would.

A Diun `new` event for a tag within the policy triggers that check right away
instead of the usual announcement; a tag beyond the policy (a new major) is
announced as before.

Safeguards:
- without `AUTO_DEPLOY`, nothing is applied: you get `🆕 … available` with a link
  (`GET /upgrade`) that applies it — once per proposed tag;
- `IGNORE_CONTAINERS` applies (the compose service name, or `<name>-<uuid>`);
- one upgrade at a time per resource, at most one attempt a day (the manual link
  included);
- never a major change, whatever the policy.

**Coolify token.** Reading a compose needs `read:sensitive` and rewriting it needs
`write`, on top of the `read` + `deploy` the dispatcher always needs: no Coolify
permission implies another. One token for everything: a second one would live
in the same container and protect nothing. Coolify's answer to the save carries the service's environment
variables in clear: the dispatcher never logs it.

**Diun filters.** Leave the Diun labels (`diun.include_tags`, `diun.max_tags`…)
alone: `include_tags` also applies to the tag in service, and the dispatcher reads
the registry itself, so a correction in an older major is found even when Diun
only follows the highest tag.

## Base images: rebuild the applications built on them

Coolify applications built from a Dockerfile (`FROM serversideup/php:8.4-fpm-nginx`)
are only rebuilt on a push. To rebuild them when their base is republished,
Diun watches the base through its **file provider**, and the entry names the
applications in its metadata:

```yaml
# DIUN_PROVIDERS_FILE_FILENAME=/etc/diun/bases.yml
- name: docker.io/serversideup/php:8.4-fpm-nginx
  notify_on:
    - update
  metadata:
    rebuild: <staging uuid>,<acc uuid>,<prod uuid>
    rebuild_series: v4
```

On an `update` of that image, the dispatcher:

1. reads the image's `org.opencontainers.image.version` label (linux/amd64) from
   the registry;
2. if its major differs from `rebuild_series` (or cannot be read), **announces
   only**: a base that moved to a new major is a planned upgrade, never an
   automatic one (the notification lists the applications by their Coolify name);
3. otherwise, with `AUTO_DEPLOY` on, deploys the applications **one at a time,
   in the listed order** (`POST /api/v1/deploy`), follows each deployment, and
   stops at the first one that does not finish: list staging before prod;
4. sends one notification with the outcome of each application.

If the dispatcher is restarted in the middle of a rebuild, it says so and **resumes where it
stopped** at the next start: the deployment in flight is awaited, the remaining applications
follow, and one report covers them all. The progress is kept in `rebuild_state.json` next to
`CACHE_FILE`, so `/data` must be a volume.

`new` events (first sighting of the entry) rebuild nothing. One run per base at
a time.

**One entry per base image**, listing every application built on it, in order:
a failure stops all the applications after it, whatever their project. A
second entry for the same image would not rebuild anything more. Base events
are refused when `WEBHOOK_SECRET` is not set, since the payload names the
applications to deploy. Coolify's `dockercompose` build pack always builds with `--pull`, so a
plain deployment picks up the new base.

## API endpoints

### POST `/webhook`

Receives Diun webhook events.

**Headers:**
- `X-Diun-Secret` (optional): Must match `WEBHOOK_SECRET` if set
- `Content-Type: application/json`

**Body:**
```json
{
  "hostname": "production-server",
  "status": "new",
  "image": "ghcr.io/music-assistant/server:latest",
  "metadata": {
    "ctn_names": "music-assistant"
  }
}
```

**Response:**
```json
{
  "ok": true,
  "uuid": "a1b2c3d4"
}
```

With `AUTO_DEPLOY`, `action` says what became of the event: `auto-deploy-scheduled` (a
restart will follow) or `auto-deploy-merged` (it joined a restart already waiting for
that service). Whether Coolify accepted the restart is reported by notification.

### GET `/deploy`

Manually trigger a redeployment. Used in notification links.

Deployments go through Coolify's `POST /api/v1/services/{uuid}/restart?latest=true` —
the API equivalent of *advanced → pull latest images and restart*. `POST /api/v1/deploy`
is **not** used: for compose-based services Coolify reuses the image it already has
locally, so it would redeploy exactly the content Diun just reported as outdated.

**Parameters:**
- `uuid` (string): Service UUID (short form cached, or full UUID)
- `secret` (string): Must match `WEBHOOK_SECRET`

**Response:**
```json
{
  "ok": true,
  "deployed": true
}
```

### GET `/upgrade`

Applies an upgrade proposed by the [virtual series](#virtual-series-follow-patches-without-a-series-tag)
check when `AUTO_DEPLOY` is off. Used in notification links.

**Parameters:** `uuid` (short or full service UUID), `service` (compose service
name), `tag` (target tag), `secret` (must match `WEBHOOK_SECRET`).

The dispatcher checks again that the tag is published, newer, and within the
service's policy (`400` otherwise), then runs the upgrade in the background; the
outcome arrives as a notification.

### GET `/health`

Health check endpoint.

**Response:**
```json
{
  "status": "ok"
}
```

## Notification format

Notifications include:

- **Server name** (from Diun hostname)
- **Container name**
- **Image name**
- **Deploy link** (if `DISPATCHER_URL` configured and `WEBHOOK_SECRET` set)

Example:
```
🆕 music-assistant — new image available

🖥️ Server: production-server
🖼️ Image: ghcr.io/music-assistant/server:latest
📦 Container: music-assistant

🚀 Deploy [a1b2c3d4]: https://dispatcher.example.com/deploy?uuid=...
```

### When Coolify is unreachable

If the Coolify API cannot be reached (tunnel cut, instance down), the dispatcher does not
send one notification per Diun alert:

1. The first failed call sends one `❌ Coolify unreachable — deployments paused` notification.
2. While Coolify is down, Diun alerts are answered `200` with `action: coolify-down`, without
   any Coolify call or notification. The image is only remembered (kept in `pending_redeploys.json`, so a
   restart of the dispatcher does not lose it). The daily series check is skipped.
3. Every `COOLIFY_PROBE_SECONDS` (default 120) the dispatcher retries Coolify.
4. When it answers, the updates reported meanwhile are handled as the webhook would have:
   - with `AUTO_DEPLOY`, an `update` of the tag in service is redeployed, one service at a time
     (a service with several missed images restarts once), `DEPLOY_PAUSE_SECONDS`
     apart. A `new` tag, an image unknown to Coolify and an update of another tag are not
     deployed. One single report at the end lists every outcome
     (`✅ Coolify is back — 3 redeployed`, or `❌ … 1 of 3 redeploys failed` with the reason);
     the usual per-service notifications are replaced by it;
   - without `AUTO_DEPLOY`, one `✅ Coolify is back` notification lists the missed updates.

### Only be notified of failures

`NOTIFY_LEVEL=failures` keeps the notifications that report a problem and drops the rest:

| Kept (failures) | Dropped |
|-----------------|---------|
| auto-deploy could not be triggered; service never came back; rebuild interrupted or stopped on a failure; series upgrade failed or compose unreadable; Coolify unreachable and back; webhook refused (invalid secret, invalid JSON, throttled to one per 10 min and reason); image Diun reports that no Coolify resource runs | ✅ redeploy done, ✅ rebuild done, ✅ series upgrade applied; new image / new version / deploy link; series proposals; base image announcements |

Dropped notifications still appear in the logs (`NOTIFY_LEVEL=failures, not sending: …`).
The default is `all`; an unknown value falls back to `all` with a warning. Since a quiet
dispatcher then means either "all went well" or "the dispatcher is down", consider an
external check on [`/health`](#get-health).

### Maintenance window: one summary instead of a night of notifications

Hosts that upgrade and reboot at night (unattended upgrades around 04:00, reboots around 04:30)
make the dispatcher see Coolify disappear and come back, services restart and batches resume.
Most of it resolves by itself, and the notifications bury the one that matters in the morning.

Set `MAINTENANCE_WINDOW=04:00-05:30` (local time of the container, so set `TZ`; a window may
cross midnight, `23:30-00:30`). While the window is open the dispatcher works as usual, but
every notification is **held** instead of sent. When the window closes, **one summary** is
sent, with the time of each held notification:

- **Still failing**: a failure that nothing fixed. A failed redeploy with no later success of
  the same resource, Coolify still unreachable, missed updates left to you, or any failure
  that names no resource. These come first, and the summary is then a failure: it is sent even
  with `NOTIFY_LEVEL=failures`.
- **Resolved during the window**: a failure followed, inside the window, by a success of the
  same resource (Coolify unreachable then back, a redeploy that failed then succeeded).
- **Other notifications**: successes and announcements (left out with `NOTIFY_LEVEL=failures`).

With nothing still failing the summary is an announcement, which `NOTIFY_LEVEL=failures` drops.
With nothing held, nothing is sent. Reports of several batches are listed one after the other,
not merged.

A failure that starts after the window is notified at once, as usual. A rejected webhook is
never held: it may be someone probing the endpoint.

The held notifications are kept in `held_notifications.json` next to `CACHE_FILE` (so `/data`
must be a volume): a reboot in the middle of the window loses nothing, and if the dispatcher is
down when the window closes the summary is sent at its next start. That file holds neither
`WEBHOOK_SECRET` nor the address of the dispatcher (deploy links are put back when the summary
is sent) nor the Coolify token. A malformed value of the variable logs a warning and turns the
feature off.

## Cloudflare Access

If your Coolify instance is protected by [Cloudflare Access](https://www.cloudflare.com/zero-trust/products/access/):

```bash
docker run -d \
  --name diun-dispatcher \
  -p 8000:8000 \
  -e COOLIFY_API_URL="https://coolify.example.com" \
  -e COOLIFY_TOKEN="your-token" \
  -e CF_ACCESS_CLIENT_ID="your-client-id" \
  -e CF_ACCESS_CLIENT_SECRET="your-client-secret" \
  -e APPRISE_URLS="ntfy://..." \
  ghcr.io/lgnap/diun-dispatcher:latest
```

The dispatcher automatically adds required Cloudflare Access headers to API requests.

## Architecture

### Caching

- **UUID mappings** are cached in-memory with disk persistence
- Cache entries expire after 7 days
- Max 100 concurrent cache entries
- Zero per-request disk I/O — lookups are O(1)
- Automatically loaded at startup, saved at shutdown

### Performance

- Image matching is O(n) where n = total containers in Coolify
- Cache lookups are O(1)
- No persistent database needed

## Troubleshooting

### Webhook not received

- Check firewall rules and port forwarding (default: `8000`)
- Verify DNS resolution: `curl https://dispatcher.example.com/health`
- Check dispatcher logs: `docker logs diun-dispatcher`

### "No application found for image"

- Verify image name matches exactly (case-sensitive)
- Check Coolify API token has correct permissions
- Run `docker logs` to see Coolify API response

### Notification not sent

- Verify `APPRISE_URLS` format is correct
- Test Apprise URL: `docker run caronc/apprise apprise -b "test" "your-url"`
- Check logs for Apprise errors

### Cloudflare Access errors

- Verify `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET` are correct
- Ensure tokens have access to Coolify API endpoint

## License

MIT
