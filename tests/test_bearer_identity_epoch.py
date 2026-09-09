from __future__ import annotations

import sys
from types import SimpleNamespace

import asyncpg
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from brain_api import auth as brain_auth
from brain_api.coaching import db as coaching_db
from career_dna_service.privacy import auth as career_auth


class _IdentityConnection:
    def __init__(
        self,
        *,
        identity_epoch: int,
        cutoff: float | None,
        deactivated: bool = False,
        erased: bool = False,
    ):
        self.row = {
            "identity_epoch": identity_epoch,
            "identity_updated_at": cutoff,
            "deactivated": deactivated,
            "erased": erased,
        }
        self.closed = False

    async def fetchrow(self, statement, *_args):
        assert "privacy_identity_epochs" in statement
        return self.row

    async def close(self):
        self.closed = True


def _request(*, method: str = "GET", path: str = "/protected") -> Request:
    return Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer verified-token")],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 443),
    })


def _install_brain_connection(monkeypatch, connection):
    async def connect():
        return connection

    monkeypatch.setattr(coaching_db, "connect", connect)


def _install_career_connection(monkeypatch, connection):
    async def connect(_dsn):
        return connection

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(career_auth, "_asyncpg_dsn", lambda: "postgresql://test")


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["brain", "career"])
async def test_epoch_zero_preserves_legacy_bearer_without_iat(monkeypatch, service):
    connection = _IdentityConnection(identity_epoch=0, cutoff=None)
    if service == "brain":
        _install_brain_connection(monkeypatch, connection)
        await brain_auth._require_current_bearer_identity("person-1", None)
    else:
        _install_career_connection(monkeypatch, connection)
        await career_auth._require_current_bearer_identity(
            career_auth.Principal(
                subject="person-1",
                roles=frozenset({"candidate"}),
                bearer=True,
            )
        )
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["brain", "career"])
@pytest.mark.parametrize(
    "issued_at",
    [None, "1001", True, float("nan"), 999, 1000],
)
async def test_advanced_epoch_rejects_missing_invalid_or_pre_cutoff_bearer(
    monkeypatch,
    service,
    issued_at,
):
    connection = _IdentityConnection(identity_epoch=2, cutoff=1000.25)
    if service == "brain":
        _install_brain_connection(monkeypatch, connection)
        check = brain_auth._require_current_bearer_identity(
            "person-1",
            issued_at,
            1001,
        )
    else:
        _install_career_connection(monkeypatch, connection)
        check = career_auth._require_current_bearer_identity(
            career_auth.Principal(
                subject="person-1",
                roles=frozenset({"candidate"}),
                bearer=True,
                bearer_issued_at=issued_at,
                bearer_authenticated_at=1001,
            )
        )

    with pytest.raises(HTTPException) as error:
        await check

    assert error.value.status_code == 401
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["brain", "career"])
@pytest.mark.parametrize(
    "authenticated_at",
    [None, "1001", True, float("nan"), 999, 1000],
)
async def test_advanced_epoch_rejects_pre_cutoff_upstream_authentication(
    monkeypatch,
    service,
    authenticated_at,
):
    """A refresh grant cannot turn an old login into a new account lifetime."""
    connection = _IdentityConnection(identity_epoch=2, cutoff=1000.25)
    if service == "brain":
        _install_brain_connection(monkeypatch, connection)
        check = brain_auth._require_current_bearer_identity(
            "person-1",
            2000,
            authenticated_at,
        )
    else:
        _install_career_connection(monkeypatch, connection)
        check = career_auth._require_current_bearer_identity(
            career_auth.Principal(
                subject="person-1",
                roles=frozenset({"candidate"}),
                bearer=True,
                bearer_issued_at=2000,
                bearer_authenticated_at=authenticated_at,
            )
        )

    with pytest.raises(HTTPException) as error:
        await check

    assert error.value.status_code == 401
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["brain", "career"])
async def test_post_cutoff_bearer_is_current(monkeypatch, service):
    connection = _IdentityConnection(identity_epoch=2, cutoff=1000.25)
    if service == "brain":
        _install_brain_connection(monkeypatch, connection)
        await brain_auth._require_current_bearer_identity(
            "person-1",
            1001,
            1001,
        )
    else:
        _install_career_connection(monkeypatch, connection)
        await career_auth._require_current_bearer_identity(
            career_auth.Principal(
                subject="person-1",
                roles=frozenset({"candidate"}),
                bearer=True,
                bearer_issued_at=1001,
                bearer_authenticated_at=1001,
            )
        )
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["brain", "career"])
async def test_deactivated_auth_mapping_rejects_even_new_bearer(monkeypatch, service):
    connection = _IdentityConnection(
        identity_epoch=2,
        cutoff=1000.25,
        deactivated=True,
    )
    if service == "brain":
        _install_brain_connection(monkeypatch, connection)
        check = brain_auth._require_current_bearer_identity(
            "person-1",
            2000,
            2000,
        )
    else:
        _install_career_connection(monkeypatch, connection)
        check = career_auth._require_current_bearer_identity(
            career_auth.Principal(
                subject="person-1",
                roles=frozenset({"candidate"}),
                bearer=True,
                bearer_issued_at=2000,
                bearer_authenticated_at=2000,
            )
        )

    with pytest.raises(HTTPException) as error:
        await check

    assert error.value.status_code == 401
    assert connection.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["brain", "career"])
async def test_erased_identity_rejects_even_new_bearer(monkeypatch, service):
    connection = _IdentityConnection(
        identity_epoch=2,
        cutoff=1000.25,
        erased=True,
    )
    if service == "brain":
        _install_brain_connection(monkeypatch, connection)
        check = brain_auth._require_current_bearer_identity(
            "person-1",
            2000,
            2000,
        )
    else:
        _install_career_connection(monkeypatch, connection)
        check = career_auth._require_current_bearer_identity(
            career_auth.Principal(
                subject="person-1",
                roles=frozenset({"candidate"}),
                bearer=True,
                bearer_issued_at=2000,
                bearer_authenticated_at=2000,
            )
        )

    with pytest.raises(HTTPException) as error:
        await check

    assert error.value.status_code == 401
    assert connection.closed is True


@pytest.mark.asyncio
async def test_brain_oidc_authorization_applies_identity_cutoff(monkeypatch):
    claims = {
        "iss": "https://accounts.google.com",
        "sub": "person-1",
        "iat": 1000,
        "auth_time": 1001,
    }

    class KeyClient:
        def get_signing_key_from_jwt(self, _token):
            return SimpleNamespace(key="public-key")

    monkeypatch.setattr(brain_auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(brain_auth, "AUTH_ISSUER", claims["iss"])
    monkeypatch.setattr(brain_auth, "AUTH_JWKS_URL", claims["iss"] + "/jwks")
    monkeypatch.setattr(brain_auth, "AUTH_AUDIENCE", "starity")
    monkeypatch.setattr(brain_auth, "_client", lambda: KeyClient())
    monkeypatch.setitem(
        sys.modules,
        "jwt",
        SimpleNamespace(decode=lambda *_args, **_kwargs: claims),
    )
    _install_brain_connection(
        monkeypatch,
        _IdentityConnection(identity_epoch=3, cutoff=1000.5),
    )

    with pytest.raises(HTTPException) as error:
        await brain_auth.current_principal(_request())

    assert error.value.status_code == 401


@pytest.mark.asyncio
async def test_career_oidc_authorization_applies_identity_cutoff(monkeypatch):
    claims = {
        "iss": "https://accounts.google.com",
        "sub": "person-1",
        "iat": 1000,
        "auth_time": 1001,
        "roles": ["candidate"],
    }

    class KeyClient:
        def get_signing_key_from_jwt(self, _token):
            return SimpleNamespace(key="public-key")

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
    monkeypatch.setenv("AUTH_ISSUER", claims["iss"])
    monkeypatch.setenv("AUTH_JWKS_URL", claims["iss"] + "/jwks")
    monkeypatch.setenv("AUTH_AUDIENCE", "career-dna")
    monkeypatch.setattr(career_auth, "_jwk_client", lambda _url: KeyClient())
    monkeypatch.setitem(
        sys.modules,
        "jwt",
        SimpleNamespace(decode=lambda *_args, **_kwargs: claims),
    )
    _install_career_connection(
        monkeypatch,
        _IdentityConnection(identity_epoch=3, cutoff=1000.5),
    )

    with pytest.raises(HTTPException) as error:
        await career_auth.authorize_person(
            _request(),
            "person-1",
            allow_erased=True,
        )

    assert error.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "deactivated", "allowed"),
    [
        ("DELETE", "/user/person-1", False, True),
        ("GET", "/user/person-1", False, False),
        ("DELETE", "/user/person-2", False, False),
        ("DELETE", "/user/person-1/extra", False, False),
        ("DELETE", "/user/person-1", True, False),
    ],
)
async def test_brain_bearer_deletion_retry_is_exact_and_incomplete_only(
    monkeypatch,
    method,
    path,
    deactivated,
    allowed,
):
    claims = {
        "iss": "https://accounts.google.com",
        "sub": "person-1",
        # Both timestamps intentionally predate the deletion cutoff. Only the
        # exact destructive retry may use this otherwise stale bearer.
        "iat": 900,
        "auth_time": 800,
    }

    class KeyClient:
        def get_signing_key_from_jwt(self, _token):
            return SimpleNamespace(key="public-key")

    monkeypatch.setattr(brain_auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(brain_auth, "AUTH_ISSUER", claims["iss"])
    monkeypatch.setattr(brain_auth, "AUTH_JWKS_URL", claims["iss"] + "/jwks")
    monkeypatch.setattr(brain_auth, "AUTH_AUDIENCE", "starity")
    monkeypatch.setattr(brain_auth, "_client", lambda: KeyClient())
    monkeypatch.setitem(
        sys.modules,
        "jwt",
        SimpleNamespace(decode=lambda *_args, **_kwargs: claims),
    )
    _install_brain_connection(
        monkeypatch,
        _IdentityConnection(
            identity_epoch=3,
            cutoff=1000.5,
            erased=True,
            deactivated=deactivated,
        ),
    )

    check = brain_auth.current_principal(_request(method=method, path=path))
    if allowed:
        principal = await check
        assert principal is not None
        assert principal.subject == "person-1"
    else:
        with pytest.raises(HTTPException) as error:
            await check
        assert error.value.status_code == 401


@pytest.mark.asyncio
async def test_career_delete_rejects_end_user_bearer(monkeypatch):
    from career_dna_service import main as career_main

    monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")

    with pytest.raises(HTTPException) as error:
        await career_main.tombstone_person(
            "person-1",
            _request(method="DELETE", path="/career-dna/person-1"),
        )

    assert error.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service", "route_name", "path"),
    [
        ("brain", "workspace_types", "/brain/workspaces/types"),
        ("brain", "followup_options", "/brain/followup/options"),
        ("career", "trajectory", "/career-dna/trajectory"),
        ("career", "outcome_types", "/career-dna/outcomes/types"),
        ("career", "company", "/company/company-1"),
        ("career", "companies", "/companies"),
    ],
)
async def test_stale_bearer_cannot_bypass_authenticated_lookup_routes(
    monkeypatch,
    service,
    route_name,
    path,
):
    from brain_api import main as brain_main
    from career_dna_service import main as career_main

    claims = {
        "iss": "https://accounts.google.com",
        "sub": "person-1",
        "iat": 2000,
        # Models a freshly refreshed JWT backed by a pre-deletion login.
        "auth_time": 900,
        "roles": ["candidate"],
    }

    class KeyClient:
        def get_signing_key_from_jwt(self, _token):
            return SimpleNamespace(key="public-key")

    monkeypatch.setitem(
        sys.modules,
        "jwt",
        SimpleNamespace(decode=lambda *_args, **_kwargs: claims),
    )
    request = _request(path=path)
    if service == "brain":
        monkeypatch.setattr(brain_auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(brain_auth, "AUTH_ISSUER", claims["iss"])
        monkeypatch.setattr(
            brain_auth,
            "AUTH_JWKS_URL",
            claims["iss"] + "/jwks",
        )
        monkeypatch.setattr(brain_auth, "AUTH_AUDIENCE", "starity")
        monkeypatch.setattr(brain_auth, "_client", lambda: KeyClient())
        _install_brain_connection(
            monkeypatch,
            _IdentityConnection(identity_epoch=3, cutoff=1000.5),
        )
        if route_name == "workspace_types":
            check = brain_main.list_workspace_types(request)
        else:
            check = brain_main.followup_options(request)
    else:
        monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
        monkeypatch.setenv("AUTH_ISSUER", claims["iss"])
        monkeypatch.setenv("AUTH_JWKS_URL", claims["iss"] + "/jwks")
        monkeypatch.setenv("AUTH_AUDIENCE", "career-dna")
        monkeypatch.setattr(career_auth, "_jwk_client", lambda _url: KeyClient())
        _install_career_connection(
            monkeypatch,
            _IdentityConnection(identity_epoch=3, cutoff=1000.5),
        )
        if route_name == "trajectory":
            check = career_main.get_trajectory(
                career_main.TrajectoryRequest(
                    current_role="Engineer",
                    target_role="Staff Engineer",
                ),
                request,
            )
        elif route_name == "outcome_types":
            check = career_main.list_outcome_types(request)
        elif route_name == "company":
            check = career_main.get_company_endpoint("company-1", request)
        else:
            check = career_main.list_companies_endpoint(request=request)

    with pytest.raises(HTTPException) as error:
        await check

    assert error.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["brain", "career"])
async def test_invalid_bearer_cannot_bypass_authenticated_lookup_route(
    monkeypatch,
    service,
):
    from brain_api import main as brain_main
    from career_dna_service import main as career_main

    issuer = "https://accounts.google.com"

    class KeyClient:
        def get_signing_key_from_jwt(self, _token):
            return SimpleNamespace(key="public-key")

    def reject_token(*_args, **_kwargs):
        raise ValueError("signature rejected")

    monkeypatch.setitem(sys.modules, "jwt", SimpleNamespace(decode=reject_token))
    if service == "brain":
        monkeypatch.setattr(brain_auth, "AUTH_ENABLED", True)
        monkeypatch.setattr(brain_auth, "AUTH_ISSUER", issuer)
        monkeypatch.setattr(brain_auth, "AUTH_JWKS_URL", issuer + "/jwks")
        monkeypatch.setattr(brain_auth, "AUTH_AUDIENCE", "starity")
        monkeypatch.setattr(brain_auth, "_client", lambda: KeyClient())
        check = brain_main.list_workspace_types(
            _request(path="/brain/workspaces/types")
        )
    else:
        monkeypatch.setenv("CAREER_DNA_AUTH_POLICY", "oidc")
        monkeypatch.setenv("AUTH_ISSUER", issuer)
        monkeypatch.setenv("AUTH_JWKS_URL", issuer + "/jwks")
        monkeypatch.setenv("AUTH_AUDIENCE", "career-dna")
        monkeypatch.setattr(career_auth, "_jwk_client", lambda _url: KeyClient())
        check = career_main.list_outcome_types(
            _request(path="/career-dna/outcomes/types")
        )

    with pytest.raises(HTTPException) as error:
        await check

    assert error.value.status_code == 401
