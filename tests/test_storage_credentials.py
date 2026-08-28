from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest

from brain_api.storage.r2 import R2Storage


STORAGE_ENV = (
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "R2_ENDPOINT",
    "R2_REGION",
    "R2_USE_DEFAULT_CREDENTIAL_CHAIN",
)


def _clear_storage_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in STORAGE_ENV:
        monkeypatch.delenv(name, raising=False)


def _capture_boto_client(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[object, dict[str, Any]]:
    sentinel = object()
    captured: dict[str, Any] = {}

    def client(service_name: str, **options: Any) -> object:
        captured["service_name"] = service_name
        captured.update(options)
        return sentinel

    monkeypatch.setattr(boto3, "client", client)
    return sentinel, captured


def test_explicit_r2_credentials_take_precedence_over_default_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_storage_env(monkeypatch)
    monkeypatch.setenv("R2_ACCOUNT_ID", "account-1")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "access-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret-key")
    monkeypatch.setenv("R2_BUCKET", "documents")
    monkeypatch.setenv("R2_ENDPOINT", "  ")
    monkeypatch.setenv("R2_USE_DEFAULT_CREDENTIAL_CHAIN", "true")
    sentinel, captured = _capture_boto_client(monkeypatch)

    storage = R2Storage()

    assert storage.configured() is True
    assert storage._c() is sentinel
    assert captured["service_name"] == "s3"
    assert captured["endpoint_url"] == (
        "https://account-1.r2.cloudflarestorage.com"
    )
    assert captured["region_name"] == "auto"
    assert captured["aws_access_key_id"] == "access-key"
    assert captured["aws_secret_access_key"] == "secret-key"
    assert captured["config"].signature_version == "s3v4"


def test_default_chain_omits_static_credentials_and_uses_aws_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_storage_env(monkeypatch)
    monkeypatch.setenv("R2_BUCKET", "documents")
    monkeypatch.setenv("R2_ENDPOINT", "https://s3.ap-south-1.amazonaws.com")
    monkeypatch.setenv("R2_REGION", "ap-south-1")
    monkeypatch.setenv("R2_USE_DEFAULT_CREDENTIAL_CHAIN", "YES")
    sentinel, captured = _capture_boto_client(monkeypatch)

    storage = R2Storage()

    assert storage.configured() is True
    assert storage._c() is sentinel
    assert captured["service_name"] == "s3"
    assert captured["endpoint_url"] == "https://s3.ap-south-1.amazonaws.com"
    assert captured["region_name"] == "ap-south-1"
    assert "aws_access_key_id" not in captured
    assert "aws_secret_access_key" not in captured


def test_aws_presigned_put_uses_the_csp_host_and_configured_signing_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_storage_env(monkeypatch)
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "test-access-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "test-secret-key")
    monkeypatch.setenv("R2_BUCKET", "documents")
    monkeypatch.setenv("R2_ENDPOINT", "https://s3.ap-south-1.amazonaws.com")
    monkeypatch.setenv("R2_REGION", "ap-south-1")

    url = R2Storage().presigned_put(
        key="resume/person-1/profile.pdf",
        content_type="application/pdf",
    )
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)

    assert parsed.netloc == "s3.ap-south-1.amazonaws.com"
    assert parsed.path == "/documents/resume/person-1/profile.pdf"
    assert "/ap-south-1/s3/aws4_request" in query["X-Amz-Credential"][0]
    assert query["X-Amz-SignedHeaders"] == ["content-type;host"]


@pytest.mark.parametrize(
    ("access_key", "secret_key"),
    (("access-key", ""), ("", "secret-key")),
)
def test_partial_explicit_credentials_fail_closed_even_with_default_chain(
    monkeypatch: pytest.MonkeyPatch,
    access_key: str,
    secret_key: str,
) -> None:
    _clear_storage_env(monkeypatch)
    monkeypatch.setenv("R2_BUCKET", "documents")
    monkeypatch.setenv("R2_ENDPOINT", "https://s3.ap-south-1.amazonaws.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", access_key)
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", secret_key)
    monkeypatch.setenv("R2_USE_DEFAULT_CREDENTIAL_CHAIN", "true")

    storage = R2Storage()

    assert storage.configured() is False
    with pytest.raises(RuntimeError, match="credential source"):
        storage._c()


def test_storage_requires_an_explicitly_selected_credential_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_storage_env(monkeypatch)
    monkeypatch.setenv("R2_BUCKET", "documents")
    monkeypatch.setenv("R2_ENDPOINT", "https://s3.ap-south-1.amazonaws.com")
    monkeypatch.setenv("R2_USE_DEFAULT_CREDENTIAL_CHAIN", "false")

    assert R2Storage().configured() is False


@pytest.mark.parametrize("missing_name", ("R2_BUCKET", "R2_ENDPOINT"))
def test_storage_requires_bucket_and_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    missing_name: str,
) -> None:
    _clear_storage_env(monkeypatch)
    monkeypatch.setenv("R2_BUCKET", "documents")
    monkeypatch.setenv("R2_ENDPOINT", "https://s3.ap-south-1.amazonaws.com")
    monkeypatch.setenv("R2_USE_DEFAULT_CREDENTIAL_CHAIN", "true")
    monkeypatch.delenv(missing_name)

    assert R2Storage().configured() is False
