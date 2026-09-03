from __future__ import annotations

from pathlib import Path

import yaml

from settings import Settings


ROOT = Path(__file__).resolve().parents[1]


def test_auth_settings_are_environment_backed_and_bounded():
    config = Settings.from_env({
        "GOOGLE_CLIENT_ID": "client.apps.googleusercontent.com",
        "AUTH_SESSION_SECRET": "s" * 64,
        "AUTH_SESSION_TTL_SECONDS": "9999999",
        "AUTH_COOKIE_NAME": "release_session",
        "AUTH_COOKIE_SECURE": "true",
        "AUTH_REQUIRED": "yes",
        "AUTH_ALLOW_DEMO_LOGIN": "false",
        "AUTH_ALLOWED_GOOGLE_DOMAINS": "Example.com, Subsidiary.Example.com",
    })

    assert config.google_client_id == "client.apps.googleusercontent.com"
    assert config.auth_session_secret == "s" * 64
    assert config.auth_session_ttl_seconds == 604_800
    assert config.auth_cookie_name == "release_session"
    assert config.auth_cookie_secure is True
    assert config.auth_required is True
    assert config.auth_allow_demo_login is False
    assert config.auth_allowed_google_domains == (
        "example.com",
        "subsidiary.example.com",
    )


def test_compose_shares_session_policy_and_keeps_local_demo_compatible():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    brain = services["brain_api"]["environment"]
    career = services["career_dna_service"]["environment"]

    for key in (
        "AUTH_SESSION_SECRET",
        "AUTH_SESSION_TTL_SECONDS",
        "AUTH_COOKIE_NAME",
        "AUTH_COOKIE_SECURE",
        "AUTH_REQUIRED",
    ):
        assert brain[key] == career[key]
    assert brain["AUTH_REQUIRED"] == "${AUTH_REQUIRED:-false}"
    assert brain["AUTH_ALLOW_DEMO_LOGIN"] == "${AUTH_ALLOW_DEMO_LOGIN:-false}"
    assert brain["GOOGLE_CLIENT_ID"] == "${GOOGLE_CLIENT_ID:-}"


def test_images_schema_proxy_and_dependency_include_auth_runtime():
    brain_dockerfile = (ROOT / "brain_api/Dockerfile").read_text()
    career_dockerfile = (ROOT / "career_dna_service/Dockerfile").read_text()
    requirements = (ROOT / "brain_api/requirements.txt").read_text()
    schema = (ROOT / "infra/postgres/init.sql").read_text()
    migration = (
        ROOT / "infra/postgres/migrations/010_google_auth.sql"
    ).read_text()
    nginx = (ROOT / "ui/nginx.conf").read_text()

    assert "COPY authn/ authn/" in brain_dockerfile
    assert "COPY authn/ authn/" in career_dockerfile
    assert "google-auth[requests]==" in requirements
    assert "CREATE TABLE IF NOT EXISTS auth_accounts" in schema
    assert "CREATE TABLE IF NOT EXISTS auth_accounts" in migration
    assert "location /api/brain/" in nginx
    assert "location /api/career-dna/" in nginx
    assert "proxy_pass http://brain_api:8000/" in nginx
    assert "proxy_pass http://career_dna_service:8001/" in nginx
    assert nginx.count("location /api/brain/") == 1
    assert nginx.count("location /api/career-dna/") == 1
    assert nginx.count('proxy_set_header X-Job-Genie-Service-Token "";') == 3
    assert nginx.count('proxy_set_header X-Brain-Internal-Secret "";') == 3


def test_ui_uses_server_verified_google_session_not_decoded_jwt_fallback():
    ui = (ROOT / "ui/index.html").read_text()

    assert "YOUR_CLIENT_ID" not in ui
    assert "authWithGoogleFallback" not in ui
    assert "response.credential.split" not in ui
    assert "google.accounts.id.renderButton" in ui
    assert '<script src="starity-api.js"></script>' in ui
    assert "StarityAPI.brain('/auth/google'" in ui
    assert "StarityAPI.brain('/auth/me'" in ui
    assert "StarityAPI.logout()" in ui
    assert "fetch(" not in ui
    starity_api = (ROOT / "ui/starity-api.js").read_text()
    assert "X-CSRF-Token" in starity_api
    assert "requestOptions.credentials = 'include'" in starity_api
    assert "restoreSession" in starity_api
    assert "clearAccessToken" in starity_api
    # ui/api-client.js was a legacy alias exposing StarityAPI as JobGenieAPI.
    # It was removed with the other files absent from the upstream ui/, and
    # nothing references that name any more. Every security assertion above
    # still covers ui/index.html and ui/starity-api.js.


def test_readiness_endpoints_remain_public_for_container_orchestrators():
    brain = (ROOT / "brain_api/main.py").read_text()
    career = (ROOT / "career_dna_service/main.py").read_text()

    assert '"/ready",' in brain
    assert 'public_paths={"/health", "/ready", "/openapi.json"}' in career
