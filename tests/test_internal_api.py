from __future__ import annotations

import pytest

from authn import SessionConfig, internal_service_headers
from brain_api import internal_api


@pytest.mark.asyncio
async def test_career_dna_client_centralizes_url_auth_and_path_encoding(
    monkeypatch,
):
    config = SessionConfig(
        secret="internal-api-test-secret-" + ("x" * 48),
        ttl_seconds=3600,
        required=True,
    )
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

    monkeypatch.setattr(internal_api, "_session_config", config)
    monkeypatch.setattr(internal_api.httpx, "AsyncClient", Client)
    monkeypatch.setenv("CAREER_DNA_SERVICE_URL", "http://career.test:9001/")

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
            "headers": internal_service_headers(config),
        }
    ]


def test_brain_career_dna_http_transport_exists_only_in_central_client():
    root = internal_api.__file__
    assert root is not None

    import pathlib

    brain_root = pathlib.Path(root).resolve().parent
    transport_owners = []
    for path in brain_root.rglob("*.py"):
        if "httpx.AsyncClient" in path.read_text():
            transport_owners.append(path.relative_to(brain_root).as_posix())

    assert transport_owners == ["internal_api.py"]
