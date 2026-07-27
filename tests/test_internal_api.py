from __future__ import annotations

import pytest

from brain_api import internal_api


@pytest.mark.asyncio
async def test_career_dna_client_centralizes_url_auth_and_path_encoding(
    monkeypatch,
):
    service_secret = "release-service-secret"
    calls: list[tuple[str, str, dict]] = []
    client_options: list[dict] = []

    class Response:
        status_code = 200

    class Client:
        def __init__(self, **kwargs):
            client_options.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, **kwargs):
            calls.append(("get", url, kwargs))
            return Response()

    monkeypatch.setattr(internal_api.httpx, "AsyncClient", Client)
    monkeypatch.setenv("CAREER_DNA_SERVICE_URL", "http://career.test:9001/")
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", service_secret)

    await internal_api.career_dna_api.get_profile(
        "person/with space",
        timeout=7,
        fallback_to_summary=False,
    )

    assert calls == [
        (
            "get",
            "http://career.test:9001/career-dna/profile/person%2Fwith%20space",
            {},
        )
    ]
    assert client_options == [
        {
            "timeout": 7,
            "headers": {"X-Brain-Internal-Secret": service_secret},
        }
    ]


def test_internal_api_uses_release_service_secret_not_browser_session_secret(
    monkeypatch,
):
    monkeypatch.setenv("BRAIN_INTERNAL_SHARED_SECRET", "release-secret")
    monkeypatch.setenv("AUTH_SESSION_SECRET", "browser-session-secret-" + ("x" * 32))

    assert internal_api.career_service_headers() == {
        "X-Brain-Internal-Secret": "release-secret"
    }
