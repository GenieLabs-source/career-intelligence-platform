from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from ..privacy_erasure import person_write_allowed
from .db import connect

logger = logging.getLogger("brain_api.coaching.idempotency")


class CoachingRequestConflict(ValueError):
    """A request ID was replayed with a different payload."""


class CoachingRequestInProgress(RuntimeError):
    """Another worker still owns the same retry-safe request."""


class CoachingOperationUnavailable(RuntimeError):
    """The claimed operation failed and its claim was released for retry."""


class CoachingRequestStoreUnavailable(RuntimeError):
    """The durable coaching replay store is unavailable."""


class ErasedCoachingSubject(RuntimeError):
    """The request owner was erased while the operation was running."""


def _stored_response(row: Any) -> dict[str, Any]:
    response = row["response"]
    if isinstance(response, str):
        response = json.loads(response)
    if not isinstance(response, dict):
        raise CoachingRequestStoreUnavailable(
            "stored coaching response is invalid"
        )
    return response


async def _close_quietly(connection: Any) -> None:
    try:
        await connection.close()
    except Exception:
        # A committed claim/result is authoritative even if connection teardown
        # itself reports a transport error.
        pass


async def _abandon_claim(
    person_id: str,
    request_type: str,
    request_id: str,
    request_hash: str,
    claim_token: str,
) -> None:
    """Best-effort removal lets a provider failure be retried immediately."""
    try:
        connection = await connect()
    except Exception:
        return
    try:
        try:
            await connection.execute(
                """
                DELETE FROM coaching_request_results
                WHERE person_id=$1 AND request_type=$2 AND request_id=$3
                  AND request_hash=$4 AND status='pending' AND claim_token=$5
                """,
                person_id,
                request_type,
                request_id,
                request_hash,
                claim_token,
            )
        except Exception:
            pass
    finally:
        await _close_quietly(connection)


async def run_once(
    *,
    person_id: str,
    request_type: str,
    request_id: str | None,
    request_hash: str,
    operation: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Claim, execute, and durably cache a mutation without a long DB transaction."""
    if not request_id:
        return await operation()

    claim_token = str(uuid.uuid4())
    try:
        connection = await connect()
    except Exception as exc:
        raise CoachingRequestStoreUnavailable(
            "coaching replay store is unavailable"
        ) from exc

    try:
        try:
            async with connection.transaction():
                if not await person_write_allowed(connection, person_id):
                    raise ErasedCoachingSubject("account has been erased")
                claimed = await connection.fetchrow(
                    """
                    INSERT INTO coaching_request_results
                        (person_id, request_type, request_id, request_hash,
                         status, response, claim_token)
                    VALUES ($1, $2, $3, $4, 'pending', NULL, $5)
                    ON CONFLICT (person_id, request_type, request_id) DO NOTHING
                    RETURNING request_hash, status, response
                    """,
                    person_id,
                    request_type,
                    request_id,
                    request_hash,
                    claim_token,
                )
                if not claimed:
                    existing = await connection.fetchrow(
                        """
                        SELECT request_hash, status, response
                        FROM coaching_request_results
                        WHERE person_id=$1 AND request_type=$2 AND request_id=$3
                        """,
                        person_id,
                        request_type,
                        request_id,
                    )
                    if not existing:
                        raise CoachingRequestStoreUnavailable(
                            "coaching request claim disappeared"
                        )
                    if existing["request_hash"] != request_hash:
                        raise CoachingRequestConflict(
                            "request_id was already used for a different message"
                        )
                    if existing["status"] == "completed":
                        return _stored_response(existing)
                    claimed = await connection.fetchrow(
                        """
                        UPDATE coaching_request_results
                        SET claim_token=$5, updated_at=NOW()
                        WHERE person_id=$1 AND request_type=$2 AND request_id=$3
                          AND request_hash=$4 AND status='pending'
                          AND updated_at < NOW() - INTERVAL '3 minutes'
                        RETURNING request_hash, status, response
                        """,
                        person_id,
                        request_type,
                        request_id,
                        request_hash,
                        claim_token,
                    )
                    if not claimed:
                        raise CoachingRequestInProgress(
                            "request is already being processed"
                        )
        except (
            CoachingRequestConflict,
            CoachingRequestInProgress,
            CoachingRequestStoreUnavailable,
            ErasedCoachingSubject,
        ):
            raise
        except Exception as exc:
            raise CoachingRequestStoreUnavailable(
                "coaching request could not be claimed"
            ) from exc
    finally:
        await _close_quietly(connection)

    try:
        response = await operation()
    except Exception as exc:
        await _abandon_claim(
            person_id,
            request_type,
            request_id,
            request_hash,
            claim_token,
        )
        if isinstance(exc, ErasedCoachingSubject):
            raise
        # The caller turns this into a generic 503 whose body cannot name a
        # cause, so without this line the only record of why coaching failed is
        # destroyed here. No person_id: request_type is what needs attributing.
        logger.exception(
            "coaching_operation_failed request_type=%s request_id=%s",
            request_type,
            request_id,
        )
        raise CoachingOperationUnavailable(
            "coaching operation did not complete"
        ) from exc

    try:
        connection = await connect()
    except Exception as exc:
        raise CoachingRequestStoreUnavailable(
            "coaching response store is unavailable"
        ) from exc
    try:
        try:
            async with connection.transaction():
                if not await person_write_allowed(connection, person_id):
                    raise ErasedCoachingSubject("account has been erased")
                completed = await connection.fetchrow(
                    """
                    UPDATE coaching_request_results
                    SET status='completed', response=$6::jsonb, updated_at=NOW()
                    WHERE person_id=$1 AND request_type=$2 AND request_id=$3
                      AND request_hash=$4 AND status='pending' AND claim_token=$5
                    RETURNING request_hash, status, response
                    """,
                    person_id,
                    request_type,
                    request_id,
                    request_hash,
                    claim_token,
                    json.dumps(response),
                )
                if completed:
                    return _stored_response(completed)
                existing = await connection.fetchrow(
                    """
                    SELECT request_hash, status, response
                    FROM coaching_request_results
                    WHERE person_id=$1 AND request_type=$2 AND request_id=$3
                    """,
                    person_id,
                    request_type,
                    request_id,
                )
                if (
                    existing
                    and existing["request_hash"] == request_hash
                    and existing["status"] == "completed"
                ):
                    return _stored_response(existing)
                raise CoachingRequestStoreUnavailable(
                    "coaching request claim was lost before completion"
                )
        except (
            CoachingRequestStoreUnavailable,
            ErasedCoachingSubject,
        ):
            raise
        except Exception as exc:
            raise CoachingRequestStoreUnavailable(
                "coaching response could not be persisted"
            ) from exc
    finally:
        await _close_quietly(connection)
