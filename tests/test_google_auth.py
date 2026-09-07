from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from authn import SessionConfig, oidc_person_id
from brain_api import google_auth as auth


CLIENT_ID = "test-client.apps.googleusercontent.com"
SESSION_SECRET = "google-auth-test-secret-" + ("s" * 48)


def _settings(
    *,
    allowed_domains: tuple[str, ...] = (),
    auth_required: bool = True,
):
    return SimpleNamespace(
        google_client_id=CLIENT_ID,
        auth_allowed_google_domains=allowed_domains,
        auth_required=auth_required,
        auth_allow_demo_login=False,
    )


def _claims(**overrides):
    return {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "google-subject-123",
        "email": "person@example.com",
        "email_verified": True,
        "name": "Test Person",
        "picture": "https://example.com/person.png",
        "hd": "example.com",
        **overrides,
    }


@pytest.mark.asyncio
async def test_google_claim_validation_requires_verified_expected_identity(monkeypatch):
    monkeypatch.setattr(auth, "app_settings", _settings())
    monkeypatch.setattr(auth, "_verify_google_token_sync", lambda _token: _claims())

    validated = await auth.verify_google_credential("credential")

    assert validated["sub"] == "google-subject-123"

    monkeypatch.setattr(
        auth,
        "_verify_google_token_sync",
        lambda _token: _claims(aud="another-client.apps.googleusercontent.com"),
    )
    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")
    assert error.value.status_code == 401

    monkeypatch.setattr(
        auth,
        "_verify_google_token_sync",
        lambda _token: _claims(email_verified=False),
    )
    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_google_workspace_allowlist_uses_hosted_domain_claim(monkeypatch):
    monkeypatch.setattr(auth, "app_settings", _settings(allowed_domains=("allowed.com",)))
    monkeypatch.setattr(
        auth,
        "_verify_google_token_sync",
        lambda _token: _claims(email="person@allowed.com", hd=""),
    )

    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")

    assert error.value.status_code == 403
    assert "domain" in str(error.value.detail).lower()


@pytest.mark.asyncio
async def test_google_verification_outage_fails_closed(monkeypatch):
    monkeypatch.setattr(auth, "app_settings", _settings())

    def unavailable(_token):
        raise RuntimeError("certificate endpoint unavailable")

    monkeypatch.setattr(auth, "_verify_google_token_sync", unavailable)

    with pytest.raises(HTTPException) as error:
        await auth.verify_google_credential("credential")

    assert error.value.status_code == 503
    assert "temporarily unavailable" in str(error.value.detail).lower()


def test_google_subject_maps_to_a_stable_non_email_person_id():
    first = auth._proposed_person_id("google-subject-123")
    second = auth._proposed_person_id("google-subject-123")

    assert first == second
    assert first != auth._proposed_person_id("google-subject-456")
    assert "person@example.com" not in first


def test_google_session_and_google_oidc_share_the_same_person_id():
    claims = _claims()

    assert oidc_person_id(claims) == auth._proposed_person_id(claims["sub"])
    assert oidc_person_id({
        "iss": "https://identity.example.test",
        "sub": "generic-oidc-subject",
    }) == "generic-oidc-subject"


def test_production_google_auth_rejects_insecure_session_policy(monkeypatch):
    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setattr(auth, "app_settings", _settings())
    monkeypatch.setattr(
        auth,
        "session_config",
        SessionConfig(
            secret=SESSION_SECRET,
            cookie_name="auth_test_session",
            ttl_seconds=3600,
            required=True,
            secure_cookie=False,
        ),
    )

    assert auth.google_auth_configured() is False


@pytest.mark.asyncio
async def test_auth_account_upsert_holds_erasure_lock_through_write(monkeypatch):
    events: list[str] = []

    class Transaction:
        async def __aenter__(self):
            events.append("transaction-enter")

        async def __aexit__(self, *_args):
            events.append("transaction-exit")

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, statement, *_args):
            events.append("schema" if "CREATE" in statement else "execute")

        async def fetchrow(self, statement, *args):
            # Sign-in first looks for an identity it already knows, then for a
            # verified email already on file. Both are reads and neither is the
            # write the erasure lock is guarding.
            if "SELECT person_id" in statement:
                events.append("lookup")
                return None
            events.append("upsert")
            return {"person_id": args[1]}

        async def close(self):
            events.append("closed")

    async def connect(_dsn):
        return Connection()

    async def write_allowed(_connection, _person_id):
        events.append("erasure-lock")
        return True

    monkeypatch.setattr(auth, "person_is_erased", lambda _person_id: _async_value(False))
    monkeypatch.setattr(auth, "person_write_allowed", write_allowed)
    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    monkeypatch.setattr(auth, "_asyncpg_dsn", lambda: "postgresql://test")

    person_id = await auth.upsert_auth_account(_claims())

    assert person_id == auth._proposed_person_id(_claims()["sub"])
    assert events.index("transaction-enter") < events.index("erasure-lock")
    # The lock is held across the write. The lookups before it are reads that
    # decide which profile this sign-in belongs to and change nothing.
    assert events.index("lookup") < events.index("erasure-lock")
    assert events.index("erasure-lock") < events.index("upsert")
    assert events.index("upsert") < events.index("transaction-exit")


@pytest.mark.asyncio
async def test_auth_schema_initializes_idempotent_table_and_index(monkeypatch):
    executed: list[str] = []

    class Connection:
        async def execute(self, statement):
            executed.append(statement)

        async def close(self):
            executed.append("closed")

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    monkeypatch.setattr(auth, "_asyncpg_dsn", lambda: "postgresql://test")

    await auth.initialize_auth_schema()

    # Asserted by content, not position: the schema step gained the
    # deactivated_at migration between the table and the index, and a
    # positional assertion would fail on any future addition too.
    statements = " | ".join(str(item) for item in executed)
    assert "CREATE TABLE IF NOT EXISTS auth_accounts" in statements
    assert "CREATE INDEX IF NOT EXISTS auth_accounts_email_idx" in statements
    # Soft delete needs the column on tables that already exist.
    assert "ADD COLUMN IF NOT EXISTS deactivated_at" in statements
    assert executed[-1] == "closed"


@pytest.mark.asyncio
async def test_google_login_session_restore_and_logout_integration(monkeypatch):
    config = SessionConfig(
        secret=SESSION_SECRET,
        cookie_name="auth_test_session",
        ttl_seconds=3600,
        required=True,
    )
    monkeypatch.setattr(auth, "session_config", config)
    monkeypatch.setattr(auth, "app_settings", _settings())
    monkeypatch.setattr(auth, "google_auth_configured", lambda: True)
    monkeypatch.setattr(
        auth,
        "verify_google_credential",
        lambda _credential: _async_value(_claims()),
    )
    monkeypatch.setattr(
        auth,
        "upsert_auth_account",
        lambda _claims: _async_value("server-person-id"),
    )
    monkeypatch.setattr(
        auth,
        "_ensure_login_allowed",
        lambda _person_id: _async_value(None),
    )

    app = FastAPI()
    app.include_router(auth.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        config_response = await client.get("/auth/config")
        assert config_response.status_code == 200
        login_csrf = config_response.json()["csrf_token"]

        login_response = await client.post(
            "/auth/google",
            json={
                "credential": "credential-" + ("x" * 120),
                "csrf_token": login_csrf,
            },
        )
        assert login_response.status_code == 200
        login = login_response.json()
        assert login["user"]["person_id"] == "server-person-id"
        assert "HttpOnly" in login_response.headers["set-cookie"]
        assert "SameSite=lax" in login_response.headers["set-cookie"]

        restored = await client.get("/auth/me")
        assert restored.status_code == 200
        assert restored.json()["authenticated"] is True
        assert restored.json()["user"]["person_id"] == "server-person-id"

        missing_csrf = await client.post("/auth/logout")
        assert missing_csrf.status_code == 403
        logout = await client.post(
            "/auth/logout",
            headers={"X-CSRF-Token": login["csrf_token"]},
        )
        assert logout.status_code == 200
        signed_out = await client.get("/auth/me")
        assert signed_out.status_code == 401
        release_contract = await client.get(
            "/auth/me",
            headers={"X-Person-Id": "release-development-person"},
        )
        assert release_contract.status_code == 200
        assert release_contract.json()["person_id"] == "release-development-person"
        assert release_contract.json()["auth_type"] == "development"


@pytest.mark.asyncio
async def test_erased_google_subject_cannot_recreate_an_auth_account(monkeypatch):
    connected = False

    async def connect(_dsn):
        nonlocal connected
        connected = True
        raise AssertionError("database upsert must not run for an erased identity")

    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    # Deletion is a soft delete, so sign-in attempts to lift the barrier first.
    # Here the lift runs and the barrier survives it - an identity that is still
    # erased afterwards is refused, and no account is recreated for it.
    import brain_api.career_dna_client as career_dna_client

    async def lift(_person_id):
        return None

    monkeypatch.setattr(career_dna_client, "reactivate_person", lift)

    with pytest.raises(HTTPException) as error:
        await auth.upsert_auth_account(_claims())

    assert error.value.status_code == 410
    assert connected is False


@pytest.mark.asyncio
async def test_development_config_preserves_explicit_local_demo_flow(monkeypatch):
    monkeypatch.setattr(auth, "app_settings", _settings(auth_required=False))
    monkeypatch.setenv("BRAIN_ENV", "development")

    response = await auth.auth_config()

    assert response.body
    assert b'"demo_login_enabled":true' in response.body


async def _async_value(value):
    return value


# -- One person, several ways in ----------------------------------------------
#
# person_id is derived from the provider and its subject, so the same human
# arriving through a second provider would derive a different one and be handed
# a new, empty profile - their roles and history still sitting under the
# identity they first signed up with. The table has always been keyed on
# (provider, provider_subject) so one person can hold several sign-ins; nothing
# was choosing the person for them.


class _LookupConnection:
    def __init__(self, by_identity=None, by_email=None):
        self._by_identity = by_identity
        self._by_email = by_email
        self.queries: list[str] = []

    async def fetchrow(self, statement, *args):
        self.queries.append(statement)
        if "provider_subject = $2" in statement:
            return {"person_id": self._by_identity} if self._by_identity else None
        if "lower(email)" in statement:
            return {"person_id": self._by_email} if self._by_email else None
        return None


@pytest.mark.asyncio
async def test_a_known_sign_in_keeps_the_profile_it_already_had():
    """Nothing here can move an account that already exists."""
    connection = _LookupConnection(by_identity="person-original")

    person_id = await auth._person_id_for_login(
        connection, provider="google", subject="sub-1", email="a@example.com",
    )

    assert person_id == "person-original"


@pytest.mark.asyncio
async def test_a_second_provider_joins_the_profile_already_on_file():
    """Signing in with a different provider must not start a second profile."""
    connection = _LookupConnection(by_email="person-original")

    person_id = await auth._person_id_for_login(
        connection, provider="linkedin", subject="li-9", email="a@example.com",
    )

    assert person_id == "person-original"


@pytest.mark.asyncio
async def test_an_unknown_person_gets_a_new_identity():
    connection = _LookupConnection()

    person_id = await auth._person_id_for_login(
        connection, provider="google", subject="sub-new", email="new@example.com",
    )

    assert person_id == auth._proposed_person_id("sub-new", "google")


@pytest.mark.asyncio
async def test_the_identity_lookup_is_tried_before_the_email_one():
    """Order is the safety property: an existing sign-in is never re-pointed at
    somebody else's profile because the addresses happen to match."""
    connection = _LookupConnection(by_identity="person-a", by_email="person-b")

    person_id = await auth._person_id_for_login(
        connection, provider="google", subject="sub-1", email="shared@example.com",
    )

    assert person_id == "person-a"
    assert len(connection.queries) == 1, "the email lookup should not have run"


@pytest.mark.asyncio
async def test_a_deactivated_account_is_not_joined():
    """A deleted profile is not the one a new sign-in should land in."""
    assert "deactivated_at IS NULL" in auth._EXISTING_PERSON_BY_EMAIL_SQL


def test_linking_only_ever_follows_an_email_the_provider_verified():
    """Matching an unverified address would let anyone register a second
    provider against somebody else's email and inherit their profile."""
    import inspect

    source = inspect.getsource(auth.verify_google_credential)

    assert 'claims.get("email_verified") is not True' in source
