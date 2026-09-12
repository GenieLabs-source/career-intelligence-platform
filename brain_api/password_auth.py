"""Email/password sign-up and sign-in.

Sits beside Google sign-in and mints the same browser session. Everything
identity-related is shared with ``google_auth``: the ``auth_accounts`` row
shape, the one-time login CSRF cookie, the erasure and deactivation checks,
and the session issuer.

What is deliberately different from the Google path:

* A typed address is unverified. A password account therefore never joins an
  existing profile by email, and a later Google sign-in with the same address
  never joins a password account (``_EXISTING_PERSON_BY_EMAIL_SQL`` only
  follows verified rows). Each password account is its own identity until an
  email verification flow exists.
* A password account is never reactivated by signing in. Deletion clears the
  hash; the person signs up again and starts a fresh identity.
* Credentials are the attack surface, so the two endpoints are rate limited,
  answer a wrong password and an unknown address identically and in the same
  time, and never say which of the two was wrong.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
import time
import unicodedata
from typing import Any

import asyncpg
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

from authn import AuthenticatedUser, provider_subject_person_id
from settings import settings as app_settings

from . import google_auth as shared_auth
from .privacy_erasure import person_identity_epoch, person_write_allowed


router = APIRouter(prefix="/auth", tags=["Authentication"])
logger = logging.getLogger("brain_api.auth")

PROVIDER = "password"

# OWASP Password Storage Cheat Sheet: Argon2id with m=19 MiB, t=2, p=1 is the
# first recommended configuration. The parameters travel inside the hash, so
# they can be raised later and ``check_needs_rehash`` upgrades an old hash at
# that person's next successful sign-in. Hashing runs off the event loop; the
# gate bounds how many run at once so a burst of sign-ins cannot exhaust the
# task's memory.
_ARGON2_TIME_COST = 2
_ARGON2_MEMORY_KIB = 19_456
_ARGON2_PARALLELISM = 1
_HASH_CONCURRENCY = 4

# NIST SP 800-63B: a minimum of eight characters, a generous maximum, no
# composition rules, and a check against passwords everybody guesses first.
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
_COMMON_PASSWORDS = frozenset({
    "password", "password1", "password12", "password123", "passw0rd",
    "p@ssw0rd", "p@ssword", "12345678", "123456789", "1234567890",
    "0123456789", "87654321", "11111111", "00000000", "12341234",
    "qwertyui", "qwertyuiop", "qwerty123", "1q2w3e4r", "1qaz2wsx",
    "asdfghjk", "asdfghjkl", "zxcvbnm1", "abcd1234", "abcdefgh",
    "abc12345", "iloveyou", "iloveyou1", "letmein1", "welcome1",
    "welcome123", "sunshine", "princess", "football", "baseball",
    "superman", "trustno1", "monkey12", "dragon12", "master12",
    "shadow12", "michael1", "jennifer", "computer", "internet",
    "whatever", "starwars", "changeme", "admin123", "administrator",
    "adminadmin", "rootroot", "test1234", "testtest", "temp1234",
    "guest123", "user1234", "pass1234", "pass@123", "india123",
    "mumbai123", "delhi123", "hello123", "hello1234", "secret12",
    "freedom1", "charlie1", "jordan23", "batman12", "google12",
    "facebook", "linkedin", "starity1", "starity123", "career123",
    "11223344", "12121212", "10203040", "19951995", "20002000",
})

_LOGIN_FAILURE_LIMIT = 10
_LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
_LOGIN_ADDRESS_LIMIT = 100
_LOGIN_ADDRESS_WINDOW_SECONDS = 15 * 60
_SIGNUP_ADDRESS_LIMIT = 20
_SIGNUP_ADDRESS_WINDOW_SECONDS = 60 * 60

_INVALID_CREDENTIALS_DETAIL = "Email or password is incorrect."

_ACTIVE_ACCOUNT_BY_EMAIL_SQL = """
    SELECT provider
      FROM auth_accounts
     WHERE lower(email) = $1
       AND deactivated_at IS NULL
     ORDER BY created_at ASC
     LIMIT 1
"""

_INSERT_PASSWORD_ACCOUNT_SQL = """
    INSERT INTO auth_accounts (
        provider,
        provider_subject,
        person_id,
        email,
        display_name,
        password_hash,
        password_updated_at,
        email_verified
    )
    VALUES ('password', $1, $2, $3, $4, $5, now(), FALSE)
    RETURNING person_id
"""

_PASSWORD_ACCOUNT_SQL = """
    SELECT provider_subject, person_id, email, display_name, password_hash
      FROM auth_accounts
     WHERE provider = 'password'
       AND lower(email) = $1
       AND deactivated_at IS NULL
     LIMIT 1
"""

_RECORD_LOGIN_SQL = """
    UPDATE auth_accounts
       SET last_login_at = now(),
           updated_at = now()
     WHERE provider = 'password'
       AND provider_subject = $1
"""

_REHASH_SQL = """
    UPDATE auth_accounts
       SET password_hash = $2,
           password_updated_at = now(),
           last_login_at = now(),
           updated_at = now()
     WHERE provider = 'password'
       AND provider_subject = $1
       AND deactivated_at IS NULL
"""


class SignupRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    # The length policy is enforced below with a message a person can act on;
    # this bound only stops a pathological body reaching the hasher.
    password: str = Field(min_length=1, max_length=1024)
    name: str = Field(default="", max_length=200)
    csrf_token: str = Field(min_length=32, max_length=200)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    csrf_token: str = Field(min_length=32, max_length=200)


# ── Password hashing ────────────────────────────────────────────────────────

_hasher: Any = None
_hash_gate: asyncio.Semaphore | None = None
_hash_gate_loop: asyncio.AbstractEventLoop | None = None
_dummy_hash: str | None = None


def _password_hasher():
    global _hasher
    if _hasher is None:
        from argon2 import PasswordHasher, Type

        _hasher = PasswordHasher(
            time_cost=_ARGON2_TIME_COST,
            memory_cost=_ARGON2_MEMORY_KIB,
            parallelism=_ARGON2_PARALLELISM,
            hash_len=32,
            salt_len=16,
            type=Type.ID,
        )
    return _hasher


def _gate() -> asyncio.Semaphore:
    global _hash_gate, _hash_gate_loop
    loop = asyncio.get_running_loop()
    if _hash_gate is None or _hash_gate_loop is not loop:
        _hash_gate = asyncio.Semaphore(_HASH_CONCURRENCY)
        _hash_gate_loop = loop
    return _hash_gate


def _normalized_secret(password: str) -> str:
    # NIST SP 800-63B: normalize before hashing so the same password typed on
    # a different keyboard or platform still verifies.
    return unicodedata.normalize("NFKC", password)


async def hash_password(password: str) -> str:
    hasher = _password_hasher()
    async with _gate():
        return await asyncio.to_thread(hasher.hash, _normalized_secret(password))


async def verify_password(stored_hash: str, password: str) -> bool:
    from argon2.exceptions import (
        InvalidHashError,
        VerificationError,
        VerifyMismatchError,
    )

    hasher = _password_hasher()
    async with _gate():
        try:
            return bool(
                await asyncio.to_thread(
                    hasher.verify,
                    stored_hash,
                    _normalized_secret(password),
                )
            )
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False


def password_needs_rehash(stored_hash: str) -> bool:
    try:
        return bool(_password_hasher().check_needs_rehash(stored_hash))
    except Exception:  # noqa: BLE001
        return False


async def _burn_a_verification(password: str) -> None:
    """Spend the same time an unknown address would have cost a known one.

    Without this, a sign-in against an address with no account returns
    tens of milliseconds sooner than a wrong password does, and that gap is
    enough to tell which addresses have accounts.
    """
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = await hash_password(secrets.token_urlsafe(32))
    await verify_password(_dummy_hash, password)


# ── Input policy ────────────────────────────────────────────────────────────

def normalize_email(raw: Any) -> str:
    """Lower-case, trimmed address, or a 422 the person can act on.

    Plain string checks on purpose: this only has to reject what cannot be an
    address at all, and a regex here has a history of quietly rejecting real
    ones.
    """
    email = str(raw or "").strip().lower()
    problem = "Enter a valid email address."
    if not email or len(email) > 254 or email.count("@") != 1:
        raise HTTPException(status_code=422, detail=problem)
    if any(character.isspace() or ord(character) < 33 for character in email):
        raise HTTPException(status_code=422, detail=problem)
    local_part, domain = email.split("@", 1)
    if not local_part or len(local_part) > 64:
        raise HTTPException(status_code=422, detail=problem)
    if (
        not domain
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
        or ".." in domain
    ):
        raise HTTPException(status_code=422, detail=problem)
    return email


def validate_password(password: Any, *, email: str = "") -> None:
    if not isinstance(password, str):
        raise HTTPException(status_code=422, detail="Enter a password.")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"Use at least {PASSWORD_MIN_LENGTH} characters.",
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"Use at most {PASSWORD_MAX_LENGTH} characters.",
        )
    if any(ord(character) < 32 or character == "\x7f" for character in password):
        raise HTTPException(
            status_code=422,
            detail="Passwords cannot contain control characters.",
        )
    lowered = password.strip().lower()
    if lowered in _COMMON_PASSWORDS or lowered.replace(" ", "") in _COMMON_PASSWORDS:
        raise HTTPException(
            status_code=422,
            detail="That password is among the most commonly guessed. Choose another.",
        )
    clean_email = str(email or "").strip().lower()
    if clean_email and lowered in {clean_email, clean_email.split("@", 1)[0]}:
        raise HTTPException(
            status_code=422,
            detail="Your password cannot be your email address.",
        )


def display_name_for(raw_name: Any, email: str) -> str:
    name = " ".join(str(raw_name or "").split())[:200]
    return name or email.split("@", 1)[0][:200]


# ── Attempt limiting ────────────────────────────────────────────────────────

def client_address(request: Request) -> str:
    """The address that sent this request, as far as the deployment can tell.

    ``AUTH_TRUSTED_PROXY_HOPS`` says how many proxies in front of the service
    append to X-Forwarded-For. The viewer is that many entries from the right;
    anything further left was supplied by the client and is not believed.
    """
    hops = int(getattr(app_settings, "auth_trusted_proxy_hops", 0) or 0)
    forwarded = request.headers.get("x-forwarded-for", "")
    if hops > 0 and forwarded:
        entries = [entry.strip() for entry in forwarded.split(",") if entry.strip()]
        if len(entries) >= hops:
            return entries[-hops][:64]
    client = request.client
    return (client.host if client else "")[:64]


class AttemptCounter:
    """Fixed-window counters in Redis when it is configured, else in-process.

    Redis is what makes the limit hold across tasks. When it cannot be
    reached the counter keeps working per process rather than failing the
    sign-in, and says so in the log; a limit that only covers one task is
    still a limit.
    """

    def __init__(self) -> None:
        self._memory: dict[str, tuple[int, float]] = {}
        self._redis: Any = None

    def _client(self):
        url = os.environ.get("REDIS_URL", "").strip()
        if not url:
            return None
        if self._redis is None:
            import redis.asyncio as aioredis

            self._redis = aioredis.from_url(
                url,
                decode_responses=True,
                socket_timeout=1.0,
                socket_connect_timeout=1.0,
            )
        return self._redis

    def _prune(self, now: float) -> None:
        expired = [key for key, (_count, until) in self._memory.items() if until <= now]
        for key in expired:
            del self._memory[key]

    def _memory_hit(self, key: str, window_seconds: int) -> int:
        now = time.monotonic()
        self._prune(now)
        count, until = self._memory.get(key, (0, now + window_seconds))
        count += 1
        self._memory[key] = (count, until)
        return count

    def _memory_peek(self, key: str) -> int:
        now = time.monotonic()
        self._prune(now)
        return self._memory.get(key, (0, 0.0))[0]

    async def hit(self, key: str, window_seconds: int) -> int:
        client = self._client()
        if client is not None:
            try:
                await client.set(key, 0, ex=window_seconds, nx=True)
                return int(await client.incr(key))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "auth_rate_limit_store_unavailable error_type=%s",
                    type(exc).__name__,
                )
        return self._memory_hit(key, window_seconds)

    async def peek(self, key: str) -> int:
        client = self._client()
        if client is not None:
            try:
                value = await client.get(key)
                return int(value or 0)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "auth_rate_limit_store_unavailable error_type=%s",
                    type(exc).__name__,
                )
        return self._memory_peek(key)

    async def reset(self, key: str) -> None:
        client = self._client()
        if client is not None:
            try:
                await client.delete(key)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "auth_rate_limit_store_unavailable error_type=%s",
                    type(exc).__name__,
                )
        self._memory.pop(key, None)


attempts = AttemptCounter()


def _email_failure_key(email: str) -> str:
    # The address itself never becomes a store key.
    digest = hashlib.sha256(email.encode("utf-8")).hexdigest()[:32]
    return f"auth:password:login:email:{digest}"


def _too_many_attempts(detail: str, window_seconds: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=detail,
        headers={"Retry-After": str(window_seconds)},
    )


async def _limit_address(
    request: Request,
    *,
    action: str,
    limit: int,
    window_seconds: int,
    detail: str,
) -> None:
    address = client_address(request)
    if not address:
        return
    count = await attempts.hit(f"auth:password:{action}:addr:{address}", window_seconds)
    if count > limit:
        logger.warning("password_%s_address_limited", action)
        raise _too_many_attempts(detail, window_seconds)


# ── Storage ─────────────────────────────────────────────────────────────────

def _account_exists(provider: str) -> HTTPException:
    if provider == "google":
        detail = (
            "An account with this email already uses Google sign-in. "
            "Continue with Google instead."
        )
    else:
        detail = "An account with this email already exists. Sign in instead."
    return HTTPException(status_code=409, detail=detail)


async def _create_account(email: str, name: str, password_hash: str) -> tuple[str, str]:
    subject = secrets.token_urlsafe(24)
    person_id = provider_subject_person_id(PROVIDER, subject)
    connection = await asyncpg.connect(shared_auth._asyncpg_dsn())
    try:
        async with connection.transaction():
            existing = await connection.fetchval(_ACTIVE_ACCOUNT_BY_EMAIL_SQL, email)
            if existing:
                raise _account_exists(str(existing))
            # A fresh random subject cannot carry an erasure tombstone; the
            # check is kept so every path that writes an identity row holds
            # the same lock deletion does.
            if not await person_write_allowed(connection, person_id):
                raise HTTPException(
                    status_code=503,
                    detail="Account storage is unavailable. Try again shortly.",
                )
            try:
                await connection.execute(
                    _INSERT_PASSWORD_ACCOUNT_SQL,
                    subject,
                    person_id,
                    email,
                    name,
                    password_hash,
                )
            except asyncpg.UniqueViolationError as exc:
                # Two sign-ups for one address at the same moment: the unique
                # index decides, and the loser gets the same answer a slower
                # second attempt would.
                raise _account_exists(PROVIDER) from exc
    finally:
        await connection.close()
    return person_id, subject


async def _password_account(email: str) -> Any:
    connection = await asyncpg.connect(shared_auth._asyncpg_dsn())
    try:
        return await connection.fetchrow(_PASSWORD_ACCOUNT_SQL, email)
    finally:
        await connection.close()


async def _record_login(subject: str, rehashed: str | None) -> None:
    connection = await asyncpg.connect(shared_auth._asyncpg_dsn())
    try:
        if rehashed:
            await connection.execute(_REHASH_SQL, subject, rehashed)
        else:
            await connection.execute(_RECORD_LOGIN_SQL, subject)
    finally:
        await connection.close()


# ── Endpoints ───────────────────────────────────────────────────────────────

def _require_configured() -> None:
    if not shared_auth.password_auth_configured():
        raise HTTPException(
            status_code=503,
            detail="Email and password sign-in is not available.",
        )


def _storage_unavailable(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Account storage is unavailable. Try again shortly.",
    )


async def _identity_epoch(person_id: str) -> int:
    try:
        return await person_identity_epoch(person_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=503,
            detail="Account privacy status is temporarily unavailable.",
        ) from exc


@router.post("/signup")
async def password_signup(payload: SignupRequest, request: Request) -> JSONResponse:
    _require_configured()
    shared_auth.require_login_csrf(request, payload.csrf_token)
    email = normalize_email(payload.email)
    validate_password(payload.password, email=email)
    name = display_name_for(payload.name, email)
    await _limit_address(
        request,
        action="signup",
        limit=_SIGNUP_ADDRESS_LIMIT,
        window_seconds=_SIGNUP_ADDRESS_WINDOW_SECONDS,
        detail="Too many accounts were created from this network. Try again later.",
    )

    password_hash = await hash_password(payload.password)
    try:
        person_id, subject = await _create_account(email, name, password_hash)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _storage_unavailable(exc) from exc

    identity_epoch = await _identity_epoch(person_id)
    user = AuthenticatedUser(
        subject=subject,
        person_id=person_id,
        email=email,
        name=name,
        identity_epoch=identity_epoch,
        provider=PROVIDER,
    )
    logger.info("password_signup person_id=%s", person_id)
    # A brand-new identity has no profile yet; say so instead of making the
    # page ask.
    return shared_auth.issue_browser_session(user, profile_exists=False)


@router.post("/login")
async def password_login(payload: LoginRequest, request: Request) -> JSONResponse:
    _require_configured()
    shared_auth.require_login_csrf(request, payload.csrf_token)
    try:
        email = normalize_email(payload.email)
    except HTTPException:
        # Not an address at all. It still costs a verification so the answer
        # arrives when a wrong password's would have.
        await _burn_a_verification(payload.password)
        raise HTTPException(status_code=401, detail=_INVALID_CREDENTIALS_DETAIL)

    failure_key = _email_failure_key(email)
    if await attempts.peek(failure_key) >= _LOGIN_FAILURE_LIMIT:
        logger.warning("password_login_email_limited")
        raise _too_many_attempts(
            "Too many failed sign-in attempts. Try again in a few minutes.",
            _LOGIN_FAILURE_WINDOW_SECONDS,
        )
    await _limit_address(
        request,
        action="login",
        limit=_LOGIN_ADDRESS_LIMIT,
        window_seconds=_LOGIN_ADDRESS_WINDOW_SECONDS,
        detail="Too many sign-in attempts from this network. Try again later.",
    )

    try:
        account = await _password_account(email)
    except Exception as exc:  # noqa: BLE001
        raise _storage_unavailable(exc) from exc

    stored_hash = str(account["password_hash"] or "") if account else ""
    if not stored_hash:
        await _burn_a_verification(payload.password)
        await attempts.hit(failure_key, _LOGIN_FAILURE_WINDOW_SECONDS)
        raise HTTPException(status_code=401, detail=_INVALID_CREDENTIALS_DETAIL)
    if not await verify_password(stored_hash, payload.password):
        await attempts.hit(failure_key, _LOGIN_FAILURE_WINDOW_SECONDS)
        raise HTTPException(status_code=401, detail=_INVALID_CREDENTIALS_DETAIL)

    person_id = str(account["person_id"])
    subject = str(account["provider_subject"])
    try:
        await shared_auth._ensure_login_allowed(person_id)
    except HTTPException as exc:
        if exc.status_code == 410:
            # Deletion is under way or finished. Sign-in does not revive a
            # password account; a fresh sign-up starts a new identity.
            raise HTTPException(
                status_code=410,
                detail="This account was deleted. Create a new account to start over.",
            ) from exc
        raise

    await attempts.reset(failure_key)
    rehashed = None
    if password_needs_rehash(stored_hash):
        rehashed = await hash_password(payload.password)
    try:
        await _record_login(subject, rehashed)
    except Exception as exc:  # noqa: BLE001
        # Bookkeeping only; the credential already verified.
        logger.warning(
            "password_login_bookkeeping_failed person_id=%s error_type=%s",
            person_id,
            type(exc).__name__,
        )

    identity_epoch = await _identity_epoch(person_id)
    user = AuthenticatedUser(
        subject=subject,
        person_id=person_id,
        email=str(account["email"]).strip().lower(),
        name=str(account["display_name"] or email).strip()[:200],
        identity_epoch=identity_epoch,
        provider=PROVIDER,
    )
    logger.info("password_login person_id=%s", person_id)
    return shared_auth.issue_browser_session(
        user,
        profile_exists=await shared_auth.profile_exists(person_id),
    )
