"""Email/password sign-up and sign-in beside Google.

The two methods mint the same browser session and land on the same page
logic; what these tests pin down is everything that is deliberately different
about a credential the server has to store and check itself.
"""

from __future__ import annotations

import inspect
import pathlib
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from authn import (
    AuthenticatedUser,
    SessionConfig,
    SessionError,
    create_session_token,
    decode_session_token,
    provider_subject_person_id,
)
from brain_api import google_auth as shared
from brain_api import password_auth as auth


ROOT = pathlib.Path(__file__).resolve().parents[1]
SESSION_SECRET = "password-auth-test-secret-" + ("s" * 48)
GOOD_PASSWORD = "correct horse battery staple"


def _settings(**overrides):
    values = dict(
        google_client_id="",
        auth_allowed_google_domains=(),
        auth_required=True,
        auth_allow_demo_login=False,
        auth_password_enabled=True,
        auth_trusted_proxy_hops=0,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _config(**overrides) -> SessionConfig:
    values = dict(
        secret=SESSION_SECRET,
        cookie_name="password_test_session",
        ttl_seconds=3600,
        required=True,
        secure_cookie=False,
    )
    values.update(overrides)
    return SessionConfig(**values)


async def _async_value(value):
    return value


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class FakeStore:
    """Just enough of auth_accounts for the statements this module issues."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.statements: list[str] = []

    def add_google(self, email: str) -> None:
        self.rows.append({
            "provider": "google",
            "provider_subject": f"google-{len(self.rows)}",
            "person_id": f"google-person-{len(self.rows)}",
            "email": email,
            "display_name": "Google Person",
            "password_hash": None,
            "deactivated_at": None,
            "created_at": len(self.rows),
        })

    def active(self, email: str) -> list[dict]:
        return [
            row for row in self.rows
            if row["email"].lower() == email and row["deactivated_at"] is None
        ]


class FakeConnection:
    def __init__(self, store: FakeStore) -> None:
        self.store = store

    def transaction(self):
        return _Transaction()

    async def fetchval(self, statement, *args):
        self.store.statements.append(statement)
        if statement is auth._ACTIVE_ACCOUNT_BY_EMAIL_SQL:
            rows = sorted(self.store.active(args[0]), key=lambda row: row["created_at"])
            return rows[0]["provider"] if rows else None
        raise AssertionError(f"unexpected fetchval: {statement}")

    async def fetchrow(self, statement, *args):
        self.store.statements.append(statement)
        if statement is auth._PASSWORD_ACCOUNT_SQL:
            for row in self.store.active(args[0]):
                if row["provider"] == "password":
                    return dict(row)
            return None
        raise AssertionError(f"unexpected fetchrow: {statement}")

    async def execute(self, statement, *args):
        self.store.statements.append(statement)
        if statement is auth._INSERT_PASSWORD_ACCOUNT_SQL:
            subject, person_id, email, name, password_hash = args
            if any(
                row["provider"] == "password" for row in self.store.active(email)
            ):
                raise asyncpg.UniqueViolationError("duplicate key value")
            self.store.rows.append({
                "provider": "password",
                "provider_subject": subject,
                "person_id": person_id,
                "email": email,
                "display_name": name,
                "password_hash": password_hash,
                "deactivated_at": None,
                "created_at": len(self.store.rows),
            })
            return "INSERT 0 1"
        if statement is auth._RECORD_LOGIN_SQL:
            return "UPDATE 1"
        if statement is auth._REHASH_SQL:
            subject, new_hash = args
            for row in self.store.rows:
                if row["provider_subject"] == subject:
                    row["password_hash"] = new_hash
            return "UPDATE 1"
        raise AssertionError(f"unexpected execute: {statement}")

    async def close(self):
        return None


@pytest.fixture
def store(monkeypatch) -> FakeStore:
    fake = FakeStore()

    async def connect(_dsn):
        return FakeConnection(fake)

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(shared, "_asyncpg_dsn", lambda: "postgresql://test")
    return fake


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("BRAIN_ENV", "development")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(shared, "session_config", _config())
    monkeypatch.setattr(shared, "app_settings", _settings())
    monkeypatch.setattr(auth, "app_settings", _settings())
    monkeypatch.setattr(auth, "attempts", auth.AttemptCounter())
    monkeypatch.setattr(auth, "person_write_allowed", lambda _c, _p: _async_value(True))
    monkeypatch.setattr(auth, "person_identity_epoch", lambda _p: _async_value(0))
    monkeypatch.setattr(shared, "person_identity_epoch", lambda _p: _async_value(0))
    monkeypatch.setattr(shared, "_ensure_login_allowed", lambda _p, **_k: _async_value(None))
    monkeypatch.setattr(shared, "profile_exists", lambda _p: _async_value(False))


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(shared.router)
    app.include_router(auth.router)
    return app


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app()),
        base_url="http://testserver",
    )


async def _login_csrf(client: httpx.AsyncClient) -> str:
    response = await client.get("/auth/config")
    assert response.status_code == 200
    return response.json()["csrf_token"]


async def _signup(client, csrf, *, email="person@example.com", password=GOOD_PASSWORD, name="Test Person"):
    return await client.post(
        "/auth/signup",
        json={"email": email, "password": password, "name": name, "csrf_token": csrf},
    )


async def _login(client, csrf, *, email="person@example.com", password=GOOD_PASSWORD):
    return await client.post(
        "/auth/login",
        json={"email": email, "password": password, "csrf_token": csrf},
    )


# -- Hashing and policy --------------------------------------------------------


@pytest.mark.asyncio
async def test_passwords_are_stored_as_argon2id_and_normalized_before_hashing():
    stored = await auth.hash_password("ﬁne password")  # U+FB01 ligature

    assert stored.startswith("$argon2id$")
    assert "m=19456,t=2,p=1" in stored
    assert await auth.verify_password(stored, "fine password") is True
    assert await auth.verify_password(stored, "fine password!") is False
    assert await auth.verify_password("not a hash", "fine password") is False
    assert auth.password_needs_rehash(stored) is False
    # Same password, different salt, different hash.
    assert await auth.hash_password("fine password") != stored


@pytest.mark.parametrize(
    ("password", "email", "fragment"),
    [
        ("short7!", "person@example.com", "at least 8"),
        ("x" * 129, "person@example.com", "at most 128"),
        ("Password123", "person@example.com", "commonly guessed"),
        ("  qwertyuiop ", "person@example.com", "commonly guessed"),
        ("person@example.com", "person@example.com", "cannot be your email"),
        ("Person.Surname", "person.surname@example.com", "cannot be your email"),
        ("tab\there!!", "person@example.com", "control characters"),
    ],
)
def test_password_policy_rejects_what_nist_says_to_reject(password, email, fragment):
    with pytest.raises(HTTPException) as error:
        auth.validate_password(password, email=email)

    assert error.value.status_code == 422
    assert fragment in str(error.value.detail)


def test_password_policy_has_no_composition_rules():
    # Long and plain is fine; so is a passphrase with spaces.
    auth.validate_password("correct horse battery staple", email="person@example.com")
    auth.validate_password("abcdefghijkl", email="person@example.com")


@pytest.mark.parametrize(
    "raw",
    ["", "person", "person@", "@example.com", "person@example", "per son@example.com",
     "person@.example.com", "person@example..com", "a" * 65 + "@example.com"],
)
def test_email_normalization_rejects_what_cannot_be_an_address(raw):
    with pytest.raises(HTTPException) as error:
        auth.normalize_email(raw)
    assert error.value.status_code == 422


def test_email_normalization_lowercases_and_trims():
    assert auth.normalize_email("  Person@Example.COM ") == "person@example.com"
    assert auth.display_name_for("  Test   Person ", "person@example.com") == "Test Person"
    assert auth.display_name_for("", "person@example.com") == "person"


# -- Sign-up -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signup_creates_its_own_identity_and_issues_the_shared_session(store):
    async with _client() as client:
        config = (await client.get("/auth/config")).json()
        assert config["password_enabled"] is True
        assert config["google_enabled"] is False

        response = await _signup(client, config["csrf_token"], email=" Person@Example.com ")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["authenticated"] is True
        assert body["user"]["email"] == "person@example.com"
        assert body["user"]["name"] == "Test Person"
        assert body["profile_exists"] is False
        assert "HttpOnly" in response.headers["set-cookie"]

        row = store.rows[0]
        assert row["provider"] == "password"
        assert row["password_hash"].startswith("$argon2id$")
        assert GOOD_PASSWORD not in row["password_hash"]
        assert row["person_id"] == provider_subject_person_id("password", row["provider_subject"])
        assert body["person_id"] == row["person_id"]
        assert "person@example.com" not in row["person_id"]

        session = decode_session_token(
            client.cookies["password_test_session"],
            shared.session_config,
        )
        assert session.provider == "password"
        assert session.person_id == row["person_id"]

        me = await client.get("/auth/me")
        assert me.status_code == 200
        assert me.json()["provider"] == "password"
        assert me.json()["user"]["person_id"] == row["person_id"]

        # The one-time login token is gone once the session exists.
        assert "job_genie_login_csrf" not in client.cookies


@pytest.mark.asyncio
async def test_signup_refuses_a_live_address_but_not_a_deleted_one(store):
    store.add_google("taken@example.com")
    async with _client() as client:
        csrf = await _login_csrf(client)

        google_conflict = await _signup(client, csrf, email="taken@example.com")
        assert google_conflict.status_code == 409
        assert "Google" in google_conflict.json()["detail"]

        first = await _signup(client, csrf, email="new@example.com")
        assert first.status_code == 200
        # The sign-up spent the one-time login token and started a session.
        spent = await _signup(client, csrf, email="New@Example.com", password="another fine pass")
        assert spent.status_code == 403
        client.cookies.clear()
        csrf = await _login_csrf(client)
        second = await _signup(client, csrf, email="New@Example.com", password="another fine pass")
        assert second.status_code == 409
        assert "Sign in instead" in second.json()["detail"]

        # A deleted account keeps its row but frees the address.
        store.rows[-1]["deactivated_at"] = "2026-09-01T00:00:00Z"
        again = await _signup(client, csrf, email="new@example.com")
        assert again.status_code == 200
        assert again.json()["person_id"] != store.rows[-2]["person_id"]


@pytest.mark.asyncio
async def test_signup_validates_before_it_hashes(store, monkeypatch):
    hashed = []
    original = auth.hash_password

    async def counting(password):
        hashed.append(password)
        return await original(password)

    monkeypatch.setattr(auth, "hash_password", counting)
    async with _client() as client:
        csrf = await _login_csrf(client)
        bad_password = await _signup(client, csrf, password="password")
        bad_email = await _signup(client, csrf, email="nobody")
        bad_csrf = await client.post(
            "/auth/signup",
            json={"email": "a@b.co", "password": GOOD_PASSWORD, "csrf_token": "x" * 40},
        )

    assert bad_password.status_code == 422
    assert bad_email.status_code == 422
    assert bad_csrf.status_code == 403
    assert hashed == []
    assert store.rows == []


@pytest.mark.asyncio
async def test_signup_is_limited_per_client_address(store, monkeypatch):
    monkeypatch.setattr(auth, "_SIGNUP_ADDRESS_LIMIT", 2)
    async with _client() as client:
        for email in ("one@example.com", "two@example.com"):
            csrf = await _login_csrf(client)
            assert (await _signup(client, csrf, email=email)).status_code == 200
            client.cookies.clear()
        csrf = await _login_csrf(client)
        third = await _signup(client, csrf, email="three@example.com")

    assert third.status_code == 429
    assert third.headers["retry-after"]
    assert len(store.rows) == 2


# -- Sign-in -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_issues_the_session_and_the_routing_hint(store, monkeypatch):
    monkeypatch.setattr(shared, "profile_exists", lambda _p: _async_value(True))
    async with _client() as client:
        csrf = await _login_csrf(client)
        assert (await _signup(client, csrf)).status_code == 200
        client.cookies.clear()

        csrf = await _login_csrf(client)
        response = await _login(client, csrf, email="PERSON@example.com")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["profile_exists"] is True
        assert body["user"]["person_id"] == store.rows[0]["person_id"]
        assert "HttpOnly" in response.headers["set-cookie"]
        assert auth._RECORD_LOGIN_SQL in store.statements
        session = decode_session_token(
            client.cookies["password_test_session"],
            shared.session_config,
        )
        assert session.provider == "password"
        assert session.email == "person@example.com"


@pytest.mark.asyncio
async def test_login_answers_a_wrong_password_and_an_unknown_address_alike(store, monkeypatch):
    burned = []

    async def burn(password):
        burned.append(password)

    monkeypatch.setattr(auth, "_burn_a_verification", burn)
    async with _client() as client:
        csrf = await _login_csrf(client)
        assert (await _signup(client, csrf)).status_code == 200
        client.cookies.clear()
        csrf = await _login_csrf(client)

        wrong = await _login(client, csrf, password="not the password")
        unknown = await _login(client, csrf, email="nobody@example.com")
        malformed = await _login(client, csrf, email="nobody")

    assert wrong.status_code == unknown.status_code == malformed.status_code == 401
    assert wrong.json() == unknown.json() == malformed.json()
    assert "password" in wrong.json()["detail"].lower()
    # No session was set on any of them.
    assert "set-cookie" not in wrong.headers
    # The unknown and malformed addresses still paid for a verification.
    assert burned == [GOOD_PASSWORD, GOOD_PASSWORD]


@pytest.mark.asyncio
async def test_repeated_failures_lock_the_address_until_a_success_resets_it(store, monkeypatch):
    monkeypatch.setattr(auth, "_LOGIN_FAILURE_LIMIT", 3)
    async with _client() as client:
        csrf = await _login_csrf(client)
        assert (await _signup(client, csrf)).status_code == 200
        client.cookies.clear()
        csrf = await _login_csrf(client)

        for _ in range(3):
            assert (await _login(client, csrf, password="wrong wrong")).status_code == 401
        locked = await _login(client, csrf)
        assert locked.status_code == 429
        assert "Retry-After" in locked.headers

        # Other addresses are unaffected.
        assert (await _login(client, csrf, email="other@example.com", password="whatever!!")).status_code == 401

        # Reset the counter as a window expiry would, then succeed, then check
        # a success clears the tally rather than leaving it one short.
        await auth.attempts.reset(auth._email_failure_key("person@example.com"))
        assert (await _login(client, csrf, password="wrong wrong")).status_code == 401
        assert (await _login(client, csrf)).status_code == 200
        client.cookies.clear()
        csrf = await _login_csrf(client)
        for _ in range(2):
            assert (await _login(client, csrf, password="wrong wrong")).status_code == 401
        assert (await _login(client, csrf)).status_code == 200


@pytest.mark.asyncio
async def test_login_never_revives_a_deleted_or_erased_account(store, monkeypatch):
    async def erased(_person_id, **_kwargs):
        raise HTTPException(status_code=410, detail="This account was erased. Sign in again to start over.")

    monkeypatch.setattr(shared, "_ensure_login_allowed", erased)
    async with _client() as client:
        csrf = await _login_csrf(client)
        assert (await _signup(client, csrf)).status_code == 200
        client.cookies.clear()
        csrf = await _login_csrf(client)
        response = await _login(client, csrf)

    assert response.status_code == 410
    assert "Create a new account" in response.json()["detail"]
    assert "set-cookie" not in response.headers


def test_deleting_an_account_clears_its_credential():
    body = inspect.getsource(shared.deactivate_auth_account)

    assert "password_hash = NULL" in body
    assert "UPDATE auth_accounts SET deactivated_at" in body


@pytest.mark.asyncio
async def test_an_old_hash_is_upgraded_at_the_next_sign_in(store, monkeypatch):
    async with _client() as client:
        csrf = await _login_csrf(client)
        assert (await _signup(client, csrf)).status_code == 200
        client.cookies.clear()
        previous = store.rows[0]["password_hash"]
        monkeypatch.setattr(auth, "password_needs_rehash", lambda _hash: True)

        csrf = await _login_csrf(client)
        assert (await _login(client, csrf)).status_code == 200

    assert auth._REHASH_SQL in store.statements
    assert store.rows[0]["password_hash"] != previous
    assert await auth.verify_password(store.rows[0]["password_hash"], GOOD_PASSWORD)


# -- Gates ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_endpoints_refuse_when_password_sign_in_is_off(store, monkeypatch):
    monkeypatch.setattr(shared, "app_settings", _settings(auth_password_enabled=False))
    async with _client() as client:
        config = (await client.get("/auth/config")).json()
        signup = await _signup(client, config["csrf_token"])
        login = await _login(client, config["csrf_token"])

    assert config["password_enabled"] is False
    assert signup.status_code == 503
    assert login.status_code == 503
    assert store.rows == []


def test_a_workspace_domain_allowlist_switches_password_sign_in_off(monkeypatch):
    monkeypatch.setattr(
        shared,
        "app_settings",
        _settings(auth_allowed_google_domains=("example.com",)),
    )

    assert shared.password_auth_configured() is False


def test_production_requires_the_required_and_secure_session_policy(monkeypatch):
    monkeypatch.setenv("BRAIN_ENV", "production")
    monkeypatch.setattr(shared, "session_config", _config(secure_cookie=False))
    assert shared.password_auth_configured() is False

    monkeypatch.setattr(shared, "session_config", _config(secure_cookie=True))
    assert shared.password_auth_configured() is True
    # Either method is enough for the shared session to be honoured.
    assert shared.browser_session_configured() is True
    assert shared.google_auth_configured() is False


@pytest.mark.asyncio
async def test_a_password_session_stops_being_honoured_when_the_method_is_switched_off(monkeypatch):
    user = AuthenticatedUser(
        subject="password-subject",
        person_id="person-1",
        email="person@example.com",
        name="Person",
        provider="password",
    )
    assert await shared.session_identity_is_current(user) is True

    monkeypatch.setattr(shared, "app_settings", _settings(auth_password_enabled=False))
    assert await shared.session_identity_is_current(user) is False

    from career_dna_service import main as career_main
    from career_dna_service.privacy import auth as career_auth

    monkeypatch.setattr(career_auth, "_session_config", _config())
    monkeypatch.setattr(career_auth, "app_settings", _settings(auth_password_enabled=False))
    assert await career_main._session_identity_is_current(user) is False
    monkeypatch.setattr(career_auth, "app_settings", _settings())
    monkeypatch.setattr(
        career_main.semantic_memory,
        "person_identity_epoch",
        lambda _person_id: _async_value(0),
    )
    assert await career_main._session_identity_is_current(user) is True
    assert career_auth.browser_session_configured() is True


def test_the_brain_app_exposes_the_endpoints_publicly_and_gates_on_any_method():
    source = (ROOT / "brain_api" / "main.py").read_text(encoding="utf-8")

    assert '"/auth/signup",' in source
    assert '"/auth/login",' in source
    assert "session_allowed=browser_session_configured," in source
    assert "app.include_router(password_auth_router)" in source
    assert "if browser_session_configured():\n        await initialize_auth_schema()" in source


# -- Identity linking ----------------------------------------------------------


def test_only_a_verified_address_can_join_an_existing_profile():
    """A password account is unverified. If Google sign-in matched it by email,
    anyone could register somebody else's address with a password first and
    receive that person's profile when they later signed in with Google."""
    assert "AND email_verified" in shared._EXISTING_PERSON_BY_EMAIL_SQL
    assert "email_verified = TRUE" in shared._UPSERT_AUTH_ACCOUNT_SQL
    assert ", FALSE)" in auth._INSERT_PASSWORD_ACCOUNT_SQL
    assert "email_verified" in auth._INSERT_PASSWORD_ACCOUNT_SQL


@pytest.mark.asyncio
async def test_the_schema_step_adds_the_password_columns_and_marks_google_rows_verified(monkeypatch):
    executed: list[str] = []

    class Connection:
        async def execute(self, statement):
            executed.append(statement)

        async def close(self):
            executed.append("closed")

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(shared, "_asyncpg_dsn", lambda: "postgresql://test")

    await shared.initialize_auth_schema()

    statements = " | ".join(str(item) for item in executed)
    assert "ADD COLUMN IF NOT EXISTS password_hash" in statements
    assert "ADD COLUMN IF NOT EXISTS email_verified" in statements
    assert "SET email_verified = TRUE" in statements
    assert "auth_accounts_password_email_active_idx" in statements
    assert statements.index("ADD COLUMN IF NOT EXISTS deactivated_at") < statements.index(
        "auth_accounts_password_email_active_idx"
    )

    migration = (ROOT / "infra/postgres/migrations/019_password_auth.sql").read_text()
    init_sql = (ROOT / "infra/postgres/init.sql").read_text()
    for text in (migration, init_sql):
        assert "password_hash" in text
        assert "email_verified" in text
        assert "auth_accounts_password_email_active_idx" in text


# -- Sessions ------------------------------------------------------------------


def test_the_session_records_which_method_minted_it():
    config = _config()
    token, _issued = create_session_token(
        AuthenticatedUser(
            subject="password-subject",
            person_id="person-1",
            email="person@example.com",
            name="Person",
            provider="password",
        ),
        config,
    )
    assert decode_session_token(token, config).provider == "password"

    legacy, _issued = create_session_token(
        AuthenticatedUser(
            subject="google-subject",
            person_id="person-2",
            email="person@example.com",
            name="Person",
        ),
        config,
    )
    assert decode_session_token(legacy, config).provider == "google"

    with pytest.raises(SessionError):
        create_session_token(
            AuthenticatedUser(
                subject="s", person_id="p", email="e@x.co", name="n", provider="magic",
            ),
            config,
        )


# -- Client address and attempt counting --------------------------------------


def _request(headers: dict[str, str], client_host: str = "10.0.0.9") -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "scheme": "https",
        "path": "/auth/login",
        "raw_path": b"/auth/login",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (client_host, 1),
        "server": ("testserver", 443),
    })


def test_client_address_believes_only_the_configured_proxy_hops(monkeypatch):
    forwarded = {"X-Forwarded-For": "1.1.1.1, 203.0.113.7, 130.176.0.1"}

    monkeypatch.setattr(auth, "app_settings", _settings(auth_trusted_proxy_hops=2))
    assert auth.client_address(_request(forwarded)) == "203.0.113.7"

    monkeypatch.setattr(auth, "app_settings", _settings(auth_trusted_proxy_hops=1))
    assert auth.client_address(_request(forwarded)) == "130.176.0.1"

    monkeypatch.setattr(auth, "app_settings", _settings(auth_trusted_proxy_hops=0))
    assert auth.client_address(_request(forwarded)) == "10.0.0.9"

    # Fewer entries than trusted hops means the header cannot be trusted.
    monkeypatch.setattr(auth, "app_settings", _settings(auth_trusted_proxy_hops=5))
    assert auth.client_address(_request(forwarded)) == "10.0.0.9"
    assert auth.client_address(_request({})) == "10.0.0.9"


@pytest.mark.asyncio
async def test_attempt_counter_keeps_counting_when_redis_is_unreachable(monkeypatch, caplog):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    counter = auth.AttemptCounter()

    assert await counter.hit("k", 60) == 1
    assert await counter.hit("k", 60) == 2
    assert await counter.peek("k") == 2
    await counter.reset("k")
    assert await counter.peek("k") == 0
    assert any(
        "auth_rate_limit_store_unavailable" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_attempt_counter_uses_redis_when_it_answers(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.values: dict[str, int] = {}
            self.ops: list[tuple] = []

        async def set(self, key, value, ex=None, nx=False):
            self.ops.append(("set", key, ex, nx))
            if nx and key in self.values:
                return None
            self.values[key] = int(value)
            return True

        async def incr(self, key):
            self.values[key] = self.values.get(key, 0) + 1
            return self.values[key]

        async def get(self, key):
            return self.values.get(key)

        async def delete(self, key):
            self.values.pop(key, None)

    fake = FakeRedis()
    counter = auth.AttemptCounter()
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    counter._redis = fake

    assert await counter.hit("k", 900) == 1
    assert await counter.hit("k", 900) == 2
    assert fake.ops[0] == ("set", "k", 900, True)
    assert await counter.peek("k") == 2
    await counter.reset("k")
    assert await counter.peek("k") == 0
    # Memory never held it: the store was Redis throughout.
    assert counter._memory == {}


def test_the_email_never_becomes_a_store_key():
    key = auth._email_failure_key("person@example.com")

    assert "person" not in key
    assert "example" not in key
    assert key.startswith("auth:password:login:email:")
