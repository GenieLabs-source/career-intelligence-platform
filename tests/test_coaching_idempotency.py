from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from brain_api.coaching import idempotency
from brain_api import privacy_consent


ROOT = Path(__file__).resolve().parents[1]


class _Connection:
    def __init__(self):
        self.rows = {}
        self.closed = False
        self.in_transaction = False
        self.transaction_count = 0

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        self.transaction_count += 1
        try:
            yield
        finally:
            self.in_transaction = False

    async def execute(self, sql, *args):
        if "DELETE FROM coaching_request_results" in sql:
            person_id, request_type, request_id, request_hash, claim_token = args
            key = (person_id, request_type, request_id)
            row = self.rows.get(key)
            if (
                row
                and row["request_hash"] == request_hash
                and row["claim_token"] == claim_token
                and row["status"] == "pending"
            ):
                del self.rows[key]
            return "DELETE 1"
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        person_id, request_type, request_id = args[:3]
        key = (person_id, request_type, request_id)
        if "INSERT INTO coaching_request_results" in sql:
            if key in self.rows:
                return None
            request_hash, claim_token = args[3:5]
            row = {
                "request_hash": request_hash,
                "status": "pending",
                "response": None,
                "claim_token": claim_token,
            }
            self.rows[key] = row
            return dict(row)
        if "SET claim_token=" in sql:
            return None
        if "SET status='completed'" in sql:
            import json

            request_hash, claim_token, response = args[3:6]
            row = self.rows.get(key)
            if (
                not row
                or row["request_hash"] != request_hash
                or row["claim_token"] != claim_token
                or row["status"] != "pending"
            ):
                return None
            row["status"] = "completed"
            row["response"] = json.loads(response)
            return dict(row)
        if "SELECT request_hash, status, response" in sql:
            row = self.rows.get(key)
            return dict(row) if row else None
        raise AssertionError(sql)

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_chat_response_replays_without_repeating_operation(monkeypatch):
    connection = _Connection()
    calls = 0

    async def connect():
        return connection

    async def allowed(_connection, person_id):
        assert person_id == "person-1"
        return True

    async def operation():
        nonlocal calls
        assert connection.in_transaction is False
        calls += 1
        return {"status_code": 200, "body": {"reply": "Hello", "session_id": "s1"}}

    monkeypatch.setattr(idempotency, "connect", connect)
    monkeypatch.setattr(idempotency, "person_write_allowed", allowed)

    first = await idempotency.run_once(
        person_id="person-1",
        request_type="brain_chat",
        request_id="request-1234",
        request_hash="hash-1",
        operation=operation,
    )
    second = await idempotency.run_once(
        person_id="person-1",
        request_type="brain_chat",
        request_id="request-1234",
        request_hash="hash-1",
        operation=operation,
    )

    assert second == first
    assert calls == 1
    assert connection.transaction_count == 3

    with pytest.raises(idempotency.CoachingRequestConflict):
        await idempotency.run_once(
            person_id="person-1",
            request_type="brain_chat",
            request_id="request-1234",
            request_hash="different-hash",
            operation=operation,
        )


def test_coaching_replay_rows_are_migrated_and_erased_with_the_person():
    migration = (
        ROOT
        / "infra"
        / "postgres"
        / "migrations"
        / "012_coaching_request_idempotency.sql"
    ).read_text()
    assert "CREATE TABLE IF NOT EXISTS coaching_request_results" in migration
    assert "PRIMARY KEY (person_id, request_type, request_id)" in migration
    assert "claim_token" in migration
    assert "ADD COLUMN IF NOT EXISTS request_hash TEXT" in migration
    assert "coaching_plans_request_id_idx" in migration
    assert "coaching_request_results" in privacy_consent._PERSON_TABLES


@pytest.mark.asyncio
async def test_failed_operation_releases_claim_for_immediate_retry(monkeypatch):
    connection = _Connection()
    attempts = 0

    async def connect():
        return connection

    async def allowed(_connection, _person_id):
        return True

    async def operation():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("provider unavailable")
        return {"status_code": 200, "body": {"reply": "recovered"}}

    monkeypatch.setattr(idempotency, "connect", connect)
    monkeypatch.setattr(idempotency, "person_write_allowed", allowed)

    with pytest.raises(idempotency.CoachingOperationUnavailable):
        await idempotency.run_once(
            person_id="person-1",
            request_type="brain_chat",
            request_id="request-1234",
            request_hash="hash-1",
            operation=operation,
        )

    assert connection.rows == {}
    result = await idempotency.run_once(
        person_id="person-1",
        request_type="brain_chat",
        request_id="request-1234",
        request_hash="hash-1",
        operation=operation,
    )
    assert result["body"]["reply"] == "recovered"
