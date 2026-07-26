from __future__ import annotations

import pytest

from brain_api.agents import career_forecasting, prediction, research
from brain_api.orchestrator import agent_coordinator


class _Response:
    status_code = 200

    def json(self):
        return {"roles": [], "skills": [], "total_cases": 1}


class _RecordingClient:
    calls: list[tuple[str, str, dict]]

    def __init__(self, *args, **kwargs):
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return _Response()

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return _Response()


def _install_client(monkeypatch, module):
    clients: list[_RecordingClient] = []

    def factory(*args, **kwargs):
        client = _RecordingClient(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)
    monkeypatch.setattr(
        module,
        "internal_headers",
        lambda: {"X-Brain-Internal-Secret": "service-secret"},
    )
    return clients


@pytest.mark.asyncio
async def test_coordinator_authenticates_career_dna_profile_read(monkeypatch):
    clients = _install_client(monkeypatch, agent_coordinator)

    await agent_coordinator.AgentCoordinator()._fetch_career_dna_context("person-1")

    assert clients[0].calls[0][2]["headers"] == {
        "X-Brain-Internal-Secret": "service-secret",
    }


@pytest.mark.asyncio
async def test_research_tools_authenticate_career_dna_reads(monkeypatch):
    clients = _install_client(monkeypatch, research)

    await research.ResearchAgent()._call_tool(
        "get_career_dna",
        {},
        "person-1",
    )

    assert clients[0].calls[0][2]["headers"] == {
        "X-Brain-Internal-Secret": "service-secret",
    }


@pytest.mark.asyncio
async def test_prediction_authenticates_career_dna_read(monkeypatch):
    clients = _install_client(monkeypatch, prediction)

    await prediction.PredictionAgent()._fetch_career_dna("person-1")

    assert clients[0].calls[0][2]["headers"] == {
        "X-Brain-Internal-Secret": "service-secret",
    }


@pytest.mark.asyncio
async def test_forecasting_authenticates_trajectory_request(monkeypatch):
    clients = _install_client(monkeypatch, career_forecasting)

    await career_forecasting.CareerForecastingAgent()._fetch_trajectory(
        "Senior Engineer",
        "Staff Engineer",
    )

    assert clients[0].calls[0][2]["headers"] == {
        "X-Brain-Internal-Secret": "service-secret",
    }
