# -*- coding: utf-8 -*-
import asyncio
import base64
import html as html_lib
import os
import json
import logging
import re
import apprise
import httpx
import time
import yaml
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


class SecretQueryFilter(logging.Filter):
    """Mask the secret query parameter of /deploy and /upgrade in uvicorn's access log."""

    PATTERN = re.compile(r"([?&]secret=)[^&\s]*")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self.PATTERN.sub(r"\1***", a) if isinstance(a, str) else a
                                for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(SecretQueryFilter())

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Starlette 1.0 removed on_event: startup and shutdown run here."""
    await startup_event()
    yield
    await shutdown_event()


app = FastAPI(title="Diun Webhook Dispatcher", lifespan=lifespan)

# Templates
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

# Static assets
STATIC_DIR = Path(__file__).parent / "static"

# UUID cache configuration
CACHE_FILE = Path(os.getenv("CACHE_FILE", "/data/uuid_cache.json"))
CACHE_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 days
CACHE_MAX_ENTRIES = 100
SHORT_UUID_LENGTH = 8

# In-memory cache (loaded from disk at startup)
_uuid_cache: dict = {}
_cache_dirty = False

# Recent deployments (in-memory only, no persistence)
_recent_deployments: list = []
MAX_RECENT_DEPLOYMENTS = 5

# Watching a redeploy we triggered: how often to ask Coolify for the resource
# status, how long to wait for it to come back, and how long to wait for the
# status to move at all before concluding the restart happened between two polls.
# Measured on a real service: restarted 7 s after the trigger, "starting" for
# ~6 s, then healthy. Polling every second during the grace window gives several
# samples of that transition; afterwards we only wait for a slow service, and
# hammering Coolify (which asks Docker on the server) every second would not help.
WATCH_FAST_INTERVAL_SECONDS = 1
WATCH_SLOW_INTERVAL_SECONDS = 15
WATCH_TIMEOUT_SECONDS = 15 * 60
WATCH_TRANSITION_GRACE_SECONDS = 60
# How long the status must hold before the redeploy counts as a success: Coolify
# can report running:healthy while the new container is still starting.
WATCH_STABLE_SECONDS = 30
# Diun reports every image of a pass within a second or so: wait this long after
# the first update of a service so that its other images join the same restart.
DEPLOY_DEBOUNCE_DEFAULT_SECONDS = 60.0
DEPLOY_PAUSE_DEFAULT_SECONDS = 20.0
# How long a service stays locked after a restart was requested, whatever the
# watch concluded: with latest=true Coolify first pulls the images while the old
# containers still report healthy, so "back to its baseline" can be seen before
# the containers are even recreated. Also covers a request that timed out on our
# side but that Coolify may still have accepted.
RESTART_MIN_HOLD_SECONDS = 5 * 60


# ---------------------------------------------------------------------------
# UUID Cache functions (in-memory with lazy disk persistence)
# ---------------------------------------------------------------------------

def _is_entry_expired(entry: dict, now: float = None) -> bool:
    """Check if a cache entry has expired"""
    if now is None:
        now = time.time()
    return (now - entry.get('timestamp', 0)) >= CACHE_TTL_SECONDS


def _clean_expired_entries() -> None:
    """Remove expired entries from in-memory cache"""
    global _uuid_cache
    now = time.time()
    original_size = len(_uuid_cache)
    _uuid_cache = {k: v for k, v in _uuid_cache.items() if not _is_entry_expired(v, now)}
    if len(_uuid_cache) < original_size:
        logger.info(f"Cleaned {original_size - len(_uuid_cache)} expired cache entries")


def _load_cache_from_disk() -> None:
    """Load UUID cache from disk into memory"""
    global _uuid_cache, _cache_dirty
    if not CACHE_FILE.exists():
        _uuid_cache = {}
        return
    try:
        with open(CACHE_FILE, 'r') as f:
            _uuid_cache = json.load(f)
        _clean_expired_entries()
        _cache_dirty = False
        logger.info(f"Loaded cache from disk: {len(_uuid_cache)} entries")
    except (FileNotFoundError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to load cache from disk: {e}")
        _uuid_cache = {}


def _save_cache_to_disk() -> None:
    """Save in-memory cache to disk"""
    global _cache_dirty
    if not _cache_dirty or not _uuid_cache:
        return
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(CACHE_FILE, 'w') as f:
            json.dump(_uuid_cache, f, separators=(',', ':'))
        _cache_dirty = False
        logger.info(f"Saved cache to disk: {len(_uuid_cache)} entries")
    except (IOError, OSError) as e:
        logger.error(f"Failed to save cache to disk: {e}")


def cache_uuid(uuid_short: str, uuid_full: str) -> None:
    """Cache a UUID mapping (in-memory, lazy disk persistence)"""
    global _uuid_cache, _cache_dirty
    now = time.time()

    # If at capacity, remove oldest entry
    if len(_uuid_cache) >= CACHE_MAX_ENTRIES:
        oldest_key = min(_uuid_cache.keys(), key=lambda k: _uuid_cache[k].get('timestamp', 0))
        del _uuid_cache[oldest_key]

    # Add new entry
    _uuid_cache[uuid_short] = {
        'uuid_full': uuid_full,
        'timestamp': now
    }
    _cache_dirty = True
    logger.info(f"Cached UUID: {uuid_short} → {uuid_full}")


def get_uuid_from_cache(uuid_short: str) -> str | None:
    """Retrieve full UUID from cache (O(1) in-memory lookup)"""
    global _uuid_cache, _cache_dirty

    if uuid_short not in _uuid_cache:
        return None

    entry = _uuid_cache[uuid_short]

    if _is_entry_expired(entry):
        # Remove expired entry
        del _uuid_cache[uuid_short]
        _cache_dirty = True
        return None

    return entry.get('uuid_full')


# ---------------------------------------------------------------------------
# Log environment configuration on startup
# ---------------------------------------------------------------------------

def log_environment_config():
    """Log which environment variables are configured (without exposing secrets)"""
    logger.info("=== Environment Configuration ===")

    # Check Coolify config
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    coolify_token = os.getenv("COOLIFY_TOKEN", "").strip()
    logger.info(f"COOLIFY_API_URL: {'✓ configured' if coolify_url else '✗ not configured'}")
    logger.info(f"COOLIFY_TOKEN: {'✓ configured' if coolify_token else '✗ not configured'}")

    # Check Cloudflare Access config
    cf_id = os.getenv("CF_ACCESS_CLIENT_ID", "").strip()
    cf_secret = os.getenv("CF_ACCESS_CLIENT_SECRET", "").strip()
    cf_configured = "✓ configured" if (cf_id and cf_secret) else "✗ not configured"
    logger.info(f"Cloudflare Access headers: {cf_configured}")

    # Check Apprise config
    apprise_urls = os.getenv("APPRISE_URLS", "").strip()
    apprise_count = len([u.strip() for u in apprise_urls.split(",") if u.strip()]) if apprise_urls else 0
    logger.info(f"APPRISE_URLS: {apprise_count} URL(s) configured")

    # Check webhook secret
    secret = os.getenv("WEBHOOK_SECRET", "").strip()
    logger.info(f"WEBHOOK_SECRET: {'✓ configured' if secret else '✗ not configured'}")

    # Check auto-deploy
    logger.info(f"AUTO_DEPLOY: {'✓ enabled' if is_auto_deploy_enabled() else '✗ disabled (manual link only)'}")

    logger.info(f"DATABASE_AUTO_DEPLOY: "
                f"{'✓ enabled' if is_database_auto_deploy_enabled() else '✗ disabled (manual link only)'}")

    # Check dispatcher URL
    dispatcher_url = os.getenv("DISPATCHER_URL", "").strip()
    logger.info(f"DISPATCHER_URL: {'✓ configured' if dispatcher_url else '✗ not configured'}")

    # Check ignore list
    logger.info(f"IGNORE_CONTAINERS: {len(ignored_containers())} container(s) to ignore")

    # Check the series follow-up (diun-dispatcher.follow labels)
    logger.info(f"SERIES_CHECK_HOUR: series check every day at {series_check_hour()}:00")

    if maintenance_window():
        logger.info(f"MAINTENANCE_WINDOW: notifications held during "
                    f"{os.getenv('MAINTENANCE_WINDOW', '').strip()}, one summary at the end")
    else:
        logger.info("MAINTENANCE_WINDOW: not set, notifications are sent as they come")

    logger.info("=== End Configuration ===\n")


# ---------------------------------------------------------------------------
# Config from environment variables
# ---------------------------------------------------------------------------

def get_env(key: str, required: bool = True) -> str:
    val = os.getenv(key, "").strip()
    if required and not val:
        raise RuntimeError(f"Missing required environment variable: {key}")
    return val


# ---------------------------------------------------------------------------
# Coolify unreachable
#
# When Coolify cannot be reached (tunnel cut, instance down), every Diun alert
# used to fail its own lookup and send its own notification. Now the first
# failure says so once and puts the dispatcher on hold: Diun alerts are only
# remembered (in memory), a probe retries Coolify periodically, and the return is
# announced once. With AUTO_DEPLOY, the updates missed meanwhile are then
# redeployed one service at a time, with a pause between two, and reported in a
# single message at the end; without it, the message lists them.
# ---------------------------------------------------------------------------
COOLIFY_DEFAULT_PROBE_SECONDS = 120
# When Coolify was first found unreachable (None: it answers)
_coolify_down_since: float | None = None
# Updates reported while it was down: image -> {container, status, hostname}
_coolify_missed: dict[str, dict] = {}


def coolify_is_down() -> bool:
    return _coolify_down_since is not None


def coolify_probe_seconds() -> int:
    raw = os.getenv("COOLIFY_PROBE_SECONDS", "").strip()
    if not raw:
        return COOLIFY_DEFAULT_PROBE_SECONDS
    try:
        seconds = int(raw)
    except ValueError:
        seconds = 0
    if seconds <= 0:
        logger.warning(f"COOLIFY_PROBE_SECONDS={raw} is not a positive number, "
                       f"using {COOLIFY_DEFAULT_PROBE_SECONDS}")
        return COOLIFY_DEFAULT_PROBE_SECONDS
    return seconds


def _coolify_down(reason: str) -> None:
    """Coolify did not answer: the first time, say so once and start probing."""
    global _coolify_down_since
    if coolify_is_down():
        return
    _coolify_down_since = time.time()
    send_notification(
        load_apprise_urls(),
        "❌ Coolify unreachable — deployments paused",
        f"⚠️ {reason}\n\nUpdates reported by Diun meanwhile are not deployed. The dispatcher "
        f"retries every {coolify_probe_seconds()} s and sends one message when Coolify is back.",
        subjects={COOLIFY_SUBJECT: False},
    )
    spawn(probe_coolify_until_back())


def _coolify_up(services: list[dict] | None = None) -> None:
    """Coolify answered: if it was down, announce the return once (or, with
    AUTO_DEPLOY, replay what was missed and announce it all in one report)."""
    global _coolify_down_since
    if not coolify_is_down():
        return
    _coolify_down_since = None
    missed = dict(_coolify_missed)
    _coolify_missed.clear()
    if missed and services is not None and is_auto_deploy_enabled():
        # The file keeps them until the replay has taken them over
        spawn(replay_missed(services, missed))
        return
    _save_pending_state()
    if missed:
        listed = "\n".join(f"• {name}: {image}" for image, name in missed.items())
        body = (f"{len(missed)} update(s) reported meanwhile were not deployed. "
                f"Redeploy them if needed:\n{listed}")
    else:
        body = "No update was reported meanwhile."
    send_notification(load_apprise_urls(),
                      f"✅ Coolify is back — {len(missed)} update(s) missed", body,
                      # Missed updates are left to the user: nothing in a window resolves that
                      subjects={COOLIFY_SUBJECT: True, **({"missed updates": False} if missed else {})})


async def replay_missed(services: list[dict], missed: dict[str, dict]) -> None:
    """Redeploy what Diun reported while Coolify was unreachable, as the webhook would
    have: only an "update" of the tag in service, one restart per service, one service
    at a time with a pause between two. One report at the end."""
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    token = os.getenv("COOLIFY_TOKEN", "").strip()
    groups: dict[str, dict] = {}
    notes: list[str] = []
    databases: list[dict] | None = None
    applications: list[dict] | None = None
    for image, event in missed.items():
        name = event["container"]
        if event["status"] != "update":
            notes.append(f"• {name}: new version {image_tag(image)} reported, nothing applied")
            continue
        hostname = event.get("hostname", "unknown")
        matched = find_service_by_image(services, image, name)
        uuid = matched.get("uuid") if matched else None
        if not uuid:
            if databases is None:
                databases = await get_coolify_databases(coolify_url, token)
            matched = find_database(databases, image, name)
            if matched:
                uuid, name = matched["uuid"], matched.get("name") or name
                if not is_database_auto_deploy_enabled():
                    notes.append(f"• {name}: database on {image}, DATABASE_AUTO_DEPLOY is off"
                                 + build_deploy_link(uuid).replace("\n\n", "\n  "))
                    continue
                server = database_server_name(matched) or hostname.split(".")[0]
            else:
                # A side container of a compose application: deployed with AUTO_DEPLOY alone
                if applications is None:
                    applications = await get_applications(coolify_url, token)
                uuid = find_application_by_container(applications, name, image)
                if not uuid:
                    notes.append(f"• {name}: no Coolify resource runs {image}")
                    continue
                matched, server = {}, hostname.split(".")[0]
        else:
            configured = find_configured_image(matched, image)
            if configured and image_tag(configured) != image_tag(image):
                continue  # another series than the one in service: nothing to do
            server = (matched.get("server") or {}).get("name") or hostname.split(".")[0]
        group = groups.setdefault(uuid, {
            "containers": [], "images": [], "items": [], "uuid": uuid,
            "baseline": matched.get("status", ""),
            "server": server, "deploy_link": build_deploy_link(uuid)})
        group["containers"].append(name)
        group["images"].append(image)
        group["items"].append((name, image))

    for _, group in groups.items():
        _track_unconfirmed(group)
    _save_pending_state()
    own = own_resource_uuid()
    queue = [g for g in groups.items() if g[0] != own]
    rows = await run_redeploys(coolify_url, token, lambda: queue.pop(0) if queue else None)
    restarting_self = own in groups
    await send_redeploy_report(
        rows, notes, heading="Coolify is back — ", always=True, ok_is_info=False,
        after=("The dispatcher restarts itself now; that restart is not followed."
               if restarting_self else ""))
    if restarting_self:
        await _restart_self(coolify_url, token, own, groups[own])


def coolify_down_response(container_name: str, image: str, status: str = "update",
                          hostname: str = "unknown") -> JSONResponse:
    """Answer a Diun alert received while Coolify is unreachable: remember it, stay silent."""
    _coolify_missed[image] = {"container": container_name, "status": status, "hostname": hostname}
    _save_pending_state()
    logger.info(f"Coolify unreachable, update of {image} ({container_name}) put on the missed list")
    return JSONResponse({"ok": True, "action": "coolify-down"})


async def probe_coolify_until_back() -> None:
    """Retry Coolify until it answers (the listing itself announces the return)."""
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    token = os.getenv("COOLIFY_TOKEN", "").strip()
    while coolify_is_down():
        await asyncio.sleep(coolify_probe_seconds())
        await get_coolify_applications(coolify_url, token)


async def get_coolify_applications(coolify_url: str, coolify_token: str) -> list[dict]:
    """Fetch all services/applications from Coolify API"""
    url = f"{coolify_url.rstrip('/')}/api/v1/services"
    cf_headers = get_cloudflare_headers()
    headers = {
        "Authorization": f"Bearer {coolify_token}",
        **cf_headers
    }

    # Log request details
    header_names = list(headers.keys())
    cf_enabled = "CF-Access-Client-Id" in headers
    logger.info(f"GET {url} | Headers: {header_names} | Cloudflare Access: {'enabled' if cf_enabled else 'disabled'}")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            logger.info(f"✓ Coolify services fetched: {len(data)} service(s)")
            _coolify_up(data)
            return data
    except Exception as e:
        logger.error(f"✗ Failed to fetch Coolify services: {e}")
        _coolify_down(f"Coolify did not answer: {e}")
        return []


# Standalone databases (a Coolify resource of its own, not part of a service): their
# uuids, so that a restart and a status read go to /databases instead of /services.
_database_uuids: set[str] = set()


async def get_coolify_databases(coolify_url: str, coolify_token: str) -> list[dict]:
    """Fetch the standalone databases from Coolify. Empty when the listing fails: it
    is only read after the services were listed, which is what tells Coolify is down.
    The payload carries the passwords of the databases: never log it."""
    url = f"{coolify_url.rstrip('/')}/api/v1/databases"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=_coolify_headers(coolify_token))
            resp.raise_for_status()
            data = resp.json()
            logger.info(f"✓ Coolify databases fetched: {len(data)} database(s)")
            return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning(f"Could not list the Coolify databases: {type(e).__name__}: {e}")
        return []


def find_database(databases: list[dict], image: str, container_name: str) -> dict | None:
    """The standalone database Diun reports: Coolify names its container by the uuid of
    the database, and it must run this very image (same repository, same tag)."""
    names = [name.strip() for name in container_name.split(",") if name.strip()]
    for database in databases:
        configured = database.get("image") or ""
        if (database.get("uuid") in names and configured
                and normalize_image(configured) == normalize_image(image)
                and image_tag(configured) == image_tag(image)):
            _database_uuids.add(database["uuid"])
            logger.info(f"Found matching standalone database uuid={database['uuid']} for image={image}")
            return database
    return None


def database_server_name(database: dict) -> str | None:
    return ((database.get("destination") or {}).get("server") or {}).get("name")


# Compose applications whose side containers (database, cache) Diun reported: their
# uuids, so that a redeploy goes to /deploy and is followed as a deployment.
_application_uuids: set[str] = set()

# <service>-<uuid of the application>-<timestamp>, how Coolify names the containers of
# a compose application
_SIDE_CONTAINER_RE = re.compile(r"-(?P<uuid>[a-z0-9]+)-\d{8}T\d{6}$")


def compose_images(raw: str | None) -> list[str] | None:
    """The image of every service of a compose file, None when the file is missing or
    unreadable. Coolify may hand the file over base64-encoded as well as plain."""
    if not raw or not raw.strip():
        return None
    candidates = [raw]
    try:
        candidates.append(base64.b64decode(raw, validate=True).decode())
    except ValueError:  # not base64 (binascii.Error and UnicodeDecodeError)
        pass
    for text in candidates:
        services = _load_compose(text).get("services")
        if isinstance(services, dict):
            return [str(service["image"]).strip() for service in services.values()
                    if isinstance(service, dict) and service.get("image")]
    return None


def find_application_by_container(applications: list[dict], container_name: str,
                                  image: str) -> str | None:
    """The uuid of the Coolify application a side container belongs to (a public image
    such as mysql:8.4 in its compose). The compose of the application must run this very
    image (same repository, same tag): only an update of the tag in service redeploys.
    None when the name carries the uuid of no known application, or when its compose is
    unreadable (never logged: it may hold secrets)."""
    by_uuid = {a["uuid"]: a for a in applications if a.get("uuid")}
    for name in (n.strip() for n in container_name.split(",")):
        found = _SIDE_CONTAINER_RE.search(name)
        application = by_uuid.get(found["uuid"]) if found else None
        if not application:
            continue
        uuid = application["uuid"]
        images = compose_images(application.get("docker_compose_raw"))
        if images is None:
            logger.warning(f"Application {uuid} has no readable compose file: not deployed")
            continue
        if any(normalize_image(ref) == normalize_image(image) and image_tag(ref) == image_tag(image)
               for ref in images):
            _application_uuids.add(uuid)
            logger.info(f"Found matching application uuid={uuid} for container={name}")
            return uuid
        logger.info(f"Application {uuid} does not run {image} in its compose: not deployed")
    return None


def load_apprise_urls() -> list[str]:
    """
    APPRISE_URLS is a comma-separated list of Apprise URLs.
    e.g. pover://userkey@apptoken,ntfy://ntfy.example.com/topic
    """
    raw = os.getenv("APPRISE_URLS", "")
    return [u.strip() for u in raw.split(",") if u.strip()]


AUTO_DEPLOY_TRUTHY = ("true", "1", "yes", "on")


def is_auto_deploy_enabled() -> bool:
    """AUTO_DEPLOY makes the dispatcher redeploy matched images by itself."""
    return os.getenv("AUTO_DEPLOY", "").strip().lower() in AUTO_DEPLOY_TRUTHY


def is_database_auto_deploy_enabled() -> bool:
    """DATABASE_AUTO_DEPLOY lets AUTO_DEPLOY restart standalone databases too (a
    restart cuts every site that uses the database for about 30 s)."""
    return os.getenv("DATABASE_AUTO_DEPLOY", "").strip().lower() in AUTO_DEPLOY_TRUTHY


def get_cloudflare_headers() -> dict:
    """
    Returns a dict with Cloudflare Access headers if both credentials are configured.
    If either is missing or empty, returns an empty dict (headers are optional).
    """
    cf_id = os.getenv("CF_ACCESS_CLIENT_ID", "").strip()
    cf_secret = os.getenv("CF_ACCESS_CLIENT_SECRET", "").strip()

    if cf_id and cf_secret:
        return {
            "CF-Access-Client-Id": cf_id,
            "CF-Access-Client-Secret": cf_secret
        }
    return {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DOCKER_HUB_REGISTRIES = ("docker.io", "index.docker.io", "registry-1.docker.io")
DOCKER_HUB_IMPLICIT_NAMESPACE = "library/"


def normalize_image(image: str) -> str:
    """Normalize an image reference to a canonical repository name.

    Diun sends fully normalized references (docker.io/library/postgres:17-alpine)
    while Coolify stores them compose-style (postgres:17-alpine). Both forms must
    collapse to the same value so they can be compared.
    """
    ref = image.strip()

    # Drop a digest, if any (redis@sha256:...)
    ref = ref.split("@", 1)[0]

    # Split off the registry: the first component is a registry only when it
    # looks like a host, otherwise it is part of the repository path.
    head, separator, remainder = ref.partition("/")
    if separator and ("." in head or ":" in head or head == "localhost"):
        registry, repository = head, remainder
    else:
        registry, repository = "", ref

    # Drop the tag from the repository only — the registry may carry a port
    if ":" in repository:
        repository = repository.rsplit(":", 1)[0]

    # docker.io is implicit, and so is its "library/" namespace
    if registry in DOCKER_HUB_REGISTRIES:
        registry = ""
    if not registry and repository.startswith(DOCKER_HUB_IMPLICIT_NAMESPACE):
        repository = repository[len(DOCKER_HUB_IMPLICIT_NAMESPACE):]

    return f"{registry}/{repository}" if registry else repository


def find_service_by_image(services: list[dict], image: str, container_name: str = "") -> dict | None:
    """Find the Coolify service whose application/database matches the image.

    Returns the full service dict so callers can read both its uuid and its
    server name (Coolify knows which server each resource runs on).

    Images are matched by repository, so several services can match: a prod on
    :latest and a staging on :staging of the same image. The service running the
    container comes first (Coolify names containers <name>-<service uuid>), then
    one configured with the same tag, then the first match.
    """
    image_normalized = normalize_image(image)
    candidates = []
    for service in services:
        resources = service.get("applications", []) + service.get("databases", [])
        configured = [r.get("image", "") for r in resources
                      if r.get("image") and normalize_image(r["image"]) == image_normalized]
        if configured:
            candidates.append((service, configured))

    if not candidates:
        logger.warning(f"No application found for image={image}")
        return None

    names = [name.strip() for name in container_name.split(",") if name.strip()]
    by_container = [service for service, _ in candidates
                    if service.get("uuid") and any(name.endswith(f"-{service['uuid']}") for name in names)]
    same_tag = [service for service, configured in candidates
                if any(image_tag(ref) == image_tag(image) for ref in configured)]
    service = (by_container or same_tag or [candidates[0][0]])[0]
    logger.info(f"Found matching service uuid={service.get('uuid')} for image={image}"
                + (f" ({len(candidates)} services pull this repository)" if len(candidates) > 1 else ""))
    return service


def image_tag(image: str) -> str:
    """The tag of an image reference ("latest" when none is given)."""
    ref = image.strip().split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    return last.rsplit(":", 1)[1] if ":" in last else "latest"


def version_key(tag: str) -> tuple[int, ...] | None:
    """The leading version numbers of a tag, for ordering: "v1.27" -> (1, 27),
    "11.8-noble" -> (11, 8). None when the tag does not start with a number
    ("latest", "alpine"), so it cannot be ordered."""
    match = re.match(r"v?(\d+(?:\.\d+)*)", tag.strip())
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def find_configured_image(service: dict, image: str) -> str | None:
    """The image reference (with its tag) the matched Coolify resource runs."""
    image_normalized = normalize_image(image)
    for resource in service.get("applications", []) + service.get("databases", []):
        configured = resource.get("image", "")
        if configured and normalize_image(configured) == image_normalized:
            return configured
    return None


def classify_new_tag(configured_image: str | None, image: str) -> str:
    """What a Diun "new" event means for the resource that runs this repository.

    Diun sends "new" both when it discovers a tag it had never seen (watch_repo)
    and when it first records the image already in service (a fresh database, a
    new container). Neither must redeploy: redeploying pulls the tag the resource
    is configured with, so a new tag can only be adopted by changing it in
    Coolify. Returns:
      "in-service" -- the tag the resource already runs: nothing to report
      "in-series"  -- a release inside the series in service (1.27.4 for a
                      resource on 1.27): it arrives by itself as an "update"
      "older"      -- a tag of an earlier series than the one in service
      "rolling"    -- the resource follows a moving tag (latest, stable,
                      trixie...): every release reaches it as an "update"
      "unmanaged"  -- no Coolify resource runs this repository (Coolify's own
                      database, buildkit...): nothing can be done from here,
                      and without a reference every tag would look new
      "newer"      -- a tag worth telling the user about
    """
    if configured_image is None:
        return "unmanaged"
    new_tag, current_tag = image_tag(image), image_tag(configured_image)
    if new_tag == current_tag:
        return "in-service"
    new_key, current_key = version_key(new_tag), version_key(current_tag)
    if current_key is None:
        return "rolling"
    if new_key is not None:
        if len(new_key) > len(current_key) and new_key[:len(current_key)] == current_key:
            return "in-series"
        if new_key <= current_key:
            return "older"
    return "newer"


def find_service_uuid_by_image(services: list[dict], image: str) -> str | None:
    """Find service UUID by matching Docker image name within applications/databases"""
    service = find_service_by_image(services, image)
    return service.get("uuid") if service else None


def _extract_deployment_uuid(resp) -> str | None:
    """Read the queued deployment id out of Coolify's response, if it carries one.

    The restart endpoint answers with a bare message, so this usually yields None.
    It is kept for the Coolify versions that do answer with a deployment id, which
    the logs then carry.
    """
    try:
        payload = resp.json()
    except Exception:
        return None
    if isinstance(payload, dict):
        deployments = payload.get("deployments") or []
        if deployments and isinstance(deployments[0], dict):
            return deployments[0].get("deployment_uuid")
        return payload.get("deployment_uuid")
    return None


async def trigger_coolify(coolify_url: str, coolify_token: str, uuid: str) -> dict:
    """Redeploy a Coolify service, pulling the image published under its tag.

    Not /api/v1/deploy: for compose-based services Coolify reuses the image it
    already has locally, so a deploy would redeploy the very content Diun just
    told us is outdated. The restart endpoint's latest=true is what the UI calls
    "pull latest images and restart" — it leaves the compose file untouched, so
    an ordinary restart still deploys the same content as before.
    """
    if uuid in _application_uuids:
        # A compose application with side containers: a deployment pulls them
        _last_restart_request[uuid] = time.time()
        deployment_uuid = await deploy_application(coolify_url, coolify_token, uuid)
        return {"ok": deployment_uuid is not None, "deployment_uuid": deployment_uuid}
    if uuid in _database_uuids:
        # A standalone database: its restart pulls the image by itself
        url = f"{coolify_url.rstrip('/')}/api/v1/databases/{uuid}/restart"
    else:
        url = f"{coolify_url.rstrip('/')}/api/v1/services/{uuid}/restart?latest=true"
    # Before the request: one that times out may still have reached Coolify
    _last_restart_request[uuid] = time.time()
    cf_headers = get_cloudflare_headers()
    headers = {
        "Authorization": f"Bearer {coolify_token}",
        **cf_headers
    }

    # Log request details
    header_names = list(headers.keys())
    cf_enabled = "CF-Access-Client-Id" in headers
    logger.info(f"POST {url} | Headers: {header_names} | Cloudflare Access: {'enabled' if cf_enabled else 'disabled'} | UUID: {uuid} | pull latest images: yes")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            # Coolify's deploy/restart endpoints are POST-only; a GET returns 405.
            resp = await client.post(url, headers=headers)
            resp.raise_for_status()
            deployment_uuid = _extract_deployment_uuid(resp)
            logger.info(
                f"✓ Coolify deploy triggered: uuid={uuid} status={resp.status_code} "
                f"deployment_uuid={deployment_uuid}"
            )
            return {"ok": True, "deployment_uuid": deployment_uuid}
    except Exception as e:
        logger.error(f"✗ Coolify deploy failed: uuid={uuid} error={e}")
        return {"ok": False, "deployment_uuid": None}


def build_deploy_link(uuid: str) -> str:
    """Build the manual deploy link shown in notifications (empty if not configurable)."""
    dispatcher_url = os.getenv("DISPATCHER_URL", "").strip()
    if not dispatcher_url:
        logger.warning("DISPATCHER_URL not configured, no deploy link generated")
        return ""

    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    uuid_short = uuid[:SHORT_UUID_LENGTH]
    cache_uuid(uuid_short, uuid)
    secret_param = f"&secret={webhook_secret}" if webhook_secret else ""
    link = f"\n\n🚀 Deploy [{uuid_short}]: {dispatcher_url}/deploy?uuid={uuid_short}{secret_param}"
    logger.info(f"Generated deploy link for {uuid_short}")
    return link


def build_notification_body(server: str, image: str, container_name: str, extra: str = "") -> str:
    """The Server/Image/Container block shared by every notification."""
    return (
        f"🖥️ Server: {server}\n"
        f"🖼️ Image: {image}\n"
        f"📦 Container: {container_name}"
        f"{extra}"
    )


def notify_failures_only() -> bool:
    """NOTIFY_LEVEL=failures keeps only the notifications about something that went wrong."""
    level = os.getenv("NOTIFY_LEVEL", "all").strip().lower()
    if level not in ("all", "failures"):
        logger.warning(f"Unknown NOTIFY_LEVEL {level!r} (expected all or failures), using all")
        return False
    return level == "failures"


# Maintenance window: hosts upgrade and reboot at night, and what the dispatcher sees
# then (Coolify gone and back, restarts, resumed batches) mostly resolves by itself.
# While the window is open the notifications are held; one summary closes it.
HELD_FILE = CACHE_FILE.with_name("held_notifications.json")
COOLIFY_SUBJECT = "Coolify"
_SECRET_MARK = "\u27e6secret\u27e7"
_DISPATCHER_MARK = "\u27e6dispatcher\u27e7"
_held: list[dict] = []
_window_warned: set[str] = set()


def local_now() -> datetime:
    return datetime.now()


def maintenance_window() -> tuple[int, int] | None:
    """MAINTENANCE_WINDOW=04:00-05:30 as minutes of the day (start, end), local time;
    None when unset. A window may cross midnight. Malformed: a warning, feature off."""
    raw = os.getenv("MAINTENANCE_WINDOW", "").strip()
    if not raw:
        return None
    found = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", raw)
    if found:
        h1, m1, h2, m2 = map(int, found.groups())
        if h1 < 24 and h2 < 24 and m1 < 60 and m2 < 60 and (h1, m1) != (h2, m2):
            return h1 * 60 + m1, h2 * 60 + m2
    if raw not in _window_warned:  # read at every notification: say it once
        _window_warned.add(raw)
        logger.warning(f"MAINTENANCE_WINDOW={raw} is not a window (expected HH:MM-HH:MM), "
                       f"notifications are not held")
    return None


def in_maintenance_window(now: datetime | None = None) -> bool:
    window = maintenance_window()
    if window is None:
        return False
    start, end = window
    now = now or local_now()
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start < end else minute >= start or minute < end


def seconds_until_window_end(now: datetime, end: int) -> float:
    """Seconds from now to the next time the clock shows the end of the window."""
    target = now.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _without_secrets(text: str) -> str:
    """What may go to the disk: links carry WEBHOOK_SECRET, so the secret and the
    address of the dispatcher are replaced by marks the summary turns back."""
    token = os.getenv("COOLIFY_TOKEN", "").strip()
    if token:
        text = text.replace(token, "***")
    secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if secret:
        text = text.replace(secret, _SECRET_MARK)
    dispatcher_url = os.getenv("DISPATCHER_URL", "").strip()
    if dispatcher_url:
        text = text.replace(dispatcher_url, _DISPATCHER_MARK)
    return text


def _with_secrets(text: str) -> str:
    return (text.replace(_SECRET_MARK, os.getenv("WEBHOOK_SECRET", "").strip())
            .replace(_DISPATCHER_MARK, os.getenv("DISPATCHER_URL", "").strip()))


def _save_held() -> None:
    """Written beside the file then renamed; no file when nothing is held."""
    try:
        if not _held:
            HELD_FILE.unlink(missing_ok=True)
            return
        HELD_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = HELD_FILE.with_name(HELD_FILE.name + ".tmp")
        temporary.write_text(json.dumps({"events": _held}, separators=(",", ":")))
        os.replace(temporary, HELD_FILE)
    except Exception as e:
        logger.error(f"Could not write {HELD_FILE}: {e}")


def _load_held() -> list[dict]:
    """The valid held notifications of the file; the others are logged and left out."""
    if not HELD_FILE.exists():
        return []
    try:
        state = json.loads(HELD_FILE.read_text())
        events = state["events"] if isinstance(state, dict) else None
        if not isinstance(events, list):
            raise ValueError("unexpected content")
    except Exception as e:
        logger.warning(f"Could not read {HELD_FILE}, held notifications are lost: {type(e).__name__}")
        return []
    valid = []
    for e in events:
        subjects = e.get("subjects", {}) if isinstance(e, dict) else None
        if (isinstance(e, dict) and isinstance(e.get("title"), str) and isinstance(e.get("body"), str)
                and isinstance(e.get("at"), (int, float)) and not isinstance(e.get("at"), bool)
                and isinstance(subjects, dict)
                and all(isinstance(k, str) and isinstance(v, bool) for k, v in subjects.items())):
            valid.append({"at": e["at"], "title": e["title"], "body": e["body"],
                          "info": bool(e.get("info")), "subjects": subjects})
        else:
            logger.warning(f"Ignoring a malformed held notification of {HELD_FILE}")
    return valid


def _hold_notification(title: str, body: str, info: bool, subjects: dict | None) -> None:
    _held.append({"at": time.time(), "title": _without_secrets(title), "body": _without_secrets(body),
                  "info": bool(info), "subjects": dict(subjects or {})})
    _save_held()
    logger.info(f"Maintenance window, held for the summary: {title}")


def flush_held_notifications() -> None:
    """The one message that closes a maintenance window. A held failure still holds
    unless everything it was about succeeded later in the window (or, for Coolify, is
    reachable now); one that says nothing of what it is about always holds. Something
    still failing makes the summary a failure, sent even with NOTIFY_LEVEL=failures;
    otherwise it is an announcement, which that level drops."""
    events = list(_held)
    _held.clear()
    _save_held()
    if not events:
        return

    def fixed_later(position: int, subject: str) -> bool:
        if subject == COOLIFY_SUBJECT and not coolify_is_down():
            return True
        return any(later["subjects"].get(subject) is True for later in events[position + 1:])

    failing, resolved, others = [], [], []
    for position, event in enumerate(events):
        if event["info"]:
            others.append(event)
            continue
        failed = [subject for subject, ok in event["subjects"].items() if not ok]
        if event["subjects"] and not failed:
            others.append(event)  # sent whatever NOTIFY_LEVEL says, yet about a success only
        elif failed and all(fixed_later(position, subject) for subject in failed):
            resolved.append(event)
        else:
            failing.append(event)
    if notify_failures_only():
        others = [event for event in others if not event["info"]]

    def listed(heading: str, group: list[dict]) -> str:
        lines = [heading]
        for event in group:
            lines.append(f"• {datetime.fromtimestamp(event['at']).strftime('%H:%M')} "
                         f"{_with_secrets(event['title'])}")
            lines += [f"  {line}" if line else "" for line in _with_secrets(event["body"]).split("\n")]
        return "\n".join(lines)

    body = "\n\n".join(listed(heading, group) for heading, group in (
        ("Still failing:", failing), ("Resolved during the window:", resolved),
        ("Other notifications:", others)) if group)
    raw = os.getenv("MAINTENANCE_WINDOW", "").strip()
    window = f"Maintenance window {raw}" if maintenance_window() else "Maintenance window"
    if failing:
        title = f"❌ {window} — {len(failing)} problem(s) remain"
    else:
        title = f"✅ {window} — {len(events)} notification(s) held, nothing left to fix"
    send_notification(load_apprise_urls(), title, body, info=not failing, urgent=True)


def resume_held_notifications() -> None:
    """At startup: take back what was held before the stop. The window closed while
    the dispatcher was down (or is no longer configured): the summary goes now."""
    _held[:0] = _load_held()
    if _held and not in_maintenance_window():
        flush_held_notifications()


async def maintenance_window_loop() -> None:
    window = maintenance_window()
    if window is None:
        return
    while True:
        await asyncio.sleep(seconds_until_window_end(local_now(), window[1]))
        flush_held_notifications()


def send_notification(urls: list[str], title: str, body: str, info: bool = False,
                      alt_bodies: dict | None = None, subjects: dict | None = None,
                      urgent: bool = False) -> None:
    """Send a notification. `info` marks what is not a failure (successes, announcements):
    NOTIFY_LEVEL=failures drops those. A call that forgets it errs on the side of sending.

    `alt_bodies` maps an Apprise NotifyFormat (HTML, MARKDOWN) to a formatted version of
    the body: each service gets the one matching its own format (a Pushover URL with
    `?format=html` shows real bold), the others get the plain `body`.

    During the maintenance window the notification is held for the summary, unless
    `urgent`. `subjects` says what it is about and how that went ({"nextcloud": False}):
    the summary uses it to tell a failure fixed later in the window from one that remains."""
    if not urgent and in_maintenance_window():
        _hold_notification(title, body, info, subjects)
        return
    if info and notify_failures_only():
        logger.info(f"NOTIFY_LEVEL=failures, not sending: {title}")
        return
    _deliver_notification(urls, title, body, alt_bodies)


def _deliver_notification(urls: list[str], title: str, body: str,
                          alt_bodies: dict | None = None) -> None:
    if not urls:
        logger.warning("No APPRISE_URLS configured, skipping notification")
        return
    if alt_bodies:
        sent = False
        for url in urls:
            apobj = apprise.Apprise()
            apobj.add(url)
            servers = list(apobj)
            fmt = servers[0].notify_format if servers else None
            if fmt in alt_bodies:
                sent = apobj.notify(title=title, body=alt_bodies[fmt], body_format=fmt) or sent
            else:
                sent = apobj.notify(title=title, body=body) or sent
        logger.info("Notification sent") if sent else logger.error("Notification failed")
        return
    apobj = apprise.Apprise()
    for url in urls:
        apobj.add(url)
    if apobj.notify(title=title, body=body):
        logger.info("Notification sent")
    else:
        logger.error("Notification failed")


def find_deployment_by_uuid(services: list[dict], uuid: str) -> dict | None:
    """Find deployment details by service UUID"""
    for service in services:
        if service.get("uuid") == uuid:
            hostname = service.get("server", {}).get("name", "unknown")

            # Try to find any app or database in the service
            for app in service.get("applications", []):
                return {
                    "container_name": app.get("name", "unknown"),
                    "image": app.get("image", "unknown"),
                    "hostname": hostname,
                    "uuid": uuid,
                    "type": "application"
                }

            for db in service.get("databases", []):
                return {
                    "container_name": db.get("name", "unknown"),
                    "image": db.get("image", "unknown"),
                    "hostname": hostname,
                    "uuid": uuid,
                    "type": "database"
                }

    return None


def extract_deployments_from_services(services: list[dict]) -> list[dict]:
    """Extract deployable applications from Coolify services"""
    deployments = []

    for service in services:
        hostname = service.get("server", {}).get("name", "unknown")
        service_uuid = service.get("uuid", "")

        # Extract applications
        for app in service.get("applications", []):
            deployment = {
                "container_name": app.get("name", "unknown"),
                "image": app.get("image", "unknown"),
                "hostname": hostname,
                "uuid": service_uuid,
                "type": "application"
            }
            deployments.append(deployment)

        # Extract databases
        for db in service.get("databases", []):
            deployment = {
                "container_name": db.get("name", "unknown"),
                "image": db.get("image", "unknown"),
                "hostname": hostname,
                "uuid": service_uuid,
                "type": "database"
            }
            deployments.append(deployment)

    return deployments


# ---------------------------------------------------------------------------
# Startup/Shutdown events
# ---------------------------------------------------------------------------

async def startup_event():
    """Initialize cache and log configuration on application startup"""
    global _series_task
    _load_cache_from_disk()
    _load_image_versions()
    log_environment_config()
    resume_rebuild()
    resume_held_notifications()
    resume_pending()
    _series_task = asyncio.create_task(series_check_loop())
    if maintenance_window():
        spawn(maintenance_window_loop())


async def shutdown_event():
    """Save cache to disk on application shutdown"""
    _save_cache_to_disk()


def log_recent_deployment(container_name: str, image: str, hostname: str) -> None:
    """Log a deployment to recent deployments history (in-memory only)"""
    global _recent_deployments
    from datetime import datetime
    deployment = {
        "container_name": container_name,
        "image": image,
        "hostname": hostname,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }
    _recent_deployments.insert(0, deployment)
    # Keep only recent deployments
    _recent_deployments[:] = _recent_deployments[:MAX_RECENT_DEPLOYMENTS]


# ---------------------------------------------------------------------------
# Watching a deployment through Coolify's resource status
# ---------------------------------------------------------------------------

def _split_status(status: str) -> tuple[str, str]:
    """Split Coolify's "running:healthy" into its state and its health."""
    state, _, health = str(status).partition(":")
    return state.strip().lower(), health.strip().lower()


def status_is_at_least(current: str, baseline: str) -> bool:
    """Is the resource back to the state it was in before we redeployed it?

    The baseline tells us whether the resource reports health at all: one that
    was running:healthy has a healthcheck and must be healthy again, while one
    that was running:unhealthy has none and would never qualify otherwise.
    """
    current_state, current_health = _split_status(current)
    _, baseline_health = _split_status(baseline)

    if current_state != "running":
        return False
    if baseline_health == "healthy":
        return current_health == "healthy"
    return True


async def get_service_status(coolify_url: str, coolify_token: str, uuid: str) -> str | None:
    """Read the current status ("running:healthy") of a service, or of a standalone
    database, or None if unreachable."""
    kind = "databases" if uuid in _database_uuids else "services"
    url = f"{coolify_url.rstrip('/')}/api/v1/{kind}/{uuid}"
    headers = {"Authorization": f"Bearer {coolify_token}", **get_cloudflare_headers()}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return resp.json().get("status")
    except Exception as e:
        logger.warning(f"Could not read status of service {uuid}: {e}")
        return None


def watch_interval(elapsed: float, grace: float = WATCH_TRANSITION_GRACE_SECONDS) -> float:
    """Poll fast while the restart can still be observed, slowly afterwards."""
    return WATCH_FAST_INTERVAL_SECONDS if elapsed < grace else WATCH_SLOW_INTERVAL_SECONDS


async def wait_for_service(coolify_url: str, coolify_token: str, uuid: str,
                           baseline_status: str, container_name: str,
                           timeout: float = WATCH_TIMEOUT_SECONDS,
                           grace: float = WATCH_TRANSITION_GRACE_SECONDS,
                           stable: float = WATCH_STABLE_SECONDS) -> tuple[bool, str | None, str]:
    """Follow a redeploy until the resource is back to its baseline status.

    Back means the status held for WATCH_STABLE_SECONDS: Coolify reported
    mealie running:healthy 2 s after its new container started, still at
    health: starting in Docker (2026-09-24), and a version that crashes a few
    seconds later must not count as a success.

    Returns (back, last status, note): back is False when the resource did not
    come back before the timeout; the note says when the restart was too quick
    to be observed.
    """
    deadline = time.time() + timeout
    started = time.time()
    transition_seen = False
    back_since = None
    status = None
    last_logged = object()  # anything the first status cannot equal

    while True:
        status = await get_service_status(coolify_url, coolify_token, uuid)
        now = time.time()
        if status != last_logged:
            logger.info(f"Watching {container_name} (service {uuid}): status={status}")
            last_logged = status

        if status is not None and status_is_at_least(status, baseline_status):
            if back_since is None:
                back_since = now
            if now - back_since >= stable:
                if transition_seen:
                    return True, status, ""
                if now - started >= grace:
                    # Coolify refreshes statuses on its own schedule; a restart
                    # that finished between two polls is invisible to us. That
                    # is the normal case for a service back in a few seconds.
                    return True, status, f" {int(grace)} s after the redeploy (restart too quick to observe)"
        else:
            # An unreachable Coolify proves nothing either way: start over
            back_since = None
            if status is not None:
                transition_seen = True

        if time.time() >= deadline:
            logger.warning(f"Gave up watching {container_name}: last status={status}")
            return False, status, ""

        await asyncio.sleep(watch_interval(time.time() - started, grace))


async def watch_deployment(coolify_url: str, coolify_token: str, uuid: str,
                           baseline_status: str, container_name: str, image: str,
                           server: str, timeout: float = WATCH_TIMEOUT_SECONDS,
                           grace: float = WATCH_TRANSITION_GRACE_SECONDS,
                           outcomes: list | None = None) -> None:
    """Follow a redeploy until the resource is back, then notify.

    Coolify notifies webhooks for deployments, not for the restart we trigger, so
    the outcome is read from the resource status instead. Success means the status
    left its baseline and came back to it — with the health the baseline had.
    With `outcomes`, the result is appended there instead of notified (the replay
    after a Coolify outage reports them all at once).
    """
    back, status, note = await wait_for_service(
        coolify_url, coolify_token, uuid, baseline_status, container_name,
        timeout=timeout, grace=grace)
    if back:
        if outcomes is not None:
            outcomes.append((container_name, image, True, f"deployed, status {status}{note}".strip()))
            return
        _notify_deployment_done(container_name, image, server, status, note)
        return
    if outcomes is not None:
        outcomes.append((container_name, image, False,
                         f"never came back (last status: {status})"))
        return
    send_notification(
        load_apprise_urls(),
        f"⏱️ {container_name} — deployment status unknown",
        build_notification_body(
            server, image, container_name,
            f"\n\n⚠️ Redeploy triggered, but the service never came back."
            f"\n📊 Last status: {status}" + build_deploy_link(uuid),
        ),
        subjects={container_name: False},
    )


def _notify_deployment_done(container_name: str, image: str, server: str,
                            status: str, extra: str) -> None:
    send_notification(
        load_apprise_urls(),
        f"✅ {container_name} — deployed",
        build_notification_body(server, image, container_name,
                                f"\n📊 Status: {status}{extra}"),
        info=True, subjects={container_name: True},
    )


# ---------------------------------------------------------------------------
# One restart at a time per Coolify service
#
# Coolify does not queue service restarts: two restarts of one service run two
# "docker compose up" at once. On 2026-10-05 that left two database containers
# on the same data directory for two days. Every restart of a service therefore
# holds its lock from the trigger until the service is back, and the updates of
# one Diun pass are merged into a single restart.
# ---------------------------------------------------------------------------
_service_restart_locks: dict[str, asyncio.Lock] = {}
# When a restart of each service was last requested from Coolify
_last_restart_request: dict[str, float] = {}
# A restart scheduled but not triggered yet, per service: later updates join it
_pending_redeploys: dict[str, dict] = {}


def service_restart_lock(uuid: str) -> asyncio.Lock:
    return _service_restart_locks.setdefault(uuid, asyncio.Lock())


async def hold_after_restart(uuid: str) -> None:
    """Keep the service's lock until RESTART_MIN_HOLD_SECONDS after its last
    restart request. Called by every holder of the lock before releasing it."""
    remaining = _last_restart_request.get(uuid, 0) + RESTART_MIN_HOLD_SECONDS - time.time()
    if remaining > 0:
        logger.info(f"Service {uuid} stays locked {int(remaining)} s more after its restart")
        await asyncio.sleep(remaining)


async def wait_until_back(coolify_url: str, coolify_token: str, uuid: str, baseline: str,
                          containers: str) -> None:
    """Before a restart resumed after a stop of the dispatcher: wait until the service is
    back at its baseline. The lock that kept its restarts apart lived in memory, so one
    accepted just before the stop (or a manual /deploy) may still be running, whatever the
    hold says. Returns at once when the service is back; gives up after
    WATCH_TIMEOUT_SECONDS, since the update may be what repairs it."""
    waited = 0
    while True:
        status = await get_service_status(coolify_url, coolify_token, uuid)
        if status is not None and status_is_at_least(status, baseline):
            return
        if waited >= WATCH_TIMEOUT_SECONDS:
            logger.warning(f"{containers} (service {uuid}) is not back after {waited // 60} min "
                           f"(status={status}): restarting it anyway")
            return
        if not waited:
            logger.info(f"{containers} (service {uuid}) is not back yet (status={status}): "
                        f"waiting before its resumed restart")
        await asyncio.sleep(WATCH_SLOW_INTERVAL_SECONDS)
        waited += WATCH_SLOW_INTERVAL_SECONDS


def deploy_pause_seconds() -> float:
    """Pause between two services redeployed one after the other."""
    raw = os.getenv("DEPLOY_PAUSE_SECONDS", "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEPLOY_PAUSE_DEFAULT_SECONDS
    return value if value >= 0 else DEPLOY_PAUSE_DEFAULT_SECONDS


def deploy_debounce_seconds() -> float:
    """The batch window: how long the first update waits for the others of the burst."""
    raw = os.getenv("DEPLOY_DEBOUNCE_SECONDS", "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEPLOY_DEBOUNCE_DEFAULT_SECONDS
    return value if value >= 0 else DEPLOY_DEBOUNCE_DEFAULT_SECONDS


# The last version deployed of each image, to show "old ⇒ new" in the report.
# Remembered in a file next to the UUID cache so that it survives a restart.
VERSIONS_FILE = CACHE_FILE.with_name("image_versions.json")
_image_versions: dict[str, str] = {}


def _load_image_versions() -> None:
    global _image_versions
    try:
        _image_versions = json.loads(VERSIONS_FILE.read_text())
    except FileNotFoundError:
        _image_versions = {}
    except Exception as e:
        logger.warning(f"Could not read {VERSIONS_FILE}: {e}")
        _image_versions = {}


def _save_image_versions() -> None:
    try:
        VERSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        VERSIONS_FILE.write_text(json.dumps(_image_versions, separators=(",", ":")))
    except Exception as e:
        logger.warning(f"Could not save {VERSIONS_FILE}: {e}")


# The digest Diun reported for each image: an image without a version label shows it
# ("latest (3f2a9c1)") so that a redeploy of the same tag does not read as "no change".
_event_digests: dict[str, str] = {}


def short_digest(digest: str | None) -> str | None:
    """"sha256:3f2a9c1d…" -> "3f2a9c1"."""
    value = (digest or "").split(":")[-1][:7]
    return value or None


def image_version_key(image: str) -> str:
    """Where the last deployed version of an image is remembered: repository and tag
    (two series of one repository, gitea 1.26 and 1.27, have their own)."""
    return f"{normalize_image(image)}:{image_tag(image)}"


async def current_image_version(image: str) -> str | None:
    """The version label of the image now published under its tag, None if unreadable."""
    return await fetch_image_version(image)


async def run_redeploys(coolify_url: str, coolify_token: str, next_group) -> list[tuple[dict, tuple]]:
    """Redeploy services one at a time, `deploy_pause_seconds` apart, and collect the
    outcomes instead of notifying. `next_group()` returns the next (uuid, pending) or
    None. Returns (pending, outcome) rows."""
    rows: list[tuple[dict, tuple]] = []
    first = True
    while (group := next_group()) is not None:
        uuid, pending = group
        if not first:
            await asyncio.sleep(deploy_pause_seconds())
        first = False
        lock = service_restart_lock(uuid)
        await lock.acquire()
        if _pending_redeploys.get(uuid) is pending:
            del _pending_redeploys[uuid]
        outcomes: list[tuple[str, str, bool, str]] = []
        try:
            if pending.get("requested"):
                # Resumed after a request that may have been accepted: let the hold run out
                await hold_after_restart(uuid)
            if pending.get("resumed") and pending.get("baseline") and uuid not in _application_uuids:
                await wait_until_back(coolify_url, coolify_token, uuid, pending["baseline"],
                                      ", ".join(pending["containers"]))
            await _redeploy(coolify_url, coolify_token, uuid, pending, outcomes=outcomes)
        except Exception as e:
            logger.exception(f"Redeploy of {pending['containers']} failed")
            outcomes.append((", ".join(pending["containers"]), ", ".join(pending["images"]),
                             False, f"{type(e).__name__}: {e}"))
        finally:
            spawn(_release_after_hold(uuid, lock))
        rows.extend((pending, outcome) for outcome in outcomes)
    return rows


async def send_redeploy_report(rows: list[tuple[dict, tuple]], notes: list[str], heading: str,
                               always: bool, ok_is_info: bool, after: str = "") -> None:
    """The one message that closes a batch of redeploys, per machine then per container:
    `- php: 8.4.1 ⇒ 8.4.2 ✅`. `ok_is_info`: an all-good report is an announcement that
    NOTIFY_LEVEL=failures drops."""
    if not rows and not notes and not always and not after:
        return
    failed = [r for r in rows if not r[1][2]]
    subjects: dict[str, bool] = {}
    for _, (name, _, ok, _) in rows:
        subjects[name] = ok and subjects.get(name, True)
    if failed:
        title = f"❌ {heading}{len(failed)} of {len(rows)} redeploys failed"
    elif rows:
        title = f"✅ {heading}{len(rows)} redeployed"
    elif after:
        title = f"🔄 {heading}restarting the dispatcher"
    else:
        title = f"✅ {heading}nothing to redeploy"

    by_server: dict[str, list[tuple[str, str]]] = {}  # server -> [(plain line, html line)]
    remembered = False
    for pending, (name, image, ok, detail) in rows:
        uuid = pending.get("uuid", "")
        items = pending.get("items") or [(name, image)]
        for position, (container, container_image) in enumerate(items):
            display = container.removesuffix(f"-{uuid}") if uuid else container
            if uuid in _application_uuids:  # <service>-<uuid>-<timestamp>: the service only
                display = _SIDE_CONTAINER_RE.sub("", container)
            key = image_version_key(container_image)
            new = await current_image_version(container_image)
            if not new:
                new = image_tag(container_image)
                if short := short_digest(_event_digests.get(key)):
                    new += f" ({short})"
            old = _image_versions.get(key, "?")
            line = f" - {display}: {old} ⇒ {new} {'✅' if ok else '❌'}"
            if not ok:
                line += f" {detail}".rstrip()
                if position == len(items) - 1:  # one manual link per service
                    line += pending.get("deploy_link", "")
            by_server.setdefault(pending.get("server", "unknown"), []).append(
                (line, html_lib.escape(line, quote=False)))
            if ok:
                _image_versions[key] = new
                remembered = True
    if remembered:
        _save_image_versions()

    plain, markdown, html = [], [], []
    for server, entries in by_server.items():
        plain.append("\n".join([server] + [p for p, _ in entries]))
        markdown.append("\n".join([f"**{server}**"] + [p for p, _ in entries]))
        html.append("\n".join([f"<b>{html_lib.escape(server, quote=False)}</b>"] + [h for _, h in entries]))
    tail = ("Not redeployed:\n" + "\n".join(notes)) if notes else ""
    tail = f"{tail}\n\n{after}" if tail and after else tail or after
    tail_html = html_lib.escape(tail, quote=False)

    def join(parts, extra):
        text = "\n".join(parts)
        text += (("\n\n" if text else "") + extra) if extra else ""
        return text or "No update was reported meanwhile."

    send_notification(
        load_apprise_urls(), title,
        join(plain, tail),
        info=ok_is_info and not failed,
        alt_bodies={apprise.NotifyFormat.MARKDOWN: join(markdown, tail),
                    apprise.NotifyFormat.HTML: join(html, tail_html)},
        subjects=subjects)


# What a restart of the dispatcher must not lose: the restarts not yet accepted by Coolify
# (in the order they were asked) and the updates missed while Coolify was down, kept in a
# file next to CACHE_FILE. The deploy link is not kept (it holds the webhook secret): it is
# rebuilt on resume. An entry a start could not get Coolify to accept is retried at the next
# start, for this long at most.
PENDING_ENTRY_MAX_AGE_SECONDS = 24 * 60 * 60
PENDING_STATE_FILE = CACHE_FILE.with_name("pending_redeploys.json")
_unconfirmed: list[dict] = []


def _merge_entries(entries: list[dict]) -> list[dict]:
    """One record per uuid, in the order of first appearance: the containers, images and
    items of the entries sharing a uuid are united without duplicates, `since` and the time
    of the last restart request (`requested`, 0 = never) are the most recent."""
    merged: dict[str, dict] = {}
    for p in entries:
        record = merged.get(p["uuid"])
        if record is None:
            merged[p["uuid"]] = {
                "uuid": p["uuid"], "containers": list(p["containers"]), "images": list(p["images"]),
                "items": [tuple(item) for item in p["items"]], "baseline": p.get("baseline", ""),
                "server": p.get("server", "unknown"), "since": p.get("since", time.time()),
                "requested": p.get("requested", 0)}
            continue
        record["containers"] += [c for c in p["containers"] if c not in record["containers"]]
        record["images"] += [i for i in p["images"] if i not in record["images"]]
        record["items"] += [t for t in map(tuple, p["items"]) if t not in record["items"]]
        record["since"] = max(record["since"], p.get("since", record["since"]))
        record["requested"] = max(record["requested"], p.get("requested", 0))
    return list(merged.values())


def _save_pending_state() -> bool:
    """Write the unconfirmed restarts and the missed updates; no file when both are empty.
    Written beside the file then renamed, so a stop never leaves a half-written file.
    False if it could not be written (logged)."""
    try:
        if not _unconfirmed and not _coolify_missed:
            PENDING_STATE_FILE.unlink(missing_ok=True)
            return True
        redeploys = [{
            "uuid": p["uuid"], "containers": p["containers"], "images": p["images"],
            "items": [list(item) for item in p["items"]], "baseline": p["baseline"],
            "server": p["server"], "since": p["since"], "requested": p["requested"],
            "database": p["uuid"] in _database_uuids,
            "application": p["uuid"] in _application_uuids,
        } for p in _merge_entries(_unconfirmed)]
        PENDING_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = PENDING_STATE_FILE.with_name(PENDING_STATE_FILE.name + ".tmp")
        temporary.write_text(json.dumps(
            {"redeploys": redeploys, "missed": _coolify_missed}, separators=(",", ":")))
        os.replace(temporary, PENDING_STATE_FILE)
        return True
    except Exception as e:
        logger.warning(f"Could not save {PENDING_STATE_FILE}: {e}")
        return False


def _track_unconfirmed(pending: dict) -> None:
    pending.setdefault("since", time.time())
    if not any(p is pending for p in _unconfirmed):
        _unconfirmed.append(pending)
    _save_pending_state()


def _forget_unconfirmed(pending: dict) -> bool:
    """Coolify accepted this restart (or, for the dispatcher itself, it is about to be
    asked): it is no longer the next start's business. The restart pulls the latest images,
    so it also settles the older entries of the same service that are not waiting for
    their own restart (a refused one, one cut by an exception). False if the file could
    not be updated."""
    uuid = pending["uuid"]
    before = len(_unconfirmed)
    _unconfirmed[:] = [p for p in _unconfirmed
                       if p is not pending and not (p["uuid"] == uuid and _pending_redeploys.get(uuid) is not p)]
    return _save_pending_state() if len(_unconfirmed) != before else True


def load_pending_state() -> dict:
    """The state of the last run, {} if absent or unreadable."""
    try:
        state = json.loads(PENDING_STATE_FILE.read_text())
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning(f"Could not read {PENDING_STATE_FILE}: {e}")
        return {}
    if not isinstance(state, dict):
        logger.warning(f"Could not read {PENDING_STATE_FILE}: unexpected content")
        return {}
    return state


def _restore_entries(redeploys) -> list[dict]:
    """The valid, recent entries of the file, one per uuid; the others are logged and left out."""
    valid = []
    for e in redeploys if isinstance(redeploys, list) else []:
        try:
            if not isinstance(e, dict):
                raise TypeError("not an object")
            entry = {"uuid": str(e["uuid"]), "containers": [str(c) for c in e["containers"]],
                     "images": [str(i) for i in e["images"]],
                     "items": [(str(n), str(i)) for n, i in e["items"]],
                     "baseline": str(e.get("baseline", "")), "server": str(e.get("server", "unknown")),
                     "since": float(e.get("since", time.time())),
                     "requested": float(e.get("requested", 0)), "database": bool(e.get("database")),
                     "application": bool(e.get("application"))}
        except Exception as err:
            logger.warning(f"Ignoring a malformed entry of {PENDING_STATE_FILE}: {type(err).__name__}")
            continue
        if time.time() - entry["since"] > PENDING_ENTRY_MAX_AGE_SECONDS:
            logger.warning(f"Abandoning the pending restart of {entry['uuid']} "
                           f"({', '.join(entry['containers'])}): older than "
                           f"{PENDING_ENTRY_MAX_AGE_SECONDS // 3600} h")
            continue
        valid.append(entry)
    databases = {e["uuid"] for e in valid if e["database"]}
    applications = {e["uuid"] for e in valid if e["application"]}
    restored = _merge_entries(valid)
    for r in restored:
        r["database"] = r["uuid"] in databases
        r["application"] = r["uuid"] in applications
    return restored


def _restore_missed(missed) -> dict[str, dict]:
    """The valid missed updates of the file; the others are logged and left out."""
    valid = {}
    for image, event in (missed.items() if isinstance(missed, dict) else []):
        if (isinstance(event, dict) and isinstance(event.get("container"), str)
                and isinstance(event.get("status"), str)
                and isinstance(event.get("hostname", ""), str)):
            valid[str(image)] = event
        else:
            logger.warning(f"Ignoring a malformed missed update of {PENDING_STATE_FILE}")
    return valid


def resume_pending() -> None:
    """At startup: carry on with the restarts and the missed updates the last run left."""
    global _batch_running, _coolify_down_since
    state = load_pending_state()
    missed = state.get("missed")
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    coolify_token = os.getenv("COOLIFY_TOKEN", "").strip()
    restored = [r for r in _restore_entries(state.get("redeploys")) if r["uuid"] not in _pending_redeploys]
    missed = _restore_missed(missed)
    if (restored or missed) and not (coolify_url and coolify_token):
        logger.warning("Redeploys were pending but COOLIFY_API_URL or COOLIFY_TOKEN is not set")
        return
    # The flags of today rule, not those of the stop (changing a variable restarts the dispatcher)
    not_applied = [r for r in restored if not is_auto_deploy_enabled()
                   or (r["database"] and not is_database_auto_deploy_enabled())]
    restored = [r for r in restored if r not in not_applied]
    for r in restored:
        r["deploy_link"] = build_deploy_link(r["uuid"])
    if missed:
        # Coolify was down when the dispatcher stopped: probe it, the usual return replays them
        _coolify_missed.update(missed)
        _coolify_down_since = time.time()
        logger.info(f"Resuming with {len(missed)} update(s) missed while Coolify was down")
        spawn(probe_coolify_until_back())
    for pending in restored:
        if pending["database"]:
            _database_uuids.add(pending["uuid"])
        if pending["application"]:
            # Else the resume would call the restart of a service instead of the deployment
            _application_uuids.add(pending["uuid"])
    if restored:
        logger.info(f"Resuming {len(restored)} redeploy(s) pending at the last stop")
        for pending in restored:
            if pending["requested"]:
                # A request may have been accepted without our knowing: the hold counts from it
                _last_restart_request[pending["uuid"]] = max(
                    _last_restart_request.get(pending["uuid"], 0), pending["requested"])
            pending["resumed"] = True  # in memory only: the lock of its last restart is lost
            _pending_redeploys[pending["uuid"]] = pending
            _batch_queue.append(pending["uuid"])
            _unconfirmed.append(pending)
    _save_pending_state()  # what was abandoned or is not applied is gone from the file
    if not_applied:
        listed = "\n".join(
            f"• {', '.join(r['containers'])}: {', '.join(r['images'])}"
            + build_deploy_link(r["uuid"]).replace("\n\n", "\n  ") for r in not_applied)
        send_notification(
            load_apprise_urls(), f"⚠️ {len(not_applied)} pending update(s) not applied after a restart",
            f"AUTO_DEPLOY (or DATABASE_AUTO_DEPLOY for a database) is off: these were not "
            f"restarted. Redeploy them if needed:\n{listed}")
    if restored and not _batch_running:
        _batch_running = True
        spawn(_run_batch(coolify_url, coolify_token, resumed=True))


# A burst of Diun alerts (one pass of several Diun instances) shares one window: the
# first update waits `deploy_debounce_seconds`, the services are then redeployed one
# at a time and a single report closes the batch.
_batch_queue: list[str] = []
_batch_running = False


def own_resource_uuid() -> str:
    """The Coolify uuid of the dispatcher's own service (Coolify injects it)."""
    return os.getenv("COOLIFY_RESOURCE_UUID", "").strip()


async def _restart_self(coolify_url: str, coolify_token: str, uuid: str, pending: dict) -> None:
    """Restart the dispatcher's own service. Not followed: the process dies with it."""
    lock = service_restart_lock(uuid)
    async with lock:
        if _pending_redeploys.get(uuid) is pending:
            del _pending_redeploys[uuid]
        # Forgotten BEFORE the call, unlike the other services: Coolify may stop this very
        # container before the answer is handled (CancelledError), and the replacement
        # would restart itself again, forever. A refusal is notified below, with the link.
        if not _forget_unconfirmed(pending):
            # Not erased from the file: the next start would restart itself again, for 24 h
            send_notification(
                load_apprise_urls(), f"❌ {', '.join(pending['containers'])} — the dispatcher did not restart itself",
                f"{PENDING_STATE_FILE} could not be written, so restarting the dispatcher "
                f"could loop. Redeploy it yourself.\n\n"
                + build_notification_body(pending["server"], ", ".join(pending["images"]),
                                          ", ".join(pending["containers"]), pending["deploy_link"]))
            return
        result = await trigger_coolify(coolify_url, coolify_token, uuid)
        if not result["ok"]:
            send_notification(
                load_apprise_urls(), f"❌ {', '.join(pending['containers'])} — auto-deploy could not be triggered",
                build_notification_body(pending["server"], ", ".join(pending["images"]),
                                        ", ".join(pending["containers"]), pending["deploy_link"]),
                subjects={", ".join(pending["containers"]): False})


async def _run_batch(coolify_url: str, coolify_token: str, resumed: bool = False) -> None:
    global _batch_running
    own = own_resource_uuid()
    try:
        if not resumed:
            await asyncio.sleep(deploy_debounce_seconds())

        def next_group():
            # The dispatcher's own service goes last, after the report
            while (uuid := next((u for u in _batch_queue if u != own), None)) is not None:
                _batch_queue.remove(uuid)
                if uuid in _pending_redeploys:
                    return uuid, _pending_redeploys[uuid]
            return None

        rows = await run_redeploys(coolify_url, coolify_token, next_group)
        heading = "Resumed after a restart — " if resumed else ""
        restarting_self = own in _batch_queue and own in _pending_redeploys
        await send_redeploy_report(
            rows, [], heading=heading, always=False, ok_is_info=True,
            after=("The dispatcher restarts itself now; that restart is not followed."
                   if restarting_self else ""))
        if restarting_self:
            _batch_queue[:] = [u for u in _batch_queue if u != own]
            await _restart_self(coolify_url, coolify_token, own, _pending_redeploys[own])
    finally:
        for uuid in _batch_queue:
            _pending_redeploys.pop(uuid, None)
        _batch_queue.clear()
        _batch_running = False


def schedule_service_redeploy(coolify_url: str, coolify_token: str, uuid: str,
                              baseline_status: str, container_name: str, image: str,
                              server: str, deploy_link: str) -> str:
    """Restart a service for an updated image, merged with the other updates
    of the same service that arrive before the restart is triggered.

    Returns "auto-deploy-scheduled", or "auto-deploy-merged" when the update
    joined a restart already waiting. An update arriving once the restart was
    triggered schedules another one: its image may have been published after
    the first restart pulled.
    """
    pending = _pending_redeploys.get(uuid)
    if pending is not None:
        if container_name not in pending["containers"]:
            pending["containers"].append(container_name)
        if image not in pending["images"]:
            pending["images"].append(image)
        if (container_name, image) not in pending["items"]:
            pending["items"].append((container_name, image))
        _save_pending_state()
        logger.info(f"Update of {image} merged into the pending restart of service {uuid}")
        return "auto-deploy-merged"

    pending = {
        "containers": [container_name],
        "images": [image],
        "items": [(container_name, image)],
        "uuid": uuid,
        "baseline": baseline_status,
        "server": server,
        "deploy_link": deploy_link,
    }
    _pending_redeploys[uuid] = pending
    _batch_queue.append(uuid)
    _track_unconfirmed(pending)
    global _batch_running
    if not _batch_running:
        _batch_running = True
        spawn(_run_batch(coolify_url, coolify_token))
    return "auto-deploy-scheduled"


async def _redeploy(coolify_url: str, coolify_token: str, uuid: str, pending: dict,
                    outcomes: list | None = None) -> None:
    containers = ", ".join(pending["containers"])
    images = ", ".join(pending["images"])
    is_application = uuid in _application_uuids
    # The listing the webhook saw may date from the middle of another restart
    baseline = ("" if is_application else
                await get_service_status(coolify_url, coolify_token, uuid) or pending["baseline"])
    # On disk before the call: a stop during it must leave the time of the request
    pending["requested"] = time.time()
    _save_pending_state()
    result = await trigger_coolify(coolify_url, coolify_token, uuid)
    if result["ok"]:
        _forget_unconfirmed(pending)
    # else the failure is reported, but the entry stays: the next start tries again
    if not result["ok"]:
        if outcomes is not None:
            outcomes.append((containers, images, False, "auto-deploy could not be triggered"))
            return
        send_notification(
            load_apprise_urls(),
            f"❌ {containers} — auto-deploy could not be triggered",
            build_notification_body(pending["server"], images, containers,
                                    pending["deploy_link"]),
            subjects={containers: False},
        )
        return
    if is_application:
        # A deployment has an id and a terminal status: no status baseline to come back to
        logger.info(f"Auto-deploy triggered for {containers} (application {uuid})")
        outcome = await wait_for_application_deployment(
            coolify_url, coolify_token, result["deployment_uuid"])
        if outcomes is not None:
            outcomes.append((containers, images, outcome == "finished",
                             "deployed" if outcome == "finished" else f"deployment {outcome}"))
        elif outcome == "finished":
            _notify_deployment_done(containers, images, pending["server"], "finished", "")
        else:
            send_notification(
                load_apprise_urls(),
                f"❌ {containers} — deployment {outcome}",
                build_notification_body(pending["server"], images, containers,
                                        pending["deploy_link"]),
                subjects={containers: False})
        return
    logger.info(f"Auto-deploy triggered for {containers} (service {uuid}), "
                f"baseline status={baseline}")
    extra = {} if outcomes is None else {"outcomes": outcomes}
    await watch_deployment(coolify_url, coolify_token, uuid, baseline,
                           container_name=containers, image=images,
                           server=pending["server"], **extra)


async def _release_when_back(coolify_url: str, coolify_token: str, uuid: str,
                             baseline_status: str, container_name: str,
                             lock: asyncio.Lock, deployment_uuid: str | None = None) -> None:
    """Hold a manual redeploy's lock until the service is back (or given up on)."""
    try:
        if deployment_uuid and uuid in _application_uuids:
            await wait_for_application_deployment(coolify_url, coolify_token, deployment_uuid)
        else:
            await wait_for_service(coolify_url, coolify_token, uuid, baseline_status, container_name)
        await hold_after_restart(uuid)
    finally:
        lock.release()


async def _release_after_hold(uuid: str, lock: asyncio.Lock) -> None:
    try:
        await hold_after_restart(uuid)
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Virtual series: follow the patches of an image that publishes no series tag
# ---------------------------------------------------------------------------
#
# A resource pinned on a series tag (gitea/gitea:1.27) gets its patches by
# itself: the publisher republishes 1.27 and Diun sends an "update". Some
# publishers have no series tag at all (lychee v6.10.1, mealie v3.21.0, n8n
# 2.40.5): pinned on an exact version, they would never receive anything. A
# label on the compose service lets the dispatcher move the tag itself, within
# a limit:
#   diun-dispatcher.follow=patch  same major and minor (v6.10.1 -> v6.10.4)
#   diun-dispatcher.follow=minor  same major           (v6.10.1 -> v6.11.0)
#   diun-dispatcher.follow=announce  same major, announced but never applied
# Never a major change, whatever the policy.
#
# announce exists because Diun (max_tags=1) only reports the highest tag of a
# repository: once a v7 is out, the patches of a v6 in service go unannounced.

SERIES_LABEL = "diun-dispatcher.follow"
# How many leading version numbers each policy keeps fixed
SERIES_POLICIES = {"patch": 2, "minor": 1, "announce": 1}
# Policies that only tell, whatever AUTO_DEPLOY says
SERIES_ANNOUNCE_ONLY = {"announce"}
SERIES_DEFAULT_CHECK_HOUR = 5
SERIES_MIN_INTERVAL_SECONDS = 24 * 60 * 60
REGISTRY_MAX_PAGES = 50

# In-memory only: a restart forgets them, at worst one more proposal or attempt.
_series_last_attempt: dict[str, float] = {}
_series_proposed: dict[str, str] = {}
_series_locks: dict[str, asyncio.Lock] = {}
_series_task: asyncio.Task | None = None
_background_tasks: set[asyncio.Task] = set()

TAG_PATTERN = re.compile(r"(v?)(\d+(?:\.\d+)*)(-[A-Za-z0-9.-]+)?")


def parse_tag(tag: str) -> tuple[str, tuple[int, ...], str] | None:
    """Split a version tag into its form: "v6.10.1" -> ("v", (6, 10, 1), ""),
    "11.8-noble" -> ("", (11, 8), "-noble"). None for a tag that is not a version."""
    match = TAG_PATTERN.fullmatch(tag.strip())
    if not match:
        return None
    prefix, numbers, suffix = match.groups()
    return prefix, tuple(int(part) for part in numbers.split(".")), suffix or ""


def pick_series_target(current_tag: str, tags: list[str], policy: str) -> str | None:
    """The highest published tag the policy allows moving to, if newer than the
    one in service. Only tags of the very same form qualify: same "v" prefix, as
    many numbers, same suffix -- which also leaves out pre-releases (-rc1,
    -beta, -legacy) for a resource running a plain version."""
    fixed = SERIES_POLICIES.get(policy)
    current = parse_tag(current_tag)
    if fixed is None or current is None:
        return None
    prefix, numbers, suffix = current
    best, best_numbers = None, numbers
    for tag in tags:
        parsed = parse_tag(tag)
        if parsed is None:
            continue
        tag_prefix, tag_numbers, tag_suffix = parsed
        if (tag_prefix, len(tag_numbers), tag_suffix) != (prefix, len(numbers), suffix):
            continue
        if tag_numbers[:fixed] != numbers[:fixed]:
            continue
        if tag_numbers > best_numbers:
            best, best_numbers = tag, tag_numbers
    return best


def _load_compose(raw: str | None) -> dict:
    """Parse a compose file with every scalar kept as a string.

    BaseLoader resolves no types, so 'yes' and yes, or '8000' and 8000, compare
    equal: Coolify re-dumps the compose on save and adds quotes (around image:,
    among others) that must not count as a change.
    """
    try:
        doc = yaml.load(raw or "", Loader=yaml.BaseLoader)
    except yaml.YAMLError as e:
        logger.warning(f"Could not parse a compose file: {type(e).__name__}")
        return {}
    return doc if isinstance(doc, dict) else {}


def series_policies(raw: str | None) -> dict[str, dict]:
    """The compose services that carry a series label: {name: {policy, image}}."""
    services = _load_compose(raw).get("services")
    if not isinstance(services, dict):
        return {}
    found = {}
    for name, service in services.items():
        if not isinstance(service, dict):
            continue
        labels = service.get("labels")
        policy = None
        if isinstance(labels, dict):
            policy = labels.get(SERIES_LABEL)
        elif isinstance(labels, list):
            for label in labels:
                key, _, value = str(label).partition("=")
                if key.strip() == SERIES_LABEL:
                    policy = value
        if policy is None:
            continue
        policy = str(policy).strip().lower()
        image = service.get("image")
        if policy not in SERIES_POLICIES:
            logger.warning(f"Unknown {SERIES_LABEL}={policy} on {name}, ignored")
        elif isinstance(image, str) and image and "$" not in image:
            found[name] = {"policy": policy, "image": image}
    return found


IMAGE_LINE = re.compile(r"(\s*image:\s*)(['\"]?)([^'\"#\s]+)\2(\s*(?:#.*)?)")


def rewrite_image_line(raw: str, service_name: str, new_image: str) -> str | None:
    """Replace the image: line of one compose service, and nothing else.

    Text is edited rather than parsed and re-dumped: a YAML round trip here
    would reinterpret values (yes, on, 010) and reorder the file. None when the
    service or its image: line cannot be found.
    """
    lines = raw.splitlines(keepends=True)
    in_services = in_target = False
    service_indent = key_indent = None
    for i, line in enumerate(lines):
        text = line.rstrip("\r\n")
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(text) - len(text.lstrip(" "))
        if indent == 0:
            in_services = re.fullmatch(r"services:\s*(#.*)?", stripped) is not None
            in_target, service_indent = False, None
            continue
        if not in_services:
            continue
        if service_indent is None:
            service_indent = indent
        if indent <= service_indent:
            name = re.fullmatch(r"(['\"]?)([^'\":]+)\1:\s*(#.*)?", stripped)
            in_target = indent == service_indent and name is not None and name.group(2) == service_name
            key_indent = None
            continue
        if not in_target:
            continue
        if key_indent is None:
            key_indent = indent
        if indent == key_indent:
            match = IMAGE_LINE.fullmatch(text)
            if match:
                lead, quote, _, trail = match.groups()
                lines[i] = f"{lead}{quote}{new_image}{quote}{trail}{line[len(text):]}"
                return "".join(lines)
    return None


def compose_matches(saved_raw: str | None, original_raw: str, service_name: str,
                    new_image: str) -> bool:
    """Is the saved compose the original one with only that image changed?"""
    expected = _load_compose(original_raw)
    services = expected.get("services")
    if not isinstance(services, dict) or not isinstance(services.get(service_name), dict):
        return False
    services[service_name]["image"] = new_image
    return _load_compose(saved_raw) == expected


def with_tag(image: str, tag: str) -> str:
    """The same image reference with another tag."""
    ref = image.strip().split("@", 1)[0]
    head, _, last = ref.rpartition("/")
    name = last.split(":", 1)[0]
    return f"{head}/{name}:{tag}" if head else f"{name}:{tag}"


def registry_repository(image: str) -> tuple[str, str]:
    """Where to list an image's tags: (registry host, repository)."""
    normalized = normalize_image(image)
    head, separator, remainder = normalized.partition("/")
    if separator and ("." in head or ":" in head or head == "localhost"):
        return head, remainder
    repository = normalized if "/" in normalized else DOCKER_HUB_IMPLICIT_NAMESPACE + normalized
    return "registry-1.docker.io", repository


async def _registry_token(client: httpx.AsyncClient, challenge: str) -> str | None:
    """Get an anonymous pull token from the realm a registry's 401 points to."""
    # Several challenges may be joined ("Bearer ..., Basic realm=..."): keep the Bearer one
    bearer = re.search(r'Bearer\s+(.*?)(?=,\s*(?:Basic|Digest|Negotiate)\s|$)', challenge, re.I)
    params = dict(re.findall(r'(\w+)="([^"]*)"', bearer.group(1) if bearer else challenge))
    realm = params.pop("realm", None)
    if not realm:
        return None
    resp = await client.get(realm, params=params)
    resp.raise_for_status()
    payload = resp.json()
    return payload.get("token") or payload.get("access_token")


async def list_registry_tags(image: str) -> list[str] | None:
    """Every tag the registry publishes for this image, or None on failure.

    Registry API v2 with an anonymous token: Docker Hub, ghcr.io and other
    public registries. Private registries are out of scope.
    """
    host, repository = registry_repository(image)
    url = f"https://{host}/v2/{repository}/tags/list?n=1000"
    headers: dict = {}
    tags: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            for _ in range(REGISTRY_MAX_PAGES):
                resp = await client.get(url, headers=headers)
                if resp.status_code == 401 and not headers:
                    token = await _registry_token(client, resp.headers.get("WWW-Authenticate", ""))
                    if not token:
                        raise RuntimeError("no anonymous token offered")
                    headers = {"Authorization": f"Bearer {token}"}
                    resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                tags.extend(resp.json().get("tags") or [])
                next_url = resp.links.get("next", {}).get("url")
                if not next_url:
                    break
                url = urljoin(url, next_url)
    except Exception as e:
        logger.error(f"✗ Could not list the tags of {host}/{repository}: {e}")
        return None
    logger.info(f"Registry {host}/{repository}: {len(tags)} tag(s)")
    return tags


# ---------------------------------------------------------------------------
# Base image rebuild: Coolify applications built on a watched base image
# ---------------------------------------------------------------------------
#
# Applications built from a Dockerfile (roadbook, lametric…) are rebuilt only
# on a push. Diun watches their base through its file provider, whose entry
# carries in metadata the applications to rebuild and the major series they
# run on. A republished base (PHP patches) rebuilds them; a base that moved to
# another major (serversideup v4 -> v5) is only announced.

BASE_VERSION_LABEL = "org.opencontainers.image.version"
BASE_PLATFORM = ("linux", "amd64")
MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


async def fetch_image_version(image: str, reference: str | None = None) -> str | None:
    """The version label of an image (linux/amd64), or None if unreadable.

    reference is the digest Diun reported, the image's tag otherwise. It may
    point to an index (multi-platform) or straight to a manifest.
    """
    host, repository = registry_repository(image)
    ref = reference or image_tag(image)
    base_url = f"https://{host}/v2/{repository}"
    auth: dict = {}
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            async def get(url: str, accept: str | None = None) -> httpx.Response:
                nonlocal auth
                extra = {"Accept": accept} if accept else {}
                resp = await client.get(url, headers={**auth, **extra})
                if resp.status_code == 401 and not auth:
                    token = await _registry_token(client, resp.headers.get("WWW-Authenticate", ""))
                    if not token:
                        raise RuntimeError("no anonymous token offered")
                    auth = {"Authorization": f"Bearer {token}"}
                    resp = await client.get(url, headers={**auth, **extra})
                resp.raise_for_status()
                return resp

            manifest = (await get(f"{base_url}/manifests/{ref}", MANIFEST_ACCEPT)).json()
            if "manifests" in manifest:
                digests = [m.get("digest") for m in manifest["manifests"]
                           if (m.get("platform", {}).get("os"),
                               m.get("platform", {}).get("architecture")) == BASE_PLATFORM]
                if not digests:
                    raise RuntimeError("no linux/amd64 image in the index")
                manifest = (await get(f"{base_url}/manifests/{digests[0]}", MANIFEST_ACCEPT)).json()
            config = (await get(f"{base_url}/blobs/{manifest['config']['digest']}")).json()
    except Exception as e:
        logger.error(f"✗ Could not read the version of {host}/{repository}@{ref}: {e}")
        return None
    labels = (config.get("config") or {}).get("Labels") or {}
    version = labels.get(BASE_VERSION_LABEL)
    logger.info(f"Registry {host}/{repository}@{ref}: version label {version!r}")
    return version


def base_series_matches(version: str | None, series: str | None) -> bool:
    """True when the base version is in the major series the applications run.

    Only the major is compared, with or without "v": "v4.5.1-33486634677" is in
    "v4", "v5.0.0-beta3" is not. Anything unreadable is not a match: the caller
    then announces instead of rebuilding.
    """
    got = parse_tag(version or "")
    want = parse_tag(series or "")
    if got is None or want is None:
        return False
    return got[1][:1] == want[1][:1]


APP_DEPLOY_TIMEOUT_SECONDS = 30 * 60
APP_DEPLOY_TERMINAL = ("finished", "failed", "cancelled-by-user")

_base_rebuild_locks: dict[str, asyncio.Lock] = {}


def base_rebuild_lock(image: str) -> asyncio.Lock:
    """One rebuild run per base image (repository and tag) at a time."""
    key = f"{normalize_image(image)}:{image_tag(image)}"
    return _base_rebuild_locks.setdefault(key, asyncio.Lock())


def _coolify_headers(coolify_token: str) -> dict:
    return {"Authorization": f"Bearer {coolify_token}", **get_cloudflare_headers()}


async def deploy_application(coolify_url: str, coolify_token: str, uuid: str) -> str | None:
    """Queue a deployment of a Coolify application; its deployment uuid, or None.

    For the dockercompose build pack, Coolify always builds with
    "docker compose build --pull": a plain deployment pulls the new base.
    """
    url = f"{coolify_url.rstrip('/')}/api/v1/deploy"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, headers=_coolify_headers(coolify_token), params={"uuid": uuid})
            resp.raise_for_status()
    except Exception as e:
        logger.error(f"✗ Coolify did not queue a deployment of application {uuid}: {e}")
        return None
    deployment_uuid = _extract_deployment_uuid(resp)
    logger.info(f"✓ Deployment of application {uuid} queued: {deployment_uuid}")
    return deployment_uuid


async def get_deployment_status(coolify_url: str, coolify_token: str, deployment_uuid: str) -> str | None:
    """A Coolify deployment's status (queued, in_progress, finished…), or None if unreachable."""
    url = f"{coolify_url.rstrip('/')}/api/v1/deployments/{deployment_uuid}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=_coolify_headers(coolify_token))
            resp.raise_for_status()
            return resp.json().get("status")
    except Exception as e:
        logger.warning(f"Could not read deployment {deployment_uuid}: {e}")
        return None


async def wait_for_application_deployment(coolify_url: str, coolify_token: str, deployment_uuid: str,
                                          timeout: float = APP_DEPLOY_TIMEOUT_SECONDS,
                                          grace: float = WATCH_TRANSITION_GRACE_SECONDS) -> str:
    """Follow a deployment until a terminal status; "timeout" if none came in time.

    An unreachable Coolify (None) proves nothing: keep waiting.
    """
    started = time.time()
    last_logged = object()
    while True:
        status = await get_deployment_status(coolify_url, coolify_token, deployment_uuid)
        if status != last_logged:
            logger.info(f"Deployment {deployment_uuid}: status={status}")
            last_logged = status
        if status in APP_DEPLOY_TERMINAL:
            return status
        if time.time() - started >= timeout:
            logger.warning(f"Gave up following deployment {deployment_uuid}: last status={status}")
            return "timeout"
        await asyncio.sleep(watch_interval(time.time() - started, grace))


async def get_applications(coolify_url: str, coolify_token: str) -> list[dict]:
    """The Coolify applications with their compose file, [] if Coolify cannot be read.
    The payload carries environment data: never log it."""
    url = f"{coolify_url.rstrip('/')}/api/v1/applications"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=_coolify_headers(coolify_token))
            resp.raise_for_status()
            return [a for a in resp.json() if isinstance(a, dict) and a.get("uuid")]
    except Exception as e:
        logger.warning(f"Could not list the Coolify applications: {e}")
        return []


async def get_application_names(coolify_url: str, coolify_token: str) -> dict[str, str]:
    """{uuid: name} of the Coolify applications, {} if Coolify cannot be read."""
    return {a["uuid"]: a.get("name") or a["uuid"]
            for a in await get_applications(coolify_url, coolify_token)}


# A rebuild cut by a restart of the dispatcher resumes where it stopped: its progress
# (applications done, deployment in flight) is kept in a file next to CACHE_FILE.
REBUILD_STATE_FILE = CACHE_FILE.with_name("rebuild_state.json")


def _save_rebuild_state(state: dict | None) -> None:
    """Keep the progress of the running rebuild; None forgets it."""
    try:
        if state is None:
            REBUILD_STATE_FILE.unlink(missing_ok=True)
            return
        REBUILD_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        REBUILD_STATE_FILE.write_text(json.dumps(state, separators=(",", ":")))
    except Exception as e:
        logger.warning(f"Could not save {REBUILD_STATE_FILE}: {e}")


def load_rebuild_state() -> dict | None:
    """The progress of a rebuild that was cut, None if there is none."""
    try:
        return json.loads(REBUILD_STATE_FILE.read_text())
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.warning(f"Could not read {REBUILD_STATE_FILE}: {e}")
        return None


def resume_rebuild() -> None:
    """At startup: carry on with a rebuild the last run did not finish."""
    state = load_rebuild_state()
    if not state:
        return
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    coolify_token = os.getenv("COOLIFY_TOKEN", "").strip()
    if not coolify_url or not coolify_token:
        logger.warning("A rebuild was cut but COOLIFY_API_URL or COOLIFY_TOKEN is not set")
        return
    logger.info(f"Resuming the rebuild on {state['image']} ({state['version']}) "
                f"after {len(state['results'])} application(s)")
    spawn(rebuild_applications(coolify_url, coolify_token, state["image"], state["version"],
                               state["uuids"], resume=state))


async def rebuild_applications(coolify_url: str, coolify_token: str, image: str,
                               version: str, uuids: list[str],
                               resume: dict | None = None) -> list[tuple[str, str, str | None]]:
    """Rebuild the applications built on a base, in order, stopping at the first failure.

    Returns (uuid, outcome, deployment uuid) per application, [] when a run for
    this base is already in progress (it already pulls the newest base).
    """
    lock = base_rebuild_lock(image)
    if lock.locked():
        logger.info(f"A rebuild on {image} is already running, this event is dropped")
        return []
    async with lock:
        names = await get_application_names(coolify_url, coolify_token)
        results: list[tuple[str, str, str | None]] = (
            [tuple(r) for r in resume["results"]] if resume else [])

        def checkpoint(current: dict | None = None) -> None:
            _save_rebuild_state({"image": image, "version": version, "uuids": uuids,
                                 "results": results, "current": current})

        try:
            if resume and resume.get("current"):
                # The deployment in flight when the dispatcher stopped went on in Coolify
                current = resume["current"]
                outcome = await wait_for_application_deployment(
                    coolify_url, coolify_token, current["deployment_uuid"])
                logger.info(f"Rebuild of {names.get(current['uuid'], current['uuid'])} "
                            f"on {image}: {outcome} (resumed)")
                results.append((current["uuid"], outcome, current["deployment_uuid"]))
                checkpoint()
            for uuid in uuids[len(results):]:
                if results and results[-1][1] != "finished":
                    results.append((uuid, "not deployed", None))
                    continue
                deployment_uuid = await deploy_application(coolify_url, coolify_token, uuid)
                if not deployment_uuid:
                    results.append((uuid, "refused", None))
                    continue
                checkpoint({"uuid": uuid, "deployment_uuid": deployment_uuid})
                outcome = await wait_for_application_deployment(coolify_url, coolify_token, deployment_uuid)
                logger.info(f"Rebuild of {names.get(uuid, uuid)} on {image}: {outcome}")
                results.append((uuid, outcome, deployment_uuid))
                checkpoint()
        except BaseException as e:
            # Stopped by a restart (not by a bug): the next start resumes from the checkpoint
            resumable = isinstance(e, asyncio.CancelledError)
            if not resumable:
                _save_rebuild_state(None)
            # Diun will not send this event again: a run that dies (dispatcher
            # restarted, unexpected error) must say where it stopped.
            done = [f"• {names.get(u, u)}: {o}" for u, o, _ in results]
            left = [f"• {names.get(u, u)}: not deployed" for u in uuids[len(results):]]
            logger.error(f"✗ Rebuild on {image} interrupted: {type(e).__name__}: {e}")
            send_notification(
                load_apprise_urls(),
                f"❌ Rebuild on {image_tag(image)} ({version}) interrupted",
                f"🖼️ Base: {image}\n\n⚠️ {type(e).__name__}: {e}\n" + "\n".join(done + left)
                + ("\n\nIt will resume when the dispatcher restarts." if resumable else ""),
            )
            raise
        _save_rebuild_state(None)

    lines = []
    for uuid, outcome, deployment_uuid in results:
        line = f"• {names.get(uuid, uuid)}: {outcome}"
        if outcome not in ("finished", "not deployed") and deployment_uuid:
            line += f" (deployment {deployment_uuid})"
        lines.append(line)
    failed = next((r for r in results if r[1] != "finished"), None)
    if failed is None:
        title = f"✅ {len(results)} application(s) rebuilt on {image_tag(image)} ({version})"
    else:
        title = f"❌ Rebuild on {image_tag(image)} ({version}) stopped at {names.get(failed[0], failed[0])}"
    send_notification(load_apprise_urls(), title, f"🖼️ Base: {image}\n\n" + "\n".join(lines),
                      info=failed is None)
    return results


BASE_REBUILD_KEY = "rebuild"
BASE_SERIES_KEY = "rebuild_series"


def parse_rebuild_list(value) -> list[str]:
    """The application uuids of a Diun metadata value: "a, b,c," -> ["a", "b", "c"]."""
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


async def handle_base_image_event(image: str, status: str, digest: str | None,
                                  metadata: dict, uuids: list[str]) -> JSONResponse:
    """A Diun event for a watched base image (file provider, metadata "rebuild")."""
    # The payload names the applications to deploy: never from an unauthenticated caller
    if not os.getenv("WEBHOOK_SECRET", "").strip():
        logger.warning(f"Base {image}: WEBHOOK_SECRET is not set, base rebuilds are refused")
        return JSONResponse({"ok": False, "action": "base-refused"})

    if status != "update":
        logger.info(f"Base {image}: status={status}, nothing to rebuild")
        return JSONResponse({"ok": True, "action": "base-ignored"})

    series = str(metadata.get(BASE_SERIES_KEY) or "").strip()
    version = await fetch_image_version(image, digest)
    apprise_urls = load_apprise_urls()
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    coolify_token = os.getenv("COOLIFY_TOKEN", "").strip()
    names = await get_application_names(coolify_url, coolify_token) \
        if coolify_url and coolify_token else {}
    listed = "\n".join(f"• {names.get(uuid, uuid)}" for uuid in uuids)

    if not base_series_matches(version, series):
        logger.warning(f"Base {image} is at {version!r}, outside series {series!r}: announce only")
        send_notification(
            apprise_urls,
            f"⚠️ {image_tag(image)} — base now {version or 'unknown'}, outside series {series or '?'}",
            f"🖼️ Base: {image}\n\nℹ️ Nothing rebuilt: {len(uuids)} application(s) stay on "
            f"their last build. Plan the upgrade, then update rebuild_series in Diun's "
            f"bases.yml.\n{listed}",
            info=True,
        )
        return JSONResponse({"ok": True, "action": "base-announced", "version": version})

    if not is_auto_deploy_enabled():
        send_notification(
            apprise_urls,
            f"⬆️ {image_tag(image)} — base updated ({version})",
            f"🖼️ Base: {image}\n\nℹ️ AUTO_DEPLOY is off: redeploy these applications in "
            f"Coolify, staging first.\n{listed}",
            info=True,
        )
        return JSONResponse({"ok": True, "action": "base-notified", "version": version})

    if not coolify_url or not coolify_token:
        logger.warning("COOLIFY_API_URL or COOLIFY_TOKEN not configured, base rebuild skipped")
        return JSONResponse({"ok": True, "action": "base-no-coolify"})

    if base_rebuild_lock(image).locked():
        logger.info(f"A rebuild on {image} is already running, this event is dropped")
        return JSONResponse({"ok": True, "action": "base-busy"})

    logger.info(f"Base {image} updated to {version}: rebuilding {', '.join(uuids)}")
    spawn(rebuild_applications(coolify_url, coolify_token, image, version, uuids))
    return JSONResponse({"ok": True, "action": "base-rebuild", "version": version})


async def get_service(coolify_url: str, coolify_token: str, uuid: str) -> dict | None:
    """Read one Coolify service, or None if unreachable."""
    url = f"{coolify_url.rstrip('/')}/api/v1/services/{uuid}"
    headers = {"Authorization": f"Bearer {coolify_token}", **get_cloudflare_headers()}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return resp.json()
    except Exception as e:
        logger.warning(f"Could not read service {uuid}: {type(e).__name__}")
        return None


async def patch_compose(coolify_url: str, coolify_token: str, uuid: str, raw: str) -> bool:
    """Save a new compose for a Coolify service.

    The response carries the service's environment variables in clear: it is
    never logged, only its status code.
    """
    url = f"{coolify_url.rstrip('/')}/api/v1/services/{uuid}"
    headers = {"Authorization": f"Bearer {coolify_token}", **get_cloudflare_headers()}
    body = {"docker_compose_raw": base64.b64encode(raw.encode()).decode()}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.patch(url, headers=headers, json=body)
    except Exception as e:
        logger.error(f"✗ Could not save the compose of service {uuid}: {type(e).__name__}")
        return False
    if resp.is_success:
        logger.info(f"✓ Compose of service {uuid} saved (status {resp.status_code})")
        return True
    logger.error(f"✗ Coolify refused the compose of service {uuid}: status {resp.status_code}")
    return False


def ignored_containers() -> list[str]:
    raw = os.getenv("IGNORE_CONTAINERS", "").strip()
    return [c.strip() for c in raw.split(",") if c.strip()]


def is_series_ignored(uuid: str, service_name: str) -> bool:
    """IGNORE_CONTAINERS names containers: Coolify names them <service>-<uuid>."""
    ignored = ignored_containers()
    return service_name in ignored or f"{service_name}-{uuid}" in ignored


def _series_lock(key: str) -> asyncio.Lock:
    return _series_locks.setdefault(key, asyncio.Lock())


def series_upgrade_blocked(key: str) -> str | None:
    """Why an upgrade of this resource cannot start now: "busy", "too-soon", or None."""
    if _series_lock(key).locked():
        logger.info(f"Upgrade of {key} already running, skipped")
        return "busy"
    if time.time() - _series_last_attempt.get(key, 0) < SERIES_MIN_INTERVAL_SECONDS:
        logger.info(f"{key} was already upgraded in the last 24 h, skipped")
        return "too-soon"
    return None


def spawn(coro) -> None:
    """Run a coroutine in the background, keeping a reference until it ends."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def build_upgrade_link(uuid: str, service_name: str, tag: str) -> str:
    """The manual link that applies a proposed upgrade (empty if not configurable)."""
    dispatcher_url = os.getenv("DISPATCHER_URL", "").strip()
    if not dispatcher_url:
        return ""
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    uuid_short = uuid[:SHORT_UUID_LENGTH]
    cache_uuid(uuid_short, uuid)
    secret_param = f"&secret={webhook_secret}" if webhook_secret else ""
    return (f"\n\n🚀 Apply: {dispatcher_url}/upgrade?uuid={uuid_short}"
            f"&service={service_name}&tag={tag}{secret_param}")


def _server_name(service: dict) -> str:
    return (service.get("server") or {}).get("name") or "unknown"


async def upgrade_resource(service: dict, service_name: str, target_tag: str) -> str:
    """Move one compose service of a Coolify service to target_tag, guarded.

    One upgrade at a time per resource, at most one attempt a day. Returns
    "applied", "failed", "busy" or "too-soon".
    """
    key = f"{service.get('uuid', '')}/{service_name}"
    blocked = series_upgrade_blocked(key)
    if blocked:
        return blocked
    uuid = service.get("uuid", "")
    async with _series_lock(key), service_restart_lock(uuid):
        _series_last_attempt[key] = time.time()
        try:
            return await _apply_series_upgrade(service, service_name, target_tag)
        finally:
            # Also covers the rollback restart, which is not watched
            await hold_after_restart(uuid)


async def _apply_series_upgrade(service: dict, service_name: str, target_tag: str) -> str:
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    token = os.getenv("COOLIFY_TOKEN", "").strip()
    uuid = service.get("uuid", "")
    server = _server_name(service)
    urls = load_apprise_urls()

    # Work from the compose as saved right now, not from a listing that may be old
    current = await get_service(coolify_url, token, uuid)
    original_raw = (current or {}).get("docker_compose_raw")
    entry = series_policies(original_raw).get(service_name)
    if not entry:
        logger.error(f"✗ Cannot read the compose of {service_name} (service {uuid}): "
                     f"does COOLIFY_TOKEN have the read:sensitive permission?")
        send_notification(urls, f"❌ {service_name} — cannot upgrade to {target_tag}",
                          build_notification_body(server, target_tag, service_name,
                                                  "\n\n⚠️ Compose not readable: nothing was changed."),
                          subjects={service_name: False})
        return "failed"

    old_image = entry["image"]
    new_image = with_tag(old_image, target_tag)
    change = f"{image_tag(old_image)} → {target_tag}"
    baseline_status = current.get("status") or service.get("status", "")

    def fail(reason: str, restored: bool) -> str:
        restored_text = "\n↩️ Original compose restored." if restored else ""
        send_notification(urls, f"❌ {service_name} {change} failed",
                          build_notification_body(server, new_image, service_name,
                                                  f"\n\n⚠️ {reason}{restored_text}"),
                          subjects={service_name: False})
        return "failed"

    async def restore() -> bool:
        return await patch_compose(coolify_url, token, uuid, original_raw)

    new_raw = rewrite_image_line(original_raw, service_name, new_image)
    if new_raw is None or not compose_matches(new_raw, original_raw, service_name, new_image):
        return fail("The image: line could not be rewritten: nothing was changed.", False)

    logger.info(f"Upgrading {service_name} (service {uuid}): {old_image} → {new_image}")
    if not await patch_compose(coolify_url, token, uuid, new_raw):
        # The save may still have gone through (a timeout): put the original back
        return fail("Coolify refused the new compose.", await restore())

    saved = await get_service(coolify_url, token, uuid)
    if not compose_matches((saved or {}).get("docker_compose_raw"), original_raw, service_name, new_image):
        logger.error(f"✗ The compose Coolify saved for {service_name} differs beyond the image line")
        return fail("The compose Coolify saved differs beyond the image: line.",
                    await restore())

    if not (await trigger_coolify(coolify_url, token, uuid))["ok"]:
        return fail("Coolify refused the redeploy.", await restore())

    back, status, note = await wait_for_service(coolify_url, token, uuid,
                                                baseline_status, service_name)
    if back:
        send_notification(urls, f"✅ {service_name} {change} applied",
                          build_notification_body(server, new_image, service_name,
                                                  f"\n📊 Status: {status}{note}"),
                          info=True, subjects={service_name: True})
        return "applied"

    restored = await restore()
    if restored:
        # Bring the previous version back up
        await trigger_coolify(coolify_url, token, uuid)
    return fail(f"The service never came back (last status: {status}).", restored)


async def check_series(service: dict, service_name: str, policy: str, image: str) -> str | None:
    """Look for a newer tag within the policy and apply it, or propose it."""
    uuid = service.get("uuid", "")
    tags = await list_registry_tags(image)
    if not tags:
        return None
    current_tag = image_tag(image)
    target = pick_series_target(current_tag, tags, policy)
    if target is None:
        logger.info(f"{service_name} (service {uuid}) is up to date on {current_tag} ({policy})")
        return None

    announce_only = policy in SERIES_ANNOUNCE_ONLY
    if is_auto_deploy_enabled() and not announce_only:
        return await upgrade_resource(service, service_name, target)

    key = f"{uuid}/{service_name}"
    if _series_proposed.get(key) == target:
        return None
    _series_proposed[key] = target
    send_notification(
        load_apprise_urls(),
        f"🆕 {service_name} {current_tag} → {target} available",
        build_notification_body(
            _server_name(service), with_tag(image, target), service_name,
            ("\n\nℹ️ Follow policy announce: never applied automatically." if announce_only
             else f"\n\nℹ️ Follow policy {policy}: AUTO_DEPLOY is off, nothing was applied.")
            + build_upgrade_link(uuid, service_name, target)),
        info=True,
    )
    return "proposed"


async def run_series_check() -> None:
    """One pass over every Coolify resource carrying a series label."""
    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    token = os.getenv("COOLIFY_TOKEN", "").strip()
    if not coolify_url or not token:
        logger.warning("Series check skipped: Coolify not configured")
        return
    if coolify_is_down():
        logger.warning("Series check skipped: Coolify is unreachable")
        return
    services = await get_coolify_applications(coolify_url, token)
    if coolify_is_down():
        return
    if services and not any(s.get("docker_compose_raw") for s in services):
        logger.warning("Series check: Coolify hides every compose, "
                       "COOLIFY_TOKEN needs the read:sensitive permission")
        return
    for service in services:
        uuid = service.get("uuid", "")
        for name, entry in series_policies(service.get("docker_compose_raw")).items():
            if is_series_ignored(uuid, name):
                logger.info(f"{name} (service {uuid}) is in IGNORE_CONTAINERS, series check skipped")
                continue
            try:
                await check_series(service, name, entry["policy"], entry["image"])
            except Exception:
                logger.exception(f"Series check of {name} (service {uuid}) failed")


async def find_series_entry(coolify_url: str, service: dict, image: str) -> tuple[dict, str, dict] | None:
    """The labelled compose service of this Coolify service that runs the image:
    (service with its compose, compose service name, {policy, image})."""
    full = await get_service(coolify_url, os.getenv("COOLIFY_TOKEN", "").strip(), service.get("uuid", ""))
    if not full:
        return None
    merged = {**service, **full}
    wanted = normalize_image(image)
    for name, entry in series_policies(merged.get("docker_compose_raw")).items():
        if normalize_image(entry["image"]) == wanted:
            return merged, name, entry
    return None


def series_check_hour() -> int:
    raw = os.getenv("SERIES_CHECK_HOUR", "").strip()
    if raw.isdigit() and int(raw) < 24:
        return int(raw)
    if raw:
        logger.warning(f"SERIES_CHECK_HOUR={raw} is not an hour (0-23), using {SERIES_DEFAULT_CHECK_HOUR}")
    return SERIES_DEFAULT_CHECK_HOUR


def seconds_until_next_check(now: datetime, hour: int) -> float:
    """Seconds from now to the next time the clock shows hour:00."""
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def series_check_loop() -> None:
    while True:
        await asyncio.sleep(seconds_until_next_check(datetime.now(), series_check_hour()))
        try:
            await run_series_check()
        except Exception:
            logger.exception("Series check failed")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# A rejected webhook is worth one notification, not one per attempt: the endpoint may be
# reachable by scanners. Throttled per reason.
REJECTED_WEBHOOK_NOTIFY_INTERVAL_SECONDS = 600
_rejected_webhook_last_notified: dict[str, float] = {}


def notify_rejected_webhook(request: Request, reason: str) -> None:
    """Tell about a webhook the dispatcher refused. Method and path only: the query
    string carries the secret."""
    now = time.time()
    last = _rejected_webhook_last_notified.get(reason)
    if last is not None and now - last < REJECTED_WEBHOOK_NOTIFY_INTERVAL_SECONDS:
        return
    _rejected_webhook_last_notified[reason] = now
    send_notification(
        load_apprise_urls(),
        f"❌ Webhook rejected — {reason}",
        f"⚠️ {request.method} {request.url.path} was refused with: {reason}.\n"
        f"Further identical rejections are not notified for "
        f"{REJECTED_WEBHOOK_NOTIFY_INTERVAL_SECONDS // 60} min.",
        urgent=True,  # someone may be probing the endpoint: not for the morning
    )


# Diun sends webhooks with GET by default (JSON in the body); accept both.
@app.api_route("/webhook", methods=["GET", "POST"])
async def diun_webhook(request: Request):
    # Debug: log request details
    content_type = request.headers.get('Content-Type', 'not set')
    content_length = request.headers.get('Content-Length', 'not set')
    logger.info(f"Webhook received | Content-Type: {content_type} | Content-Length: {content_length}")

    # Try to get raw body first
    try:
        raw_body = await request.body()
        logger.info(f"Raw body (first 300 chars): {raw_body[:300]}")

        # Parse JSON manually from raw body
        data = json.loads(raw_body)
        logger.info(f"✓ Parsed JSON successfully")
    except json.JSONDecodeError as e:
        logger.error(f"✗ Failed to parse JSON from body: {e}")
        notify_rejected_webhook(request, "invalid JSON")
        raise HTTPException(status_code=400, detail="Invalid JSON")
    except Exception as e:
        logger.error(f"✗ Error reading body: {e}")
        notify_rejected_webhook(request, "request body unreadable")
        raise HTTPException(status_code=400, detail="Error reading request")

    # Optional secret validation
    secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if secret:
        provided = (
            request.headers.get("X-Diun-Secret")
            or request.query_params.get("secret")
        )
        if provided != secret:
            logger.warning("Invalid webhook secret")
            notify_rejected_webhook(request, "invalid secret")
            raise HTTPException(status_code=401, detail="Unauthorized")

    logger.info(f"Received webhook payload: {json.dumps(data, indent=2)}")

    hostname = data.get("hostname", "unknown")
    status = data.get("status", "")
    image = data.get("image", "unknown")
    metadata = data.get("metadata", {})
    container_name = metadata.get("ctn_names", "unknown")
    if status == "update" and image != "unknown" and data.get("digest"):
        _event_digests[image_version_key(image)] = data["digest"]

    # A base image watched by Diun's file provider: rebuild what is built on it
    rebuild = parse_rebuild_list(metadata.get(BASE_REBUILD_KEY))
    if rebuild:
        logger.info(f"Base image event: image={image} status={status} rebuild={rebuild}")
        return await handle_base_image_event(image, status, data.get("digest"), metadata, rebuild)

    logger.info(f"Event: hostname={hostname} container={container_name} image={image} status={status}")

    if status not in ("new", "update"):
        logger.info(f"Ignoring status={status}")
        return JSONResponse({"ok": True, "action": "ignored"})

    # Check if container is in ignore list
    if container_name in ignored_containers():
        logger.info(f"Container {container_name} is in ignore list, skipping notification")
        return JSONResponse({"ok": True, "action": "ignored"})

    apprise_urls = load_apprise_urls()

    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    coolify_token = os.getenv("COOLIFY_TOKEN", "").strip()

    uuid = None
    matched_service = None
    database = None
    deploy_link = ""
    if coolify_url and coolify_token:
        if coolify_is_down():
            return coolify_down_response(container_name, image, status, hostname)
        services = await get_coolify_applications(coolify_url, coolify_token)
        if coolify_is_down():
            return coolify_down_response(container_name, image, status, hostname)
        matched_service = find_service_by_image(services, image, container_name)
        uuid = matched_service.get("uuid") if matched_service else None
        if not uuid and status == "update":
            # Neither a service nor an application: a standalone database, maybe
            database = find_database(
                await get_coolify_databases(coolify_url, coolify_token), image, container_name)
            if database:
                uuid = database["uuid"]
                container_name = database.get("name") or container_name
        if not uuid and status == "update":
            # Not a database either: a side container (database, cache) of a compose
            # application, named after the uuid of the application
            uuid = find_application_by_container(
                await get_applications(coolify_url, coolify_token), container_name, image)
        if uuid:
            deploy_link = build_deploy_link(uuid)
    else:
        logger.warning("COOLIFY_API_URL or COOLIFY_TOKEN not configured")

    status_emoji = "🆕" if status == "new" else "⬆️"
    available_text = "new image available" if uuid else "new image (no deploy available)"

    # Prefer the real server name Coolify knows for the matched resource;
    # fall back to the hostname Diun reported (often just the container id).
    server_display = hostname.split('.')[0] if hostname != "unknown" else hostname
    if matched_service:
        coolify_server = matched_service.get("server", {}).get("name")
        if coolify_server:
            server_display = coolify_server
    elif database:
        server_display = database_server_name(database) or server_display

    # "new": never a redeploy (see classify_new_tag). Only a tag newer than the
    # one in service is worth a notification; the user adopts it by changing the
    # tag in Coolify. Before this, a "new" event redeployed like an "update": a
    # Diun restarted with an empty database redeployed every resource at once.
    configured = find_configured_image(matched_service, image) if matched_service else None
    if status == "new":
        kind = classify_new_tag(configured, image)
        if kind != "newer":
            logger.info(f"New tag {image} is {kind} for {container_name} "
                        f"(configured: {configured}), nothing to do")
            return JSONResponse({"ok": True, "uuid": uuid, "action": f"new-tag-{kind}"})
        # A resource following a virtual series (diun-dispatcher.follow) moves
        # to a tag within its policy by itself (or, with follow=announce, says
        # so once): check it now rather than announcing it. Beyond the policy,
        # announce as usual.
        series = await find_series_entry(coolify_url, matched_service, image) if uuid else None
        if series:
            series_service, name, entry = series
            if pick_series_target(image_tag(entry["image"]), [image_tag(image)], entry["policy"]):
                logger.info(f"New tag {image} is within the {entry['policy']} policy of {name}, "
                            f"checking its series")
                spawn(check_series(series_service, name, entry["policy"], entry["image"]))
                return JSONResponse({"ok": True, "uuid": uuid, "action": "series-check"})
        running = f" (running {image_tag(configured)})" if configured else ""
        send_notification(
            apprise_urls,
            f"{status_emoji} {container_name} — new version available: {image_tag(image)}{running}",
            build_notification_body(
                server_display, image, container_name,
                "\n\nℹ️ No automatic deployment: change the tag in Coolify to upgrade."),
            info=True,
        )
        return JSONResponse({"ok": True, "uuid": uuid, "action": "new-tag-notified"})

    # "update" for another tag than the one in service: with watch_repo, Diun
    # also follows the other series it listed, and reports them when they are
    # republished. Resources are matched by repository, so without this check a
    # republished 1.26 or 1.28 would restart the resource running 1.27 for nothing.
    if configured and image_tag(configured) != image_tag(image):
        logger.info(f"Update of {image} is not the tag in service for {container_name} "
                    f"(configured: {configured}), nothing to do")
        return JSONResponse({"ok": True, "uuid": uuid, "action": "update-other-tag"})

    # AUTO_DEPLOY ("update" of the tag in service): redeploy by itself, one restart
    # per service for the whole Diun pass, and stay silent until Coolify reports back.
    # A standalone database only with DATABASE_AUTO_DEPLOY as well: same queue, same lock.
    database_held = database is not None and not is_database_auto_deploy_enabled()
    if uuid and is_auto_deploy_enabled() and not database_held:
        action = schedule_service_redeploy(
            coolify_url, coolify_token, uuid, (matched_service or database or {}).get("status", ""),
            container_name, image, server_display, deploy_link)
        return JSONResponse({"ok": True, "uuid": uuid, "action": action})

    title = f"{status_emoji} {container_name} — {available_text}"
    body = build_notification_body(server_display, image, container_name, deploy_link)

    # Coolify is configured but runs nothing for this image: Diun watches something the
    # dispatcher cannot act on, which is a problem to look at, not an announcement.
    unknown_to_coolify = bool(coolify_url and coolify_token) and not uuid
    # A database held back while the rest redeploys by itself waits for the user: that
    # must reach them even with NOTIFY_LEVEL=failures.
    needs_the_user = unknown_to_coolify or (database_held and is_auto_deploy_enabled())
    send_notification(apprise_urls, title, body, info=not needs_the_user)

    return JSONResponse({"ok": True, "uuid": uuid})


@app.get("/deploy")
async def manual_deploy(request: Request, uuid: str, secret: str = ""):
    """Manually trigger a Coolify deployment and show confirmation page"""
    # Validate secret
    expected_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if expected_secret and secret != expected_secret:
        logger.warning(f"Invalid deploy secret")
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Resolve UUID (short → full if cached)
    resolved_uuid = uuid
    if len(uuid) <= SHORT_UUID_LENGTH:
        full_uuid = get_uuid_from_cache(uuid)
        if full_uuid:
            logger.info(f"Resolved short UUID {uuid} → {full_uuid}")
            resolved_uuid = full_uuid
        else:
            logger.warning(f"Short UUID {uuid} not found in cache, may be expired")
            raise HTTPException(status_code=404, detail="UUID not found in cache (may be expired)")

    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    coolify_token = os.getenv("COOLIFY_TOKEN", "").strip()

    if not coolify_url or not coolify_token:
        raise HTTPException(status_code=500, detail="Coolify not configured")

    # Enrich logs with deployment details
    deployment_info = "unknown service"
    container_name = "unknown"
    image = "unknown"
    hostname = "unknown"
    deployed = False
    busy = False

    services = await get_coolify_applications(coolify_url, coolify_token)
    deployment = find_deployment_by_uuid(services, resolved_uuid)
    baseline = next((s.get("status", "") for s in services if s.get("uuid") == resolved_uuid), "")
    if not deployment and not coolify_is_down():
        database = next((d for d in await get_coolify_databases(coolify_url, coolify_token)
                         if d.get("uuid") == resolved_uuid), None)
        if database:
            _database_uuids.add(resolved_uuid)
            baseline = database.get("status", "")
            deployment = {
                "container_name": database.get("name", "unknown"),
                "image": database.get("image", "unknown"),
                "hostname": database_server_name(database) or "unknown",
                "uuid": resolved_uuid,
                "type": "standalone database",
            }
    if not deployment and not coolify_is_down():
        application_name = (await get_application_names(coolify_url, coolify_token)).get(resolved_uuid)
        if application_name:
            _application_uuids.add(resolved_uuid)
            deployment = {
                "container_name": application_name,
                "image": "unknown",
                "hostname": "unknown",
                "uuid": resolved_uuid,
                "type": "application with side containers",
            }
    lock = service_restart_lock(resolved_uuid)
    # A pending automatic redeploy counts too: the request would otherwise
    # queue behind it and hang for the whole restart.
    if deployment and (lock.locked() or resolved_uuid in _pending_redeploys):
        busy = True
        logger.warning(f"✗ Not deploying {resolved_uuid}: a redeploy of this service is already running")
    elif deployment:
        container_name = deployment['container_name']
        image = deployment['image']
        hostname = deployment['hostname']
        deployment_info = f"{container_name} ({deployment['type']}) @ {hostname}"
        logger.info(f"🚀 Deploying: {deployment_info} | Image: {image}")

        # Trigger deployment, and keep the service locked until it is back
        await lock.acquire()
        try:
            result = await trigger_coolify(coolify_url, coolify_token, resolved_uuid)
            deployed = result["ok"]
        except BaseException:
            lock.release()
            raise
        if deployed:
            spawn(_release_when_back(coolify_url, coolify_token, resolved_uuid,
                                     baseline, container_name, lock,
                                     result.get("deployment_uuid")))
        else:
            # Refused or timed out: Coolify may still have accepted it
            spawn(_release_after_hold(resolved_uuid, lock))

        if deployed:
            logger.info(f"✓ Deployment triggered successfully: {deployment_info}")
            log_recent_deployment(container_name, image, hostname)
        else:
            logger.warning(f"✗ Deployment failed: {deployment_info}")

    return templates.TemplateResponse(request, "deploy_confirmation.html", {
        "deployed": deployed,
        "busy": busy,
        "container_name": container_name,
        "image": image,
        "hostname": hostname,
        "uuid": resolved_uuid,
        "recent_deployments": _recent_deployments
    })


@app.get("/upgrade")
async def manual_upgrade(request: Request, uuid: str, service: str, tag: str, secret: str = ""):
    """Apply an upgrade proposed by the series check (link in the notification)."""
    expected_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if expected_secret and secret != expected_secret:
        logger.warning("Invalid upgrade secret")
        raise HTTPException(status_code=401, detail="Unauthorized")

    resolved_uuid = uuid
    if len(uuid) <= SHORT_UUID_LENGTH:
        resolved_uuid = get_uuid_from_cache(uuid)
        if not resolved_uuid:
            raise HTTPException(status_code=404, detail="UUID not found in cache (may be expired)")

    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    token = os.getenv("COOLIFY_TOKEN", "").strip()
    if not coolify_url or not token:
        raise HTTPException(status_code=500, detail="Coolify not configured")

    coolify_service = await get_service(coolify_url, token, resolved_uuid)
    entry = series_policies((coolify_service or {}).get("docker_compose_raw")).get(service)
    if not entry:
        raise HTTPException(status_code=404, detail=f"No {SERIES_LABEL} label on {service}")

    # Re-check everything the link claims: the tag must still be newer, within
    # the policy, and published.
    tags = await list_registry_tags(entry["image"]) or []
    if tag not in tags or pick_series_target(image_tag(entry["image"]), [tag], entry["policy"]) != tag:
        raise HTTPException(status_code=400,
                            detail=f"{tag} is not an upgrade within the {entry['policy']} policy")

    # The upgrade lasts as long as the restart (up to WATCH_TIMEOUT_SECONDS):
    # run it in the background, its outcome comes as a notification.
    blocked = series_upgrade_blocked(f"{resolved_uuid}/{service}")
    if not blocked:
        spawn(upgrade_resource(coolify_service, service, tag))
    return templates.TemplateResponse(request, "deploy_confirmation.html", {
        "deployed": blocked is None,
        "container_name": f"{service} ({blocked or 'upgrade started'})",
        "image": with_tag(entry["image"], tag),
        "hostname": _server_name(coolify_service),
        "uuid": resolved_uuid,
        "recent_deployments": _recent_deployments,
    })


@app.get("/api/deployments")
async def get_deployments_api(secret: str = "", status: str = None, container: str = None, hostname: str = None):
    """Get all deployable applications/databases from Coolify services (requires secret)"""
    # Authenticate
    expected_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not expected_secret or secret != expected_secret:
        logger.warning("Unauthorized API access to /api/deployments")
        raise HTTPException(status_code=401, detail="Unauthorized")

    coolify_url = os.getenv("COOLIFY_API_URL", "").strip()
    coolify_token = os.getenv("COOLIFY_TOKEN", "").strip()

    if not coolify_url or not coolify_token:
        logger.warning("Coolify not configured, returning empty deployments")
        return JSONResponse({"deployments": []})

    services = await get_coolify_applications(coolify_url, coolify_token)
    deployments = extract_deployments_from_services(services)

    # Apply filters
    if container:
        deployments = [d for d in deployments if container.lower() in d.get("container_name", "").lower()]
    if hostname:
        deployments = [d for d in deployments if d.get("hostname") == hostname]

    return JSONResponse({"deployments": deployments})


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")
