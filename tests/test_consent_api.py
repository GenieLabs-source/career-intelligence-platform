from __future__ import annotations

import pytest
from fastapi import HTTPException

import career_dna_service.main as main


@pytest.mark.asyncio
async def test_consent_api_grants_normalized_scope(monkeypatch):
    observed = {}

    async def fake_grant(person_id, purpose, scope, expires_days):
        observed.update({
            "person_id": person_id,
            "purpose": purpose,
            "scope": scope,
            "expires_days": expires_days,
        })
        return {"status": "consent_granted", **observed}

    monkeypatch.setattr(main, "grant_consent", fake_grant)
    response = await main.grant_behavioral_consent(main.ConsentRequest(
        person_id=" person-1 ",
        purpose="behavioral_profile",
        scope=["work_style", " work_style ", "motivators"],
        expires_days=90,
    ))

    assert response["status"] == "consent_granted"
    assert observed == {
        "person_id": "person-1",
        "purpose": "behavioral_profile",
        "scope": ["work_style", "motivators"],
        "expires_days": 90,
    }


@pytest.mark.asyncio
async def test_consent_api_rejects_blank_scope_without_storage_call(monkeypatch):
    async def should_not_run(*_args, **_kwargs):
        raise AssertionError("storage must not be called")

    monkeypatch.setattr(main, "grant_consent", should_not_run)
    with pytest.raises(HTTPException) as error:
        await main.grant_behavioral_consent(main.ConsentRequest(
            person_id="person-1",
            purpose="behavioral_profile",
            scope=["   "],
        ))

    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_consent_api_lists_and_revokes_explicit_purpose(monkeypatch):
    async def fake_list(person_id):
        return [{"purpose": "behavioral_profile", "granted": True}]

    async def fake_revoke(person_id, purpose):
        return {
            "status": "consent_revoked",
            "person_id": person_id,
            "purpose": purpose,
        }

    monkeypatch.setattr(main, "list_consent", fake_list)
    monkeypatch.setattr(main, "revoke_consent", fake_revoke)

    listed = await main.get_behavioral_consent("person-1")
    revoked = await main.revoke_behavioral_consent(
        "person-1", "behavioral_profile"
    )

    assert listed["consents"][0]["granted"] is True
    assert revoked == {
        "status": "consent_revoked",
        "person_id": "person-1",
        "purpose": "behavioral_profile",
    }


@pytest.mark.asyncio
async def test_consent_api_hides_storage_error_details(monkeypatch):
    async def fail(_person_id):
        raise RuntimeError("postgresql://secret@private-host")

    monkeypatch.setattr(main, "list_consent", fail)
    with pytest.raises(HTTPException) as error:
        await main.get_behavioral_consent("person-1")

    assert error.value.status_code == 503
    assert "secret" not in str(error.value.detail)


def test_documented_consent_routes_are_registered():
    paths = {(route.path, tuple(route.methods or ())) for route in main.app.routes}

    assert any(path == "/career-dna/consent" and "POST" in methods for path, methods in paths)
    assert any(
        path == "/career-dna/consent/{person_id}" and "GET" in methods
        for path, methods in paths
    )
    assert any(
        path == "/career-dna/consent/{person_id}/{purpose}" and "DELETE" in methods
        for path, methods in paths
    )
