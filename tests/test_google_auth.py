from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from authn import (
    AuthenticatedUser,
    SessionConfig,
    create_session_token,
    oidc_person_id,
)
from brain_api import google_auth as auth


CLIENT_ID = "test-client.apps.googleusercontent.com"
SESSION_SECRET = "google-auth-test-secret-" + ("s" * 48)


@pytest.fixture(autouse=True)
def _use_in_process_lifecycle_guard(monkeypatch):
    """Unit tests must not acquire a live Postgres advisory lock."""

    @asynccontextmanager
    async def unlocked(_person_id):
        yield

    monkeypatch.setattr(auth, "account_lifecycle_guard", unlocked)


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
async def test_stale_session_deletion_retry_requires_same_path_and_tombstone(
    monkeypatch,
):
    user = AuthenticatedUser(
        subject="google-subject-123",
        person_id="person-1",
        email="person@example.com",
        name="Test Person",
        identity_epoch=0,
    )
    tombstone_exists = True
    auth_deactivated = False
    database_reads: list[tuple[str, tuple[str, str]]] = []

    class Connection:
        async def fetchval(self, statement, *args):
            database_reads.append((statement, args))
            return tombstone_exists and not auth_deactivated

        async def close(self):
            return None

    async def connect(_dsn):
        return Connection()

    def request(method: str, path: str) -> Request:
        return Request({
            "type": "http",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 443),
        })

    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    monkeypatch.setattr(auth, "_asyncpg_dsn", lambda: "postgresql://test")

    assert await auth.deletion_retry_session_is_allowed(
        request("DELETE", "/user/person-1"),
        user,
    ) is True
    assert await auth.deletion_retry_session_is_allowed(
        request("GET", "/user/person-1"),
        user,
    ) is False
    assert await auth.deletion_retry_session_is_allowed(
        request("DELETE", "/user/person-2"),
        user,
    ) is False

    # Completed deletion sets deactivated_at, so the invalidated cookie cannot
    # initiate a second account lifecycle after the first DELETE succeeded.
    auth_deactivated = True
    assert await auth.deletion_retry_session_is_allowed(
        request("DELETE", "/user/person-1"),
        user,
    ) is False
    assert len(database_reads) == 2
    statement, args = database_reads[0]
    assert "privacy_erasure_tombstones" in statement
    assert "deactivated_at IS NULL" in statement
    assert args == (auth.person_erasure_hash("person-1"), "person-1")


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
    monkeypatch.setattr(
        auth,
        "_auth_account_deactivated",
        lambda _person_id: _async_value(False),
    )
    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    monkeypatch.setattr(auth, "_asyncpg_dsn", lambda: "postgresql://test")

    person_id = await auth.upsert_auth_account(_claims())

    assert person_id == auth._proposed_person_id(_claims()["sub"])
    assert events.index("transaction-enter") < events.index("erasure-lock")
    # The lock is held across the write. The lookups before it are reads that
    # decide which profile this sign-in belongs to and change nothing.
    assert events.index("lookup") < events.index("erasure-lock")
    assert events.index("erasure-lock") < events.index("upsert")
    upsert_index = events.index("upsert")
    assert max(
        index for index, event in enumerate(events[:upsert_index])
        if event == "transaction-enter"
    ) < upsert_index
    assert min(
        index for index, event in enumerate(events[upsert_index:], upsert_index)
        if event == "transaction-exit"
    ) > upsert_index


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
        lambda _claims, **_kwargs: _async_value("server-person-id"),
    )
    monkeypatch.setattr(
        auth,
        "reactivate_auth_account",
        lambda _person_id: (_ for _ in ()).throw(
            AssertionError("Google login must not clear auth outside lifecycle lock")
        ),
    )
    monkeypatch.setattr(
        auth,
        "_ensure_login_allowed",
        lambda _person_id: _async_value(None),
    )
    monkeypatch.setattr(
        auth,
        "person_identity_epoch",
        lambda _person_id: _async_value(0),
    )
    monkeypatch.setattr(
        auth,
        "profile_exists",
        lambda _person_id: _async_value(True),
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
        # The page routes on this without a second request.
        assert login["profile_exists"] is True
        assert "HttpOnly" in login_response.headers["set-cookie"]
        assert "SameSite=lax" in login_response.headers["set-cookie"]

        restored = await client.get("/auth/me")
        assert restored.status_code == 200
        assert restored.json()["authenticated"] is True
        assert restored.json()["user"]["person_id"] == "server-person-id"
        assert restored.json()["profile_exists"] is True
        assert restored.json()["provider"] == "google"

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
async def test_auth_me_rejects_a_session_from_before_reactivation(monkeypatch):
    config = SessionConfig(
        secret=SESSION_SECRET,
        cookie_name="auth_test_session",
        ttl_seconds=3600,
        required=True,
    )
    token, _issued = create_session_token(
        AuthenticatedUser(
            subject="google-subject-1",
            person_id="server-person-id",
            email="person@example.com",
            name="Test Person",
            identity_epoch=1,
        ),
        config,
    )
    monkeypatch.setattr(auth, "session_config", config)
    monkeypatch.setattr(auth, "google_auth_configured", lambda: True)
    monkeypatch.setattr(
        auth,
        "person_identity_epoch",
        lambda _person_id: _async_value(2),
    )

    app = FastAPI()
    app.include_router(auth.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        cookies={config.cookie_name: token},
    ) as client:
        response = await client.get("/auth/me")

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication session is no longer valid."
    assert "Max-Age=0" in response.headers["set-cookie"]


@pytest.mark.asyncio
async def test_erased_google_subject_cannot_recreate_an_auth_account(monkeypatch):
    connection_count = 0

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, _statement, *_args):
            return None

        async def fetchrow(self, statement, *_args):
            if "SELECT person_id" in statement:
                return None
            raise AssertionError("database upsert must not run for an erased identity")

        async def close(self):
            return None

    async def connect(_dsn):
        nonlocal connection_count
        connection_count += 1
        return Connection()

    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    monkeypatch.setattr(auth, "_asyncpg_dsn", lambda: "postgresql://test")
    # A generic upsert is not a fresh credential flow and must not lift anything.
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    async def lift(_person_id):
        return None

    monkeypatch.setattr(usage, "reactivate_person_data", lift)
    monkeypatch.setattr(career_dna_client, "reactivate_person", lift)

    with pytest.raises(HTTPException) as error:
        await auth.upsert_auth_account(_claims())

    assert error.value.status_code == 410
    assert connection_count == 1


@pytest.mark.asyncio
async def test_fresh_login_reactivates_the_retained_non_derived_person_id(monkeypatch):
    ensured: list[tuple[str, bool]] = []
    legacy_person_id = "imported-person-42"

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, _statement, *_args):
            return None

        async def fetchrow(self, statement, *args):
            if "INSERT INTO auth_accounts" in statement:
                return {"person_id": args[1]}
            return {"person_id": legacy_person_id}

        async def close(self):
            return None

    async def connect(_dsn):
        return Connection()

    async def ensure(person_id, *, allow_reactivation=False):
        ensured.append((person_id, allow_reactivation))

    monkeypatch.setattr(auth.asyncpg, "connect", connect)
    monkeypatch.setattr(auth, "_asyncpg_dsn", lambda: "postgresql://test")
    monkeypatch.setattr(auth, "_ensure_login_allowed", ensure)
    monkeypatch.setattr(
        auth,
        "person_write_allowed",
        lambda _connection, _person_id: _async_value(True),
    )

    person_id = await auth.upsert_auth_account(
        _claims(),
        reactivate_erased=True,
    )

    assert person_id == legacy_person_id
    assert ensured == [(legacy_person_id, True)]


@pytest.mark.asyncio
async def test_login_reactivation_keeps_brain_blocked_until_career_finishes(
    monkeypatch,
):
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    events: list[str] = []
    state = {"erased": True, "deactivated": True}

    async def erased(_person_id):
        return state["erased"]

    async def deactivated(_person_id):
        return state["deactivated"]

    async def prepare_brain(_person_id):
        events.append("brain-prepare")
        return 0

    async def clear_career(_person_id):
        events.append("career-finalize")
        state["erased"] = False

    async def finalize_brain(_person_id):
        events.append("brain-finalize")
        return 0

    async def clear_auth(_person_id):
        events.append("auth-finalize")
        state["deactivated"] = False
        return True

    monkeypatch.setenv("ACCOUNT_REACTIVATION_ENABLED", "true")
    monkeypatch.setattr(auth, "person_is_erased", erased)
    monkeypatch.setattr(auth, "_auth_account_deactivated", deactivated)
    monkeypatch.setattr(auth, "reactivate_auth_account", clear_auth)
    monkeypatch.setattr(usage, "prepare_person_reactivation", prepare_brain)
    monkeypatch.setattr(usage, "finalize_person_reactivation", finalize_brain)
    monkeypatch.setattr(career_dna_client, "reactivate_person", clear_career)

    await auth._ensure_login_allowed(
        "returning-person",
        allow_reactivation=True,
    )

    assert events == [
        "brain-prepare",
        "career-finalize",
        "brain-finalize",
        "auth-finalize",
    ]


@pytest.mark.asyncio
async def test_failed_reactivation_verification_restores_deactivated_flag(
    monkeypatch,
):
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    state = {"erased": True, "deactivated": True, "brain_marker": False}
    events: list[str] = []

    async def prepare_brain(_person_id):
        events.append("brain-prepare")
        state["brain_marker"] = True
        return 0

    async def finalize_brain(_person_id):
        events.append("brain-finalize")
        state["brain_marker"] = False
        return 0

    async def clear_auth(_person_id):
        events.append("auth-cleared")
        state["deactivated"] = False
        return True

    async def restore_auth(_person_id):
        events.append("auth-deactivated")
        state["deactivated"] = True

    monkeypatch.setenv("ACCOUNT_REACTIVATION_ENABLED", "true")
    # Simulate Career reporting a tombstone even after its cleanup returned.
    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(state["erased"]),
    )
    monkeypatch.setattr(
        auth,
        "_auth_account_deactivated",
        lambda _person_id: _async_value(state["deactivated"]),
    )
    monkeypatch.setattr(auth, "reactivate_auth_account", clear_auth)
    monkeypatch.setattr(auth, "deactivate_auth_account", restore_auth)
    monkeypatch.setattr(usage, "prepare_person_reactivation", prepare_brain)
    monkeypatch.setattr(usage, "finalize_person_reactivation", finalize_brain)
    monkeypatch.setattr(
        career_dna_client,
        "reactivate_person",
        lambda _person_id: _async_value(None),
    )

    with pytest.raises(HTTPException) as error:
        await auth._ensure_login_allowed(
            "returning-person",
            allow_reactivation=True,
        )

    assert error.value.status_code == 503
    assert events == [
        "brain-prepare",
        "brain-finalize",
        "auth-cleared",
        "brain-prepare",
        "auth-deactivated",
    ]
    assert state["brain_marker"] is True
    assert state["deactivated"] is True


@pytest.mark.asyncio
async def test_reactivation_reports_both_compensation_failures(
    monkeypatch,
    caplog,
):
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    prepare_calls = 0
    events: list[str] = []

    async def prepare_brain(_person_id):
        nonlocal prepare_calls
        prepare_calls += 1
        events.append(f"brain-prepare-{prepare_calls}")
        if prepare_calls == 2:
            raise RuntimeError("brain marker restore unavailable")
        return 0

    async def clear_auth(_person_id):
        events.append("auth-cleared")
        return True

    async def fail_auth_restore(_person_id):
        events.append("auth-restore-failed")
        raise RuntimeError("auth deactivation unavailable")

    monkeypatch.setenv("ACCOUNT_REACTIVATION_ENABLED", "true")
    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(
        auth,
        "_auth_account_deactivated",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(auth, "reactivate_auth_account", clear_auth)
    monkeypatch.setattr(auth, "deactivate_auth_account", fail_auth_restore)
    monkeypatch.setattr(usage, "prepare_person_reactivation", prepare_brain)
    monkeypatch.setattr(
        usage,
        "finalize_person_reactivation",
        lambda _person_id: _async_value(0),
    )
    monkeypatch.setattr(
        career_dna_client,
        "reactivate_person",
        lambda _person_id: _async_value(None),
    )

    with (
        caplog.at_level("ERROR", logger="brain_api.auth"),
        pytest.raises(HTTPException) as error,
    ):
        await auth._ensure_login_allowed(
            "returning-person",
            allow_reactivation=True,
        )

    assert error.value.status_code == 503
    assert isinstance(error.value.__cause__, RuntimeError)
    assert events == [
        "brain-prepare-1",
        "auth-cleared",
        "brain-prepare-2",
        "auth-restore-failed",
    ]
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "reactivation_brain_barrier_compensation_failed" in message
        for message in messages
    )
    assert any(
        "reactivation_auth_compensation_failed" in message
        for message in messages
    )


@pytest.mark.asyncio
async def test_concurrent_reactivation_waiter_rechecks_active_state_under_lock(
    monkeypatch,
):
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    lifecycle_lock = asyncio.Lock()
    career_entered = asyncio.Event()
    second_checked_initial_state = asyncio.Event()
    release_career = asyncio.Event()
    state = {"erased": True, "deactivated": True}
    events: list[str] = []

    @asynccontextmanager
    async def serialized(_person_id):
        async with lifecycle_lock:
            yield

    async def erased(_person_id):
        if asyncio.current_task().get_name() == "second-reactivation":
            second_checked_initial_state.set()
        return state["erased"]

    async def deactivated(_person_id):
        return state["deactivated"]

    async def prepare(_person_id):
        events.append("prepare")
        return 0

    async def clear_career(_person_id):
        events.append("career")
        career_entered.set()
        await release_career.wait()
        state["erased"] = False

    async def finalize(_person_id):
        events.append("finalize")
        return 0

    async def clear_auth(_person_id):
        events.append("auth")
        state["deactivated"] = False
        return True

    monkeypatch.setenv("ACCOUNT_REACTIVATION_ENABLED", "true")
    monkeypatch.setattr(auth, "account_lifecycle_guard", serialized)
    monkeypatch.setattr(auth, "person_is_erased", erased)
    monkeypatch.setattr(auth, "_auth_account_deactivated", deactivated)
    monkeypatch.setattr(auth, "reactivate_auth_account", clear_auth)
    monkeypatch.setattr(usage, "prepare_person_reactivation", prepare)
    monkeypatch.setattr(usage, "finalize_person_reactivation", finalize)
    monkeypatch.setattr(career_dna_client, "reactivate_person", clear_career)

    first = asyncio.create_task(
        auth._ensure_login_allowed(
            "returning-person",
            allow_reactivation=True,
        ),
        name="first-reactivation",
    )
    await career_entered.wait()
    second = asyncio.create_task(
        auth._ensure_login_allowed(
            "returning-person",
            allow_reactivation=True,
        ),
        name="second-reactivation",
    )
    await second_checked_initial_state.wait()
    release_career.set()
    await asyncio.gather(first, second)

    assert events == ["prepare", "career", "finalize", "auth"]
    assert state == {"erased": False, "deactivated": False}


@pytest.mark.asyncio
async def test_career_reactivation_failure_does_not_finalize_brain_marker(
    monkeypatch,
):
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    events: list[str] = []
    marker_present = False

    async def prepare_brain(_person_id):
        nonlocal marker_present
        events.append("brain-prepare")
        marker_present = True
        return 0

    async def fail_career(_person_id):
        events.append("career-failed")
        raise RuntimeError("career cleanup unavailable")

    async def finalize_brain(_person_id):
        nonlocal marker_present
        events.append("brain-finalize")
        marker_present = False
        return 0

    async def clear_auth(_person_id):
        events.append("auth-finalize")
        return True

    monkeypatch.setenv("ACCOUNT_REACTIVATION_ENABLED", "true")
    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(
        auth,
        "_auth_account_deactivated",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(usage, "prepare_person_reactivation", prepare_brain)
    monkeypatch.setattr(usage, "finalize_person_reactivation", finalize_brain)
    monkeypatch.setattr(career_dna_client, "reactivate_person", fail_career)
    monkeypatch.setattr(auth, "reactivate_auth_account", clear_auth)

    with pytest.raises(HTTPException) as error:
        await auth._ensure_login_allowed(
            "returning-person",
            allow_reactivation=True,
        )

    assert error.value.status_code == 503
    assert events == ["brain-prepare", "career-failed"]
    assert marker_present is True


@pytest.mark.asyncio
async def test_reactivation_feature_gate_fails_closed_before_cleanup(monkeypatch):
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    events: list[str] = []

    async def record_cleanup(_person_id):
        events.append("cleanup")
        return 0

    monkeypatch.delenv("ACCOUNT_REACTIVATION_ENABLED", raising=False)
    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(
        auth,
        "_auth_account_deactivated",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(usage, "prepare_person_reactivation", record_cleanup)
    monkeypatch.setattr(usage, "finalize_person_reactivation", record_cleanup)
    monkeypatch.setattr(career_dna_client, "reactivate_person", record_cleanup)

    with pytest.raises(HTTPException) as error:
        await auth._ensure_login_allowed(
            "returning-person",
            allow_reactivation=True,
        )

    assert error.value.status_code == 503
    assert events == []


@pytest.mark.asyncio
async def test_incomplete_deletion_cannot_be_reactivated(monkeypatch):
    cleanup_called = False

    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(True),
    )
    monkeypatch.setattr(
        auth,
        "_auth_account_deactivated",
        lambda _person_id: _async_value(False),
    )

    from brain_api.entitlements import usage

    async def cleanup(_person_id):
        nonlocal cleanup_called
        cleanup_called = True

    monkeypatch.setattr(usage, "prepare_person_reactivation", cleanup)

    with pytest.raises(HTTPException) as error:
        await auth._ensure_login_allowed(
            "partly-deleted-person",
            allow_reactivation=True,
        )

    assert error.value.status_code == 503
    assert cleanup_called is False


@pytest.mark.asyncio
async def test_deactivated_account_without_pg_tombstone_is_repaired_on_fresh_login(
    monkeypatch,
):
    from brain_api import career_dna_client
    from brain_api.entitlements import usage

    events: list[str] = []
    deactivated = True

    async def prepare_brain(_person_id):
        events.append("brain-prepare")
        return 0

    async def clear_career(_person_id):
        events.append("career-finalize")

    async def finalize_brain(_person_id):
        events.append("brain-finalize")
        return 0

    async def is_deactivated(_person_id):
        return deactivated

    async def clear_auth(_person_id):
        nonlocal deactivated
        events.append("auth-finalize")
        deactivated = False
        return True

    monkeypatch.setenv("ACCOUNT_REACTIVATION_ENABLED", "true")
    monkeypatch.setattr(
        auth,
        "person_is_erased",
        lambda _person_id: _async_value(False),
    )
    monkeypatch.setattr(auth, "_auth_account_deactivated", is_deactivated)
    monkeypatch.setattr(auth, "reactivate_auth_account", clear_auth)
    monkeypatch.setattr(usage, "prepare_person_reactivation", prepare_brain)
    monkeypatch.setattr(usage, "finalize_person_reactivation", finalize_brain)
    monkeypatch.setattr(career_dna_client, "reactivate_person", clear_career)

    with pytest.raises(HTTPException) as error:
        await auth._ensure_login_allowed("returning-person")

    assert error.value.status_code == 410
    # Only the verified Google credential flow supplies this opt-in. A legacy
    # failed attempt may have removed the Postgres tombstone while leaving the
    # retained auth row deactivated and Career data blocked, so it must run the
    # complete idempotent repair instead of treating no tombstone as active.
    await auth._ensure_login_allowed(
        "returning-person",
        allow_reactivation=True,
    )

    assert events == [
        "brain-prepare",
        "career-finalize",
        "brain-finalize",
        "auth-finalize",
    ]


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
