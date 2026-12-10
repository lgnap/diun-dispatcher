import os
import json
import time
import httpx
from unittest.mock import patch, AsyncMock, MagicMock
from fastapi.testclient import TestClient
from main import app, get_cloudflare_headers, current_image_version as _real_current_image_version
from main import get_coolify_databases as _real_get_coolify_databases
import apprise
import pytest


@pytest.fixture(autouse=True)
def _isolated_image_versions(tmp_path):
    """The report reads the registry and remembers versions in a file: neither may
    touch the network or the disk of the test machine."""
    import main
    main._image_versions.clear()
    main._event_digests.clear()
    with patch.object(main, "VERSIONS_FILE", tmp_path / "image_versions.json"), \
         patch.object(main, "REBUILD_STATE_FILE", tmp_path / "rebuild_state.json"), \
         patch.object(main, "PENDING_STATE_FILE", tmp_path / "pending_redeploys.json", create=True), \
         patch.object(main, "HELD_FILE", tmp_path / "held_notifications.json", create=True), \
         patch.object(main, "current_image_version", new=AsyncMock(return_value=None)), \
         patch.object(main, "get_coolify_databases", new=AsyncMock(return_value=[])), \
         patch.object(main, "get_application_names", new=AsyncMock(return_value={})), \
         patch.object(main, "get_applications", new=AsyncMock(return_value=[])):
        yield
    main._image_versions.clear()
    main._database_uuids.clear()
    main._application_uuids.clear()
    if hasattr(main, "_unconfirmed"):
        main._unconfirmed.clear()


def test_get_cloudflare_headers_with_both_credentials():
    """Test that both headers are returned when both env vars are set"""
    with patch.dict(os.environ, {
        "CF_ACCESS_CLIENT_ID": "test-client-id",
        "CF_ACCESS_CLIENT_SECRET": "test-client-secret"
    }):
        headers = get_cloudflare_headers()
        assert headers == {
            "CF-Access-Client-Id": "test-client-id",
            "CF-Access-Client-Secret": "test-client-secret"
        }


def test_get_cloudflare_headers_missing_client_id():
    """Test that empty dict is returned when CF_ACCESS_CLIENT_ID is missing"""
    with patch.dict(os.environ, {
        "CF_ACCESS_CLIENT_SECRET": "test-secret"
    }, clear=True):
        headers = get_cloudflare_headers()
        assert headers == {}


def test_get_cloudflare_headers_missing_secret():
    """Test that empty dict is returned when CF_ACCESS_CLIENT_SECRET is missing"""
    with patch.dict(os.environ, {
        "CF_ACCESS_CLIENT_ID": "test-id"
    }, clear=True):
        headers = get_cloudflare_headers()
        assert headers == {}


def test_get_cloudflare_headers_both_empty():
    """Test that empty dict is returned when both env vars are empty"""
    with patch.dict(os.environ, {
        "CF_ACCESS_CLIENT_ID": "",
        "CF_ACCESS_CLIENT_SECRET": ""
    }, clear=True):
        headers = get_cloudflare_headers()
        assert headers == {}


# ============================================================================
# Integration Tests for Routes
# ============================================================================

client = TestClient(app)


def test_health_endpoint():
    """Test that /health returns 200 OK"""
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_favicon_endpoint():
    """Test that /favicon.ico is served (no 404 when opening the page)"""
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in response.content


def test_deploy_missing_secret():
    """Test that /deploy rejects request without valid secret"""
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "test-secret"}):
        response = client.get("/deploy?uuid=test-uuid&secret=wrong-secret")
        assert response.status_code == 401


def test_deploy_missing_uuid_in_cache():
    """Test that /deploy returns 404 when UUID not in cache"""
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "test-secret"}):
        response = client.get("/deploy?uuid=unknown&secret=test-secret")
        assert response.status_code == 404


@patch('main.get_coolify_applications')
@patch('main.trigger_coolify')
def test_deploy_success(mock_trigger, mock_coolify):
    """Test successful /deploy with valid credentials"""
    # Mock Coolify API responses
    mock_coolify.return_value = [
        {
            "uuid": "full-uuid-12345",
            "server": {"name": "server1"},
            "applications": [
                {"name": "app1", "image": "nginx:latest"}
            ],
            "databases": []
        }
    ]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": "dep-1"}

    with patch.dict(os.environ, {
        "WEBHOOK_SECRET": "test-secret",
        "COOLIFY_API_URL": "http://coolify",
        "COOLIFY_TOKEN": "token"
    }):
        # Cache the UUID first
        from main import cache_uuid
        cache_uuid("full-uui", "full-uuid-12345")

        # The background wait for the service is covered by its own tests
        with patch("main.spawn", new=lambda coro: coro.close()):
            response = client.get("/deploy?uuid=full-uui&secret=test-secret")
        assert response.status_code == 200
        assert "Deployment Status" in response.text


def test_api_deployments_missing_secret():
    """Test that /api/deployments requires secret"""
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "test-secret"}):
        response = client.get("/api/deployments?secret=wrong")
        assert response.status_code == 401


@patch('main.get_coolify_applications')
def test_api_deployments_success(mock_coolify):
    """Test /api/deployments with valid secret"""
    mock_coolify.return_value = [
        {
            "uuid": "service-1",
            "server": {"name": "prod"},
            "applications": [
                {"name": "web", "image": "nginx:latest"}
            ],
            "databases": [
                {"name": "db", "image": "postgres:14"}
            ]
        }
    ]

    with patch.dict(os.environ, {
        "WEBHOOK_SECRET": "test-secret",
        "COOLIFY_API_URL": "http://coolify",
        "COOLIFY_TOKEN": "token"
    }):
        response = client.get("/api/deployments?secret=test-secret")
        assert response.status_code == 200
        data = response.json()
        assert "deployments" in data
        assert len(data["deployments"]) == 2
        assert data["deployments"][0]["container_name"] == "web"
        assert data["deployments"][1]["container_name"] == "db"


@patch('main.get_coolify_applications')
def test_api_deployments_filtering(mock_coolify):
    """Test /api/deployments with container filter"""
    mock_coolify.return_value = [
        {
            "uuid": "service-1",
            "server": {"name": "prod"},
            "applications": [
                {"name": "web", "image": "nginx:latest"},
                {"name": "api", "image": "node:18"}
            ],
            "databases": []
        }
    ]

    with patch.dict(os.environ, {
        "WEBHOOK_SECRET": "test-secret",
        "COOLIFY_API_URL": "http://coolify",
        "COOLIFY_TOKEN": "token"
    }):
        response = client.get("/api/deployments?secret=test-secret&container=web")
        assert response.status_code == 200
        data = response.json()
        assert len(data["deployments"]) == 1
        assert data["deployments"][0]["container_name"] == "web"


def test_webhook_invalid_secret():
    """Test that /webhook rejects invalid secret"""
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "test-secret"}):
        payload = {"hostname": "host1", "status": "update", "image": "test:1.0"}
        response = client.post(
            "/webhook?secret=wrong",
            json=payload,
            headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 401


@patch('main.send_notification')
def test_webhook_ignored_status(mock_notify):
    """Test that /webhook ignores non-update statuses"""
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "test-secret"}):
        payload = {
            "hostname": "host1",
            "status": "ignored-status",
            "image": "test:1.0"
        }
        response = client.post(
            "/webhook?secret=test-secret",
            json=payload,
            headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 200
        assert response.json()["action"] == "ignored"
        mock_notify.assert_not_called()


# ============================================================================
# Image normalization / matching (regression: official Docker Hub images)
# ============================================================================

import pytest
from main import normalize_image, find_service_uuid_by_image, find_service_by_image


@pytest.mark.parametrize("diun_image,coolify_image", [
    # Official Docker Hub images: Diun normalizes them with the "library/"
    # namespace, Coolify stores them bare.
    ("docker.io/library/nextcloud:34-apache", "nextcloud:34-apache"),
    ("docker.io/library/redis:7-alpine", "redis:7-alpine"),
    ("docker.io/library/postgres:17-alpine", "postgres:17-alpine"),
    ("docker.io/library/eclipse-mosquitto:latest", "eclipse-mosquitto"),
    ("docker.io/library/busybox:latest", "busybox"),
    # Namespaced Docker Hub images (already working, guard against regression)
    ("docker.io/crazymax/diun:latest", "crazymax/diun:latest"),
    ("docker.io/vikunja/vikunja:latest", "vikunja/vikunja"),
    ("docker.io/privatebin/nginx-fpm-alpine:latest", "privatebin/nginx-fpm-alpine"),
    # Explicit registries (already working, guard against regression)
    ("ghcr.io/mealie-recipes/mealie:v3.21.0", "ghcr.io/mealie-recipes/mealie:v3.21.0"),
    ("docker.n8n.io/n8nio/n8n:latest", "docker.n8n.io/n8nio/n8n"),
    ("registry.example.com/lgnap/utick-sapiti-filling:latest",
     "registry.example.com/lgnap/utick-sapiti-filling:latest"),
])
def test_normalize_image_matches_diun_and_coolify_forms(diun_image, coolify_image):
    """Diun sends fully normalized refs; Coolify stores compose-style refs."""
    assert normalize_image(diun_image) == normalize_image(coolify_image)


def test_normalize_image_keeps_registry_port():
    """A registry port must not be mistaken for a tag separator."""
    assert normalize_image("registry.internal:5000/team/app:1.2") == \
        "registry.internal:5000/team/app"


def test_normalize_image_strips_digest():
    assert normalize_image("docker.io/library/redis@sha256:abc123") == "redis"


def test_normalize_image_does_not_strip_library_from_other_registries():
    """'library' is only the implicit Docker Hub namespace."""
    assert normalize_image("ghcr.io/library/thing:1") == "ghcr.io/library/thing"


def test_find_service_uuid_matches_official_image_in_databases():
    """Regression: nextcloud-server2's postgres was reported as not deployable."""
    services = [
        {
            "uuid": "svc-nextcloud",
            "server": {"name": "server2"},
            "applications": [{"name": "nextcloud", "image": "nextcloud:34-apache"}],
            "databases": [
                {"name": "redis", "image": "redis:7-alpine"},
                {"name": "postgres", "image": "postgres:17-alpine"},
            ],
        }
    ]
    assert find_service_uuid_by_image(
        services, "docker.io/library/postgres:17-alpine") == "svc-nextcloud"
    assert find_service_uuid_by_image(
        services, "docker.io/library/nextcloud:34-apache") == "svc-nextcloud"


def test_find_service_uuid_returns_none_for_unknown_image():
    services = [
        {
            "uuid": "svc-1",
            "applications": [{"name": "a", "image": "nginx:latest"}],
            "databases": [],
        }
    ]
    assert find_service_uuid_by_image(services, "docker.io/library/mariadb:11") is None


# ============================================================================
# Server name comes from Coolify, not from Diun's container-id hostname
# ============================================================================


def test_find_service_by_image_exposes_server_name():
    services = [
        {
            "uuid": "svc-1",
            "server": {"name": "server2-prod"},
            "applications": [{"name": "nextcloud", "image": "nextcloud:34-apache"}],
            "databases": [],
        }
    ]
    service = find_service_by_image(services, "docker.io/library/nextcloud:34-apache")
    assert service is not None
    assert service["uuid"] == "svc-1"
    assert service["server"]["name"] == "server2-prod"


# Two services pulling the same repository with different tags (prod :latest,
# staging :staging): the event must reach the one running the container.
STAGING_AND_PROD = [
    {"uuid": "svc000000000000000000001", "server": {"name": "server1"},
     "applications": [{"name": "nginx", "image": "registry.example.com/namour/mmss-nginx:staging"}], "databases": []},
    {"uuid": "svc000000000000000000002", "server": {"name": "server1"},
     "applications": [{"name": "nginx", "image": "registry.example.com/namour/mmss-nginx:latest"}], "databases": []},
]


def test_find_service_by_image_prefers_the_service_running_the_container():
    service = find_service_by_image(STAGING_AND_PROD, "registry.example.com/namour/mmss-nginx:latest",
                                    container_name="nginx-svc000000000000000000002")
    assert service["uuid"] == "svc000000000000000000002"


def test_find_service_by_image_reads_every_container_name():
    """Diun joins the names of a container with commas."""
    service = find_service_by_image(STAGING_AND_PROD, "registry.example.com/namour/mmss-nginx:staging",
                                    container_name="other, nginx-svc000000000000000000001")
    assert service["uuid"] == "svc000000000000000000001"


def test_find_service_by_image_without_container_prefers_the_same_tag():
    service = find_service_by_image(STAGING_AND_PROD, "registry.example.com/namour/mmss-nginx:latest")
    assert service["uuid"] == "svc000000000000000000002"


def test_find_service_by_image_falls_back_to_the_repository():
    """watch_repo: another tag of the repository still finds the service (and is
    then left alone because its tag is not the one in service)."""
    service = find_service_by_image(STAGING_AND_PROD[:1], "registry.example.com/namour/mmss-nginx:1.2",
                                    container_name="unknown")
    assert service["uuid"] == "svc000000000000000000001"


@patch('main.send_notification')
@patch('main.get_coolify_applications')
def test_webhook_uses_coolify_server_name(mock_coolify, mock_notify):
    """A matched image is labelled with Coolify's server name, not Diun's hostname."""
    mock_coolify.return_value = [
        {
            "uuid": "svc-1",
            "server": {"name": "server2-prod"},
            "applications": [{"name": "nextcloud", "image": "nextcloud:34-apache"}],
            "databases": [],
        }
    ]
    with patch.dict(os.environ, {
        "COOLIFY_API_URL": "http://coolify",
        "COOLIFY_TOKEN": "token",
    }, clear=True):
        payload = {
            "hostname": "b90c71eaee78",  # Diun's default container-id hostname
            "status": "update",
            "image": "docker.io/library/nextcloud:34-apache",
            "metadata": {"ctn_names": "nextcloud-abc"},
        }
        resp = client.post("/webhook", json=payload,
                           headers={"Content-Type": "application/json"})
        assert resp.status_code == 200
        body = mock_notify.call_args.args[2]
        assert "Server: server2-prod" in body
        assert "b90c71eaee78" not in body


@patch('main.send_notification')
@patch('main.get_coolify_applications')
def test_webhook_accepts_get_with_body(mock_coolify, mock_notify):
    """Diun's default webhook method is GET with a JSON body; it must not 405."""
    mock_coolify.return_value = []
    with patch.dict(os.environ, {}, clear=True):
        payload = {"hostname": "srv", "status": "update", "image": "nextcloud:34-apache"}
        resp = client.request("GET", "/webhook", content=json.dumps(payload),
                              headers={"Content-Type": "application/json"})
        assert resp.status_code == 200
        mock_notify.assert_called_once()


@patch('main.send_notification')
@patch('main.get_coolify_applications')
def test_webhook_falls_back_to_diun_hostname_without_match(mock_coolify, mock_notify):
    """With no Coolify match, keep Diun's reported hostname (domain trimmed)."""
    mock_coolify.return_value = [
        {
            "uuid": "svc-1",
            "server": {"name": "server2-prod"},
            "applications": [{"name": "other", "image": "otherimage:1"}],
            "databases": [],
        }
    ]
    with patch.dict(os.environ, {
        "COOLIFY_API_URL": "http://coolify",
        "COOLIFY_TOKEN": "token",
    }, clear=True):
        payload = {
            "hostname": "diun-host.example.com",
            "status": "update",
            "image": "docker.io/library/nginx:latest",
            "metadata": {"ctn_names": "nginx"},
        }
        resp = client.post("/webhook", json=payload,
                           headers={"Content-Type": "application/json"})
        assert resp.status_code == 200
        body = mock_notify.call_args.args[2]
        assert "Server: diun-host" in body
        assert "server2-prod" not in body


# ============================================================================
# Coolify deploy trigger must use POST (GET returns 405 Method Not Allowed)
# ============================================================================


@patch("main.httpx.AsyncClient")
def test_trigger_coolify_uses_post(mock_client_cls):
    import asyncio
    from main import trigger_coolify

    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()

    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=resp)
    http_client.get = AsyncMock(side_effect=AssertionError("deploy must POST, not GET"))

    cm = mock_client_cls.return_value
    cm.__aenter__ = AsyncMock(return_value=http_client)
    cm.__aexit__ = AsyncMock(return_value=False)

    result = asyncio.run(trigger_coolify("http://coolify", "tok", "svc-1"))

    assert result["ok"] is True
    http_client.post.assert_awaited_once()
    assert http_client.post.call_args.args[0] == \
        "http://coolify/api/v1/services/svc-1/restart?latest=true"


# ============================================================================
# AUTO_DEPLOY: the dispatcher redeploys by itself instead of sending a link
# ============================================================================


MATCHING_SERVICE = {
    "uuid": "svc-1",
    "status": "running:healthy",
    "server": {"name": "server2-prod"},
    "applications": [{"name": "nextcloud", "image": "nextcloud:34-apache"}],
    "databases": [],
}

# "update": the tag in service was republished -- the only event that deploys.
DIUN_PAYLOAD = {
    "hostname": "diun-host",
    "status": "update",
    "image": "docker.io/library/nextcloud:34-apache",
    "metadata": {"ctn_names": "nextcloud"},
}

AUTO_DEPLOY_ENV = {
    "COOLIFY_API_URL": "http://coolify",
    "COOLIFY_TOKEN": "token",
    "AUTO_DEPLOY": "true",
    "DISPATCHER_URL": "http://dispatcher",
    "WEBHOOK_SECRET": "s3cret",
}


def test_auto_deploy_is_disabled_by_default():
    from main import is_auto_deploy_enabled
    with patch.dict(os.environ, {}, clear=True):
        assert is_auto_deploy_enabled() is False


def test_auto_deploy_accepts_common_truthy_values():
    from main import is_auto_deploy_enabled
    for value in ("true", "TRUE", "1", "yes", "on"):
        with patch.dict(os.environ, {"AUTO_DEPLOY": value}, clear=True):
            assert is_auto_deploy_enabled() is True, value


def test_auto_deploy_treats_other_values_as_disabled():
    from main import is_auto_deploy_enabled
    for value in ("false", "0", "no", ""):
        with patch.dict(os.environ, {"AUTO_DEPLOY": value}, clear=True):
            assert is_auto_deploy_enabled() is False, value


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch('main.watch_deployment')
@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_webhook_triggers_deploy_when_auto_deploy_enabled(mock_coolify, mock_trigger, mock_notify, mock_watch, mock_status):
    """With AUTO_DEPLOY on, a matched image is redeployed without waiting for a click."""
    mock_coolify.return_value = [MATCHING_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": "dep-1"}

    resp, = _post_webhooks([DIUN_PAYLOAD])

    assert resp.status_code == 200
    assert mock_trigger.call_args.args[2] == "svc-1"


@patch('main.watch_deployment')
@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_webhook_stays_silent_until_deployment_finishes(mock_coolify, mock_trigger, mock_notify, mock_watch):
    """A successful auto-deploy notifies only once Coolify reports back."""
    mock_coolify.return_value = [MATCHING_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": "dep-1"}

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
        client.post("/webhook", json=DIUN_PAYLOAD, headers={"X-Diun-Secret": "s3cret"})

    mock_notify.assert_not_called()


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_webhook_notifies_with_manual_link_when_trigger_fails(mock_coolify, mock_trigger, mock_notify, mock_status):
    """If Coolify refuses the deploy, the user is told and gets the manual link."""
    mock_coolify.return_value = [MATCHING_SERVICE]
    mock_trigger.return_value = {"ok": False, "deployment_uuid": None}

    _post_webhooks([DIUN_PAYLOAD])

    mock_notify.assert_called_once()
    title = mock_notify.call_args.args[1]
    body = mock_notify.call_args.args[2]
    assert "\u274c" in title, "an auto-deploy that could not be triggered must read as a failure"
    assert "nextcloud" in body and "could not be triggered" in body
    assert "/deploy?uuid=" in body


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_webhook_keeps_manual_link_when_auto_deploy_disabled(mock_coolify, mock_trigger, mock_notify):
    """Default behaviour is unchanged: notify with a link, deploy nothing."""
    mock_coolify.return_value = [MATCHING_SERVICE]

    env = {**AUTO_DEPLOY_ENV, "AUTO_DEPLOY": "false"}
    with patch.dict(os.environ, env, clear=True):
        client.post("/webhook", json=DIUN_PAYLOAD, headers={"X-Diun-Secret": "s3cret"})

    mock_trigger.assert_not_called()
    mock_notify.assert_called_once()
    assert "/deploy?uuid=" in mock_notify.call_args.args[2]


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_ignored_container_is_never_auto_deployed(mock_coolify, mock_trigger, mock_notify):
    """IGNORE_CONTAINERS wins over AUTO_DEPLOY."""
    mock_coolify.return_value = [MATCHING_SERVICE]

    env = {**AUTO_DEPLOY_ENV, "IGNORE_CONTAINERS": "nextcloud"}
    with patch.dict(os.environ, env, clear=True):
        client.post("/webhook", json=DIUN_PAYLOAD, headers={"X-Diun-Secret": "s3cret"})

    mock_trigger.assert_not_called()
    mock_notify.assert_not_called()


def _mock_httpx_post(mock_client_cls, resp=None, error=None):
    """Wire a mocked httpx.AsyncClient whose post() returns resp or raises error."""
    http_client = MagicMock()
    if error is not None:
        http_client.post = AsyncMock(side_effect=error)
    else:
        http_client.post = AsyncMock(return_value=resp)
    cm = mock_client_cls.return_value
    cm.__aenter__ = AsyncMock(return_value=http_client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return http_client


@patch("main.httpx.AsyncClient")
def test_trigger_coolify_returns_the_deployment_uuid(mock_client_cls):
    """Coolify answers with the queued deployment id; we need it to track the result."""
    import asyncio
    from main import trigger_coolify

    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "deployments": [{"resource_uuid": "svc-1", "deployment_uuid": "dep-9"}]
    }
    _mock_httpx_post(mock_client_cls, resp=resp)

    result = asyncio.run(trigger_coolify("http://coolify", "tok", "svc-1"))

    assert result == {"ok": True, "deployment_uuid": "dep-9"}


@patch("main.httpx.AsyncClient")
def test_trigger_coolify_survives_an_unexpected_response_body(mock_client_cls):
    """A deploy that succeeds without a parsable body is still a success."""
    import asyncio
    from main import trigger_coolify

    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    resp.json.side_effect = ValueError("not json")
    _mock_httpx_post(mock_client_cls, resp=resp)

    result = asyncio.run(trigger_coolify("http://coolify", "tok", "svc-1"))

    assert result == {"ok": True, "deployment_uuid": None}


@patch("main.httpx.AsyncClient")
def test_trigger_coolify_reports_failure(mock_client_cls):
    import asyncio
    from main import trigger_coolify

    _mock_httpx_post(mock_client_cls, error=RuntimeError("boom"))

    result = asyncio.run(trigger_coolify("http://coolify", "tok", "svc-1"))

    assert result == {"ok": False, "deployment_uuid": None}


# ============================================================================
# Deploying must pull the new image, or the whole feature is pointless
# ============================================================================


@patch("main.httpx.AsyncClient")
def test_trigger_coolify_asks_coolify_to_pull_the_latest_images(mock_client_cls):
    """/api/v1/deploy does not repull an image a service already has locally.

    The restart endpoint with latest=true is Coolify's "pull latest images and
    restart", and it leaves the compose file alone: an ordinary restart still
    deploys the same content.
    """
    import asyncio
    from main import trigger_coolify

    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"message": "Service restaring request queued."}
    http_client = _mock_httpx_post(mock_client_cls, resp=resp)

    result = asyncio.run(trigger_coolify("http://coolify", "tok", "svc-1"))

    url = http_client.post.call_args.args[0]
    assert "/api/v1/services/svc-1/restart" in url
    assert "latest=true" in url
    assert result == {"ok": True, "deployment_uuid": None}


# ============================================================================
# Watching a deployment through Coolify's resource status
# ============================================================================


def test_a_running_service_meets_an_unhealthy_baseline():
    """A resource with no healthcheck reports running:unhealthy forever."""
    from main import status_is_at_least
    assert status_is_at_least("running:unhealthy", "running:unhealthy") is True
    assert status_is_at_least("running:healthy", "running:unhealthy") is True


def test_a_healthy_baseline_demands_a_healthy_return():
    """A resource that reported healthy before must report healthy again."""
    from main import status_is_at_least
    assert status_is_at_least("running:unhealthy", "running:healthy") is False
    assert status_is_at_least("running:healthy", "running:healthy") is True


def test_a_service_that_is_not_running_never_qualifies():
    from main import status_is_at_least
    for status in ("restarting:unhealthy", "exited:unhealthy", "degraded:unhealthy"):
        assert status_is_at_least(status, "running:unhealthy") is False, status


def test_a_status_without_health_suffix_is_accepted():
    from main import status_is_at_least
    assert status_is_at_least("running", "running") is True


def _watch(statuses, baseline="running:healthy", **kwargs):
    """Run watch_deployment against a canned sequence of Coolify statuses, on a
    simulated clock that each sleep advances. The last status repeats."""
    import asyncio
    import main
    clock = {"now": 1000.0}
    remaining = list(statuses)

    async def next_status(*args):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    async def sleep(seconds):
        clock["now"] += seconds

    with patch('main.get_service_status', new=AsyncMock(side_effect=next_status)) as status, \
         patch('main.asyncio.sleep', new=sleep), \
         patch('main.time.time', new=lambda: clock["now"]):
        asyncio.run(main.watch_deployment(
            "http://coolify", "tok", "svc-1", baseline,
            container_name="meshmonitor", image="ghcr.io/yeraze/meshmonitor:latest",
            server="server2-prod", **kwargs))
    status.elapsed = clock["now"] - 1000.0
    return status


@patch('main.send_notification')
def test_watch_reports_success_once_the_service_is_back(mock_notify):
    _watch(["restarting:unhealthy", "running:healthy"])

    mock_notify.assert_called_once()
    title, body = mock_notify.call_args.args[1], mock_notify.call_args.args[2]
    assert "✅" in title
    assert "meshmonitor" in title
    assert "running:healthy" in body


@patch('main.send_notification')
def test_watch_accepts_unhealthy_for_a_service_without_healthcheck(mock_notify):
    _watch(["restarting:unhealthy", "running:unhealthy"], baseline="running:unhealthy")

    mock_notify.assert_called_once()
    assert "✅" in mock_notify.call_args.args[1]


@patch('main.send_notification')
def test_watch_keeps_waiting_while_a_healthy_service_is_still_unhealthy(mock_notify):
    """running:unhealthy is not good enough when the resource has a healthcheck."""
    status = _watch(["running:unhealthy", "running:unhealthy", "running:healthy"])

    assert status.await_count >= 3
    mock_notify.assert_called_once()
    assert "✅" in mock_notify.call_args.args[1]


@patch('main.send_notification')
def test_watch_concludes_anyway_when_the_restart_was_never_observed(mock_notify):
    """Coolify refreshes statuses on its own schedule; a quick restart can be missed."""
    _watch(["running:healthy"], grace=0)

    mock_notify.assert_called_once()
    assert "✅" in mock_notify.call_args.args[1]
    body = mock_notify.call_args.args[2]
    assert "too quick" in body.lower()
    assert "⚠️" not in body, "a quick restart is the normal case, not a warning"


def test_watch_polls_often_enough_to_catch_a_short_restart():
    """Measured: the 'starting' window lasts ~6 s. At 5 s we saw it exactly once."""
    import main
    assert main.WATCH_FAST_INTERVAL_SECONDS <= 1
    assert main.WATCH_TRANSITION_GRACE_SECONDS <= 60


def test_watch_slows_down_once_the_transition_window_is_over():
    """A stuck service must not be hammered every second for 15 minutes."""
    from main import watch_interval
    assert watch_interval(elapsed=0) == 1
    assert watch_interval(elapsed=59) == 1
    assert watch_interval(elapsed=60) == 15
    assert watch_interval(elapsed=600) == 15


@patch('main.send_notification')
def test_watch_logs_only_status_changes(mock_notify, caplog):
    """At 1 s a poll per line would be 60 identical lines a minute."""
    import logging
    with caplog.at_level(logging.INFO, logger="main"):
        _watch(["running:healthy", "running:healthy", "starting:unhealthy",
                "starting:unhealthy", "running:healthy"])
    watching = [r.message for r in caplog.records if r.message.startswith("Watching")]
    assert len(watching) == 3, watching


@patch('main.send_notification')
def test_watch_waits_for_the_service_to_stay_back(mock_notify):
    """Coolify said running:healthy 2 s after mealie's new container started,
    while Docker still had it at health: starting (2026-09-24): one good status
    right after the restart proves nothing."""
    import main
    status = _watch(["starting:unhealthy", "running:healthy"])

    mock_notify.assert_called_once()
    assert "✅" in mock_notify.call_args.args[1]
    assert status.elapsed >= main.WATCH_STABLE_SECONDS


@patch('main.send_notification')
def test_watch_does_not_report_success_for_a_version_that_crashes_after_starting(mock_notify):
    _watch(["starting:unhealthy", "running:healthy", "running:healthy", "exited:unhealthy"],
           timeout=300)

    mock_notify.assert_called_once()
    assert "⏱️" in mock_notify.call_args.args[1]
    assert "exited:unhealthy" in mock_notify.call_args.args[2]


@patch('main.send_notification')
def test_watch_restarts_the_stability_window_after_a_relapse(mock_notify):
    import main
    statuses = (["starting:unhealthy"] + ["running:healthy"] * 10
                + ["restarting:unhealthy", "running:healthy"])
    status = _watch(statuses)

    mock_notify.assert_called_once()
    assert "✅" in mock_notify.call_args.args[1]
    # 10 polls at 1 s before the relapse, then a full window after it
    assert status.elapsed >= 11 + main.WATCH_STABLE_SECONDS


def test_watch_stability_window_fits_in_the_fast_polling_window():
    """At 1 s polls, a relapse inside the window is caught; after it, polls are 15 s apart."""
    import main
    assert 15 <= main.WATCH_STABLE_SECONDS < main.WATCH_TRANSITION_GRACE_SECONDS


@patch('main.send_notification')
def test_watch_gives_up_after_the_timeout(mock_notify):
    _watch(["restarting:unhealthy"], timeout=0)

    mock_notify.assert_called_once()
    title, body = mock_notify.call_args.args[1], mock_notify.call_args.args[2]
    assert "⏱️" in title
    assert "restarting:unhealthy" in body


@patch('main.send_notification')
def test_watch_survives_an_unreachable_coolify(mock_notify):
    """A failed status call must not crash the watcher, nor count as success."""
    _watch([None], timeout=0)

    mock_notify.assert_called_once()
    assert "⏱️" in mock_notify.call_args.args[1]


@patch("main.get_service_status", new_callable=AsyncMock, return_value=None)
@patch('main.watch_deployment')
@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_auto_deploy_watches_the_service_it_restarted(mock_coolify, mock_trigger,
                                                      mock_notify, mock_watch, mock_status):
    """Without a fresher status, the baseline is the one of the service listing."""
    mock_coolify.return_value = [MATCHING_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}

    _post_webhooks([DIUN_PAYLOAD])

    mock_notify.assert_not_called()
    mock_watch.assert_called_once()
    args, kwargs = mock_watch.call_args
    assert args[2] == "svc-1"
    assert args[3] == "running:healthy"
    assert kwargs["container_name"] == "nextcloud"
    assert kwargs["server"] == "server2-prod"


# ---------------------------------------------------------------------------
# "new" events: never a redeploy, a notification only for a newer series
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("image, tag", [
    ("docker.io/library/nextcloud:34-apache", "34-apache"),
    ("gitea/gitea", "latest"),
    ("registry.local:5000/team/app:1.2", "1.2"),
    ("registry.local:5000/team/app", "latest"),
    ("redis:7@sha256:abc", "7"),
])
def test_image_tag(image, tag):
    from main import image_tag
    assert image_tag(image) == tag


@pytest.mark.parametrize("tag, key", [
    ("1.27", (1, 27)),
    ("v6.10.1", (6, 10, 1)),
    ("11.8-noble", (11, 8)),
    ("34-apache", (34,)),
    ("latest", None),
    ("alpine", None),
])
def test_version_key(tag, key):
    from main import version_key
    assert version_key(tag) == key


@pytest.mark.parametrize("configured, image, kind", [
    ("nextcloud:34-apache", "docker.io/library/nextcloud:34-apache", "in-service"),
    ("nextcloud:34-apache", "docker.io/library/nextcloud:33-apache", "older"),
    ("nextcloud:34-apache", "docker.io/library/nextcloud:35-apache", "newer"),
    ("gitea/gitea:1.27", "docker.io/gitea/gitea:1.28", "newer"),
    ("gitea/gitea:1.27", "docker.io/gitea/gitea:1.27.4", "in-series"),
    ("crazymax/diun:4", "docker.io/crazymax/diun:4.34.0", "in-series"),
    ("postgres:18-alpine", "docker.io/library/postgres:18.7", "in-series"),
    ("n8nio/n8n:2.40.5", "docker.io/n8nio/n8n:2.40.6", "newer"),
    ("n8nio/n8n:2.40.5", "docker.io/n8nio/n8n:2.41", "newer"),
    ("n8nio/n8n:2.40.5", "docker.io/n8nio/n8n:2.40", "older"),
    ("gitea/gitea:1.27", "docker.io/gitea/gitea:1.9", "older"),
    ("gitea/gitea:latest", "docker.io/gitea/gitea:1.28", "rolling"),
    ("mwader/postfix-relay:trixie", "docker.io/mwader/postfix-relay:2.1", "rolling"),
    ("gitea/gitea", "docker.io/gitea/gitea:latest", "in-service"),
    (None, "docker.io/library/nextcloud:35-apache", "unmanaged"),
])
def test_classify_new_tag(configured, image, kind):
    from main import classify_new_tag
    assert classify_new_tag(configured, image) == kind


def _new_event(image):
    return {**DIUN_PAYLOAD, "status": "new", "image": image}


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_new_event_for_the_tag_in_service_does_nothing(mock_coolify, mock_trigger, mock_notify):
    """A Diun restarted with an empty database reports every image in service as
    "new": that must neither redeploy nor notify (it used to redeploy them all)."""
    mock_coolify.return_value = [MATCHING_SERVICE]

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
        resp = client.post("/webhook", json=_new_event("docker.io/library/nextcloud:34-apache"),
                           headers={"X-Diun-Secret": "s3cret"})

    assert resp.json()["action"] == "new-tag-in-service"
    mock_trigger.assert_not_called()
    mock_notify.assert_not_called()


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_new_event_for_an_older_series_is_ignored(mock_coolify, mock_trigger, mock_notify):
    """watch_repo also lists older tags: they are not news."""
    mock_coolify.return_value = [MATCHING_SERVICE]

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
        resp = client.post("/webhook", json=_new_event("docker.io/library/nextcloud:33-apache"),
                           headers={"X-Diun-Secret": "s3cret"})

    assert resp.json()["action"] == "new-tag-older"
    mock_trigger.assert_not_called()
    mock_notify.assert_not_called()


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_new_event_for_a_newer_series_notifies_without_deploying(mock_coolify, mock_trigger, mock_notify):
    """A newer series is announced, never deployed: redeploying would only pull
    the tag already configured, and a major upgrade is the user's call."""
    mock_coolify.return_value = [MATCHING_SERVICE]

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True), \
         patch("main.get_service", new=AsyncMock(return_value=None)):
        resp = client.post("/webhook", json=_new_event("docker.io/library/nextcloud:35-apache"),
                           headers={"X-Diun-Secret": "s3cret"})

    assert resp.json()["action"] == "new-tag-notified"
    mock_trigger.assert_not_called()
    mock_notify.assert_called_once()
    title = mock_notify.call_args.args[1]
    body = mock_notify.call_args.args[2]
    assert "35-apache" in title and "running 34-apache" in title
    assert "/deploy?uuid=" not in body, "a deploy link would redeploy the old tag"


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_new_event_without_matching_resource_is_not_announced(mock_coolify, mock_trigger, mock_notify):
    """Containers Coolify does not manage (its own database, buildkit) cannot be
    upgraded from here, and with no tag to compare to, every tag would look new."""
    mock_coolify.return_value = []

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
        resp = client.post("/webhook", json=_new_event("docker.io/library/nextcloud:35-apache"),
                           headers={"X-Diun-Secret": "s3cret"})

    assert resp.json()["action"] == "new-tag-unmanaged"
    mock_trigger.assert_not_called()
    mock_notify.assert_not_called()


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch('main.watch_deployment')
@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_update_event_still_auto_deploys(mock_coolify, mock_trigger, mock_notify, mock_watch, mock_status):
    """An "update" (the tag in service was republished) keeps deploying by itself."""
    mock_coolify.return_value = [MATCHING_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": "dep-1"}

    resp, = _post_webhooks([DIUN_PAYLOAD])

    assert resp.json()["action"] == "auto-deploy-scheduled"
    mock_trigger.assert_called_once()


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_update_of_another_tag_than_the_one_in_service_does_nothing(mock_coolify, mock_trigger, mock_notify):
    """With watch_repo, Diun also reports republished tags of other series; they
    must not restart the resource, which is matched by repository only."""
    mock_coolify.return_value = [MATCHING_SERVICE]

    for other in ("docker.io/library/nextcloud:33-apache", "docker.io/library/nextcloud:35-apache"):
        with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
            resp = client.post("/webhook", json={**DIUN_PAYLOAD, "image": other},
                               headers={"X-Diun-Secret": "s3cret"})
        assert resp.json()["action"] == "update-other-tag", other

    mock_trigger.assert_not_called()
    mock_notify.assert_not_called()


@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_new_release_inside_the_series_in_service_is_not_announced(mock_coolify, mock_trigger, mock_notify):
    """A 1.27.4 for a resource pinned on 1.27 reaches it as an "update" of 1.27:
    announcing it as a new version would only be noise."""
    mock_coolify.return_value = [{**MATCHING_SERVICE, "applications": [
        {"name": "gitea", "image": "gitea/gitea:1.27"}]}]

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
        resp = client.post("/webhook", json=_new_event("docker.io/gitea/gitea:1.27.4"),
                           headers={"X-Diun-Secret": "s3cret"})

    assert resp.json()["action"] == "new-tag-in-series"
    mock_trigger.assert_not_called()
    mock_notify.assert_not_called()


def test_deploy_link_does_not_log_the_secret(caplog):
    """The link carries WEBHOOK_SECRET: it goes to the notification, never to the logs."""
    import logging
    from main import build_deploy_link
    env = {"DISPATCHER_URL": "https://dispatcher.example", "WEBHOOK_SECRET": "s3cret"}
    with patch.dict(os.environ, env, clear=True), caplog.at_level(logging.INFO, logger="main"):
        link = build_deploy_link("abcdefgh12345678")
    assert "secret=s3cret" in link
    assert "s3cret" not in caplog.text


def test_access_log_masks_the_secret_query_parameter():
    """Uvicorn logs the full path of a click on /deploy, query string included."""
    import logging
    from main import SecretQueryFilter
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                               '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/deploy?uuid=abc&secret=s3cret", "1.1", 200),
                               None)
    assert SecretQueryFilter().filter(record)
    assert "s3cret" not in record.getMessage()
    assert "/deploy?uuid=abc&secret=***" in record.getMessage()


# ---------------------------------------------------------------------------
# Virtual series: the dispatcher moves the tag itself, within a policy
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tag, parsed", [
    ("v6.10.1", ("v", (6, 10, 1), "")),
    ("2.40.5", ("", (2, 40, 5), "")),
    ("11.8-noble", ("", (11, 8), "-noble")),
    ("v3.0.0-rc1", ("v", (3, 0, 0), "-rc1")),
    ("latest", None),
    ("alpine3.20", None),
])
def test_parse_tag(tag, parsed):
    from main import parse_tag
    assert parse_tag(tag) == parsed


LYCHEE_TAGS = ["v6.9.0", "v6.10.0", "v6.10.1", "v6.10.2", "v6.10.4", "v6.10.3",
               "v6.11.0", "v6.11.1", "v7.0.0", "v6.10.5-rc1", "6.10.9", "v6.10",
               "v6.10.6-legacy", "v6", "latest", "v6.10.10.1"]


@pytest.mark.parametrize("current, policy, target", [
    ("v6.10.1", "patch", "v6.10.4"),
    ("v6.10.1", "minor", "v6.11.1"),
    ("v6.10.4", "patch", None),
    ("v6.11.1", "minor", None),
    ("v7.0.0", "minor", None),          # never a major change
    ("v6.10", "patch", None),         # a series tag has no patch to follow
    ("v6.10", "minor", None),           # "v6.11" is not published
    ("latest", "minor", None),
    ("v6.10.1", "inconnue", None),
])
def test_pick_series_target(current, policy, target):
    from main import pick_series_target
    assert pick_series_target(current, LYCHEE_TAGS, policy) == target


def test_pick_series_target_keeps_the_suffix_of_the_tag_in_service():
    from main import pick_series_target
    tags = ["11.8-noble", "11.9-noble", "11.9", "11.10-bookworm", "12.0-noble"]
    assert pick_series_target("11.8-noble", tags, "minor") == "11.9-noble"


def test_pick_series_target_orders_numerically():
    from main import pick_series_target
    assert pick_series_target("2.40.5", ["2.40.9", "2.40.10"], "patch") == "2.40.10"


LYCHEE_COMPOSE = """services:
  lychee:
    image: 'lycheeorg/lychee:v6.10.1'
    labels:
      - diun.watch_repo=true
      - 'diun-dispatcher.follow=patch'
    environment:
      FLAG: yes
      PORT: 8000
  lychee-db:
    image: lycheeorg/lychee:v6.10.1
    command: worker
  redis:
    image: "redis:7"
    labels:
      diun-dispatcher.follow: minor
volumes:
  data: {}
"""


def test_series_policies_reads_list_and_mapping_labels():
    from main import series_policies
    assert series_policies(LYCHEE_COMPOSE) == {
        "lychee": {"policy": "patch", "image": "lycheeorg/lychee:v6.10.1"},
        "redis": {"policy": "minor", "image": "redis:7"},
    }


def test_series_policies_survives_a_broken_compose():
    from main import series_policies
    assert series_policies("services: [unclosed") == {}
    assert series_policies("") == {}


def test_rewrite_image_line_changes_only_that_service():
    from main import rewrite_image_line, compose_matches
    new = rewrite_image_line(LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")

    changed = [(a, b) for a, b in zip(LYCHEE_COMPOSE.splitlines(), new.splitlines()) if a != b]
    assert changed == [("    image: 'lycheeorg/lychee:v6.10.1'",
                        "    image: 'lycheeorg/lychee:v6.10.4'")]
    assert compose_matches(new, LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")


def test_rewrite_image_line_handles_unquoted_and_double_quoted_images():
    from main import rewrite_image_line
    assert "    image: \"redis:7.4\"\n" in rewrite_image_line(LYCHEE_COMPOSE, "redis", "redis:7.4")
    assert "    image: lycheeorg/lychee:v6.10.4\n    command: worker" in \
        rewrite_image_line(LYCHEE_COMPOSE, "lychee-db", "lycheeorg/lychee:v6.10.4")


def test_rewrite_image_line_refuses_an_unknown_service():
    from main import rewrite_image_line
    assert rewrite_image_line(LYCHEE_COMPOSE, "nope", "x:1") is None


def test_compose_matches_ignores_the_quotes_coolify_adds():
    """Coolify re-dumps the compose on save and quotes image: (seen on server1)."""
    from main import compose_matches
    saved = LYCHEE_COMPOSE.replace("image: lycheeorg/lychee:v6.10.1", "image: 'lycheeorg/lychee:v6.10.1'") \
                          .replace("FLAG: yes", "FLAG: 'yes'").replace("'lycheeorg/lychee:v6.10.1'\n    labels",
                                                                        "lycheeorg/lychee:v6.10.4\n    labels")
    assert compose_matches(saved, LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")


def test_compose_matches_detects_any_other_change():
    from main import compose_matches, rewrite_image_line
    new = rewrite_image_line(LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")
    assert not compose_matches(new.replace("PORT: 8000", "PORT: 8001"),
                               LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")
    assert not compose_matches(LYCHEE_COMPOSE, LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")


@pytest.mark.parametrize("image, where", [
    ("lycheeorg/lychee:v6.10.1", ("registry-1.docker.io", "lycheeorg/lychee")),
    ("postgres:17", ("registry-1.docker.io", "library/postgres")),
    ("docker.io/library/postgres:17", ("registry-1.docker.io", "library/postgres")),
    ("ghcr.io/mealie-recipes/mealie:v3.21.0", ("ghcr.io", "mealie-recipes/mealie")),
])
def test_registry_repository(image, where):
    from main import registry_repository
    assert registry_repository(image) == where


def _registry_response(status, json_body=None, headers=None):
    import httpx
    request = httpx.Request("GET", "https://registry.test/v2/x/tags/list")
    return httpx.Response(status, json=json_body, headers=headers or {}, request=request)


@patch("main.httpx.AsyncClient")
def test_list_registry_tags_gets_an_anonymous_token_and_follows_pages(mock_client_cls):
    import asyncio
    import main
    challenge = {"WWW-Authenticate": 'Bearer realm="https://auth.docker.io/token",'
                                     'service="registry.docker.io",scope="repository:lycheeorg/lychee:pull"'}
    client_ = MagicMock()
    client_.get = AsyncMock(side_effect=[
        _registry_response(401, {}, challenge),
        _registry_response(200, {"token": "anon"}),
        _registry_response(200, {"tags": ["v6.10.1"]},
                           {"Link": '</v2/lycheeorg/lychee/tags/list?last=v6.10.1&n=1000>; rel="next"'}),
        _registry_response(200, {"tags": ["v6.10.4"]}),
    ])
    mock_client_cls.return_value.__aenter__.return_value = client_

    tags = asyncio.run(main.list_registry_tags("lycheeorg/lychee:v6.10.1"))

    assert tags == ["v6.10.1", "v6.10.4"]
    token_call = client_.get.call_args_list[1]
    assert token_call.args[0] == "https://auth.docker.io/token"
    assert token_call.kwargs["params"] == {"service": "registry.docker.io",
                                           "scope": "repository:lycheeorg/lychee:pull"}
    assert client_.get.call_args_list[2].kwargs["headers"] == {"Authorization": "Bearer anon"}
    assert client_.get.call_args_list[3].args[0] == \
        "https://registry-1.docker.io/v2/lycheeorg/lychee/tags/list?last=v6.10.1&n=1000"


@patch("main.httpx.AsyncClient")
def test_list_registry_tags_returns_none_on_failure(mock_client_cls):
    import asyncio
    import main
    client_ = MagicMock()
    client_.get = AsyncMock(side_effect=RuntimeError("boom"))
    mock_client_cls.return_value.__aenter__.return_value = client_
    assert asyncio.run(main.list_registry_tags("lycheeorg/lychee:v6.10.1")) is None


# --- applying an upgrade ---------------------------------------------------

SERIES_ENV = {
    "COOLIFY_API_URL": "http://coolify",
    "COOLIFY_TOKEN": "coolify-token",
    "AUTO_DEPLOY": "true",
    "DISPATCHER_URL": "http://dispatcher",
    "WEBHOOK_SECRET": "s3cret",
}

LYCHEE_SERVICE = {
    "uuid": "lychee-svc-uuid",
    "status": "running:healthy",
    "server": {"name": "server1"},
    "docker_compose_raw": LYCHEE_COMPOSE,
    "applications": [{"name": "lychee", "image": "lycheeorg/lychee:v6.10.1"}],
    "databases": [],
}


def _saved(raw):
    return {**LYCHEE_SERVICE, "docker_compose_raw": raw}


def _upgrade(get_service, patch_ok=True, trigger_ok=True, back=True):
    """Run upgrade_resource against mocked Coolify calls; return the mocks."""
    import asyncio
    import main
    mocks = {
        "get_service": AsyncMock(side_effect=get_service),
        "patch_compose": AsyncMock(return_value=patch_ok) if not isinstance(patch_ok, list)
        else AsyncMock(side_effect=patch_ok),
        "trigger_coolify": AsyncMock(side_effect=[{"ok": ok, "deployment_uuid": None} for ok in
                                                  (trigger_ok if isinstance(trigger_ok, list) else [trigger_ok, True])]),
        "wait_for_service": AsyncMock(return_value=(back, "running:healthy" if back else "exited", "")),
        "send_notification": MagicMock(),
    }
    main._series_last_attempt.clear()
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch.multiple("main", **mocks):
        outcome = asyncio.run(main.upgrade_resource(LYCHEE_SERVICE, "lychee", "v6.10.4"))
    return outcome, mocks


def test_upgrade_rewrites_the_compose_then_restarts_and_reports():
    from main import rewrite_image_line
    new_raw = rewrite_image_line(LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")
    outcome, m = _upgrade([LYCHEE_SERVICE, _saved(new_raw.replace("'", ""))])

    assert outcome == "applied"
    m["patch_compose"].assert_awaited_once()
    args = m["patch_compose"].await_args.args
    assert args[1] == "coolify-token" and args[2] == "lychee-svc-uuid" and args[3] == new_raw
    assert m["trigger_coolify"].await_args.args[1] == "coolify-token"
    title = m["send_notification"].call_args.args[1]
    assert "✅" in title and "v6.10.1 → v6.10.4" in title


def test_upgrade_restores_the_compose_when_the_patch_fails():
    outcome, m = _upgrade([LYCHEE_SERVICE], patch_ok=[False, True])

    assert outcome == "failed"
    assert m["patch_compose"].await_args_list[-1].args[3] == LYCHEE_COMPOSE
    m["trigger_coolify"].assert_not_awaited()
    assert "❌" in m["send_notification"].call_args.args[1]


def test_upgrade_restores_the_compose_when_coolify_saved_something_else():
    from main import rewrite_image_line
    new_raw = rewrite_image_line(LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")
    outcome, m = _upgrade([LYCHEE_SERVICE, _saved(new_raw.replace("PORT: 8000", "PORT: 1"))])

    assert outcome == "failed"
    assert m["patch_compose"].await_count == 2
    assert m["patch_compose"].await_args_list[-1].args[3] == LYCHEE_COMPOSE
    m["trigger_coolify"].assert_not_awaited()


def test_upgrade_restores_the_compose_when_the_restart_is_refused():
    from main import rewrite_image_line
    new_raw = rewrite_image_line(LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")
    outcome, m = _upgrade([LYCHEE_SERVICE, _saved(new_raw)], trigger_ok=[False])

    assert outcome == "failed"
    assert m["patch_compose"].await_args_list[-1].args[3] == LYCHEE_COMPOSE
    m["wait_for_service"].assert_not_awaited()


def test_upgrade_restores_and_restarts_the_old_version_when_the_service_never_comes_back():
    from main import rewrite_image_line
    new_raw = rewrite_image_line(LYCHEE_COMPOSE, "lychee", "lycheeorg/lychee:v6.10.4")
    outcome, m = _upgrade([LYCHEE_SERVICE, _saved(new_raw)], back=False)

    assert outcome == "failed"
    assert m["patch_compose"].await_args_list[-1].args[3] == LYCHEE_COMPOSE
    assert m["trigger_coolify"].await_count == 2
    body = m["send_notification"].call_args.args[2]
    assert "restored" in body


def test_upgrade_never_touches_a_compose_it_cannot_read():
    """Without read:sensitive, Coolify hides docker_compose_raw."""
    outcome, m = _upgrade([{**LYCHEE_SERVICE, "docker_compose_raw": None}])
    assert outcome == "failed"
    m["patch_compose"].assert_not_awaited()


def test_upgrade_happens_at_most_once_a_day():
    import asyncio
    import main
    main._series_last_attempt.clear()
    main._series_last_attempt["lychee-svc-uuid/lychee"] = time.time() - 3600
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main.patch_compose", new=AsyncMock()) as patch_compose:
        outcome = asyncio.run(main.upgrade_resource(LYCHEE_SERVICE, "lychee", "v6.10.4"))
    main._series_last_attempt.clear()
    assert outcome == "too-soon"
    patch_compose.assert_not_awaited()


def test_upgrade_runs_once_at_a_time_per_resource():
    import asyncio
    import main

    async def scenario():
        main._series_last_attempt.clear()
        lock = main._series_lock("lychee-svc-uuid/lychee")
        async with lock:
            return await main.upgrade_resource(LYCHEE_SERVICE, "lychee", "v6.10.4")

    with patch.dict(os.environ, SERIES_ENV, clear=True):
        assert asyncio.run(scenario()) == "busy"


# --- the periodic check ----------------------------------------------------

def _run_check(services, env=SERIES_ENV, tags=LYCHEE_TAGS):
    import asyncio
    import main
    main._series_proposed.clear()
    with patch.dict(os.environ, env, clear=True), \
         patch("main.get_coolify_applications", new=AsyncMock(return_value=services)) as listing, \
         patch("main.list_registry_tags", new=AsyncMock(return_value=tags)) as registry, \
         patch("main.upgrade_resource", new=AsyncMock(return_value="applied")) as upgrade, \
         patch("main.send_notification") as notify:
        asyncio.run(main.run_series_check())
    return listing, registry, upgrade, notify


def test_series_check_only_looks_at_labelled_resources():
    plain = {**LYCHEE_SERVICE, "uuid": "plain", "docker_compose_raw": "services:\n  app:\n    image: nginx:1.27\n"}
    listing, registry, upgrade, notify = _run_check([LYCHEE_SERVICE, plain])

    assert listing.await_args.args[1] == "coolify-token"
    assert [c.args[0] for c in registry.await_args_list] == ["lycheeorg/lychee:v6.10.1", "redis:7"]
    upgrade.assert_awaited_once()
    assert upgrade.await_args.args[1:] == ("lychee", "v6.10.4")


def test_series_check_skips_ignored_containers():
    env = {**SERIES_ENV, "IGNORE_CONTAINERS": "other,lychee-lychee-svc-uuid,redis"}
    _, registry, upgrade, _ = _run_check([LYCHEE_SERVICE], env=env)
    registry.assert_not_awaited()
    upgrade.assert_not_awaited()


def test_series_check_without_auto_deploy_only_proposes_once():
    import asyncio
    import main
    env = {k: v for k, v in SERIES_ENV.items() if k != "AUTO_DEPLOY"}
    _, _, upgrade, notify = _run_check([LYCHEE_SERVICE], env=env)

    upgrade.assert_not_awaited()
    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "v6.10.1 → v6.10.4" in title
    assert "/upgrade?uuid=lychee-s" in body and "service=lychee" in body and "tag=v6.10.4" in body

    # the next day, same proposal: silent
    with patch.dict(os.environ, env, clear=True), \
         patch("main.get_coolify_applications", new=AsyncMock(return_value=[LYCHEE_SERVICE])), \
         patch("main.list_registry_tags", new=AsyncMock(return_value=LYCHEE_TAGS)), \
         patch("main.send_notification") as notify_again:
        asyncio.run(main.run_series_check())
    notify_again.assert_not_called()


def test_series_check_does_nothing_without_a_newer_tag_in_policy():
    _, _, upgrade, notify = _run_check([LYCHEE_SERVICE], tags=["v6.10.1", "v7.0.0"])
    upgrade.assert_not_awaited()
    notify.assert_not_called()


def test_series_check_hour():
    from main import seconds_until_next_check
    from datetime import datetime
    assert seconds_until_next_check(datetime(2026, 9, 23, 4, 0, 0), 5) == 3600
    assert seconds_until_next_check(datetime(2026, 9, 23, 5, 0, 0), 5) == 24 * 3600
    assert seconds_until_next_check(datetime(2026, 9, 23, 6, 30, 0), 5) == 22.5 * 3600


# --- manual upgrade link ---------------------------------------------------

def test_upgrade_link_rejects_a_wrong_secret():
    with patch.dict(os.environ, SERIES_ENV, clear=True):
        resp = client.get("/upgrade?uuid=x&service=lychee&tag=v6.10.4&secret=nope")
    assert resp.status_code == 401


def test_upgrade_link_refuses_a_tag_outside_the_policy():
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main.get_service", new=AsyncMock(return_value=LYCHEE_SERVICE)), \
         patch("main.list_registry_tags", new=AsyncMock(return_value=LYCHEE_TAGS)), \
         patch("main.upgrade_resource", new=AsyncMock()) as upgrade:
        resp = client.get("/upgrade?uuid=lychee-svc-uuid&service=lychee&tag=v7.0.0&secret=s3cret")
    assert resp.status_code == 400
    upgrade.assert_not_awaited()


def test_upgrade_link_applies_a_tag_within_the_policy():
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main.get_service", new=AsyncMock(return_value=LYCHEE_SERVICE)), \
         patch("main.list_registry_tags", new=AsyncMock(return_value=LYCHEE_TAGS)), \
         patch("main.upgrade_resource", new=AsyncMock(return_value="applied")) as upgrade:
        resp = client.get("/upgrade?uuid=lychee-svc-uuid&service=lychee&tag=v6.10.4&secret=s3cret")
    assert resp.status_code == 200
    upgrade.assert_called_once()
    assert upgrade.await_args.args[1:] == ("lychee", "v6.10.4")


def test_upgrade_link_respects_the_daily_limit():
    import main
    main._series_last_attempt["lychee-svc-uuid/lychee"] = time.time()
    try:
        with patch.dict(os.environ, SERIES_ENV, clear=True), \
             patch("main.get_service", new=AsyncMock(return_value=LYCHEE_SERVICE)), \
             patch("main.list_registry_tags", new=AsyncMock(return_value=LYCHEE_TAGS)), \
             patch("main.upgrade_resource", new=AsyncMock()) as upgrade:
            resp = client.get("/upgrade?uuid=lychee-svc-uuid&service=lychee&tag=v6.10.4&secret=s3cret")
    finally:
        main._series_last_attempt.clear()
    assert "too-soon" in resp.text
    upgrade.assert_not_called()


# --- a Diun "new" event within the policy ----------------------------------

@patch('main.send_notification')
@patch('main.get_coolify_applications')
def test_new_event_within_the_policy_checks_the_series_instead_of_announcing(mock_coolify, mock_notify):
    mock_coolify.return_value = [LYCHEE_SERVICE]
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main.get_service", new=AsyncMock(return_value=LYCHEE_SERVICE)), \
         patch("main.check_series", new=AsyncMock()) as check:
        resp = client.post("/webhook", json={**DIUN_PAYLOAD, "status": "new",
                                             "image": "docker.io/lycheeorg/lychee:v6.10.4",
                                             "metadata": {"ctn_names": "lychee-lychee-svc-uuid"}},
                           headers={"X-Diun-Secret": "s3cret"})
    assert resp.json()["action"] == "series-check"
    mock_notify.assert_not_called()
    check.assert_called_once()


@patch('main.send_notification')
@patch('main.get_coolify_applications')
def test_new_event_beyond_the_policy_is_still_announced(mock_coolify, mock_notify):
    mock_coolify.return_value = [LYCHEE_SERVICE]
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main.get_service", new=AsyncMock(return_value=LYCHEE_SERVICE)), \
         patch("main.check_series", new=AsyncMock()) as check:
        resp = client.post("/webhook", json={**DIUN_PAYLOAD, "status": "new",
                                             "image": "docker.io/lycheeorg/lychee:v7.0.0",
                                             "metadata": {"ctn_names": "lychee-lychee-svc-uuid"}},
                           headers={"X-Diun-Secret": "s3cret"})
    assert resp.json()["action"] == "new-tag-notified"
    mock_notify.assert_called_once()
    check.assert_not_called()


# --- announce-only series ----------------------------------------------------

ANNOUNCED_LYCHEE = {**LYCHEE_SERVICE, "docker_compose_raw": LYCHEE_COMPOSE.replace(
    "diun-dispatcher.follow=patch", "diun-dispatcher.follow=announce")}


def test_announce_policy_follows_the_same_major():
    from main import pick_series_target
    assert pick_series_target("v6.10.1", ["v6.10.4", "v6.11.0", "v7.0.0"], "announce") == "v6.11.0"


def test_announce_policy_never_applies_even_with_auto_deploy():
    """The label says: tell me about my series, never touch it."""
    _, _, upgrade, notify = _run_check([ANNOUNCED_LYCHEE], tags=["v6.10.1", "v6.10.4", "v7.0.0"])

    upgrade.assert_not_awaited()
    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "v6.10.1 → v6.10.4" in title
    assert "AUTO_DEPLOY" not in body, "AUTO_DEPLOY is on: the reason is the label"
    assert "/upgrade?uuid=lychee-s" in body and "tag=v6.10.4" in body


def test_announce_policy_announces_a_tag_once():
    import asyncio
    import main
    _run_check([ANNOUNCED_LYCHEE], tags=["v6.10.1", "v6.10.4"])
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main.get_coolify_applications", new=AsyncMock(return_value=[ANNOUNCED_LYCHEE])), \
         patch("main.list_registry_tags", new=AsyncMock(return_value=["v6.10.1", "v6.10.4"])), \
         patch("main.send_notification") as notify_again:
        asyncio.run(main.run_series_check())
    notify_again.assert_not_called()


def test_upgrade_link_applies_an_announced_tag():
    """The link in the announcement is the one-click way to apply it."""
    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main.get_service", new=AsyncMock(return_value=ANNOUNCED_LYCHEE)), \
         patch("main.list_registry_tags", new=AsyncMock(return_value=LYCHEE_TAGS)), \
         patch("main.upgrade_resource", new=AsyncMock(return_value="applied")) as upgrade:
        resp = client.get("/upgrade?uuid=lychee-svc-uuid&service=lychee&tag=v6.10.4&secret=s3cret")
    assert resp.status_code == 200
    upgrade.assert_called_once()


def test_lifespan_loads_the_cache_starts_the_series_check_and_saves_on_exit():
    """Starlette 1.0 removed on_event: startup and shutdown go through the lifespan."""
    import main
    with patch("main._load_cache_from_disk") as load, \
         patch("main._save_cache_to_disk") as save, \
         patch("main.log_environment_config"), \
         patch("main.series_check_loop", new=AsyncMock()) as loop:
        with TestClient(app) as c:
            load.assert_called_once()
            save.assert_not_called()
            assert c.get("/health").status_code == 200
        save.assert_called_once()
    loop.assert_called_once()
    assert main._series_task is not None


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch('main.watch_deployment')
@patch('main.send_notification')
@patch('main.trigger_coolify')
@patch('main.get_coolify_applications')
def test_update_reaches_prod_when_staging_pulls_the_same_repository(mock_coolify, mock_trigger, mock_notify, mock_watch, mock_status):
    """2026-10-03: the prod :latest update matched the staging service first and
    was dropped as "another tag"; prod was never redeployed."""
    mock_coolify.return_value = STAGING_AND_PROD
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}
    event = {**DIUN_PAYLOAD, "image": "registry.example.com/namour/mmss-nginx:latest",
             "metadata": {**DIUN_PAYLOAD.get("metadata", {}), "ctn_names": "nginx-svc000000000000000000002"}}

    resp, = _post_webhooks([event])

    assert resp.json()["action"] == "auto-deploy-scheduled"
    assert resp.json()["uuid"] == "svc000000000000000000002"
    assert mock_trigger.call_args.args[2] == "svc000000000000000000002"


# --- base image rebuild: version and series ---------------------------------

import pytest


@pytest.mark.parametrize("version,series,expected", [
    ("v4.5.1-33486634677", "v4", True),
    ("v4.6.0", "v4", True),
    ("v5.0.0-beta3", "v4", False),
    ("v5.0.0", "v4", False),
    ("4.5.1", "v4", True),
    (None, "v4", False),
    ("", "v4", False),
    ("v4.5.1", "", False),
    ("v4.5.1", None, False),
    ("latest", "v4", False),
])
def test_base_series_matches(version, series, expected):
    from main import base_series_matches
    assert base_series_matches(version, series) is expected


def _manifest_response(body, status=200, headers=None):
    request = httpx.Request("GET", "https://registry.test/v2/x/manifests/y")
    return httpx.Response(status, json=body, headers=headers or {}, request=request)


INDEX = {"manifests": [
    {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
    {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
]}
MANIFEST = {"config": {"digest": "sha256:cfg"}}
CONFIG = {"config": {"Labels": {"org.opencontainers.image.version": "v4.5.1-33486634677"}}}


@patch("main.httpx.AsyncClient")
def test_fetch_image_version_follows_index_manifest_and_config(mock_client_cls):
    import asyncio
    import main
    challenge = {"WWW-Authenticate": 'Bearer realm="https://auth.docker.io/token",'
                                     'service="registry.docker.io",scope="repository:serversideup/php:pull"'}
    client_ = MagicMock()
    client_.get = AsyncMock(side_effect=[
        _manifest_response({}, 401, challenge),
        _manifest_response({"token": "anon"}),
        _manifest_response(INDEX),
        _manifest_response(MANIFEST),
        _manifest_response(CONFIG),
    ])
    mock_client_cls.return_value.__aenter__.return_value = client_

    version = asyncio.run(main.fetch_image_version(
        "docker.io/serversideup/php:8.4-fpm-nginx", "sha256:index"))

    assert version == "v4.5.1-33486634677"
    urls = [c.args[0] for c in client_.get.call_args_list]
    assert urls[2] == "https://registry-1.docker.io/v2/serversideup/php/manifests/sha256:index"
    assert urls[3] == "https://registry-1.docker.io/v2/serversideup/php/manifests/sha256:amd"
    assert urls[4] == "https://registry-1.docker.io/v2/serversideup/php/blobs/sha256:cfg"
    assert client_.get.call_args_list[2].kwargs["headers"]["Authorization"] == "Bearer anon"
    assert "manifest.list" in client_.get.call_args_list[2].kwargs["headers"]["Accept"]


@patch("main.httpx.AsyncClient")
def test_fetch_image_version_reads_a_single_manifest(mock_client_cls):
    import asyncio
    import main
    client_ = MagicMock()
    client_.get = AsyncMock(side_effect=[_manifest_response(MANIFEST), _manifest_response(CONFIG)])
    mock_client_cls.return_value.__aenter__.return_value = client_

    version = asyncio.run(main.fetch_image_version("serversideup/php:8.4-fpm-nginx"))

    assert version == "v4.5.1-33486634677"
    assert client_.get.call_args_list[0].args[0] == \
        "https://registry-1.docker.io/v2/serversideup/php/manifests/8.4-fpm-nginx"


@patch("main.httpx.AsyncClient")
def test_fetch_image_version_without_amd64_is_none(mock_client_cls):
    import asyncio
    import main
    client_ = MagicMock()
    client_.get = AsyncMock(side_effect=[_manifest_response({"manifests": [INDEX["manifests"][0]]})])
    mock_client_cls.return_value.__aenter__.return_value = client_
    assert asyncio.run(main.fetch_image_version("serversideup/php:8.4-fpm-nginx")) is None


@patch("main.httpx.AsyncClient")
def test_fetch_image_version_without_label_is_none(mock_client_cls):
    import asyncio
    import main
    client_ = MagicMock()
    client_.get = AsyncMock(side_effect=[_manifest_response(MANIFEST),
                                         _manifest_response({"config": {"Labels": None}})])
    mock_client_cls.return_value.__aenter__.return_value = client_
    assert asyncio.run(main.fetch_image_version("serversideup/php:8.4-fpm-nginx")) is None


@patch("main.httpx.AsyncClient")
def test_fetch_image_version_on_registry_failure_is_none(mock_client_cls):
    import asyncio
    import main
    client_ = MagicMock()
    client_.get = AsyncMock(side_effect=RuntimeError("boom"))
    mock_client_cls.return_value.__aenter__.return_value = client_
    assert asyncio.run(main.fetch_image_version("serversideup/php:8.4-fpm-nginx")) is None


# --- base image rebuild: deploying the applications ------------------------

def _coolify_response(body, status=200, method="POST", url="http://coolify/api/v1/deploy"):
    return httpx.Response(status, json=body, request=httpx.Request(method, url))


@patch("main.httpx.AsyncClient")
def test_deploy_application_posts_and_returns_the_deployment(mock_client_cls):
    import asyncio
    import main
    client_ = MagicMock()
    client_.post = AsyncMock(return_value=_coolify_response(
        {"deployments": [{"message": "queued", "resource_uuid": "app-1", "deployment_uuid": "dep-1"}]}))
    mock_client_cls.return_value.__aenter__.return_value = client_

    dep = asyncio.run(main.deploy_application("http://coolify/", "token", "app-1"))

    assert dep == "dep-1"
    call = client_.post.call_args
    assert call.args[0] == "http://coolify/api/v1/deploy"
    assert call.kwargs["params"] == {"uuid": "app-1"}
    assert call.kwargs["headers"]["Authorization"] == "Bearer token"


@patch("main.httpx.AsyncClient")
def test_deploy_application_refused_is_none(mock_client_cls):
    import asyncio
    import main
    client_ = MagicMock()
    client_.post = AsyncMock(return_value=_coolify_response({"message": "Unauthenticated."}, 401))
    mock_client_cls.return_value.__aenter__.return_value = client_
    assert asyncio.run(main.deploy_application("http://coolify", "token", "app-1")) is None


def _wait(statuses, timeout=1800.0):
    """Run wait_for_application_deployment against a scripted list of statuses."""
    import asyncio
    import main
    clock = {"now": 1000.0}

    async def fake_sleep(seconds):
        clock["now"] += seconds

    status = AsyncMock(side_effect=statuses)
    with patch("main.get_deployment_status", new=status), \
         patch("main.asyncio.sleep", new=fake_sleep), \
         patch("main.time.time", new=lambda: clock["now"]):
        outcome = asyncio.run(main.wait_for_application_deployment(
            "http://coolify", "token", "dep-1", timeout=timeout))
    return outcome, status


def test_wait_for_application_deployment_ends_on_finished():
    outcome, status = _wait(["queued", "in_progress", "in_progress", "finished"])
    assert outcome == "finished"
    assert status.await_count == 4


def test_wait_for_application_deployment_ends_on_failed():
    outcome, _ = _wait(["in_progress", "failed"])
    assert outcome == "failed"


def test_wait_for_application_deployment_survives_unreachable_coolify():
    outcome, _ = _wait([None, None, "in_progress", "finished"])
    assert outcome == "finished"


def test_wait_for_application_deployment_times_out():
    outcome, _ = _wait(["in_progress"] * 1000, timeout=120.0)
    assert outcome == "timeout"


def _rebuild(outcomes, deploys=None, names=None):
    """Run rebuild_applications with scripted deploy results and outcomes."""
    import asyncio
    import main
    uuids = ["stg", "acc", "prod"]
    mocks = {
        "deploy_application": AsyncMock(side_effect=deploys or [f"dep-{u}" for u in uuids]),
        "wait_for_application_deployment": AsyncMock(side_effect=outcomes),
        "get_application_names": AsyncMock(return_value=names if names is not None else
                                           {"stg": "roadbook-staging", "acc": "roadbook-acc",
                                            "prod": "roadbook-prod"}),
        "send_notification": MagicMock(),
        "load_apprise_urls": MagicMock(return_value=["json://x"]),
    }
    with patch.multiple("main", **mocks):
        results = asyncio.run(main.rebuild_applications(
            "http://coolify", "token", "docker.io/serversideup/php:8.4-fpm-nginx",
            "v4.5.2-1", uuids))
    return results, mocks


def test_rebuild_applications_deploys_in_order_and_reports_success():
    results, m = _rebuild(["finished", "finished", "finished"])

    assert [r[:2] for r in results] == [("stg", "finished"), ("acc", "finished"), ("prod", "finished")]
    assert [c.args[2] for c in m["deploy_application"].await_args_list] == ["stg", "acc", "prod"]
    m["send_notification"].assert_called_once()
    title, body = m["send_notification"].call_args.args[1], m["send_notification"].call_args.args[2]
    assert "✅" in title and "v4.5.2-1" in title
    assert "roadbook-prod: finished" in body


def test_rebuild_applications_stops_at_the_first_failure():
    results, m = _rebuild(["finished", "failed"])

    assert [r[:2] for r in results] == [("stg", "finished"), ("acc", "failed"), ("prod", "not deployed")]
    assert m["deploy_application"].await_count == 2
    title, body = m["send_notification"].call_args.args[1], m["send_notification"].call_args.args[2]
    assert "❌" in title and "roadbook-acc" in title
    assert "dep-acc" in body
    assert "roadbook-prod: not deployed" in body


def test_rebuild_applications_stops_when_coolify_refuses_a_deploy():
    results, m = _rebuild(["finished"], deploys=["dep-stg", None])

    assert [r[:2] for r in results] == [("stg", "finished"), ("acc", "refused"), ("prod", "not deployed")]
    assert m["wait_for_application_deployment"].await_count == 1


def test_rebuild_applications_names_unknown_uuids_by_uuid():
    _, m = _rebuild(["finished", "finished", "finished"], names={})
    assert "stg: finished" in m["send_notification"].call_args.args[2]


def test_rebuild_applications_runs_once_per_base():
    import asyncio
    import main

    async def scenario():
        lock = main.base_rebuild_lock("serversideup/php:8.4-fpm-nginx")
        async with lock:
            return await main.rebuild_applications(
                "http://coolify", "token", "docker.io/serversideup/php:8.4-fpm-nginx",
                "v4.5.2-1", ["stg"])

    deploy = AsyncMock()
    with patch("main.deploy_application", new=deploy):
        assert asyncio.run(scenario()) == []
    deploy.assert_not_awaited()


# --- base image rebuild: webhook routing -----------------------------------

BASE_ENV = {
    "COOLIFY_API_URL": "http://coolify",
    "COOLIFY_TOKEN": "token",
    "AUTO_DEPLOY": "true",
    "WEBHOOK_SECRET": "s3cret",
    "APPRISE_URLS": "json://x",
}


def _base_payload(status="update", rebuild="stg, acc,prod,", series="v4"):
    return {
        "hostname": "server2", "status": status, "provider": "file",
        "image": "docker.io/serversideup/php:8.4-fpm-nginx",
        "digest": "sha256:index", "platform": "linux/amd64",
        "metadata": {"rebuild": rebuild, "rebuild_series": series},
    }


def _post_base(payload, env=BASE_ENV, version="v4.5.2-1"):
    mocks = {
        "fetch_image_version": AsyncMock(return_value=version),
        "rebuild_applications": AsyncMock(return_value=[]),
        "send_notification": MagicMock(),
        "get_coolify_applications": AsyncMock(side_effect=AssertionError("no service matching")),
        "get_application_names": AsyncMock(return_value={"stg": "roadbook-staging",
                                                         "prod": "roadbook-prod"}),
    }
    with patch.dict(os.environ, env, clear=True), patch.multiple("main", **mocks):
        resp = client.post("/webhook", json=payload, headers={"X-Diun-Secret": "s3cret"})
    return resp, mocks


@pytest.mark.parametrize("value,expected", [
    ("stg, acc,prod,", ["stg", "acc", "prod"]),
    ("", []),
    (None, []),
    (" , ", []),
    ("only", ["only"]),
])
def test_parse_rebuild_list(value, expected):
    from main import parse_rebuild_list
    assert parse_rebuild_list(value) == expected


def test_base_update_in_series_rebuilds_in_order():
    resp, m = _post_base(_base_payload())

    assert resp.json()["action"] == "base-rebuild"
    m["fetch_image_version"].assert_awaited_once_with(
        "docker.io/serversideup/php:8.4-fpm-nginx", "sha256:index")
    m["rebuild_applications"].assert_called_once()
    args = m["rebuild_applications"].call_args.args
    assert args[1:] == ("token", "docker.io/serversideup/php:8.4-fpm-nginx", "v4.5.2-1",
                        ["stg", "acc", "prod"])
    m["send_notification"].assert_not_called()


def test_base_new_is_ignored():
    resp, m = _post_base(_base_payload(status="new"))

    assert resp.json()["action"] == "base-ignored"
    m["fetch_image_version"].assert_not_awaited()
    m["rebuild_applications"].assert_not_called()


def test_base_in_another_major_is_only_announced():
    resp, m = _post_base(_base_payload(), version="v5.0.0")

    assert resp.json()["action"] == "base-announced"
    m["rebuild_applications"].assert_not_called()
    title, body = m["send_notification"].call_args.args[1], m["send_notification"].call_args.args[2]
    assert "v5.0.0" in title and "v4" in title
    assert "3 application(s)" in body


def test_base_announcement_names_the_applications():
    resp, m = _post_base(_base_payload(), version="v5.0.0")

    body = m["send_notification"].call_args.args[2]
    assert "• roadbook-staging" in body and "• roadbook-prod" in body
    assert "• acc" in body  # unknown to Coolify: the uuid is the fallback


def test_base_notice_without_auto_deploy_names_the_applications():
    env = {k: v for k, v in BASE_ENV.items() if k != "AUTO_DEPLOY"}
    resp, m = _post_base(_base_payload(), env=env)

    assert "• roadbook-staging" in m["send_notification"].call_args.args[2]


def test_base_with_unreadable_version_is_only_announced():
    resp, m = _post_base(_base_payload(), version=None)

    assert resp.json()["action"] == "base-announced"
    m["rebuild_applications"].assert_not_called()
    assert "unknown" in m["send_notification"].call_args.args[1]


def test_base_without_auto_deploy_only_notifies():
    env = {k: v for k, v in BASE_ENV.items() if k != "AUTO_DEPLOY"}
    resp, m = _post_base(_base_payload(), env=env)

    assert resp.json()["action"] == "base-notified"
    m["rebuild_applications"].assert_not_called()
    assert "roadbook-staging" in m["send_notification"].call_args.args[2]


def test_base_rebuild_already_running_is_dropped():
    import main
    lock = main.base_rebuild_lock("serversideup/php:8.4-fpm-nginx")
    with patch.object(lock, "locked", return_value=True):
        resp, m = _post_base(_base_payload())

    assert resp.json()["action"] == "base-busy"
    m["rebuild_applications"].assert_not_called()


def test_event_without_rebuild_metadata_keeps_the_service_path():
    payload = _base_payload(rebuild="")
    payload["metadata"]["ctn_names"] = "nextcloud"
    mocks = {"get_coolify_applications": AsyncMock(return_value=[]),
             "send_notification": MagicMock(),
             "fetch_image_version": AsyncMock(side_effect=AssertionError("not a base event"))}
    with patch.dict(os.environ, BASE_ENV, clear=True), patch.multiple("main", **mocks):
        resp = client.post("/webhook", json=payload, headers={"X-Diun-Secret": "s3cret"})

    assert resp.status_code == 200
    mocks["get_coolify_applications"].assert_awaited()


# --- base image rebuild: review fixes ---------------------------------------

def test_rebuild_applications_reports_an_unexpected_error():
    results, m = None, None
    import asyncio
    import main
    mocks = {
        "deploy_application": AsyncMock(side_effect=RuntimeError("boom")),
        "get_application_names": AsyncMock(return_value={"stg": "roadbook-staging"}),
        "send_notification": MagicMock(),
        "load_apprise_urls": MagicMock(return_value=["json://x"]),
    }
    with patch.multiple("main", **mocks):
        with pytest.raises(RuntimeError):
            asyncio.run(main.rebuild_applications(
                "http://coolify", "token", "docker.io/serversideup/php:8.4-fpm-nginx",
                "v4.5.2-1", ["stg", "acc"]))
    mocks["send_notification"].assert_called_once()
    title, body = mocks["send_notification"].call_args.args[1], mocks["send_notification"].call_args.args[2]
    assert "❌" in title and "interrupted" in title
    assert "boom" in body and "acc" in body


def test_base_rebuild_lock_is_per_tag():
    import main
    assert main.base_rebuild_lock("docker.io/serversideup/php:8.4-fpm-nginx") is \
        main.base_rebuild_lock("serversideup/php:8.4-fpm-nginx")
    assert main.base_rebuild_lock("serversideup/php:8.4-fpm-nginx") is not \
        main.base_rebuild_lock("serversideup/php:8.4-cli")


def test_base_event_refused_without_webhook_secret():
    env = {k: v for k, v in BASE_ENV.items() if k != "WEBHOOK_SECRET"}
    resp, m = _post_base(_base_payload(), env=env)

    assert resp.json()["action"] == "base-refused"
    m["fetch_image_version"].assert_not_awaited()
    m["rebuild_applications"].assert_not_called()


# ---------------------------------------------------------------------------
# One restart at a time per Coolify service
#
# 2026-10-05: two images of the same service were updated in the same Diun
# pass; two webhooks restarted the service twice at once, and the two
# overlapping "compose up" left two database containers on one data directory.
# ---------------------------------------------------------------------------

NO_DEBOUNCE_ENV = {**AUTO_DEPLOY_ENV, "DEPLOY_DEBOUNCE_SECONDS": "0", "DEPLOY_PAUSE_SECONDS": "0"}


def _reset_redeploy_state():
    import main
    main._pending_redeploys.clear()
    main._batch_queue.clear()
    main._batch_running = False
    main._service_restart_locks.clear()
    main._last_restart_request.clear()


def _post_webhooks(events, env=NO_DEBOUNCE_ENV):
    """Post the events, then run the background redeploys they scheduled, together."""
    import asyncio
    _reset_redeploy_state()
    spawned = []
    with patch.dict(os.environ, env, clear=True), \
         patch("main.spawn", new=lambda coro: spawned.append(coro)):
        responses = [client.post("/webhook", json=e, headers={"X-Diun-Secret": "s3cret"})
                     for e in events]

        async def run_all():
            while spawned:
                await spawned.pop(0)

        asyncio.run(run_all())
    return responses


def _event(image, container):
    return {**DIUN_PAYLOAD, "image": image, "metadata": {"ctn_names": container}}


TWO_IMAGE_SERVICE = {
    "uuid": "svc-2",
    "status": "running:healthy",
    "server": {"name": "server1"},
    "applications": [
        {"name": "nginx", "image": "registry.example.com/team/app-nginx:latest"},
        {"name": "php", "image": "registry.example.com/team/app-php:latest"},
    ],
    "databases": [{"name": "db", "image": "postgres:18-alpine"}],
}

NGINX_EVENT = _event("registry.example.com/team/app-nginx:latest", "nginx-svc-2")
PHP_EVENT = _event("registry.example.com/team/app-php:latest", "php-svc-2")


def test_service_restart_lock_is_per_service():
    import main
    _reset_redeploy_state()
    assert main.service_restart_lock("svc-1") is main.service_restart_lock("svc-1")
    assert main.service_restart_lock("svc-1") is not main.service_restart_lock("svc-2")


@pytest.mark.parametrize("value, expected", [
    (None, 60.0), ("0", 0.0), ("2.5", 2.5), ("-1", 60.0), ("soon", 60.0),
])
def test_deploy_debounce_seconds(value, expected):
    import main
    env = {} if value is None else {"DEPLOY_DEBOUNCE_SECONDS": value}
    with patch.dict(os.environ, env, clear=True):
        assert main.deploy_debounce_seconds() == expected


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch("main.watch_deployment", new_callable=AsyncMock)
@patch("main.send_notification")
@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_two_images_of_one_service_restart_it_once(mock_coolify, mock_trigger, mock_notify,
                                                   mock_watch, mock_status):
    mock_coolify.return_value = [TWO_IMAGE_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}

    first, second = _post_webhooks([NGINX_EVENT, PHP_EVENT])

    assert first.json()["action"] == "auto-deploy-scheduled"
    assert second.json()["action"] == "auto-deploy-merged"
    mock_trigger.assert_awaited_once()
    assert mock_trigger.call_args.args[2] == "svc-2"
    mock_watch.assert_awaited_once()
    kwargs = mock_watch.call_args.kwargs
    assert "nginx-svc-2" in kwargs["container_name"] and "php-svc-2" in kwargs["container_name"]
    assert "app-nginx" in kwargs["image"] and "app-php" in kwargs["image"]


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch("main.watch_deployment", new_callable=AsyncMock)
@patch("main.send_notification")
@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_two_services_restart_each(mock_coolify, mock_trigger, mock_notify, mock_watch, mock_status):
    mock_coolify.return_value = [MATCHING_SERVICE, TWO_IMAGE_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}

    responses = _post_webhooks([DIUN_PAYLOAD, NGINX_EVENT])

    assert [r.json()["action"] for r in responses] == ["auto-deploy-scheduled"] * 2
    assert sorted(c.args[2] for c in mock_trigger.call_args_list) == ["svc-1", "svc-2"]


def test_update_during_a_restart_restarts_again_afterwards_never_at_once():
    """An image published after the first restart pulled must still be deployed,
    by a second restart that starts only once the first one is over."""
    import asyncio
    import main
    _reset_redeploy_state()
    timeline = []

    async def trigger(url, token, uuid):
        timeline.append(("trigger", uuid))
        return {"ok": True, "deployment_uuid": None}

    async def watch(url, token, uuid, baseline, **kwargs):
        timeline.append(("watch-start", kwargs["container_name"]))
        if len(timeline) == 2:
            # A webhook arrives while the first restart is being watched
            main.schedule_service_redeploy("http://coolify", "token", "svc-2", "running:healthy",
                                           "php-svc-2", "app-php:latest", "server1", "")
        await asyncio.sleep(0.05)
        timeline.append(("watch-end", kwargs["container_name"]))

    async def scenario():
        spawned = []
        with patch("main.spawn", new=lambda coro: spawned.append(asyncio.ensure_future(coro))):
            main.schedule_service_redeploy("http://coolify", "token", "svc-2", "running:healthy",
                                           "nginx-svc-2", "app-nginx:latest", "server1", "")
            while any(not t.done() for t in spawned):
                await asyncio.gather(*spawned)

    with patch.dict(os.environ, {"DEPLOY_DEBOUNCE_SECONDS": "0", "DEPLOY_PAUSE_SECONDS": "0"}, clear=True), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.watch_deployment", new=watch), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")):
        asyncio.run(scenario())

    assert timeline == [
        ("trigger", "svc-2"), ("watch-start", "nginx-svc-2"), ("watch-end", "nginx-svc-2"),
        ("trigger", "svc-2"), ("watch-start", "php-svc-2"), ("watch-end", "php-svc-2"),
    ]


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch("main.watch_deployment", new_callable=AsyncMock)
@patch("main.send_notification")
@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_redeploy_rereads_the_baseline_once_it_holds_the_lock(mock_coolify, mock_trigger,
                                                             mock_notify, mock_watch, mock_status):
    """The listing seen by the webhook may be from the middle of another restart."""
    mock_coolify.return_value = [{**TWO_IMAGE_SERVICE, "status": "exited"}]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}

    _post_webhooks([NGINX_EVENT])

    assert mock_watch.call_args.args[3] == "running:healthy"


@patch("main.get_service_status", new_callable=AsyncMock, return_value=None)
@patch("main.watch_deployment", new_callable=AsyncMock)
@patch("main.send_notification")
@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_redeploy_keeps_the_listing_baseline_when_coolify_is_unreachable(
        mock_coolify, mock_trigger, mock_notify, mock_watch, mock_status):
    mock_coolify.return_value = [TWO_IMAGE_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}

    _post_webhooks([NGINX_EVENT])

    assert mock_watch.call_args.args[3] == "running:healthy"


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch("main.watch_deployment", new_callable=AsyncMock)
@patch("main.send_notification")
@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_merged_redeploy_that_cannot_be_triggered_is_notified_once(mock_coolify, mock_trigger,
                                                                  mock_notify, mock_watch, mock_status):
    mock_coolify.return_value = [TWO_IMAGE_SERVICE]
    mock_trigger.return_value = {"ok": False, "deployment_uuid": None}

    _post_webhooks([NGINX_EVENT, PHP_EVENT])

    mock_watch.assert_not_awaited()
    mock_notify.assert_called_once()
    title, body = mock_notify.call_args.args[1], mock_notify.call_args.args[2]
    assert "❌" in title and "1 of 1" in title
    assert " - nginx: " in body and " - php: " in body
    assert body.count("could not be triggered") == 2 and body.count("/deploy?uuid=") == 1
    assert "/deploy?uuid=" in body


def test_series_upgrade_waits_for_a_running_restart():
    import asyncio
    import main
    _reset_redeploy_state()
    main._series_last_attempt.clear()
    order = []

    async def apply(service, service_name, target_tag):
        order.append("upgrade")
        return "applied"

    async def scenario():
        lock = main.service_restart_lock("lychee-svc-uuid")
        await lock.acquire()
        upgrade = asyncio.ensure_future(main.upgrade_resource(LYCHEE_SERVICE, "lychee", "v6.10.4"))
        await asyncio.sleep(0.01)
        order.append("restart-over")
        lock.release()
        return await upgrade

    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main._apply_series_upgrade", new=apply):
        assert asyncio.run(scenario()) == "applied"
    assert order == ["restart-over", "upgrade"]


@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_manual_deploy_refuses_while_the_service_restarts(mock_coolify, mock_trigger):
    import asyncio
    import main
    _reset_redeploy_state()
    full_uuid = "svc000000000000000000001"
    mock_coolify.return_value = [{**MATCHING_SERVICE, "uuid": full_uuid}]
    lock = main.service_restart_lock(full_uuid)
    asyncio.run(lock.acquire())
    try:
        with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
            resp = client.get("/deploy", params={"uuid": full_uuid, "secret": "s3cret"})
    finally:
        lock.release()

    mock_trigger.assert_not_awaited()
    assert "already running" in resp.text


@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_manual_deploy_holds_the_lock_until_the_service_is_back(mock_coolify, mock_trigger):
    import asyncio
    import main
    _reset_redeploy_state()
    full_uuid = "svc000000000000000000001"
    mock_coolify.return_value = [{**MATCHING_SERVICE, "uuid": full_uuid}]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}
    spawned = []
    seen = {}

    async def wait(url, token, uuid, baseline, container_name, **kwargs):
        seen["locked"] = main.service_restart_lock(uuid).locked()
        seen["baseline"] = baseline
        return True, baseline, ""

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True), \
         patch("main.spawn", new=lambda coro: spawned.append(coro)), \
         patch("main.wait_for_service", new=wait):
        resp = client.get("/deploy", params={"uuid": full_uuid, "secret": "s3cret"})
        assert main.service_restart_lock(full_uuid).locked()

        async def run_all():
            await asyncio.gather(*spawned)

        asyncio.run(run_all())

    assert "Success" in resp.text
    assert seen == {"locked": True, "baseline": "running:healthy"}
    assert not main.service_restart_lock(full_uuid).locked()


@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_manual_deploy_releases_the_lock_when_coolify_refuses(mock_coolify, mock_trigger):
    import main
    _reset_redeploy_state()
    full_uuid = "svc000000000000000000001"
    mock_coolify.return_value = [{**MATCHING_SERVICE, "uuid": full_uuid}]
    mock_trigger.return_value = {"ok": False, "deployment_uuid": None}

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
        resp = client.get("/deploy", params={"uuid": full_uuid, "secret": "s3cret"})

    assert "Failed" in resp.text
    assert not main.service_restart_lock(full_uuid).locked()


def test_hold_after_restart_waits_out_the_minimum_since_the_request():
    """The watch can call a service back while Coolify is still pulling its images."""
    import asyncio
    import main
    _reset_redeploy_state()
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    main._last_restart_request["svc-2"] = time.time() - 60
    with patch("main.asyncio.sleep", new=fake_sleep):
        asyncio.run(main.hold_after_restart("svc-2"))
        asyncio.run(main.hold_after_restart("never-restarted"))

    assert len(slept) == 1
    assert main.RESTART_MIN_HOLD_SECONDS - 61 < slept[0] <= main.RESTART_MIN_HOLD_SECONDS - 60


def test_trigger_records_the_request_even_when_it_fails():
    import asyncio
    import main
    _reset_redeploy_state()
    failing = MagicMock()
    failing.__aenter__ = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
    failing.__aexit__ = AsyncMock(return_value=False)

    with patch("main.httpx.AsyncClient", return_value=failing):
        result = asyncio.run(main.trigger_coolify("http://coolify", "tok", "svc-2"))

    assert result["ok"] is False
    assert time.time() - main._last_restart_request["svc-2"] < 5


def test_restart_lock_is_held_after_a_quick_watch():
    """A second restart must not start right after a watch that saw nothing."""
    import asyncio
    import main
    _reset_redeploy_state()
    order = []

    async def trigger(url, token, uuid):
        main._last_restart_request[uuid] = time.time()
        order.append("trigger")
        return {"ok": True, "deployment_uuid": None}

    async def watch(*args, **kwargs):
        order.append("watched")

    async def hold(uuid):
        order.append("hold")

    async def scenario():
        spawned = []
        with patch("main.spawn", new=lambda coro: spawned.append(asyncio.ensure_future(coro))):
            main.schedule_service_redeploy("http://coolify", "token", "svc-2", "running:healthy",
                                           "nginx-svc-2", "app-nginx:latest", "server1", "")
            await asyncio.gather(*spawned)

    with patch.dict(os.environ, {"DEPLOY_DEBOUNCE_SECONDS": "0", "DEPLOY_PAUSE_SECONDS": "0"}, clear=True), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.watch_deployment", new=watch), \
         patch("main.hold_after_restart", new=hold), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")):
        asyncio.run(scenario())

    assert order == ["trigger", "watched", "hold"]


def test_series_upgrade_holds_the_lock_after_its_rollback():
    import asyncio
    import main
    _reset_redeploy_state()
    main._series_last_attempt.clear()
    order = []

    async def apply(service, service_name, target_tag):
        order.append("rollback-triggered")
        return "failed"

    async def hold(uuid):
        assert main.service_restart_lock(uuid).locked()
        order.append("hold")

    with patch.dict(os.environ, SERIES_ENV, clear=True), \
         patch("main._apply_series_upgrade", new=apply), \
         patch("main.hold_after_restart", new=hold):
        assert asyncio.run(main.upgrade_resource(LYCHEE_SERVICE, "lychee", "v6.10.4")) == "failed"
    assert order == ["rollback-triggered", "hold"]


def test_updates_during_the_debounce_join_the_same_restart():
    """With real timing: a webhook arriving while the first one waits is merged."""
    import asyncio
    import main
    _reset_redeploy_state()
    triggers = []

    async def trigger(url, token, uuid):
        triggers.append(uuid)
        return {"ok": True, "deployment_uuid": None}

    async def scenario():
        spawned = []
        with patch("main.spawn", new=lambda coro: spawned.append(asyncio.ensure_future(coro))):
            first = main.schedule_service_redeploy("http://coolify", "token", "svc-2", "running:healthy",
                                                   "nginx-svc-2", "app-nginx:latest", "server1", "")
            await asyncio.sleep(0.02)
            second = main.schedule_service_redeploy("http://coolify", "token", "svc-2", "running:healthy",
                                                    "php-svc-2", "app-php:latest", "server1", "")
            await asyncio.gather(*spawned)
        return first, second

    with patch.dict(os.environ, {"DEPLOY_DEBOUNCE_SECONDS": "0.1"}, clear=True), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.watch_deployment", new=AsyncMock()), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")):
        assert asyncio.run(scenario()) == ("auto-deploy-scheduled", "auto-deploy-merged")
    assert triggers == ["svc-2"]


@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_manual_deploy_refuses_while_an_automatic_redeploy_waits(mock_coolify, mock_trigger):
    """Never queue behind it: the request would hang for the whole restart."""
    import main
    _reset_redeploy_state()
    full_uuid = "svc000000000000000000001"
    mock_coolify.return_value = [{**MATCHING_SERVICE, "uuid": full_uuid}]
    main._pending_redeploys[full_uuid] = {"containers": ["nextcloud"], "images": []}

    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True):
        resp = client.get("/deploy", params={"uuid": full_uuid, "secret": "s3cret"})

    mock_trigger.assert_not_awaited()
    assert "already running" in resp.text


# ============================================================================
# NOTIFY_LEVEL: all (default) or failures only
# ============================================================================

def _send(level, **kwargs):
    import main
    env = {} if level is None else {"NOTIFY_LEVEL": level}
    with patch.dict(os.environ, env, clear=True), \
         patch('main.apprise.Apprise') as apobj:
        main.send_notification(["json://x"], "title", "body", **kwargs)
    return apobj.return_value.notify


def test_notify_level_defaults_to_all():
    assert _send(None, info=True).called
    assert _send(None).called


def test_notify_level_all_sends_info_and_failures():
    assert _send("all", info=True).called
    assert _send("all").called


def test_notify_level_failures_drops_info_but_keeps_failures():
    assert not _send("failures", info=True).called
    assert _send("failures").called


def test_notify_level_is_case_and_space_tolerant():
    assert not _send(" Failures ", info=True).called


def test_notify_level_unknown_value_falls_back_to_all(caplog):
    assert _send("errors", info=True).called
    assert "NOTIFY_LEVEL" in caplog.text


@patch('main.send_notification')
def test_watch_success_is_info_and_unknown_status_is_a_failure(mock_notify):
    _watch(["restarting:unhealthy", "running:healthy"])
    assert mock_notify.call_args.kwargs.get("info") is True

    mock_notify.reset_mock()
    _watch(["exited"], timeout=60)
    assert "⏱️" in mock_notify.call_args.args[1]
    assert not mock_notify.call_args.kwargs.get("info")


def test_rebuild_summary_is_info_on_success_and_failure_otherwise():
    _, m = _rebuild(["finished", "finished", "finished"])
    assert m["send_notification"].call_args.kwargs.get("info") is True

    _, m = _rebuild(["finished", "failed"])
    assert not m["send_notification"].call_args.kwargs.get("info")


@patch("main.get_service_status", new_callable=AsyncMock, return_value="running:healthy")
@patch('main.send_notification')
@patch('main.trigger_coolify', new_callable=AsyncMock, return_value={"ok": False, "deployment_uuid": None})
@patch('main.get_coolify_applications', new_callable=AsyncMock, return_value=[MATCHING_SERVICE])
def test_webhook_announcements_are_info_and_failed_trigger_is_not(mock_coolify, mock_trigger, mock_notify, mock_status):
    with patch.dict(os.environ, {**AUTO_DEPLOY_ENV, "AUTO_DEPLOY": "false"}, clear=True):
        client.post("/webhook?secret=s3cret", json=DIUN_PAYLOAD)
    assert mock_notify.call_args.kwargs.get("info") is True

    mock_notify.reset_mock()
    _post_webhooks([DIUN_PAYLOAD])
    mock_notify.assert_called_once()
    assert "\u274c" in mock_notify.call_args.args[1]
    assert "could not be triggered" in mock_notify.call_args.args[2]
    assert not mock_notify.call_args.kwargs.get("info")


# ============================================================================
# Rejected webhooks and unknown resources are failures
# ============================================================================

def _rejected_env(**extra):
    return {"WEBHOOK_SECRET": "s3cret", **extra}


@patch('main.send_notification')
def test_webhook_with_wrong_secret_notifies_a_failure_without_leaking_secrets(mock_notify):
    import main
    main._rejected_webhook_last_notified.clear()
    with patch.dict(os.environ, _rejected_env(), clear=True):
        resp = client.post("/webhook?secret=guess123", json=DIUN_PAYLOAD)
    assert resp.status_code == 401
    mock_notify.assert_called_once()
    title, body = mock_notify.call_args.args[1], mock_notify.call_args.args[2]
    assert "❌" in title and "secret" in title.lower()
    assert "/webhook" in body
    assert "guess123" not in title + body and "s3cret" not in title + body
    assert not mock_notify.call_args.kwargs.get("info")


@patch('main.send_notification')
def test_webhook_with_invalid_json_notifies_a_failure(mock_notify):
    import main
    main._rejected_webhook_last_notified.clear()
    with patch.dict(os.environ, _rejected_env(), clear=True):
        resp = client.post("/webhook?secret=s3cret", content=b"not json")
    assert resp.status_code == 400
    mock_notify.assert_called_once()
    assert "❌" in mock_notify.call_args.args[1]
    assert "JSON" in mock_notify.call_args.args[1]
    assert not mock_notify.call_args.kwargs.get("info")


@patch('main.send_notification')
def test_rejected_webhook_notifications_are_throttled_per_reason(mock_notify):
    import main
    main._rejected_webhook_last_notified.clear()
    clock = {"now": 1000.0}
    with patch.dict(os.environ, _rejected_env(), clear=True), \
         patch('main.time.time', new=lambda: clock["now"]):
        for _ in range(3):
            client.post("/webhook?secret=bad", json=DIUN_PAYLOAD)
        assert mock_notify.call_count == 1
        client.post("/webhook?secret=s3cret", content=b"not json")  # another reason
        assert mock_notify.call_count == 2
        clock["now"] += main.REJECTED_WEBHOOK_NOTIFY_INTERVAL_SECONDS + 1
        client.post("/webhook?secret=bad", json=DIUN_PAYLOAD)
        assert mock_notify.call_count == 3


@patch('main.send_notification')
@patch('main.get_coolify_applications', new_callable=AsyncMock, return_value=[MATCHING_SERVICE])
def test_webhook_for_an_image_unknown_to_coolify_is_a_failure(mock_coolify, mock_notify):
    payload = {**DIUN_PAYLOAD, "image": "docker.io/library/unknown:1",
               "metadata": {"ctn_names": "unknown"}}
    with patch.dict(os.environ, {**AUTO_DEPLOY_ENV, "AUTO_DEPLOY": "false"}, clear=True):
        client.post("/webhook?secret=s3cret", json=payload)
    mock_notify.assert_called_once()
    assert "no deploy available" in mock_notify.call_args.args[1]
    assert not mock_notify.call_args.kwargs.get("info")


@patch('main.send_notification')
def test_webhook_without_coolify_configured_stays_an_announcement(mock_notify):
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "s3cret"}, clear=True):
        client.post("/webhook?secret=s3cret", json=DIUN_PAYLOAD)
    assert mock_notify.call_args.kwargs.get("info") is True


# ============================================================================
# Coolify unreachable: one notification, pause, one notification on return
# ============================================================================

def _reset_coolify_state():
    import main
    main._coolify_down_since = None
    main._coolify_missed.clear()


def _failing_coolify_client(exc=None):
    """An httpx.AsyncClient whose GET fails like a cut tunnel (HTTP 530)."""
    resp = MagicMock()
    resp.raise_for_status = MagicMock(side_effect=exc or httpx.HTTPStatusError(
        "Server error '530'", request=MagicMock(), response=MagicMock(status_code=530)))
    http_client = MagicMock()
    http_client.get = AsyncMock(return_value=resp)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=http_client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm)


def _working_coolify_client(services):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value=services)
    http_client = MagicMock()
    http_client.get = AsyncMock(return_value=resp)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=http_client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=cm)


def _list_services(client):
    import asyncio
    import main
    with patch('main.httpx.AsyncClient', new=client):
        return asyncio.run(main.get_coolify_applications("http://coolify", "tok"))


@patch('main.send_notification')
def test_first_coolify_failure_notifies_once_and_marks_it_down(mock_notify):
    import main
    _reset_coolify_state()
    with patch('main.spawn') as spawn:
        spawn.side_effect = lambda coro: coro.close()
        assert _list_services(_failing_coolify_client()) == []
        assert _list_services(_failing_coolify_client()) == []
    assert main.coolify_is_down()
    mock_notify.assert_called_once()
    title = mock_notify.call_args.args[1]
    assert "❌" in title and "Coolify unreachable" in title
    assert not mock_notify.call_args.kwargs.get("info")
    assert spawn.call_count == 1, "one probe task, not one per failure"


@patch('main.send_notification')
def test_coolify_back_notifies_once_and_lists_what_was_missed(mock_notify):
    import main
    _reset_coolify_state()
    with patch('main.spawn') as spawn:
        spawn.side_effect = lambda coro: coro.close()
        _list_services(_failing_coolify_client())
    main._coolify_missed["docker.io/library/nextcloud:34-apache"] = {
        "container": "nextcloud", "status": "update", "hostname": "diun-host"}
    mock_notify.reset_mock()

    assert _list_services(_working_coolify_client([MATCHING_SERVICE])) == [MATCHING_SERVICE]
    assert not main.coolify_is_down()
    mock_notify.assert_called_once()
    title, body = mock_notify.call_args.args[1], mock_notify.call_args.args[2]
    assert "✅" in title and "back" in title
    assert "nextcloud" in body and "34-apache" in body
    assert main._coolify_missed == {}

    mock_notify.reset_mock()  # a later success says nothing more
    _list_services(_working_coolify_client([MATCHING_SERVICE]))
    mock_notify.assert_not_called()


@patch('main.send_notification')
def test_coolify_back_without_missed_updates_still_says_so(mock_notify):
    _reset_coolify_state()
    with patch('main.spawn') as spawn:
        spawn.side_effect = lambda coro: coro.close()
        _list_services(_failing_coolify_client())
    mock_notify.reset_mock()
    _list_services(_working_coolify_client([]))
    mock_notify.assert_called_once()
    assert "no update" in mock_notify.call_args.args[2].lower()


@patch('main.send_notification')
@patch('main.get_coolify_applications', new_callable=AsyncMock)
def test_webhook_while_coolify_is_down_is_queued_without_calling_coolify_or_notifying(mock_coolify, mock_notify):
    import main
    _reset_coolify_state()
    main._coolify_down_since = 1000.0
    with patch.dict(os.environ, {**AUTO_DEPLOY_ENV}, clear=True):
        resp = client.post("/webhook?secret=s3cret", json=DIUN_PAYLOAD)
        client.post("/webhook?secret=s3cret", json=DIUN_PAYLOAD)  # same image twice
    assert resp.status_code == 200
    assert resp.json()["action"] == "coolify-down"
    mock_coolify.assert_not_awaited()
    mock_notify.assert_not_called()
    assert main._coolify_missed == {"docker.io/library/nextcloud:34-apache": {
        "container": "nextcloud", "status": "update", "hostname": "diun-host"}}
    _reset_coolify_state()


@patch('main.send_notification')
def test_webhook_whose_listing_fails_is_queued_not_announced_as_unknown(mock_notify):
    import main
    _reset_coolify_state()
    with patch.dict(os.environ, {**AUTO_DEPLOY_ENV}, clear=True), \
         patch('main.httpx.AsyncClient', new=_failing_coolify_client()), \
         patch('main.spawn') as spawn:
        spawn.side_effect = lambda coro: coro.close()
        resp = client.post("/webhook?secret=s3cret", json=DIUN_PAYLOAD)
    assert resp.json()["action"] == "coolify-down"
    mock_notify.assert_called_once()
    assert "Coolify unreachable" in mock_notify.call_args.args[1]
    assert "no deploy available" not in mock_notify.call_args.args[1]
    assert [e["container"] for e in main._coolify_missed.values()] == ["nextcloud"]
    _reset_coolify_state()


def test_probe_retries_on_a_simulated_clock_until_coolify_answers():
    import asyncio
    import main
    _reset_coolify_state()
    main._coolify_down_since = 1000.0
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    outcomes = [[], [], [MATCHING_SERVICE]]

    async def listing(*args):
        result = outcomes.pop(0)
        if result:
            main._coolify_up()
        return result

    with patch.dict(os.environ, {"COOLIFY_API_URL": "http://coolify", "COOLIFY_TOKEN": "t",
                                 "COOLIFY_PROBE_SECONDS": "30"}, clear=True), \
         patch('main.asyncio.sleep', new=sleep), \
         patch('main.get_coolify_applications', new=AsyncMock(side_effect=listing)), \
         patch('main.send_notification'):
        asyncio.run(main.probe_coolify_until_back())
    assert sleeps == [30, 30, 30]
    assert not main.coolify_is_down()


def test_probe_interval_defaults_and_rejects_nonsense():
    import main
    with patch.dict(os.environ, {}, clear=True):
        assert main.coolify_probe_seconds() == 120
    for bad in ("abc", "0", "-5"):
        with patch.dict(os.environ, {"COOLIFY_PROBE_SECONDS": bad}, clear=True):
            assert main.coolify_probe_seconds() == 120


@patch('main.get_coolify_applications', new_callable=AsyncMock)
def test_series_check_is_skipped_while_coolify_is_down(mock_coolify):
    import asyncio
    import main
    _reset_coolify_state()
    main._coolify_down_since = 1000.0
    with patch.dict(os.environ, {"COOLIFY_API_URL": "http://coolify", "COOLIFY_TOKEN": "t"}, clear=True):
        asyncio.run(main.run_series_check())
    mock_coolify.assert_not_awaited()
    _reset_coolify_state()


# ============================================================================
# Coolify back: replay the missed updates one by one, one report at the end
# ============================================================================

def _missed(*events):
    return {image: {"container": name, "status": status, "hostname": "diun-host"}
            for image, name, status in events}


SECOND_SERVICE = {
    "uuid": "svc-2", "status": "running:healthy", "server": {"name": "server3"},
    "applications": [{"name": "gitea", "image": "gitea/gitea:1.27"}], "databases": [],
}


def _replay(missed, services, outcomes_by_uuid=None, env=None):
    """Run replay_missed with a fake _redeploy that records the order of the calls."""
    import asyncio
    import main
    calls, sleeps = [], []
    outcomes_by_uuid = outcomes_by_uuid or {}

    async def fake_redeploy(url, token, uuid, pending, outcomes=None):
        calls.append((uuid, list(pending["containers"]), list(pending["images"])))
        ok, detail = outcomes_by_uuid.get(uuid, (True, "running:healthy"))
        outcomes.append((", ".join(pending["containers"]), ", ".join(pending["images"]), ok, detail))

    async def sleep(seconds):
        sleeps.append(seconds)

    async def release(uuid, lock):
        lock.release()

    main._service_restart_locks.clear()
    env = {"COOLIFY_API_URL": "http://coolify", "COOLIFY_TOKEN": "t", "AUTO_DEPLOY": "true",
           "DEPLOY_PAUSE_SECONDS": "15", **(env or {})}
    with patch.dict(os.environ, env, clear=True), \
         patch('main._redeploy', new=fake_redeploy), \
         patch('main._release_after_hold', new=release), \
         patch('main.spawn', new=lambda coro: asyncio.get_event_loop().create_task(coro)), \
         patch('main.asyncio.sleep', new=sleep), \
         patch('main.send_notification') as notify:
        async def run():
            await main.replay_missed(services, missed)
        asyncio.run(run())
    return calls, sleeps, notify


def test_replay_redeploys_services_one_by_one_with_a_delay_and_reports_once():
    missed = _missed(("docker.io/library/nextcloud:34-apache", "nextcloud", "update"),
                     ("docker.io/gitea/gitea:1.27", "gitea", "update"))
    calls, sleeps, notify = _replay(missed, [MATCHING_SERVICE, SECOND_SERVICE])

    assert [c[0] for c in calls] == ["svc-1", "svc-2"]
    assert sleeps == [15.0], "a delay between two services, none before the first"
    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "✅" in title and "2 redeployed" in title
    assert "nextcloud" in body and "gitea" in body
    assert not notify.call_args.kwargs.get("info")


def test_replay_restarts_a_service_once_for_all_its_missed_images():
    service = {**MATCHING_SERVICE, "applications": [
        {"name": "nextcloud", "image": "nextcloud:34-apache"},
        {"name": "redis", "image": "redis:7"}]}
    missed = _missed(("docker.io/library/nextcloud:34-apache", "nextcloud", "update"),
                     ("docker.io/library/redis:7", "redis", "update"))
    calls, _, notify = _replay(missed, [service])
    assert len(calls) == 1
    assert calls[0][1] == ["nextcloud", "redis"]
    assert "1 redeployed" in notify.call_args.args[1]


def test_replay_reports_a_failure_in_the_same_single_message():
    missed = _missed(("docker.io/library/nextcloud:34-apache", "nextcloud", "update"),
                     ("docker.io/gitea/gitea:1.27", "gitea", "update"))
    calls, _, notify = _replay(missed, [MATCHING_SERVICE, SECOND_SERVICE],
                               {"svc-1": (False, "never came back (last status: exited)")})
    assert len(calls) == 2, "a failure does not stop the others"
    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "❌" in title and "1 of 2" in title
    assert "never came back" in body
    assert not notify.call_args.kwargs.get("info")


def test_replay_does_not_redeploy_a_new_tag_or_an_unknown_image():
    missed = _missed(("docker.io/library/nextcloud:35-apache", "nextcloud", "new"),
                     ("docker.io/library/unknown:1", "unknown", "update"))
    calls, _, notify = _replay(missed, [MATCHING_SERVICE])
    assert calls == []
    notify.assert_called_once()
    body = notify.call_args.args[2]
    assert "nextcloud" in body and "unknown" in body


def test_replay_skips_an_update_of_another_tag_than_the_one_in_service():
    missed = _missed(("docker.io/library/nextcloud:33-apache", "nextcloud", "update"))
    calls, _, _ = _replay(missed, [MATCHING_SERVICE])
    assert calls == []


@patch('main.send_notification')
def test_coolify_back_with_auto_deploy_replays_instead_of_listing(mock_notify):
    import main
    _reset_coolify_state()
    with patch('main.spawn') as spawn:
        spawn.side_effect = lambda coro: coro.close()
        _list_services(_failing_coolify_client())
        main._coolify_missed.update(_missed(("docker.io/library/nextcloud:34-apache", "nextcloud", "update")))
        mock_notify.reset_mock()
        spawn.reset_mock()
        with patch.dict(os.environ, {"AUTO_DEPLOY": "true"}):
            _list_services(_working_coolify_client([MATCHING_SERVICE]))
    mock_notify.assert_not_called()  # the replay sends the one report itself
    spawn.assert_called_once()
    assert not main.coolify_is_down() and main._coolify_missed == {}


def test_redeploy_collects_its_outcome_instead_of_notifying():
    import asyncio
    import main
    pending = {"containers": ["nextcloud"], "images": ["nextcloud:34"], "baseline": "running:healthy",
               "server": "srv", "deploy_link": ""}
    outcomes = []
    with patch('main.get_service_status', new=AsyncMock(return_value="running:healthy")), \
         patch('main.trigger_coolify', new=AsyncMock(return_value={"ok": False})), \
         patch('main.send_notification') as notify:
        asyncio.run(main._redeploy("http://c", "t", "svc-1", pending, outcomes=outcomes))
    notify.assert_not_called()
    assert outcomes == [("nextcloud", "nextcloud:34", False, "auto-deploy could not be triggered")]


def test_watch_collects_success_and_failure_instead_of_notifying():
    outcomes = []
    with patch('main.send_notification') as notify:
        _watch(["restarting:unhealthy", "running:healthy"], outcomes=outcomes)
        _watch(["exited"], outcomes=outcomes, timeout=60)
    notify.assert_not_called()
    assert [o[2] for o in outcomes] == [True, False]
    assert "never came back" in outcomes[1][3]


def test_replay_delay_defaults_and_accepts_zero():
    import main
    with patch.dict(os.environ, {}, clear=True):
        assert main.deploy_pause_seconds() == 20
    with patch.dict(os.environ, {"DEPLOY_PAUSE_SECONDS": "0"}, clear=True):
        assert main.deploy_pause_seconds() == 0
    with patch.dict(os.environ, {"DEPLOY_PAUSE_SECONDS": "abc"}, clear=True):
        assert main.deploy_pause_seconds() == 20


# ============================================================================
# A burst of Diun alerts: one window, one service at a time, one report
# ============================================================================

def _burst(events, services, outcomes_by_uuid=None, env=None, window_sleeps=None):
    """Post the events, then run the batch they started with fake redeploys."""
    import asyncio
    import main
    _reset_redeploy_state()
    sleeps, order = [], []
    outcomes_by_uuid = outcomes_by_uuid or {}

    async def fake_redeploy(url, token, uuid, pending, outcomes=None):
        order.append((uuid, list(pending["containers"])))
        ok, detail = outcomes_by_uuid.get(uuid, (True, "running:healthy"))
        outcomes.append((", ".join(pending["containers"]), ", ".join(pending["images"]), ok, detail))

    async def sleep(seconds):
        sleeps.append(seconds)

    async def release(uuid, lock):
        lock.release()

    spawned = []
    env = {**AUTO_DEPLOY_ENV, "DEPLOY_PAUSE_SECONDS": "15", **(env or {})}
    with patch.dict(os.environ, env, clear=True), \
         patch('main.get_coolify_applications', new=AsyncMock(return_value=services)), \
         patch("main.spawn", new=lambda coro: spawned.append(coro)), \
         patch('main._redeploy', new=fake_redeploy), \
         patch('main._release_after_hold', new=release), \
         patch('main.asyncio.sleep', new=sleep), \
         patch('main.send_notification') as notify:
        responses = [client.post("/webhook", json=e, headers={"X-Diun-Secret": "s3cret"}) for e in events]

        async def run_all():
            while spawned:
                await spawned.pop(0)
        asyncio.run(run_all())
    return responses, order, sleeps, notify


def test_a_burst_waits_one_window_then_redeploys_one_service_at_a_time():
    responses, order, sleeps, notify = _burst(
        [DIUN_PAYLOAD, NGINX_EVENT], [MATCHING_SERVICE, TWO_IMAGE_SERVICE])

    assert [r.json()["action"] for r in responses] == ["auto-deploy-scheduled"] * 2
    assert [o[0] for o in order] == ["svc-1", "svc-2"]
    assert sleeps == [60.0, 15.0], "one 60 s window for the whole burst, then a pause between services"


def test_a_burst_sends_one_report_not_one_notification_per_service():
    _, _, _, notify = _burst([DIUN_PAYLOAD, NGINX_EVENT], [MATCHING_SERVICE, TWO_IMAGE_SERVICE])

    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "✅" in title and "2 redeployed" in title
    assert "nextcloud" in body and "nginx" in body
    assert "server2-prod\n" in body and "server1\n" in body
    assert "**" not in body and "<b>" not in body, "the plain body carries no markup"
    alt = notify.call_args.kwargs["alt_bodies"]
    assert "**server2-prod**" in alt[apprise.NotifyFormat.MARKDOWN]
    assert "<b>server2-prod</b>" in alt[apprise.NotifyFormat.HTML]
    assert notify.call_args.kwargs.get("info") is True, "NOTIFY_LEVEL=failures drops an all-good report"


def test_a_burst_report_is_a_failure_when_one_service_failed():
    _, order, _, notify = _burst(
        [DIUN_PAYLOAD, NGINX_EVENT], [MATCHING_SERVICE, TWO_IMAGE_SERVICE],
        {"svc-1": (False, "never came back (last status: exited)")})

    assert len(order) == 2, "a failure does not stop the next services"
    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "❌" in title and "1 of 2" in title
    assert "never came back" in body
    assert not notify.call_args.kwargs.get("info")


def test_a_lone_update_is_reported_the_same_way():
    _, order, sleeps, notify = _burst([DIUN_PAYLOAD], [MATCHING_SERVICE])
    assert len(order) == 1 and sleeps == [60.0]
    assert "1 redeployed" in notify.call_args.args[1]


def test_the_batch_window_can_be_set():
    _, _, sleeps, _ = _burst([DIUN_PAYLOAD], [MATCHING_SERVICE], env={"DEPLOY_DEBOUNCE_SECONDS": "5"})
    assert sleeps == [5.0]



# ============================================================================
# Report layout: per machine, per container, old version => new version, status
# ============================================================================

def _report(rows, notes=(), versions=None, published=None):
    """Build the report body for (pending, outcome) rows; returns (title, body, info)."""
    import asyncio
    import main
    main._image_versions.clear()
    main._image_versions.update(versions or {})
    published = published or {}

    async def current(image):
        return published.get(image)

    with patch('main.current_image_version', new=current), \
         patch('main.send_notification') as notify:
        asyncio.run(main.send_redeploy_report(rows, list(notes), heading="", always=False,
                                              ok_is_info=True))
    _report.alt_bodies = notify.call_args.kwargs.get("alt_bodies")
    return notify.call_args.args[1], notify.call_args.args[2], notify.call_args.kwargs.get("info")


def _row(name, image, server="srv1", uuid="svc-9", ok=True, detail="", link="", items=None):
    pending = {"containers": [name], "images": [image], "server": server, "uuid": uuid,
               "deploy_link": link, "items": items or [(name, image)]}
    return pending, (name, image, ok, detail)


NEXTCLOUD = "docker.io/library/nextcloud:34-apache"


def test_report_groups_containers_under_their_machine_with_old_and_new_version():
    import main
    rows = [_row("nextcloud-svc-9", NEXTCLOUD, server="music-assistant"),
            _row("redis-svc-9", "docker.io/library/redis:7", server="music-assistant"),
            _row("gitea-svc-8", "docker.io/gitea/gitea:1.27", server="boum", uuid="svc-8")]
    versions = {main.image_version_key(NEXTCLOUD): "34.0.0"}
    published = {NEXTCLOUD: "34.0.1", "docker.io/gitea/gitea:1.27": "1.27.4"}
    title, body, info = _report(rows, versions=versions, published=published)

    assert body.split("\n") == [
        "music-assistant",
        " - nextcloud: 34.0.0 ⇒ 34.0.1 ✅",
        " - redis: ? ⇒ 7 ✅",
        "boum",
        " - gitea: ? ⇒ 1.27.4 ✅",
    ]
    assert title == "✅ 3 redeployed" and info is True
    markdown = _report.alt_bodies[apprise.NotifyFormat.MARKDOWN].split("\n")
    assert markdown[0] == "**music-assistant**" and markdown[3] == "**boum**"
    html = _report.alt_bodies[apprise.NotifyFormat.HTML].split("\n")
    assert html[0] == "<b>music-assistant</b>" and html[3] == "<b>boum</b>"
    assert html[1:3] == body.split("\n")[1:3]


def test_report_strips_the_service_uuid_from_the_container_name():
    _, body, _ = _report([_row("php-svc-9", NEXTCLOUD, uuid="svc-9")])
    assert " - php: " in body and "svc-9" not in body


def test_report_falls_back_to_the_tag_when_the_image_has_no_version_label():
    _, body, _ = _report([_row("nextcloud", NEXTCLOUD)], published={NEXTCLOUD: None})
    assert " - nextcloud: ? ⇒ 34-apache ✅" in body


def test_report_shows_the_reason_and_the_manual_link_of_a_failure():
    rows = [_row("diun", "docker.io/crazymax/diun:4", ok=False,
                 detail="never came back (last status: exited)", link="\n🚀 http://x/deploy?uuid=svc-9")]
    import main
    title, body, info = _report(rows, versions={main.image_version_key("docker.io/crazymax/diun:4"): "4.28.0"},
                                published={"docker.io/crazymax/diun:4": "4.29.0"})
    assert " - diun: 4.28.0 ⇒ 4.29.0 ❌ never came back (last status: exited)" in body
    assert "/deploy?uuid=svc-9" in body
    assert "❌" in title and not info


def test_report_lists_what_was_not_redeployed_after_the_machines():
    _, body, _ = _report([_row("nextcloud", NEXTCLOUD)], notes=["• gitea: new version 1.28 reported, nothing applied"])
    assert body.index("srv1") < body.index("Not redeployed") < body.index("• gitea")


def test_report_remembers_the_deployed_version_but_not_after_a_failure():
    import main
    ok_rows = [_row("nextcloud", NEXTCLOUD)]
    _report(ok_rows, published={NEXTCLOUD: "34.0.1"})
    assert main._image_versions[main.image_version_key(NEXTCLOUD)] == "34.0.1"
    assert json.loads(main.VERSIONS_FILE.read_text()) == {main.image_version_key(NEXTCLOUD): "34.0.1"}

    _report([_row("nextcloud", NEXTCLOUD, ok=False, detail="boom")],
            versions={main.image_version_key(NEXTCLOUD): "34.0.1"}, published={NEXTCLOUD: "34.0.2"})
    assert main._image_versions[main.image_version_key(NEXTCLOUD)] == "34.0.1"


def test_remembered_versions_survive_a_restart():
    import main
    main.VERSIONS_FILE.write_text(json.dumps({"docker.io/library/nextcloud:34-apache": "34.0.1"}))
    main._image_versions.clear()
    main._load_image_versions()
    assert main._image_versions == {"docker.io/library/nextcloud:34-apache": "34.0.1"}


def test_unreadable_versions_file_is_ignored():
    import main
    main.VERSIONS_FILE.write_text("not json")
    main._load_image_versions()
    assert main._image_versions == {}



def test_current_image_version_reads_the_registry_label():
    import asyncio
    with patch('main.fetch_image_version', new=AsyncMock(return_value="4.2.1")) as fetch:
        assert asyncio.run(_real_current_image_version("ghcr.io/yeraze/meshmonitor:4")) == "4.2.1"
    fetch.assert_awaited_once_with("ghcr.io/yeraze/meshmonitor:4")


def test_report_escapes_markup_in_its_html_version():
    _, body, _ = _report([_row("<app>", NEXTCLOUD, server="a&b")])
    assert " - <app>: " in body, "plain text is left alone"
    html = _report.alt_bodies[apprise.NotifyFormat.HTML]
    assert "<b>a&amp;b</b>" in html and " - &lt;app&gt;: " in html


class _FakeApprise:
    """Stands for Apprise with one service per URL; `?format=` picks its own format."""
    calls: list = []

    def __init__(self):
        self.url = None

    def add(self, url):
        self.url = url

    def __iter__(self):
        fmt = {"html": apprise.NotifyFormat.HTML, "markdown": apprise.NotifyFormat.MARKDOWN}.get(
            self.url.split("format=")[-1] if "format=" in self.url else "", apprise.NotifyFormat.TEXT)
        return iter([MagicMock(notify_format=fmt)])

    def notify(self, title, body, body_format=None):
        _FakeApprise.calls.append((self.url, body, body_format))
        return True


def test_each_service_gets_the_body_matching_its_own_format():
    import main
    _FakeApprise.calls = []
    alt = {apprise.NotifyFormat.HTML: "<b>m</b>", apprise.NotifyFormat.MARKDOWN: "**m**"}
    with patch('main.apprise.Apprise', new=_FakeApprise):
        main.send_notification(["pover://a?format=html", "ntfy://b?format=markdown", "json://c"],
                               "t", "m", alt_bodies=alt)
    assert _FakeApprise.calls == [
        ("pover://a?format=html", "<b>m</b>", apprise.NotifyFormat.HTML),
        ("ntfy://b?format=markdown", "**m**", apprise.NotifyFormat.MARKDOWN),
        ("json://c", "m", None),
    ]


def test_notify_level_failures_also_drops_a_formatted_info_notification():
    import main
    _FakeApprise.calls = []
    with patch.dict(os.environ, {"NOTIFY_LEVEL": "failures"}, clear=True), \
         patch('main.apprise.Apprise', new=_FakeApprise):
        main.send_notification(["json://c"], "t", "m", info=True,
                               alt_bodies={apprise.NotifyFormat.HTML: "<b>m</b>"})
    assert _FakeApprise.calls == []


def test_each_tag_of_a_repository_remembers_its_own_version():
    import main
    assert main.image_version_key("docker.io/gitea/gitea:1.26") != main.image_version_key("docker.io/gitea/gitea:1.27")
    assert main.image_version_key("docker.io/gitea/gitea:1.27") == main.image_version_key("gitea/gitea:1.27")
    assert main.image_version_key("nextcloud") == main.image_version_key("docker.io/library/nextcloud:latest")

    rows = [_row("gitea-old", "docker.io/gitea/gitea:1.26"), _row("gitea-new", "docker.io/gitea/gitea:1.27")]
    versions = {main.image_version_key("docker.io/gitea/gitea:1.26"): "1.26.3",
                main.image_version_key("docker.io/gitea/gitea:1.27"): "1.27.1"}
    _, body, _ = _report(rows, versions=versions, published={
        "docker.io/gitea/gitea:1.26": "1.26.4", "docker.io/gitea/gitea:1.27": "1.27.2"})
    assert " - gitea-old: 1.26.3 ⇒ 1.26.4 ✅" in body
    assert " - gitea-new: 1.27.1 ⇒ 1.27.2 ✅" in body


# A registry may offer Basic next to Bearer (Gitea does): httpx joins the two
# WWW-Authenticate headers, and the Basic realm ("Gitea Container Registry") is
# not a URL. Only the Bearer challenge is used.
@pytest.mark.parametrize("challenge", [
    'Bearer realm="https://reg.test/v2/token",service="container_registry",scope="*", '
    'Basic realm="Gitea Container Registry"',
    'Basic realm="Gitea Container Registry", '
    'Bearer realm="https://reg.test/v2/token",service="container_registry",scope="*"',
])
@patch("main.httpx.AsyncClient")
def test_registry_token_ignores_a_basic_challenge(mock_client_cls, challenge):
    import asyncio
    import main
    client_ = MagicMock()
    client_.get = AsyncMock(return_value=_registry_response(200, {"token": "anon"}))

    token = asyncio.run(main._registry_token(client_, challenge))

    assert token == "anon"
    assert client_.get.call_args.args[0] == "https://reg.test/v2/token"
    assert client_.get.call_args.kwargs["params"] == {"service": "container_registry", "scope": "*"}


# --- no version label: the tag alone ("latest ⇒ latest") hides a change; the digest shows it

def test_short_digest_is_seven_hex_characters():
    import main
    assert main.short_digest("sha256:0123456789abcdef") == "0123456"
    assert main.short_digest("") is None and main.short_digest(None) is None


def test_report_shows_the_digest_when_the_image_has_no_version_label():
    import main
    image = "git.example.test/team/app:latest"
    main._event_digests[main.image_version_key(image)] = "sha256:bbbbbbb1111"
    versions = {main.image_version_key(image): "latest (aaaaaaa)"}
    _, body, _ = _report([_row("app-svc-9", image)], versions=versions)
    assert "- app: latest (aaaaaaa) ⇒ latest (bbbbbbb) ✅" in body


def test_report_prefers_the_version_label_over_the_digest():
    import main
    image = "git.example.test/team/app:latest"
    main._event_digests[main.image_version_key(image)] = "sha256:bbbbbbb1111"
    _, body, _ = _report([_row("app-svc-9", image)], published={image: "2.0.0"})
    assert "⇒ 2.0.0 ✅" in body


def test_report_without_label_or_digest_falls_back_to_the_tag():
    _, body, _ = _report([_row("app-svc-9", "git.example.test/team/app:latest")])
    assert "? ⇒ latest ✅" in body


def test_webhook_remembers_the_digest_of_an_update():
    import main
    payload = {"hostname": "h", "status": "update", "image": "git.example.test/team/app:latest",
               "digest": "sha256:cccccccdddd", "metadata": {"ctn_names": "app-svc-9"}}
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "s3cret"}, clear=True):
        client.post("/webhook", json=payload, headers={"X-Diun-Secret": "s3cret"})
    assert main._event_digests[main.image_version_key(payload["image"])] == "sha256:cccccccdddd"


# --- a rebuild cut by a restart resumes where it stopped

BASE_IMAGE = "docker.io/serversideup/php:8.4-fpm-nginx"


def _run_rebuild(uuids, deploys, outcomes, resume=None):
    import asyncio
    import main
    mocks = {
        "deploy_application": AsyncMock(side_effect=deploys),
        "wait_for_application_deployment": AsyncMock(side_effect=outcomes),
        "get_application_names": AsyncMock(return_value={}),
        "send_notification": MagicMock(),
        "load_apprise_urls": MagicMock(return_value=["json://x"]),
    }
    with patch.multiple("main", **mocks):
        try:
            results = asyncio.run(main.rebuild_applications(
                "http://coolify", "token", BASE_IMAGE, "v5.0.5-1", uuids, resume=resume))
        except BaseException as e:
            results = e
    return results, mocks


def test_rebuild_keeps_its_progress_when_the_dispatcher_is_stopped():
    import asyncio
    import main
    results, m = _run_rebuild(["stg", "acc", "prod"], ["dep-stg", asyncio.CancelledError()],
                              ["finished"])

    assert isinstance(results, asyncio.CancelledError)
    state = main.load_rebuild_state()
    assert state["uuids"] == ["stg", "acc", "prod"] and state["version"] == "v5.0.5-1"
    assert [r[:2] for r in state["results"]] == [["stg", "finished"]]
    assert "resume" in m["send_notification"].call_args.args[2]


def test_rebuild_forgets_its_progress_on_an_unexpected_error():
    import main
    results, m = _run_rebuild(["stg", "acc"], ["dep-stg", RuntimeError("boom")], ["finished"])

    assert isinstance(results, RuntimeError)
    assert main.load_rebuild_state() is None
    assert "resume" not in m["send_notification"].call_args.args[2]


@pytest.mark.parametrize("outcomes", [["finished", "finished"], ["failed"]])
def test_rebuild_forgets_its_progress_once_finished_or_failed(outcomes):
    import main
    _run_rebuild(["stg", "acc"], ["dep-stg", "dep-acc"], outcomes)

    assert main.load_rebuild_state() is None


def test_resumed_rebuild_waits_for_the_deployment_in_flight_then_goes_on():
    resume = {"image": BASE_IMAGE, "version": "v5.0.5-1", "uuids": ["stg", "acc", "prod"],
              "results": [["stg", "finished", "dep-stg"]],
              "current": {"uuid": "acc", "deployment_uuid": "dep-acc"}}
    results, m = _run_rebuild(["stg", "acc", "prod"], ["dep-prod"], ["finished", "finished"],
                              resume=resume)

    assert [r[:2] for r in results] == [("stg", "finished"), ("acc", "finished"),
                                        ("prod", "finished")]
    assert [c.args[2] for c in m["deploy_application"].await_args_list] == ["prod"]
    assert m["wait_for_application_deployment"].await_args_list[0].args[2] == "dep-acc"
    assert "✅" in m["send_notification"].call_args.args[1]


def test_startup_resumes_a_saved_rebuild():
    import asyncio
    import main
    main._save_rebuild_state({"image": BASE_IMAGE, "version": "v5.0.5-1", "uuids": ["stg"],
                              "results": [], "current": None})
    spawned = []
    env = {"COOLIFY_API_URL": "http://coolify", "COOLIFY_TOKEN": "token"}
    with patch.dict(os.environ, env, clear=True), \
         patch("main.rebuild_applications", new=MagicMock(return_value="coro")) as rebuild, \
         patch("main.spawn", new=lambda coro: spawned.append(coro)), \
         patch("main.series_check_loop", new=MagicMock(return_value=None)), \
         patch("main.asyncio.create_task", new=MagicMock()):
        asyncio.run(main.startup_event())

    assert spawned == ["coro"]
    assert rebuild.call_args.args[2:5] == (BASE_IMAGE, "v5.0.5-1", ["stg"])
    assert rebuild.call_args.kwargs["resume"]["uuids"] == ["stg"]


# ============================================================================
# A standalone Coolify database (issue #25): Diun names its container by the
# uuid of the database, and no service or application runs its image.
# ============================================================================

DB_UUID = "db00000000000000000000aa"
STANDALONE_DB = {
    "uuid": DB_UUID, "name": "mariadb-main", "image": "mariadb:11.8-noble",
    "status": "running:healthy", "database_type": "standalone-mariadb",
    "mariadb_root_password": "never-shown",
    "destination": {"server": {"name": "dbhost"}},
}
DB_EVENT = {"hostname": "diun-host", "status": "update",
            "image": "docker.io/library/mariadb:11.8-noble",
            "metadata": {"ctn_names": DB_UUID}}
DB_ENV = {"DATABASE_AUTO_DEPLOY": "true"}


def _db_burst(events, databases=(STANDALONE_DB,), services=(MATCHING_SERVICE,), **kwargs):
    with patch("main.get_coolify_databases", new=AsyncMock(return_value=list(databases))) as listing:
        return (*_burst(events, list(services), **kwargs), listing)


def test_database_auto_deploy_is_off_by_default():
    import main
    with patch.dict(os.environ, {}, clear=True):
        assert main.is_database_auto_deploy_enabled() is False
    with patch.dict(os.environ, {"DATABASE_AUTO_DEPLOY": "true"}, clear=True):
        assert main.is_database_auto_deploy_enabled() is True


def test_find_database_matches_the_container_named_by_its_uuid_and_the_same_tag():
    import main
    assert main.find_database([STANDALONE_DB], DB_EVENT["image"], DB_UUID) is STANDALONE_DB
    assert main.find_database([STANDALONE_DB], DB_EVENT["image"], f"other, {DB_UUID}") is STANDALONE_DB


def test_find_database_ignores_another_tag_another_image_or_another_container():
    import main
    assert main.find_database([STANDALONE_DB], "mariadb:12.0", DB_UUID) is None
    assert main.find_database([STANDALONE_DB], "mysql:11.8-noble", DB_UUID) is None
    assert main.find_database([STANDALONE_DB], DB_EVENT["image"], "mariadb") is None
    assert main.find_database([], DB_EVENT["image"], DB_UUID) is None


def test_an_update_of_a_standalone_database_restarts_it_once_and_reports_it():
    responses, order, _, notify, _ = _db_burst([DB_EVENT], env=DB_ENV)

    assert responses[0].json() == {"ok": True, "uuid": DB_UUID, "action": "auto-deploy-scheduled"}
    assert order == [(DB_UUID, ["mariadb-main"])]
    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "1 redeployed" in title
    assert "dbhost\n - mariadb-main: " in body, "under its Coolify server, by its name"
    assert "never-shown" not in body


def test_two_updates_of_one_database_in_a_window_restart_it_once():
    responses, order, _, _, _ = _db_burst([DB_EVENT, DB_EVENT], env=DB_ENV)

    assert [r.json()["action"] for r in responses] == ["auto-deploy-scheduled", "auto-deploy-merged"]
    assert order == [(DB_UUID, ["mariadb-main"])]


def test_a_database_is_only_announced_with_a_link_when_database_auto_deploy_is_off():
    responses, order, _, notify, _ = _db_burst([DB_EVENT])

    assert order == [], "nothing restarted"
    assert responses[0].json() == {"ok": True, "uuid": DB_UUID}
    notify.assert_called_once()
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "mariadb-main" in title and "new image available" in title
    assert "/deploy?uuid=" in body and "dbhost" in body
    assert not notify.call_args.kwargs.get("info"), \
        "with AUTO_DEPLOY on, a database left to the user must reach them (NOTIFY_LEVEL=failures)"


def test_a_database_announcement_is_plain_information_without_auto_deploy():
    env = {k: v for k, v in AUTO_DEPLOY_ENV.items() if k != "AUTO_DEPLOY"}
    with patch.dict(AUTO_DEPLOY_ENV, env, clear=True):
        _, order, _, notify, _ = _db_burst([DB_EVENT], env=DB_ENV)

    assert order == [], "DATABASE_AUTO_DEPLOY alone redeploys nothing"
    assert notify.call_args.kwargs.get("info") is True


def test_an_image_without_service_or_database_is_reported_as_before():
    responses, order, _, notify, listing = _db_burst([DB_EVENT], databases=(), env=DB_ENV)

    listing.assert_awaited_once()
    assert order == []
    assert responses[0].json() == {"ok": True, "uuid": None}
    assert "no deploy available" in notify.call_args.args[1]
    assert not notify.call_args.kwargs.get("info")


def test_databases_are_not_listed_when_a_service_matches_or_for_a_new_tag():
    _, order, _, _, listing = _db_burst([DIUN_PAYLOAD, {**DB_EVENT, "status": "new"}], env=DB_ENV)

    listing.assert_not_awaited()
    assert order == [("svc-1", ["nextcloud"])]


def test_a_database_that_does_not_come_back_is_a_notified_failure():
    _, order, _, notify, _ = _db_burst(
        [DB_EVENT], env=DB_ENV,
        outcomes_by_uuid={DB_UUID: (False, "never came back (last status: exited)")})

    assert len(order) == 1
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "❌" in title and "never came back" in body and "/deploy?uuid=" in body
    assert not notify.call_args.kwargs.get("info")


@patch("main.httpx.AsyncClient")
def test_a_database_is_restarted_and_watched_through_the_databases_api(mock_client_cls):
    import asyncio
    import main
    resp = MagicMock(status_code=200)
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"message": "Database restarting request queued.", "status": "running:healthy"}
    http_client = _mock_httpx_post(mock_client_cls, resp=resp)
    http_client.get = AsyncMock(return_value=resp)
    main._database_uuids.add(DB_UUID)

    assert asyncio.run(main.trigger_coolify("http://coolify", "tok", DB_UUID))["ok"] is True
    assert http_client.post.await_args.args[0] == f"http://coolify/api/v1/databases/{DB_UUID}/restart"
    assert asyncio.run(main.get_service_status("http://coolify", "tok", DB_UUID)) == "running:healthy"
    assert http_client.get.await_args.args[0] == f"http://coolify/api/v1/databases/{DB_UUID}"

    asyncio.run(main.trigger_coolify("http://coolify", "tok", "svc-1"))
    assert http_client.post.await_args.args[0] == "http://coolify/api/v1/services/svc-1/restart?latest=true"


def test_listing_databases_returns_them_and_never_logs_their_content(caplog):
    import asyncio
    import logging
    with caplog.at_level(logging.DEBUG), \
         patch("main.httpx.AsyncClient", new=_working_coolify_client([STANDALONE_DB])):
        assert asyncio.run(_real_get_coolify_databases("http://coolify", "tok")) == [STANDALONE_DB]
    assert "never-shown" not in caplog.text


@patch("main.send_notification")
def test_a_failed_database_listing_is_empty_and_does_not_declare_coolify_down(mock_notify):
    import asyncio
    import main
    _reset_coolify_state()
    with patch("main.httpx.AsyncClient", new=_failing_coolify_client()):
        assert asyncio.run(_real_get_coolify_databases("http://coolify", "tok")) == []
    assert main.coolify_is_down() is False
    mock_notify.assert_not_called()


@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_manual_deploy_restarts_a_standalone_database(mock_coolify, mock_trigger):
    import main
    _reset_redeploy_state()
    mock_coolify.return_value = [MATCHING_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": None}
    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True), \
         patch("main.get_coolify_databases", new=AsyncMock(return_value=[STANDALONE_DB])), \
         patch("main.spawn", new=lambda coro: coro.close()):
        resp = client.get("/deploy", params={"uuid": DB_UUID, "secret": "s3cret"})

    mock_trigger.assert_awaited_once()
    assert mock_trigger.await_args.args[2] == DB_UUID
    assert DB_UUID in main._database_uuids, "so that the restart goes to the databases API"
    assert "mariadb-main" in resp.text and "dbhost" in resp.text
    _reset_redeploy_state()


def test_replay_restarts_a_missed_database_update():
    missed = _missed((DB_EVENT["image"], DB_UUID, "update"))
    with patch("main.get_coolify_databases", new=AsyncMock(return_value=[STANDALONE_DB])):
        calls, _, notify = _replay(missed, [MATCHING_SERVICE], env=DB_ENV)

    assert calls == [(DB_UUID, ["mariadb-main"], [DB_EVENT["image"]])]
    assert "1 redeployed" in notify.call_args.args[1]
    assert "dbhost" in notify.call_args.args[2]


def test_replay_only_lists_a_missed_database_update_when_database_auto_deploy_is_off():
    missed = _missed((DB_EVENT["image"], DB_UUID, "update"))
    with patch("main.get_coolify_databases", new=AsyncMock(return_value=[STANDALONE_DB])):
        calls, _, notify = _replay(missed, [MATCHING_SERVICE])

    assert calls == []
    assert "mariadb-main" in notify.call_args.args[2] and "DATABASE_AUTO_DEPLOY" in notify.call_args.args[2]


# ============================================================================
# A side container of a compose application (issue #22): Coolify names it
# <service>-<application uuid>-<timestamp>, and no Coolify service runs its image.
# ============================================================================

APP_UUID = "ap00000000000000000000aa"
APP_NAMES = {APP_UUID: "shop"}
APP_COMPOSE = """services:
  web:
    image: ghcr.io/example/shop:1.0
  db:
    image: 'mysql:8.4'
  redis:
    image: redis:7-alpine
"""
APPLICATIONS = [{"uuid": APP_UUID, "name": "shop", "docker_compose_raw": APP_COMPOSE}]
SIDE_DB_EVENT = {"hostname": "diun-host", "status": "update",
                 "image": "docker.io/library/mysql:8.4",
                 "metadata": {"ctn_names": f"db-{APP_UUID}-20261027T170121"}}
SIDE_CACHE_EVENT = {"hostname": "diun-host", "status": "update",
                    "image": "docker.io/library/redis:7-alpine",
                    "metadata": {"ctn_names": f"redis-{APP_UUID}-20261027T170121"}}


def _app_burst(events, applications=APPLICATIONS, **kwargs):
    with patch("main.get_applications", new=AsyncMock(return_value=list(applications))) as listing:
        return (*_burst(events, [MATCHING_SERVICE], **kwargs), listing)


def test_find_application_by_container_reads_the_uuid_before_the_timestamp():
    import main
    assert main.find_application_by_container(
        APPLICATIONS, f"db-{APP_UUID}-20261027T170121", "docker.io/library/mysql:8.4") == APP_UUID
    assert main.find_application_by_container(
        APPLICATIONS, f"x, my-cache-{APP_UUID}-20261027T170121", "docker.io/library/redis:7-alpine") == APP_UUID


def test_find_application_by_container_ignores_other_names():
    import main
    image = "docker.io/library/mysql:8.4"
    assert main.find_application_by_container(
        APPLICATIONS, "db-zz00000000000000000000zz-20261027T170121", image) is None
    assert main.find_application_by_container(APPLICATIONS, f"db-{APP_UUID}", image) is None, "no timestamp"
    assert main.find_application_by_container(APPLICATIONS, "mysql", image) is None
    assert main.find_application_by_container([], f"db-{APP_UUID}-20261027T170121", image) is None


def test_find_application_by_container_remembers_the_application_uuid():
    import main
    main.find_application_by_container(
        APPLICATIONS, f"db-{APP_UUID}-20261027T170121", "docker.io/library/mysql:8.4")
    assert APP_UUID in main._application_uuids


def test_find_application_by_container_requires_the_tag_in_the_compose():
    import main
    name = f"db-{APP_UUID}-20261027T170121"
    # mysql:8.0 republished while the compose runs mysql:8.4 (Diun watch_repo)
    assert main.find_application_by_container(APPLICATIONS, name, "docker.io/library/mysql:8.0") is None
    assert APP_UUID not in main._application_uuids
    # another repository
    assert main.find_application_by_container(APPLICATIONS, name, "docker.io/library/mariadb:8.4") is None


def test_find_application_by_container_reads_a_base64_compose():
    import base64
    import main
    encoded = [{"uuid": APP_UUID, "docker_compose_raw": base64.b64encode(APP_COMPOSE.encode()).decode()}]
    name = f"db-{APP_UUID}-20261027T170121"
    assert main.find_application_by_container(encoded, name, "docker.io/library/mysql:8.4") == APP_UUID
    assert main.find_application_by_container(encoded, name, "docker.io/library/mysql:8.0") is None


def test_find_application_by_container_does_not_deploy_without_a_readable_compose(caplog):
    import main
    name = f"db-{APP_UUID}-20261027T170121"
    secret = "SECRET_PASSWORD_VALUE"
    for raw in (None, "", "services: [unclosed", f"not a compose {secret}"):
        apps = [{"uuid": APP_UUID, "docker_compose_raw": raw}]
        with caplog.at_level("INFO"):
            assert main.find_application_by_container(apps, name, "docker.io/library/mysql:8.4") is None
    assert APP_UUID not in main._application_uuids
    assert secret not in caplog.text
    assert "no readable compose" in caplog.text


def test_an_update_of_a_side_container_deploys_its_application():
    responses, order, _, notify, _ = _app_burst([SIDE_DB_EVENT])

    assert responses[0].json() == {"ok": True, "uuid": APP_UUID, "action": "auto-deploy-scheduled"}
    assert order == [(APP_UUID, [f"db-{APP_UUID}-20261027T170121"])]
    notify.assert_called_once()
    assert "1 redeployed" in notify.call_args.args[1]
    assert "no deploy available" not in notify.call_args.args[1]


def test_two_side_containers_of_one_application_deploy_it_once():
    responses, order, _, notify, _ = _app_burst([SIDE_DB_EVENT, SIDE_CACHE_EVENT])

    assert [r.json()["action"] for r in responses] == ["auto-deploy-scheduled", "auto-deploy-merged"]
    assert len(order) == 1 and order[0][0] == APP_UUID
    assert len(order[0][1]) == 2
    notify.assert_called_once()


def test_a_container_of_no_known_application_keeps_the_old_behaviour():
    responses, order, _, notify, listing = _app_burst(
        [SIDE_DB_EVENT], applications=[{**APPLICATIONS[0], "uuid": "zz00000000000000000000zz"}])

    listing.assert_awaited_once()
    assert order == []
    assert responses[0].json() == {"ok": True, "uuid": None}
    assert "no deploy available" in notify.call_args.args[1]


def test_a_new_tag_of_a_side_container_deploys_nothing():
    responses, order, _, notify, listing = _app_burst([{**SIDE_DB_EVENT, "status": "new"}])

    listing.assert_not_awaited()
    assert order == []
    assert responses[0].json()["uuid"] is None


def test_applications_are_not_listed_when_a_service_matches():
    _, order, _, _, listing = _app_burst([DIUN_PAYLOAD])

    listing.assert_not_awaited()
    assert order == [("svc-1", ["nextcloud"])]


def test_a_side_container_is_only_announced_with_a_link_without_auto_deploy():
    env = {k: v for k, v in AUTO_DEPLOY_ENV.items() if k != "AUTO_DEPLOY"}
    with patch.dict(AUTO_DEPLOY_ENV, env, clear=True):
        responses, order, _, notify, _ = _app_burst([SIDE_DB_EVENT])

    assert order == []
    assert responses[0].json() == {"ok": True, "uuid": APP_UUID}
    title, body = notify.call_args.args[1], notify.call_args.args[2]
    assert "new image available" in title and "/deploy?uuid=" in body
    assert notify.call_args.kwargs.get("info") is True


def test_an_application_that_fails_to_deploy_is_a_notified_failure():
    _, order, _, notify, _ = _app_burst(
        [SIDE_DB_EVENT], outcomes_by_uuid={APP_UUID: (False, "deployment failed")})

    assert len(order) == 1
    assert "❌" in notify.call_args.args[1] and "deployment failed" in notify.call_args.args[2]
    assert not notify.call_args.kwargs.get("info")


def _redeploy_application(status, deployment_uuid="dep-1"):
    import asyncio
    import main
    main._application_uuids.add(APP_UUID)
    pending = {"containers": ["db"], "images": ["mysql:8.4"], "uuid": APP_UUID,
               "baseline": "", "server": "host", "deploy_link": ""}
    outcomes = []
    with patch("main.deploy_application", new=AsyncMock(return_value=deployment_uuid)) as deploy, \
         patch("main.wait_for_application_deployment", new=AsyncMock(return_value=status)) as wait, \
         patch("main.get_service_status", new=AsyncMock()) as service_status:
        asyncio.run(main._redeploy("http://coolify", "tok", APP_UUID, pending, outcomes=outcomes))
    return outcomes, deploy, wait, service_status


def test_redeploy_of_an_application_deploys_it_and_follows_the_deployment():
    outcomes, deploy, wait, service_status = _redeploy_application("finished")

    deploy.assert_awaited_once()
    assert wait.await_args.args[2] == "dep-1"
    service_status.assert_not_awaited()
    assert outcomes[0][:3] == ("db", "mysql:8.4", True)


def test_redeploy_of_an_application_reports_a_failed_deployment():
    outcomes, *_ = _redeploy_application("failed")
    assert outcomes[0][2] is False and "failed" in outcomes[0][3]


def test_redeploy_of_an_application_refused_by_coolify_is_a_failure():
    outcomes, _, wait, _ = _redeploy_application("finished", deployment_uuid=None)
    wait.assert_not_awaited()
    assert outcomes[0][2] is False and "could not be triggered" in outcomes[0][3]


@patch("main.trigger_coolify", new_callable=AsyncMock)
@patch("main.get_coolify_applications", new_callable=AsyncMock)
def test_manual_deploy_deploys_an_application(mock_coolify, mock_trigger):
    import main
    _reset_redeploy_state()
    mock_coolify.return_value = [MATCHING_SERVICE]
    mock_trigger.return_value = {"ok": True, "deployment_uuid": "dep-1"}
    with patch.dict(os.environ, AUTO_DEPLOY_ENV, clear=True), \
         patch("main.get_application_names", new=AsyncMock(return_value=APP_NAMES)), \
         patch("main.spawn", new=lambda coro: coro.close()):
        resp = client.get("/deploy", params={"uuid": APP_UUID, "secret": "s3cret"})

    mock_trigger.assert_awaited_once()
    assert APP_UUID in main._application_uuids, "so that the trigger goes to the deploy API"
    assert "shop" in resp.text
    _reset_redeploy_state()


@patch("main.httpx.AsyncClient")
def test_trigger_of_an_application_queues_a_deployment(mock_client_cls):
    import asyncio
    import main
    resp = MagicMock(status_code=200)
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"deployments": [{"deployment_uuid": "dep-1"}]}
    http_client = _mock_httpx_post(mock_client_cls, resp=resp)
    main._application_uuids.add(APP_UUID)

    result = asyncio.run(main.trigger_coolify("http://coolify", "tok", APP_UUID))
    assert result == {"ok": True, "deployment_uuid": "dep-1"}
    assert http_client.post.await_args.args[0] == "http://coolify/api/v1/deploy"
    assert http_client.post.await_args.kwargs["params"] == {"uuid": APP_UUID}


def test_replay_deploys_the_application_of_a_missed_side_container_update():
    missed = _missed((SIDE_DB_EVENT["image"], SIDE_DB_EVENT["metadata"]["ctn_names"], "update"),
                     (SIDE_CACHE_EVENT["image"], SIDE_CACHE_EVENT["metadata"]["ctn_names"], "update"))
    with patch("main.get_applications", new=AsyncMock(return_value=APPLICATIONS)):
        calls, _, notify = _replay(missed, [MATCHING_SERVICE])

    assert len(calls) == 1 and calls[0][0] == APP_UUID and len(calls[0][1]) == 2
    assert "1 redeployed" in notify.call_args.args[1]


# --- review of issue #22: tag check, real trigger, lock release, report names ---

def test_an_update_of_another_tag_of_a_side_container_deploys_nothing():
    """mysql:8.0 republished (Diun watch_repo) while the compose runs mysql:8.4."""
    responses, order, _, notify, _ = _app_burst(
        [{**SIDE_DB_EVENT, "image": "docker.io/library/mysql:8.0"}])

    assert order == []
    assert responses[0].json() == {"ok": True, "uuid": None}
    assert "no deploy available" in notify.call_args.args[1]


def test_a_side_container_of_an_application_without_a_compose_is_not_deployed():
    responses, order, _, _, _ = _app_burst(
        [SIDE_DB_EVENT], applications=[{"uuid": APP_UUID, "name": "shop"}])

    assert order == []
    assert responses[0].json() == {"ok": True, "uuid": None}


def test_replay_skips_a_side_container_update_of_another_tag():
    missed = _missed(("docker.io/library/mysql:8.0", SIDE_DB_EVENT["metadata"]["ctn_names"], "update"))
    with patch("main.get_applications", new=AsyncMock(return_value=APPLICATIONS)):
        calls, _, notify = _replay(missed, [MATCHING_SERVICE])

    assert calls == []
    assert "no Coolify resource runs docker.io/library/mysql:8.0" in notify.call_args.args[2]


def test_replay_notes_a_side_container_of_no_known_application():
    missed = _missed((SIDE_DB_EVENT["image"], "db-zz00000000000000000000zz-20261027T170121", "update"))
    with patch("main.get_applications", new=AsyncMock(return_value=APPLICATIONS)):
        calls, _, notify = _replay(missed, [MATCHING_SERVICE])

    assert calls == []
    assert "no Coolify resource runs" in notify.call_args.args[2]


def test_a_real_side_container_webhook_triggers_the_deploy_api():
    """No fake _redeploy: what Coolify is really asked for."""
    import main
    resp = MagicMock(status_code=200)
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"deployments": [{"deployment_uuid": "dep-1"}]}
    with patch("main.httpx.AsyncClient") as mock_client_cls, \
         patch("main.get_coolify_applications", new=AsyncMock(return_value=[MATCHING_SERVICE])), \
         patch("main.get_applications", new=AsyncMock(return_value=APPLICATIONS)), \
         patch("main.wait_for_application_deployment", new=AsyncMock(return_value="finished")) as wait, \
         patch("main.hold_after_restart", new=AsyncMock()), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.send_notification") as notify:
        http_client = _mock_httpx_post(mock_client_cls, resp=resp)
        responses = _post_webhooks([SIDE_DB_EVENT])

    assert responses[0].json()["uuid"] == APP_UUID
    http_client.post.assert_awaited_once()
    assert http_client.post.await_args.args[0] == "http://coolify/api/v1/deploy"
    assert http_client.post.await_args.kwargs["params"] == {"uuid": APP_UUID}
    assert wait.await_args.args[2] == "dep-1"
    assert "1 redeployed" in notify.call_args.args[1]


def test_release_when_back_follows_the_deployment_of_an_application():
    import asyncio
    import main
    _reset_redeploy_state()
    main._application_uuids.add(APP_UUID)
    order = []

    async def wait_deployment(url, token, deployment_uuid, *args, **kwargs):
        order.append(("deployment", deployment_uuid))
        return "finished"

    async def wait_service(*args, **kwargs):
        order.append("service")

    async def hold(uuid):
        assert lock.locked()
        order.append("hold")

    async def scenario():
        await lock.acquire()
        await main._release_when_back("http://coolify", "tok", APP_UUID, "", "shop", lock,
                                      deployment_uuid="dep-7")

    lock = main.service_restart_lock(APP_UUID)
    with patch("main.wait_for_application_deployment", new=wait_deployment), \
         patch("main.wait_for_service", new=wait_service), \
         patch("main.hold_after_restart", new=hold):
        asyncio.run(scenario())

    assert order == [("deployment", "dep-7"), "hold"]
    assert not lock.locked()


@patch("main.httpx.AsyncClient")
def test_trigger_of_an_application_records_the_restart_request(mock_client_cls):
    import asyncio
    import main
    _reset_redeploy_state()
    resp = MagicMock(status_code=200)
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"deployments": [{"deployment_uuid": "dep-1"}]}
    _mock_httpx_post(mock_client_cls, resp=resp)
    main._application_uuids.add(APP_UUID)

    asyncio.run(main.trigger_coolify("http://coolify", "tok", APP_UUID))
    assert APP_UUID in main._last_restart_request, "the lock is held a minimum time after it"


def _redeploy_application_alone(status, deployment_uuid="dep-1"):
    import asyncio
    import main
    main._application_uuids.add(APP_UUID)
    pending = {"containers": [f"db-{APP_UUID}-20261027T170121"], "images": ["mysql:8.4"],
               "uuid": APP_UUID, "baseline": "", "server": "host", "deploy_link": "\n\nLINK"}
    with patch("main.deploy_application", new=AsyncMock(return_value=deployment_uuid)), \
         patch("main.wait_for_application_deployment", new=AsyncMock(return_value=status)), \
         patch("main.send_notification") as notify:
        asyncio.run(main._redeploy("http://coolify", "tok", APP_UUID, pending))
    return notify


def test_redeploy_of_an_application_alone_notifies_its_success_as_info():
    notify = _redeploy_application_alone("finished")

    notify.assert_called_once()
    assert "✅" in notify.call_args.args[1] and "deployed" in notify.call_args.args[1]
    assert notify.call_args.kwargs.get("info") is True


def test_redeploy_of_an_application_alone_notifies_its_failure_not_as_info():
    notify = _redeploy_application_alone("failed")

    notify.assert_called_once()
    assert "❌" in notify.call_args.args[1] and "deployment failed" in notify.call_args.args[1]
    assert not notify.call_args.kwargs.get("info")


def test_redeploy_of_an_application_alone_refused_by_coolify_is_a_failure():
    notify = _redeploy_application_alone("finished", deployment_uuid=None)

    notify.assert_called_once()
    assert "❌" in notify.call_args.args[1] and not notify.call_args.kwargs.get("info")


def test_the_report_shows_the_compose_service_of_a_side_container():
    import asyncio
    import main
    main._application_uuids.add(APP_UUID)
    container = f"db-{APP_UUID}-20261027T170121"
    pending = {"uuid": APP_UUID, "server": "host", "deploy_link": "",
               "items": [(container, "mysql:8.4")]}
    with patch("main.send_notification") as notify:
        asyncio.run(main.send_redeploy_report(
            [(pending, (container, "mysql:8.4", True, "deployed"))], [], heading="",
            always=False, ok_is_info=True))

    body = notify.call_args.args[2]
    assert " - db: " in body
    assert APP_UUID not in body and "2026" not in body
# ---------------------------------------------------------------------------
# Pending redeploys survive a restart of the dispatcher (issue #24)
# ---------------------------------------------------------------------------

SELF_UUID = "dispatcher-uuid"
STATE_ENV = {**NO_DEBOUNCE_ENV, "COOLIFY_RESOURCE_UUID": SELF_UUID}


def _run_spawned(spawned):
    import asyncio

    async def run_all():
        while spawned:
            await spawned.pop(0)

    asyncio.run(run_all())


def _schedule(uuid, container, image, deploy_link="", server="srv"):
    import main
    return main.schedule_service_redeploy("http://c", "t", uuid, "running:healthy",
                                          container, image, server, deploy_link)


def _forget_memory():
    """What a restart of the process does: the memory is gone, the files stay."""
    import main
    _reset_redeploy_state()
    main._unconfirmed.clear()
    main._coolify_missed.clear()
    main._database_uuids.clear()
    main._application_uuids.clear()
    main._coolify_down_since = None


def test_pending_state_file_holds_no_secret():
    import main
    _forget_memory()
    link = "\n\nhttp://dispatcher/deploy?uuid=svc-1&secret=s3cret-value"
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        _schedule("svc-1", "nextcloud", "nextcloud:34", deploy_link=link)
    text = main.PENDING_STATE_FILE.read_text()
    assert "s3cret" not in text and "secret" not in text
    state = json.loads(text)
    assert state["redeploys"][0]["uuid"] == "svc-1"
    assert state["redeploys"][0]["items"] == [["nextcloud", "nextcloud:34"]]


def test_dispatcher_is_restarted_after_the_other_services_and_the_report():
    _forget_memory()
    timeline = []

    async def trigger(url, token, uuid):
        timeline.append(("trigger", uuid))
        return {"ok": True, "deployment_uuid": None}

    def notify(urls, title, body, **kwargs):
        timeline.append(("report", title))

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=AsyncMock()), \
         patch("main.send_notification", new=notify):
        _schedule(SELF_UUID, "dispatcher", "ghcr.io/example/diun-dispatcher:latest")
        _schedule("svc-1", "nextcloud", "nextcloud:34")
        _run_spawned(spawned)

    assert [e[:2] if e[0] == "trigger" else e[0] for e in timeline] == [
        ("trigger", "svc-1"), "report", ("trigger", SELF_UUID)]


def test_without_own_uuid_the_order_is_unchanged():
    _forget_memory()
    triggered = []

    async def trigger(url, token, uuid):
        triggered.append(uuid)
        return {"ok": True, "deployment_uuid": None}

    spawned = []
    with patch.dict(os.environ, NO_DEBOUNCE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=AsyncMock()), \
         patch("main.send_notification"):
        _schedule(SELF_UUID, "dispatcher", "ghcr.io/example/diun-dispatcher:latest")
        _schedule("svc-1", "nextcloud", "nextcloud:34")
        _run_spawned(spawned)

    assert triggered == [SELF_UUID, "svc-1"]


def test_dispatcher_entry_is_erased_before_its_restart_is_requested():
    """No restart loop: Coolify may stop the container before our call returns (CancelledError),
    so the entry must be gone from the file before the call, the one exception to the
    'erased once accepted' rule."""
    import main
    _forget_memory()
    seen = {}

    async def trigger(url, token, uuid):
        seen["during"] = main.PENDING_STATE_FILE.exists() and \
            [r["uuid"] for r in json.loads(main.PENDING_STATE_FILE.read_text())["redeploys"]]
        return {"ok": True, "deployment_uuid": None}

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.send_notification"):
        _schedule(SELF_UUID, "dispatcher", "ghcr.io/example/diun-dispatcher:latest")
        _run_spawned(spawned)

    assert not seen["during"], "already gone while Coolify is being called"
    assert not main.PENDING_STATE_FILE.exists()


def test_dispatcher_entry_is_gone_even_if_the_process_is_stopped_during_its_restart():
    import asyncio
    import main
    _forget_memory()

    async def trigger(url, token, uuid):
        raise asyncio.CancelledError()

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.send_notification"):
        _schedule(SELF_UUID, "dispatcher", "ghcr.io/example/diun-dispatcher:latest")
        try:
            _run_spawned(spawned)
        except asyncio.CancelledError:
            pass
    assert not main.PENDING_STATE_FILE.exists()


def test_refused_restart_of_the_dispatcher_is_notified_as_a_failure():
    _forget_memory()
    notes = []

    async def trigger(url, token, uuid):
        return {"ok": False, "deployment_uuid": None}

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.send_notification", new=lambda urls, title, body, **k: notes.append((title, k))):
        _schedule(SELF_UUID, "dispatcher", "ghcr.io/example/diun-dispatcher:latest")
        _run_spawned(spawned)

    failures = [n for n in notes if "could not be triggered" in n[0]]
    assert len(failures) == 1 and "❌" in failures[0][0]
    assert not failures[0][1].get("info")


def test_a_lone_dispatcher_restart_is_announced_before_it_happens():
    _forget_memory()
    timeline = []

    async def trigger(url, token, uuid):
        timeline.append("trigger")
        return {"ok": True, "deployment_uuid": None}

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.send_notification", new=lambda *a, **k: timeline.append(("notify", k.get("info")))):
        _schedule(SELF_UUID, "dispatcher", "ghcr.io/example/diun-dispatcher:latest")
        _run_spawned(spawned)

    assert timeline == [("notify", True), "trigger"]


def test_a_stop_during_the_window_is_resumed_and_reported_at_next_start():
    import main
    _forget_memory()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        _schedule("svc-1", "nextcloud", "nextcloud:34")
    _forget_memory()  # the dispatcher is stopped and started again

    triggered, notes = [], []

    async def trigger(url, token, uuid):
        triggered.append(uuid)
        return {"ok": True, "deployment_uuid": None}

    async def watch(url, token, uuid, baseline, **kwargs):
        kwargs["outcomes"].append((kwargs["container_name"], kwargs["image"], True, "deployed"))

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=watch), \
         patch("main.send_notification", new=lambda urls, title, body, **k: notes.append((title, k))):
        main.resume_pending()
        _run_spawned(spawned)

    assert triggered == ["svc-1"]
    assert len(notes) == 1
    assert "Resumed" in notes[0][0] and "1 redeployed" in notes[0][0]
    assert notes[0][1]["info"] is True  # NOTIFY_LEVEL=failures drops a good report
    assert not main.PENDING_STATE_FILE.exists()  # nothing left to resume


def test_a_stop_mid_batch_resumes_at_the_service_not_yet_restarted():
    import asyncio
    import main
    _forget_memory()

    async def trigger(url, token, uuid):
        if uuid == "svc-2":
            raise asyncio.CancelledError()  # the process is stopped here
        return {"ok": True, "deployment_uuid": None}

    spawned = []
    with patch.dict(os.environ, NO_DEBOUNCE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=AsyncMock()), \
         patch("main.send_notification"):
        _schedule("svc-1", "a", "a:1")
        _schedule("svc-2", "b", "b:1")
        try:
            _run_spawned(spawned)
        except asyncio.CancelledError:
            pass

    assert [r["uuid"] for r in json.loads(main.PENDING_STATE_FILE.read_text())["redeploys"]] == ["svc-2"]


def test_missing_or_unreadable_state_does_not_block_startup(caplog):
    import main
    _forget_memory()
    with patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()  # no file
        assert main._batch_queue == []
        main.PENDING_STATE_FILE.write_text("{not json")
        with caplog.at_level("WARNING"):
            main.resume_pending()
    assert main._batch_queue == [] and main._pending_redeploys == {}
    assert "Could not read" in caplog.text
    main.PENDING_STATE_FILE.write_text('{"redeploys": "oops", "missed": 3}')
    with patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()
    assert main._batch_queue == []


def test_resumed_database_entry_still_goes_to_the_databases_api():
    import main
    _forget_memory()
    with patch.dict(os.environ, {**STATE_ENV, "DATABASE_AUTO_DEPLOY": "true"}, clear=True), patch("main.spawn", new=lambda c: c.close()):
        main._database_uuids.add("db-uuid")
        _schedule("db-uuid", "db-uuid", "mariadb:11")
    _forget_memory()
    with patch.dict(os.environ, {**STATE_ENV, "DATABASE_AUTO_DEPLOY": "true"}, clear=True), patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()
    assert "db-uuid" in main._database_uuids
    assert main._batch_queue == ["db-uuid"]


def test_resumed_application_entry_still_goes_to_the_deploy_api():
    import main
    _forget_memory()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        main._application_uuids.add(APP_UUID)
        _schedule(APP_UUID, f"db-{APP_UUID}-20261027T170121", "mysql:8.4")
    assert json.loads(main.PENDING_STATE_FILE.read_text())["redeploys"][0]["application"] is True
    _forget_memory()
    main._application_uuids.clear()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()
    assert APP_UUID in main._application_uuids, "else the restart API of services would be called"
    assert main._batch_queue == [APP_UUID]


def test_resumed_service_entry_is_not_taken_for_an_application():
    import main
    _forget_memory()
    main._application_uuids.clear()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        _schedule("svc-1", "nextcloud", "nextcloud:34")
    assert json.loads(main.PENDING_STATE_FILE.read_text())["redeploys"][0]["application"] is False
    _forget_memory()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()
    assert "svc-1" not in main._application_uuids and main._batch_queue == ["svc-1"]


def test_missed_updates_are_kept_and_replayed_after_a_restart():
    import main
    _forget_memory()
    main.coolify_down_response("nextcloud", "nextcloud:34", "update", "host")
    assert json.loads(main.PENDING_STATE_FILE.read_text())["missed"]["nextcloud:34"]["container"] == "nextcloud"
    _forget_memory()
    probes = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.probe_coolify_until_back", new=lambda: probes.append(1) or AsyncMock()()), \
         patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()
    assert main._coolify_missed["nextcloud:34"]["hostname"] == "host"
    assert main.coolify_is_down() and probes == [1]


def test_coolify_back_empties_the_persisted_missed_list():
    import main
    _reset_coolify_state()
    main.coolify_down_response("nextcloud", "nextcloud:34", "update", "host")
    with patch("main.spawn", new=lambda c: c.close()), patch("main.send_notification"):
        main._coolify_down_since = 1.0
        main._coolify_up([])
    assert not main.PENDING_STATE_FILE.exists()


def test_missed_updates_stay_on_disk_until_their_replay_has_taken_them_over():
    import main
    _reset_coolify_state()
    main.coolify_down_response("nextcloud", "nextcloud:34", "update", "host")
    # Coolify is back, but the dispatcher stops before the replay has started
    with patch.dict(os.environ, {"AUTO_DEPLOY": "true"}), patch("main.spawn", new=lambda c: c.close()):
        main._coolify_down_since = 1.0
        main._coolify_up([])
    assert json.loads(main.PENDING_STATE_FILE.read_text())["missed"]["nextcloud:34"]["container"] == "nextcloud"


# ---------------------------------------------------------------------------
# Issue #24, review fixes
# ---------------------------------------------------------------------------

def _state():
    import main
    return json.loads(main.PENDING_STATE_FILE.read_text())


def _resume_and_run(env=STATE_ENV, trigger=None, notes=None, status=None):
    """Start the dispatcher again and let what it spawned run."""
    import main
    triggered = []

    async def default_trigger(url, token, uuid):
        triggered.append(uuid)
        return {"ok": True, "deployment_uuid": None}

    async def watch(url, token, uuid, baseline, **kwargs):
        kwargs["outcomes"].append((kwargs["container_name"], kwargs["image"], True, "deployed"))

    spawned = []
    notes = notes if notes is not None else []
    with patch.dict(os.environ, env, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger or default_trigger), \
         patch("main.get_service_status", new=status or AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=watch), \
         patch("main.send_notification", new=lambda urls, title, body, **k: notes.append((title, body, k))):
        main.resume_pending()
        _run_spawned(spawned)
    return triggered, notes


def _stopped_with(*updates, env=STATE_ENV):
    """The dispatcher scheduled these (uuid, container, image) then was stopped."""
    _forget_memory()
    with patch.dict(os.environ, env, clear=True), patch("main.spawn", new=lambda c: c.close()):
        for u in updates:
            _schedule(*u)
    _forget_memory()


def test_a_refused_restart_stays_in_the_file_and_is_retried_at_next_start():
    import main
    _forget_memory()

    async def refuse(url, token, uuid):
        return {"ok": False, "deployment_uuid": None}

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=refuse), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.send_notification"):
        _schedule("svc-1", "nextcloud", "nextcloud:34")
        _run_spawned(spawned)
    assert [r["uuid"] for r in _state()["redeploys"]] == ["svc-1"]
    assert isinstance(_state()["redeploys"][0]["since"], float)


def test_resume_with_coolify_not_answering_reports_the_failure_and_keeps_the_entry():
    import main
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))

    async def refuse(url, token, uuid):
        return {"ok": False, "deployment_uuid": None}

    triggered, notes = _resume_and_run(trigger=refuse)
    assert len(notes) == 1 and "❌" in notes[0][0] and not notes[0][2].get("info")
    assert [r["uuid"] for r in _state()["redeploys"]] == ["svc-1"]


def test_an_entry_older_than_a_day_is_dropped_at_resume(caplog):
    import main
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"), ("svc-2", "gitea", "gitea:1"))
    state = _state()
    state["redeploys"][0]["since"] = 1.0  # long ago
    main.PENDING_STATE_FILE.write_text(json.dumps(state))
    with caplog.at_level("WARNING"):
        triggered, _ = _resume_and_run()
    assert triggered == ["svc-2"]
    assert "svc-1" in caplog.text and "abandon" in caplog.text.lower()
    assert main.PENDING_ENTRY_MAX_AGE_SECONDS == 24 * 60 * 60


def test_two_entries_for_one_uuid_in_memory_make_one_entry_in_the_file():
    import main
    _forget_memory()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        _schedule("svc-1", "nextcloud", "nextcloud:34")
        main._track_unconfirmed({"uuid": "svc-1", "containers": ["redis", "nextcloud"],
                                 "images": ["redis:7", "nextcloud:34"],
                                 "items": [("redis", "redis:7"), ("nextcloud", "nextcloud:34")],
                                 "baseline": "", "server": "srv", "deploy_link": "", "since": time.time()})
    entries = _state()["redeploys"]
    assert len(entries) == 1
    assert entries[0]["containers"] == ["nextcloud", "redis"]
    assert entries[0]["images"] == ["nextcloud:34", "redis:7"]
    assert entries[0]["items"] == [["nextcloud", "nextcloud:34"], ["redis", "redis:7"]]


def test_a_file_with_the_same_uuid_twice_is_resumed_as_one_restart_with_one_report():
    import main
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    state = _state()
    other = {**state["redeploys"][0], "containers": ["redis"], "images": ["redis:7"],
             "items": [["redis", "redis:7"]]}
    state["redeploys"].append(other)
    main.PENDING_STATE_FILE.write_text(json.dumps(state))
    triggered, notes = _resume_and_run()
    assert triggered == ["svc-1"]
    assert len(notes) == 1 and "1 redeployed" in notes[0][0]
    assert "nextcloud" in notes[0][1] and "redis" in notes[0][1]
    assert not main.PENDING_STATE_FILE.exists()


def test_the_batch_ignores_a_queued_uuid_without_pending_entry():
    import main
    _forget_memory()
    main._batch_queue.extend(["ghost", "svc-1", "svc-1"])
    main._pending_redeploys["svc-1"] = {
        "containers": ["a"], "images": ["a:1"], "items": [("a", "a:1")], "uuid": "svc-1",
        "baseline": "", "server": "srv", "deploy_link": "", "since": time.time()}
    triggered = []

    async def trigger(url, token, uuid):
        triggered.append(uuid)
        return {"ok": True, "deployment_uuid": None}

    async def watch(url, token, uuid, baseline, **kwargs):
        kwargs["outcomes"].append(("a", "a:1", True, "deployed"))

    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: c.close()), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=watch), \
         patch("main.send_notification"):
        import asyncio
        asyncio.run(main._run_batch("http://c", "t", resumed=True))
    assert triggered == ["svc-1"]


def test_memory_and_file_stay_consistent_when_the_batch_dies_of_an_exception():
    import main
    _forget_memory()
    spawned = []

    async def boom(*a, **k):
        raise RuntimeError("report failed")

    with patch.dict(os.environ, NO_DEBOUNCE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.run_redeploys", new=lambda *a, **k: boom()):
        _schedule("svc-1", "a", "a:1")
        _schedule("svc-2", "b", "b:1")
        try:
            _run_spawned(spawned)
        except RuntimeError:
            pass
    assert main._pending_redeploys == {} and main._batch_queue == [] and main._batch_running is False
    # nothing lost: both still wait in the file for the next start
    assert [r["uuid"] for r in _state()["redeploys"]] == ["svc-1", "svc-2"]


def test_a_new_update_after_a_refused_restart_does_not_leave_a_ghost():
    """Refused (stays in file), then a new update for the same service, accepted: one restart
    pulled everything, nothing is left to retry."""
    import main
    _forget_memory()
    answers = iter([False, True])

    async def trigger(url, token, uuid):
        return {"ok": next(answers), "deployment_uuid": None}

    async def watch(url, token, uuid, baseline, **kwargs):
        kwargs["outcomes"].append((kwargs["container_name"], kwargs["image"], True, "deployed"))

    spawned = []
    with patch.dict(os.environ, NO_DEBOUNCE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=watch), \
         patch("main.send_notification"):
        _schedule("svc-1", "a", "a:1")
        _run_spawned(spawned)
        assert [r["uuid"] for r in _state()["redeploys"]] == ["svc-1"]
        _schedule("svc-1", "a", "a:2")
        assert len(_state()["redeploys"]) == 1  # merged in the file
        _run_spawned(spawned)
    assert not main.PENDING_STATE_FILE.exists()


def test_resume_does_not_restart_without_auto_deploy_and_notifies_once_with_links():
    import main
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"), ("svc-2", "gitea", "gitea:1"))
    env = {**STATE_ENV, "DISPATCHER_URL": "http://dispatcher"}
    del env["AUTO_DEPLOY"]
    triggered, notes = _resume_and_run(env=env)
    assert triggered == []
    assert len(notes) == 1
    title, body, kwargs = notes[0]
    assert not kwargs.get("info")
    assert "nextcloud" in body and "gitea" in body and "/deploy?uuid=" in body
    assert not main.PENDING_STATE_FILE.exists()


def test_resume_leaves_a_database_alone_without_database_auto_deploy():
    import main
    _forget_memory()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        main._database_uuids.add("db-uuid")
        _schedule("db-uuid", "db-uuid", "mariadb:11")
        _schedule("svc-1", "nextcloud", "nextcloud:34")
    _forget_memory()
    triggered, notes = _resume_and_run(env={**STATE_ENV, "DISPATCHER_URL": "http://dispatcher"})
    assert triggered == ["svc-1"]
    announcements = [n for n in notes if "mariadb" in n[1]]
    assert len(announcements) == 1 and not announcements[0][2].get("info")
    assert not main.PENDING_STATE_FILE.exists()


def test_the_state_file_is_written_atomically():
    import main
    _forget_memory()
    replaced = []
    real_replace = os.replace

    def spy(src, dst):
        replaced.append((str(src), str(dst), os.path.exists(src)))
        return real_replace(src, dst)

    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()), \
         patch("main.os.replace", new=spy):
        _schedule("svc-1", "nextcloud", "nextcloud:34")
    assert len(replaced) == 1
    src, dst, existed = replaced[0]
    assert dst == str(main.PENDING_STATE_FILE) and src != dst and existed
    assert [p.name for p in main.PENDING_STATE_FILE.parent.iterdir()] == ["pending_redeploys.json"]


def test_replay_restarts_the_dispatcher_last_after_the_report():
    import main
    _forget_memory()
    timeline = []

    async def trigger(url, token, uuid):
        timeline.append(("trigger", uuid))
        return {"ok": True, "deployment_uuid": None}

    async def watch(url, token, uuid, baseline, **kwargs):
        kwargs["outcomes"].append((kwargs["container_name"], kwargs["image"], True, "deployed"))

    own = {**MATCHING_SERVICE, "uuid": SELF_UUID,
           "applications": [{"name": "dispatcher", "image": "ghcr.io/example/diun-dispatcher:latest"}]}
    missed = _missed(("ghcr.io/example/diun-dispatcher:latest", "dispatcher", "update"),
                     ("docker.io/gitea/gitea:1.27", "gitea", "update"))
    import asyncio
    with patch.dict(os.environ, {**STATE_ENV, "DEPLOY_PAUSE_SECONDS": "0"}, clear=True), \
         patch("main.spawn", new=lambda c: c.close()), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=watch), \
         patch("main.send_notification", new=lambda urls, title, body, **k: timeline.append(("report", title))):
        asyncio.run(main.replay_missed([own, SECOND_SERVICE], missed))
    assert [e if e[0] == "report" else e for e in timeline][0] == ("trigger", "svc-2")
    assert [e[0] for e in timeline] == ["trigger", "report", "trigger"]
    assert timeline[-1] == ("trigger", SELF_UUID)
    assert not main.PENDING_STATE_FILE.exists()


def test_replay_tracks_its_groups_in_the_file_while_it_runs():
    import asyncio
    import main
    _forget_memory()
    seen = {}

    async def fake_run(url, token, next_group):
        seen["file"] = _state()["redeploys"]
        return []

    missed = _missed(("docker.io/library/nextcloud:34-apache", "nextcloud", "update"))
    with patch.dict(os.environ, {"COOLIFY_API_URL": "http://c", "COOLIFY_TOKEN": "t", "AUTO_DEPLOY": "true"},
                    clear=True), \
         patch("main.run_redeploys", new=fake_run), patch("main.send_notification"):
        asyncio.run(main.replay_missed([MATCHING_SERVICE], missed))
    assert [r["uuid"] for r in seen["file"]] == [MATCHING_SERVICE["uuid"]]
    assert seen["file"][0]["containers"] == ["nextcloud"]


def test_startup_event_resumes_the_pending_redeploys():
    import asyncio
    import main
    with patch("main.resume_pending") as resume, \
         patch("main.series_check_loop", new=MagicMock(return_value=None)), \
         patch("main.asyncio.create_task", new=MagicMock()):
        asyncio.run(main.startup_event())
    resume.assert_called_once_with()


def test_merging_an_update_into_a_waiting_restart_is_saved():
    _forget_memory()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        assert _schedule("svc-1", "nextcloud", "nextcloud:34") == "auto-deploy-scheduled"
        assert _schedule("svc-1", "redis", "redis:7") == "auto-deploy-merged"
    entry = _state()["redeploys"][0]
    assert entry["containers"] == ["nextcloud", "redis"]
    assert entry["items"] == [["nextcloud", "nextcloud:34"], ["redis", "redis:7"]]


def test_malformed_entries_are_ignored_with_a_warning_and_the_valid_ones_resumed(caplog):
    import main
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    good = _state()["redeploys"][0]
    bad = ["not a dict", {"containers": ["x"]}, {"uuid": "svc-9"},
           {"uuid": "svc-8", "containers": 5, "images": [], "items": []}]
    main.PENDING_STATE_FILE.write_text(json.dumps({"redeploys": [*bad, good], "missed": {}}))
    with caplog.at_level("WARNING"):
        triggered, notes = _resume_and_run()
    assert triggered == ["svc-1"]
    assert "Ignoring" in caplog.text


def test_a_json_array_at_the_root_does_not_block_startup(caplog):
    import main
    _forget_memory()
    main.PENDING_STATE_FILE.write_text("[1, 2]")
    with caplog.at_level("WARNING"), patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()
    assert "unexpected content" in caplog.text and main._batch_queue == []


def test_resume_does_not_go_through_the_grouping_window():
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    with patch("main.asyncio.sleep", new=sleep):
        triggered, _ = _resume_and_run(env={**STATE_ENV, "DEPLOY_DEBOUNCE_SECONDS": "7"})
    assert triggered == ["svc-1"]
    assert 7 not in slept and 7.0 not in slept


# ---------------------------------------------------------------------------
# Issue #24, third review: no second restart at resume, `since`, unwritable state
# ---------------------------------------------------------------------------

def _requested_ago(seconds, uuid="svc-1"):
    """Edit the file: the restart of `uuid` was requested `seconds` ago (None: never)."""
    import main
    state = _state()
    for entry in state["redeploys"]:
        if entry["uuid"] == uuid:
            if seconds is None:
                entry.pop("requested", None)
            else:
                entry["requested"] = time.time() - seconds
    main.PENDING_STATE_FILE.write_text(json.dumps(state))


def _resume_recording_sleeps(status=None):
    """Resume, with every sleep recorded; also what the trigger saw when it ran."""
    import main
    log = []

    async def sleep(seconds):
        log.append(("sleep", seconds, main.service_restart_lock("svc-1").locked(),
                    "svc-1" in main._pending_redeploys))

    async def trigger(url, token, uuid):
        log.append(("trigger", uuid))
        return {"ok": True, "deployment_uuid": None}

    with patch("main.asyncio.sleep", new=sleep):
        _resume_and_run(trigger=trigger, status=status)
    return log, [e[1] for e in log if e[0] == "trigger"]


def _statuses(*sequence):
    """A status reader answering the sequence, then its last value for ever."""
    answers = list(sequence)
    return AsyncMock(side_effect=lambda *a, **k: answers.pop(0) if len(answers) > 1 else answers[0])


def test_resume_waits_for_a_service_still_restarting_after_the_hold():
    # A restart accepted just before the stop can still be running 5 min later (large pull)
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    _requested_ago(6 * 60)
    status = _statuses("restarting:unknown", None, "running:unhealthy", "running:healthy")
    log, triggered = _resume_recording_sleeps(status)
    assert triggered == ["svc-1"], "one restart only"
    before = log[:log.index(("trigger", "svc-1"))]
    assert [e[1] for e in before] == [15, 15, 15], "polled until back at its baseline"
    assert all(e[2] for e in before), "the service lock is held during the wait (/deploy refused)"


def test_resume_waits_for_a_service_not_back_even_if_never_requested():
    # Its lock lived in memory only: a manual /deploy may be running
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    _requested_ago(None)
    log, triggered = _resume_recording_sleeps(_statuses("exited", "running:healthy"))
    assert triggered == ["svc-1"]
    assert [e[1] for e in log[:log.index(("trigger", "svc-1"))]] == [15]


def test_resume_gives_up_waiting_for_a_service_that_does_not_come_back(caplog):
    import main
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    _requested_ago(None)
    with caplog.at_level("WARNING"):
        log, triggered = _resume_recording_sleeps(_statuses("exited"))
    assert triggered == ["svc-1"], "the update may be what repairs it"
    waited = sum(e[1] for e in log[:log.index(("trigger", "svc-1"))])
    assert waited == main.WATCH_TIMEOUT_SECONDS
    assert "not back" in caplog.text


def test_resume_does_not_read_the_status_of_an_application_before_its_deployment():
    import main
    _forget_memory()
    with patch.dict(os.environ, STATE_ENV, clear=True), patch("main.spawn", new=lambda c: c.close()):
        main._application_uuids.add(APP_UUID)
        _schedule(APP_UUID, f"db-{APP_UUID}-20261027T170121", "mysql:8.4")
    _forget_memory()
    status = _statuses("exited")
    with patch("main.wait_for_application_deployment", new=AsyncMock(return_value="finished")):
        triggered, notes = _resume_and_run(status=status)
    assert triggered == [APP_UUID] and status.await_count == 0


def test_a_batch_that_was_not_resumed_does_not_wait_for_the_service():
    import asyncio
    import main
    _forget_memory()
    slept, redeployed = [], []
    groups = [("svc-1", {"uuid": "svc-1", "containers": ["nextcloud"], "images": ["nextcloud:34"],
                         "baseline": "running:healthy"})]

    async def sleep(seconds):
        slept.append(seconds)

    async def redeploy(url, token, uuid, pending, outcomes=None):
        redeployed.append(uuid)

    with patch("main.asyncio.sleep", new=sleep), patch("main._redeploy", new=redeploy), \
         patch("main.spawn", new=lambda c: c.close()), \
         patch("main.get_service_status", new=_statuses("exited")):
        asyncio.run(main.run_redeploys("http://c", "t", lambda: groups.pop(0) if groups else None))
    assert redeployed == ["svc-1"] and slept == []


def test_a_malformed_missed_update_is_ignored_and_the_valid_ones_are_kept(caplog):
    import main
    _forget_memory()
    good = {"container": "nextcloud", "status": "update", "hostname": "host"}
    main.PENDING_STATE_FILE.write_text(json.dumps({"redeploys": [], "missed": {
        "nextcloud:34": good, "b:1": 5, "c:1": {"status": "update"},
        "d:1": {"container": ["x"], "status": "update"}, "e:1": {"container": "e", "status": 3}}}))
    with patch.dict(os.environ, STATE_ENV, clear=True), caplog.at_level("WARNING"), \
         patch("main.probe_coolify_until_back", new=lambda: AsyncMock()()), \
         patch("main.spawn", new=lambda c: c.close()):
        main.resume_pending()
    assert main._coolify_missed == {"nextcloud:34": good}
    assert caplog.text.count("Ignoring a malformed missed update") == 4
    assert _state()["missed"] == {"nextcloud:34": good}, "the file no longer holds the malformed ones"


def test_only_malformed_missed_updates_do_not_start_the_probe(caplog):
    import main
    _forget_memory()
    main.PENDING_STATE_FILE.write_text(json.dumps({"redeploys": [], "missed": {"b:1": 5}}))
    probes = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.probe_coolify_until_back", new=lambda: probes.append(1)), \
         patch("main.spawn", new=lambda c: None):
        main.resume_pending()
    assert probes == [] and not main.coolify_is_down() and not main.PENDING_STATE_FILE.exists()


def test_resume_waits_for_the_rest_of_the_hold_after_a_recent_request():
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    _requested_ago(30)
    log, triggered = _resume_recording_sleeps()
    assert triggered == ["svc-1"], "one restart only"
    assert log[0][0] == "sleep" and log[0][1] == pytest.approx(270, abs=3)
    assert log.index(("trigger", "svc-1")) > 0, "no call to Coolify before the wait"
    assert log[0][2] is True, "the service lock is held during the wait (/deploy refused)"


def test_resume_does_not_wait_when_the_request_is_older_than_the_hold():
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    _requested_ago(6 * 60)
    log, triggered = _resume_recording_sleeps()
    assert triggered == ["svc-1"]
    assert [e for e in log if e[0] == "sleep"] == []


def test_resume_does_not_wait_for_an_entry_never_requested():
    _stopped_with(("svc-1", "nextcloud", "nextcloud:34"))
    _requested_ago(None)
    log, triggered = _resume_recording_sleeps()
    assert triggered == ["svc-1"]
    assert [e for e in log if e[0] == "sleep"] == []


def test_the_request_time_is_on_disk_while_coolify_is_being_called():
    import asyncio
    import main
    _forget_memory()
    seen = []

    async def trigger(url, token, uuid):
        seen.append(_state()["redeploys"][0].get("requested"))
        raise asyncio.CancelledError()  # stopped during the call

    spawned = []
    with patch.dict(os.environ, NO_DEBOUNCE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.send_notification"):
        before = time.time()
        _schedule("svc-1", "nextcloud", "nextcloud:34")
        try:
            _run_spawned(spawned)
        except asyncio.CancelledError:
            pass
    assert seen and seen[0] >= before, "written before the call"
    assert _state()["redeploys"][0]["requested"] == seen[0], "still there after the stop"


def test_merging_keeps_the_most_recent_since_and_request_time():
    import main
    base = {"uuid": "svc-1", "containers": ["a"], "images": ["a:1"], "items": [("a", "a:1")],
            "baseline": "", "server": "srv"}
    merged = main._merge_entries([{**base, "since": 100.0, "requested": 500.0},
                                  {**base, "since": 900.0, "requested": 300.0}])
    assert merged[0]["since"] == 900.0 and merged[0]["requested"] == 500.0
    merged = main._merge_entries([{**base, "since": 900.0}, {**base, "since": 100.0, "requested": 7.0}])
    assert merged[0]["since"] == 900.0 and merged[0]["requested"] == 7.0


def test_the_dispatcher_does_not_restart_itself_when_its_state_cannot_be_written():
    _forget_memory()
    triggered, notes = [], []

    async def trigger(url, token, uuid):
        triggered.append(uuid)
        return {"ok": True, "deployment_uuid": None}

    spawned = []
    with patch.dict(os.environ, STATE_ENV, clear=True), \
         patch("main.spawn", new=lambda c: spawned.append(c)), \
         patch("main.trigger_coolify", new=trigger), \
         patch("main.get_service_status", new=AsyncMock(return_value="running:healthy")), \
         patch("main.watch_deployment", new=AsyncMock()), \
         patch("main.send_notification", new=lambda urls, title, body, **k: notes.append((title, body, k))):
        _schedule(SELF_UUID, "dispatcher", "ghcr.io/example/diun-dispatcher:latest",
                  deploy_link="\n\nhttp://d/deploy?uuid=x")
        with patch("main._save_pending_state", return_value=False):
            _run_spawned(spawned)
    assert triggered == [], "the dispatcher stays up"
    failures = [n for n in notes if n[2].get("info") is not True]
    assert failures and "http://d/deploy?uuid=x" in failures[-1][1]


# ============================================================================
# Maintenance window (issue #29): notifications raised while it is open are held,
# one summary is sent when it closes.
# ============================================================================

from datetime import datetime as _datetime

WINDOW_ENV = {"MAINTENANCE_WINDOW": "04:00-05:30", "APPRISE_URLS": "json://localhost",
              "WEBHOOK_SECRET": "s3cret-value", "DISPATCHER_URL": "http://dispatcher",
              "COOLIFY_TOKEN": "t0ken-value"}


def _at(hour, minute=0):
    return _datetime(2026, 12, 10, hour, minute)


class _Window:
    """The dispatcher with a maintenance window, a clock the test moves and the
    notifications really delivered."""

    def __init__(self, env=None, hour=4, minute=10):
        self.env = {**WINDOW_ENV, **(env or {})}
        self.now = _at(hour, minute)
        self.sent = []

    def __enter__(self):
        import main
        main._held.clear()
        main._coolify_down_since = None
        self._patches = [
            patch.dict(os.environ, self.env, clear=True),
            patch("main.local_now", new=lambda: self.now),
            patch("main.time.time", new=lambda: self.now.timestamp()),
            patch("main._deliver_notification",
                  new=lambda urls, title, body, alt_bodies=None: self.sent.append((title, body))),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        import main
        for p in reversed(self._patches):
            p.stop()
        main._held.clear()
        main._coolify_down_since = None

    def clock(self, hour, minute=0):
        self.now = _at(hour, minute)

    def notify(self, title, body="body", **kwargs):
        import main
        main.send_notification(["json://localhost"], title, body, **kwargs)

    def restart(self):
        """What a restart of the process does: the memory is gone, the file stays."""
        import main
        main._held.clear()
        main.resume_held_notifications()


@pytest.mark.parametrize("raw, expected", [
    ("04:00-05:30", (240, 330)), ("4:00 - 5:30", (240, 330)), ("23:30-00:30", (1410, 30)),
    ("", None), ("  ", None)])
def test_maintenance_window_is_read_from_the_environment(raw, expected):
    import main
    with patch.dict(os.environ, {"MAINTENANCE_WINDOW": raw}, clear=True):
        assert main.maintenance_window() == expected
    with patch.dict(os.environ, {}, clear=True):
        assert main.maintenance_window() is None


@pytest.mark.parametrize("raw", ["04:00", "4-5", "25:00-26:00", "04:60-05:00", "04:00-04:00", "night"])
def test_a_malformed_maintenance_window_disables_the_feature_with_a_warning(raw, caplog):
    import main
    with patch.dict(os.environ, {"MAINTENANCE_WINDOW": raw}, clear=True), caplog.at_level("WARNING"):
        assert main.maintenance_window() is None
        assert main.in_maintenance_window(_at(4, 10)) is False
    assert "MAINTENANCE_WINDOW" in caplog.text


def test_the_window_is_open_from_its_start_to_just_before_its_end():
    import main
    with patch.dict(os.environ, {"MAINTENANCE_WINDOW": "04:00-05:30"}, clear=True):
        assert [main.in_maintenance_window(_at(h, m)) for h, m in
                [(3, 59), (4, 0), (5, 29), (5, 30), (16, 0)]] == [False, True, True, False, False]
    with patch.dict(os.environ, {"MAINTENANCE_WINDOW": "23:30-00:30"}, clear=True):
        assert [main.in_maintenance_window(_at(h, m)) for h, m in
                [(23, 29), (23, 30), (0, 0), (0, 29), (0, 30)]] == [False, True, True, True, False]


def test_seconds_until_the_end_of_the_window():
    import main
    assert main.seconds_until_window_end(_at(4, 10), 330) == 80 * 60
    assert main.seconds_until_window_end(_at(5, 30), 330) == 24 * 3600, "the next one, tomorrow"
    assert main.seconds_until_window_end(_at(23, 45), 30) == 45 * 60


def test_without_a_window_a_notification_is_sent_at_once():
    import main
    with _Window(env={"MAINTENANCE_WINDOW": ""}) as w:
        w.notify("❌ nextcloud — deployment failed")
        assert [t for t, _ in w.sent] == ["❌ nextcloud — deployment failed"]
        assert main._held == [] and not main.HELD_FILE.exists()


def test_a_notification_raised_in_the_window_is_held():
    import main
    with _Window() as w:
        w.notify("❌ nextcloud — deployment failed")
        w.notify("✅ mealie — deployed", info=True)
        assert w.sent == []
        assert [e["title"] for e in main._held] == ["❌ nextcloud — deployment failed", "✅ mealie — deployed"]
        assert len(json.loads(main.HELD_FILE.read_text())["events"]) == 2


def test_a_notification_raised_after_the_window_is_sent_at_once():
    import main
    with _Window(hour=5, minute=31) as w:
        w.notify("❌ nextcloud — deployment failed")
        assert [t for t, _ in w.sent] == ["❌ nextcloud — deployment failed"] and main._held == []


def test_one_summary_lists_everything_held_when_the_window_closes():
    import main
    with _Window() as w:
        w.notify("✅ mealie — deployed", "mealie body", info=True)
        w.clock(4, 45)
        w.notify("🆕 n8n 1.2 → 1.3 available", "n8n body", info=True)
        w.clock(5, 30)
        main.flush_held_notifications()
        assert len(w.sent) == 1
        title, body = w.sent[0]
        assert title.startswith("✅ Maintenance window 04:00-05:30") and "2 notification" in title
        assert body.index("04:10 ✅ mealie — deployed") < body.index("04:45 🆕 n8n 1.2 → 1.3 available")
        assert "mealie body" in body and "n8n body" in body
        assert main._held == [] and not main.HELD_FILE.exists()
        main.flush_held_notifications()
        assert len(w.sent) == 1, "nothing held: nothing sent"


def _summary_kwargs(w):
    """Close the window, return the title, body and keyword arguments of the summary."""
    import main
    calls = []
    real = main.send_notification

    def spy(urls, title, body, **kwargs):
        calls.append((title, body, kwargs))
        real(urls, title, body, **kwargs)

    w.clock(5, 30)
    with patch("main.send_notification", new=spy):
        main.flush_held_notifications()
    assert len(calls) == 1
    return calls[0]


def test_coolify_down_then_back_in_the_window_is_a_resolved_line_of_an_info_summary():
    import main
    with _Window() as w, patch("main.spawn", new=lambda c: c.close()):
        main._coolify_down("530 from the tunnel")
        assert main.coolify_is_down() and w.sent == []
        w.clock(4, 40)
        main._coolify_up()
        title, body, kwargs = _summary_kwargs(w)
        assert kwargs["info"] is True and title.startswith("✅")
        assert "Resolved during the window" in body and "Still failing" not in body
        assert body.index("04:10 ❌ Coolify unreachable") < body.index("04:40 ✅ Coolify is back")


def test_a_resolved_only_summary_is_dropped_by_notify_level_failures():
    import main
    with _Window(env={"NOTIFY_LEVEL": "failures"}) as w, patch("main.spawn", new=lambda c: c.close()):
        main._coolify_down("530 from the tunnel")
        w.clock(4, 40)
        main._coolify_up()
        w.clock(5, 30)
        main.flush_held_notifications()
        assert w.sent == [] and main._held == []


def test_coolify_back_with_missed_updates_left_to_the_user_is_still_failing():
    import main
    with _Window(env={"AUTO_DEPLOY": "false"}) as w, patch("main.spawn", new=lambda c: c.close()):
        main._coolify_down("530 from the tunnel")
        main._coolify_missed["nextcloud:34"] = "nextcloud"
        w.clock(4, 40)
        main._coolify_up()
        main._coolify_missed.clear()
        title, body, kwargs = _summary_kwargs(w)
        assert kwargs.get("info", False) is False and "1 problem" in title
        assert body.index("Still failing") < body.index("04:40 ✅ Coolify is back — 1 update(s) missed")
        assert body.index("Resolved during the window") < body.index("04:10 ❌ Coolify unreachable")


def test_coolify_still_down_when_the_window_closes_is_a_failure_summary():
    import main
    with _Window(env={"NOTIFY_LEVEL": "failures"}) as w, patch("main.spawn", new=lambda c: c.close()):
        main._coolify_down("530 from the tunnel")
        w.notify("✅ mealie — deployed", info=True, subjects={"mealie": True})
        title, body, kwargs = _summary_kwargs(w)
        assert kwargs.get("info", False) is False and title.startswith("❌") and "1 problem" in title
        assert len(w.sent) == 1, "sent even with NOTIFY_LEVEL=failures"
        assert "Still failing" in body and "04:10 ❌ Coolify unreachable" in body
        assert "mealie" not in body, "NOTIFY_LEVEL=failures: successes stay out"


def test_a_failed_redeploy_without_a_later_success_is_still_failing():
    with _Window() as w:
        w.notify("❌ 1 of 2 redeploys failed", "report", subjects={"nextcloud": False, "mealie": True})
        w.clock(4, 50)
        w.notify("✅ mealie — deployed", info=True, subjects={"mealie": True})
        title, body, kwargs = _summary_kwargs(w)
        assert kwargs.get("info", False) is False and "1 problem" in title
        assert body.index("Still failing") < body.index("04:10 ❌ 1 of 2 redeploys failed")
        assert body.index("04:10 ❌ 1 of 2 redeploys failed") < body.index("Other notifications")


def test_a_failed_redeploy_followed_by_a_success_of_the_same_resource_is_resolved():
    with _Window() as w:
        w.notify("❌ nextcloud — auto-deploy could not be triggered", subjects={"nextcloud": False})
        w.clock(4, 50)
        w.notify("✅ 1 redeployed", "report", info=True, subjects={"nextcloud": True})
        title, body, kwargs = _summary_kwargs(w)
        assert kwargs["info"] is True and "Still failing" not in body
        assert "Resolved during the window" in body


def test_a_success_before_the_failure_does_not_resolve_it():
    with _Window() as w:
        w.notify("✅ nextcloud — deployed", info=True, subjects={"nextcloud": True})
        w.clock(4, 50)
        w.notify("❌ nextcloud — deployment status unknown", subjects={"nextcloud": False})
        title, body, kwargs = _summary_kwargs(w)
        assert kwargs.get("info", False) is False and "Still failing" in body


def test_a_failure_about_nothing_in_particular_is_still_failing():
    with _Window() as w:
        w.notify("⚠️ 2 pending update(s) not applied after a restart")
        w.notify("✅ nextcloud — deployed", info=True, subjects={"nextcloud": True})
        title, body, kwargs = _summary_kwargs(w)
        assert kwargs.get("info", False) is False and "1 problem" in title


def test_a_restart_inside_the_window_loses_nothing():
    import main
    with _Window() as w:
        w.notify("❌ nextcloud — deployment failed", subjects={"nextcloud": False})
        w.clock(4, 30)
        w.restart()
        assert w.sent == [], "still in the window: nothing sent at the start"
        w.notify("✅ mealie — deployed", info=True)
        w.clock(5, 30)
        main.flush_held_notifications()
        assert len(w.sent) == 1
        assert "04:10 ❌ nextcloud — deployment failed" in w.sent[0][1] and "04:30 ✅ mealie" in w.sent[0][1]


def test_the_summary_is_sent_at_the_next_start_when_the_dispatcher_was_down_at_the_end():
    import main
    with _Window() as w:
        w.notify("❌ nextcloud — deployment failed", subjects={"nextcloud": False})
        w.clock(6, 0)
        w.restart()
        assert len(w.sent) == 1 and "04:10 ❌ nextcloud — deployment failed" in w.sent[0][1]
        assert not main.HELD_FILE.exists()


def test_the_summary_is_sent_at_the_next_start_when_the_window_is_no_longer_configured():
    with _Window() as w:
        w.notify("❌ nextcloud — deployment failed")
        w.clock(4, 20)
        with patch.dict(os.environ, {"MAINTENANCE_WINDOW": ""}):
            w.restart()
        assert len(w.sent) == 1 and w.sent[0][0].startswith("❌ Maintenance window —")


def test_the_held_file_holds_no_secret_and_the_summary_gets_its_links_back():
    import main
    with _Window() as w:
        link = main.build_deploy_link("abcdefgh12345678")
        assert "secret=s3cret-value" in link and "http://dispatcher/deploy" in link
        w.notify("❌ nextcloud — deployment failed", "Status: exited" + link)
        w.notify("❌ odd", "token t0ken-value leaked")
        text = main.HELD_FILE.read_text()
        assert "s3cret" not in text and "http://dispatcher" not in text and "t0ken" not in text
        w.restart()
        w.clock(5, 30)
        main.flush_held_notifications()
        assert "http://dispatcher/deploy?uuid=abcdefgh&secret=s3cret-value" in w.sent[0][1], \
            "the deploy link is rebuilt in the summary"
        assert "t0ken" not in w.sent[0][1]


def test_malformed_held_notifications_are_ignored_with_a_warning(caplog):
    import main
    with _Window() as w:
        good = {"at": _at(4, 10).timestamp(), "title": "❌ nextcloud — deployment failed", "body": "b",
                "info": False, "subjects": {"nextcloud": False}}
        main.HELD_FILE.write_text(json.dumps({"events": [
            "x", {"title": "no time"}, {**good, "title": 5}, {**good, "subjects": ["a"]},
            {**good, "at": "soon"}, good]}))
        with caplog.at_level("WARNING"):
            w.restart()
        assert [e["title"] for e in main._held] == ["❌ nextcloud — deployment failed"]
        assert caplog.text.count("Ignoring a malformed held notification") == 5
        for content in ("{not json", "[1, 2]", '{"events": 3}'):
            main.HELD_FILE.write_text(content)
            w.restart()
            assert main._held == []


def test_a_rejected_webhook_is_notified_at_once_even_in_the_window():
    import main
    with _Window() as w:
        w.notify("❌ Webhook rejected — invalid secret", urgent=True)
        assert [t for t, _ in w.sent] == ["❌ Webhook rejected — invalid secret"] and main._held == []


def test_the_webhook_rejection_is_marked_urgent():
    import main
    main._rejected_webhook_last_notified.clear()
    client = TestClient(app)
    with patch.dict(os.environ, {"WEBHOOK_SECRET": "right"}, clear=True), \
         patch("main.send_notification") as notify:
        assert client.post("/webhook", json={}, headers={"X-Diun-Secret": "wrong"}).status_code == 401
    assert notify.call_args.kwargs.get("urgent") is True


def test_the_loop_sends_the_summary_when_the_window_closes():
    import asyncio
    import main

    class Stop(Exception):
        pass

    with _Window() as w:
        w.notify("❌ nextcloud — deployment failed")
        slept = []

        async def sleep(seconds):
            slept.append(seconds)
            if len(slept) == 2:
                raise Stop
            w.clock(5, 30)

        with patch("main.asyncio.sleep", new=sleep), pytest.raises(Stop):
            asyncio.run(main.maintenance_window_loop())
        assert slept == [80 * 60, 24 * 3600] and len(w.sent) == 1


def test_the_loop_does_not_run_without_a_window():
    import asyncio
    import main
    with patch.dict(os.environ, {}, clear=True), patch("main.asyncio.sleep", new=AsyncMock()) as sleep:
        asyncio.run(main.maintenance_window_loop())
    sleep.assert_not_awaited()


def test_the_notifications_say_what_they_are_about():
    import asyncio
    import main
    calls = []
    with patch.dict(os.environ, WINDOW_ENV, clear=True), \
         patch("main.send_notification", new=lambda urls, title, body, **k: calls.append((title, k))), \
         patch("main.spawn", new=lambda c: c.close()):
        main._coolify_down_since = None
        main._coolify_down("530")
        main._coolify_up()
        rows = [({"uuid": "svc-1", "server": "host"}, ("nextcloud", "nextcloud:34", True, "deployed")),
                ({"uuid": "svc-2", "server": "host"}, ("mealie", "mealie:2", False, "never came back"))]
        asyncio.run(main.send_redeploy_report(rows, [], "", always=False, ok_is_info=True))
    assert calls[0][1]["subjects"] == {main.COOLIFY_SUBJECT: False}
    assert calls[1][1]["subjects"] == {main.COOLIFY_SUBJECT: True}
    assert calls[2][1]["subjects"] == {"nextcloud": True, "mealie": False}


def test_startup_resumes_the_held_notifications_and_starts_the_loop():
    import asyncio
    import main
    started = []

    async def loop():
        started.append("loop")

    async def run():
        await main.startup_event()
        await asyncio.sleep(0)
        main._series_task.cancel()

    with patch.dict(os.environ, {"WEBHOOK_SECRET": "x", "MAINTENANCE_WINDOW": "04:00-05:30"}, clear=True), \
         patch("main.resume_held_notifications", new=lambda: started.append("resume")), \
         patch("main.maintenance_window_loop", new=loop), \
         patch("main.resume_rebuild"), patch("main.resume_pending"), \
         patch("main._load_cache_from_disk"), patch("main.series_check_loop", new=AsyncMock()):
        asyncio.run(run())
    assert started == ["resume", "loop"]
