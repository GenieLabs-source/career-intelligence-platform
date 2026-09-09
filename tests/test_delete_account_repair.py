from __future__ import annotations

import fnmatch
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from starlette.requests import Request

import brain_api.auth as brain_auth
import brain_api.google_auth as google_auth
import career_dna_service.cache as career_cache
from career_dna_service.ingestion import discovery_pipeline


ROOT = Path(__file__).resolve().parents[1]


def _request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (name.lower().encode(), value.encode())
        for name, value in (headers or {}).items()
    ]
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/auth/me",
        "headers": raw_headers,
    })


@pytest.mark.asyncio
async def test_oidc_session_details_include_verified_email_for_settings(monkeypatch):
    claims = {
        "iss": "https://identity.example.test",
        "sub": "oidc-person-1",
        "email": "Person@Example.Test",
        "name": "OIDC Person",
        "roles": ["candidate"],
    }

    class KeyClient:
        def get_signing_key_from_jwt(self, _token):
            return SimpleNamespace(key="public-key")

    monkeypatch.setattr(brain_auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(brain_auth, "AUTH_ISSUER", claims["iss"])
    monkeypatch.setattr(brain_auth, "AUTH_JWKS_URL", claims["iss"] + "/jwks")
    monkeypatch.setattr(brain_auth, "AUTH_AUDIENCE", "starity")
    monkeypatch.setattr(brain_auth, "_client", lambda: KeyClient())
    monkeypatch.setattr(
        brain_auth,
        "_require_current_bearer_identity",
        lambda *_args, **_kwargs: _async_value(None),
    )
    monkeypatch.setitem(
        sys.modules,
        "jwt",
        SimpleNamespace(decode=lambda *_args, **_kwargs: claims),
    )

    principal = await brain_auth.current_principal(
        _request({"Authorization": "Bearer verified-token"})
    )

    assert principal is not None
    assert principal.subject == "oidc-person-1"
    assert principal.email == "person@example.test"
    assert principal.name == "OIDC Person"

    monkeypatch.setattr(google_auth, "google_auth_configured", lambda: False)
    monkeypatch.setattr(
        google_auth,
        "_ensure_login_allowed",
        lambda _person_id: _async_value(None),
    )

    session = await google_auth.auth_me(
        _request({"Authorization": "Bearer verified-token"})
    )

    assert session["user"] == {
        "person_id": "oidc-person-1",
        "email": "person@example.test",
        "name": "OIDC Person",
    }


def test_settings_delete_confirmation_never_falls_back_to_person_id():
    source = (ROOT / "ui" / "product" / "settings.html").read_text()
    deletion = source[source.index("/* ── Delete account ── */"):]

    assert 'expected: "DELETE MY ACCOUNT"' in deletion
    assert "String(_sessionUser.email || \"\").trim()" in deletion
    assert '$("#email").value.trim() || uid()' not in deletion
    assert "if (!deleteConfirmationMatches())" in deletion
    confirmation = deletion[deletion.index('$("#confirmDelete").onclick'):]
    assert confirmation.index("await brainDelete(") < confirmation.index(
        '$("#deleteModal").classList.remove("show");'
    )


class _ClusterDeleteGuardRedis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.delete_calls: list[tuple[str, ...]] = []

    async def set(self, key, value):
        self.values[key] = value
        return True

    async def smembers(self, key):
        return set(self.sets.get(key, set()))

    async def scan_iter(self, *, match, count):
        del count
        for key in sorted(set(self.values) | set(self.sets)):
            if fnmatch.fnmatch(key, match):
                yield key

    async def delete(self, *keys):
        # This models the production cluster constraint: callers must never
        # send unrelated person/session keys in one command.
        if len(keys) != 1:
            raise RuntimeError("CROSSSLOT Keys in request don't hash to the same slot")
        self.delete_calls.append(keys)
        key = keys[0]
        existed = key in self.values or key in self.sets
        self.values.pop(key, None)
        self.sets.pop(key, None)
        return int(existed)


@pytest.mark.asyncio
async def test_career_cache_erasure_uses_cluster_safe_single_key_deletes(monkeypatch):
    redis = _ClusterDeleteGuardRedis()
    person_id = "cluster-person"
    index_key = career_cache._person_key_index(person_id)
    profile_key = career_cache._key("career_dna", pid=person_id)
    gap_key = career_cache._skill_gap_key(person_id, "Staff Engineer")
    redis.values[profile_key] = "{}"
    redis.values[gap_key] = "[]"
    redis.sets[index_key] = {profile_key, gap_key}
    monkeypatch.setattr(career_cache, "_get_redis", lambda: redis)

    removed = await career_cache.erase_person(person_id)

    assert removed == 3
    assert redis.values[career_cache._person_erasure_key(person_id)] == "1"
    assert redis.delete_calls
    assert all(len(keys) == 1 for keys in redis.delete_calls)


@pytest.mark.asyncio
async def test_discovery_erasure_keeps_indexes_last_and_uses_single_key_deletes(
    monkeypatch,
):
    redis = _ClusterDeleteGuardRedis()
    person_id = "cluster-discovery-person"
    session_ids = {"session-a", "session-b"}
    person_key = discovery_pipeline._person_session_key(person_id)
    start_index = discovery_pipeline._person_start_index_key(person_id)
    start_key = discovery_pipeline._start_request_key(person_id, "request-a")
    redis.sets[person_key] = set(session_ids)
    redis.sets[start_index] = {start_key}
    redis.values[start_key] = "session-a"
    for session_id in session_ids:
        redis.values[discovery_pipeline._session_key(session_id)] = "{}"

    monkeypatch.setattr(discovery_pipeline, "_DISCOVERY_REDIS_URL", "redis://cluster")
    monkeypatch.setattr(discovery_pipeline, "_redis_pool", redis)

    removed = await discovery_pipeline.erase_person_sessions(person_id)

    assert removed == 2
    assert all(len(keys) == 1 for keys in redis.delete_calls)
    assert redis.delete_calls[-2:] == [(person_key,), (start_index,)]
    assert redis.values == {}
    assert redis.sets == {}


async def _async_value(value):
    return value
