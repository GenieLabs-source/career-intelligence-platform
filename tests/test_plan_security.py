from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

import brain_api.main as brain_main
from brain_api.coaching import plans


class _ReadConnection:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False

    async def fetch(self, *_args):
        return self.rows

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_stored_plan_cannot_override_authoritative_fields(monkeypatch):
    connection = _ReadConnection([
        {
            "id": "11111111-1111-4111-8111-111111111111",
            "status": "completed",
            "updated_at": datetime(2026, 8, 24, tzinfo=timezone.utc),
            "plan": json.dumps({
                "id": "');window.planXssExecuted=true;//",
                "status": 'active\" onmouseover="window.planXssExecuted=true',
                "updated_at": "attacker-controlled",
                "title": "<img src=x onerror=window.planXssExecuted=true>",
                "unknown": "not part of the plan contract",
                "action_points": [{
                    "title": "Ship a portfolio",
                    "status": 'pending\" autofocus onfocus="window.planXssExecuted=true',
                    "unknown": "discard me",
                }],
            }),
        }
    ])

    async def connect():
        return connection

    monkeypatch.setattr(plans, "connect", connect)

    result = await plans.get_all_plans("owner-person")

    assert result == [{
        "title": "<img src=x onerror=window.planXssExecuted=true>",
        "horizon": "",
        "summary": "",
        "action_points": [{
            "title": "Ship a portfolio",
            "why": "",
            "how": "",
            "done_when": "",
            "due_date": "",
            "status": "pending",
        }],
        "id": "11111111-1111-4111-8111-111111111111",
        "status": "completed",
        "updated_at": "2026-08-24T00:00:00+00:00",
    }]
    assert connection.closed is True


def test_plan_action_update_rejects_untrusted_status_and_index():
    with pytest.raises(ValidationError):
        brain_main.PlanActionUpdate(
            action_index=0,
            status='pending\" onfocus="window.planXssExecuted=true',
        )
    with pytest.raises(ValidationError):
        brain_main.PlanActionUpdate(action_index=-1, status="pending")
    with pytest.raises(ValidationError):
        brain_main.PlanActionUpdate(action_index=50, status="pending")


def test_plan_and_chat_mutations_require_retry_stable_request_ids():
    with pytest.raises(ValidationError):
        brain_main.PlanGenerateRequest(user_id="person-1", message="Build a roadmap")
    with pytest.raises(ValidationError):
        brain_main.ChatRequest(user_id="person-1", message="Coach me")

    assert brain_main.PlanGenerateRequest(
        user_id="person-1",
        message="Build a roadmap",
        request_id="request-1234",
    ).request_id == "request-1234"


@pytest.mark.asyncio
async def test_plan_reads_do_not_collapse_storage_outage_to_empty(monkeypatch):
    async def unavailable():
        raise OSError("database offline")

    monkeypatch.setattr(plans, "connect", unavailable)

    with pytest.raises(plans.PlanPersistenceUnavailable):
        await plans.get_active_plan("person-1")
    with pytest.raises(plans.PlanPersistenceUnavailable):
        await plans.get_all_plans("person-1")
    with pytest.raises(plans.PlanPersistenceUnavailable):
        await plans.get_plan_owner("11111111-1111-4111-8111-111111111111")


class _ActionConnection:
    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, *_args):
        return "person-1"

    async def fetchrow(self, *_args):
        return {"plan": json.dumps({"action_points": []})}

    async def close(self):
        return None


@pytest.mark.asyncio
async def test_missing_plan_action_is_not_reported_as_success(monkeypatch):
    connection = _ActionConnection()

    async def connect():
        return connection

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(plans, "connect", connect)
    monkeypatch.setattr(plans, "person_write_allowed", allowed)

    with pytest.raises(plans.PlanActionNotFound):
        await plans.update_action_status(
            "11111111-1111-4111-8111-111111111111",
            0,
            "done",
        )
