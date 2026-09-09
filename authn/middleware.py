from __future__ import annotations

import hmac
import os
from collections.abc import Awaitable, Callable, Iterable

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from .session import (
    AuthenticatedUser,
    SessionConfig,
    SessionError,
    clear_session_cookie,
    decode_session_token,
    internal_service_token,
)


_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class SessionAuthMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        *,
        config: SessionConfig,
        public_paths: Iterable[str] = (),
        public_prefixes: Iterable[str] = (),
        session_allowed: Callable[[], bool] | None = None,
        session_validator: Callable[[AuthenticatedUser], Awaitable[bool]] | None = None,
        deletion_retry_validator: (
            Callable[[Request, AuthenticatedUser], Awaitable[bool]] | None
        ) = None,
    ):
        super().__init__(app)
        self.config = config
        self.public_paths = frozenset(public_paths)
        self.public_prefixes = tuple(public_prefixes)
        self.session_allowed = session_allowed or (lambda: True)
        self.session_validator = session_validator
        self.deletion_retry_validator = deletion_retry_validator

    def _is_public(self, path: str) -> bool:
        return path in self.public_paths or any(
            path.startswith(prefix) for prefix in self.public_prefixes
        )

    @staticmethod
    def _has_alternative_credential(request: Request) -> bool:
        authorization = request.headers.get("authorization", "")
        expected_internal_secret = os.environ.get(
            "BRAIN_INTERNAL_SHARED_SECRET",
            "",
        )
        supplied_internal_secret = request.headers.get(
            "x-brain-internal-secret",
            "",
        )
        valid_internal_secret = bool(
            expected_internal_secret
            and supplied_internal_secret
            and hmac.compare_digest(
                supplied_internal_secret,
                expected_internal_secret,
            )
        )
        return authorization.startswith("Bearer ") or valid_internal_secret

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method == "OPTIONS" or self._is_public(path):
            return await call_next(request)

        expected_internal_token = internal_service_token(self.config)
        supplied_internal_token = request.headers.get(
            "x-job-genie-service-token",
            "",
        )
        if (
            expected_internal_token
            and supplied_internal_token
            and hmac.compare_digest(
                supplied_internal_token,
                expected_internal_token,
            )
        ):
            request.state.auth_internal_service = True
            return await call_next(request)

        # Bearer OIDC and the release service credential are independent,
        # stronger authentication mechanisms. They must not be shadowed by a
        # stale browser cookie or depend on Google session configuration.
        if self._has_alternative_credential(request):
            return await call_next(request)

        if self.config.required and not self.config.configured:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "error": "authentication_not_configured",
                        "message": (
                            "Authentication is required but session signing is not configured."
                        ),
                    }
                },
            )

        if not self.session_allowed():
            if self.config.required:
                response = JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication session is not available."},
                )
                clear_session_cookie(response, self.config)
                return response
            return await call_next(request)

        token = request.cookies.get(self.config.cookie_name, "")
        user = None
        if token and self.config.configured:
            try:
                user = decode_session_token(token, self.config)
            except SessionError:
                if self.config.required:
                    response = JSONResponse(
                        status_code=401,
                        content={"detail": "Authentication session is invalid or expired."},
                    )
                    clear_session_cookie(response, self.config)
                    return response
        if user is None and self.config.required:
            return JSONResponse(
                status_code=401,
                content={"detail": "Authentication is required."},
            )
        if user is not None and self.session_validator is not None:
            try:
                identity_current = await self.session_validator(user)
            except Exception:
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Authentication session status is unavailable."},
                )
            deletion_retry_allowed = False
            if not identity_current and self.deletion_retry_validator is not None:
                try:
                    deletion_retry_allowed = await self.deletion_retry_validator(
                        request,
                        user,
                    )
                except Exception:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "detail": "Authentication session status is unavailable."
                        },
                    )
            if not identity_current and not deletion_retry_allowed:
                response = JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication session is no longer valid."},
                )
                clear_session_cookie(response, self.config)
                return response
            request.state.auth_session_identity_validated = identity_current
            request.state.auth_session_deletion_retry_allowed = (
                deletion_retry_allowed
            )
        if user is not None:
            request.state.auth_user = user
            if request.method in _UNSAFE_METHODS:
                supplied_csrf = request.headers.get("x-csrf-token", "")
                if not supplied_csrf or not hmac.compare_digest(
                    supplied_csrf,
                    user.csrf_token,
                ):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "CSRF validation failed."},
                    )
        return await call_next(request)


def get_authenticated_user(
    request: Request,
    config: SessionConfig,
    *,
    required: bool = True,
) -> AuthenticatedUser | None:
    user = getattr(request.state, "auth_user", None)
    if isinstance(user, AuthenticatedUser):
        return user
    token = request.cookies.get(config.cookie_name, "")
    if token and config.configured:
        try:
            return decode_session_token(token, config)
        except SessionError:
            pass
    if required:
        raise HTTPException(status_code=401, detail="Authentication is required.")
    return None


def require_person_access(
    request: Request | None,
    supplied_person_id: str,
    config: SessionConfig,
) -> str:
    normalized = str(supplied_person_id or "").strip()
    if not config.required:
        return normalized
    if request is None:
        raise HTTPException(status_code=401, detail="Authentication is required.")
    if getattr(request.state, "auth_internal_service", False) is True:
        return normalized
    user = get_authenticated_user(request, config)
    if user is None or not hmac.compare_digest(user.person_id, normalized):
        raise HTTPException(
            status_code=403,
            detail="The requested person does not match the authenticated account.",
        )
    return user.person_id
