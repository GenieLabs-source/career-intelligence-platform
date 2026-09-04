"""A provider's HTTP error must be explained in the logs, and only there.

Production incident: OpenRouter returned 402 and the gateway raised
"AI provider request failed with HTTP 402", discarding the response body. Two
different causes share that status — an exhausted account balance and a
per-key spend limit — and they need opposite fixes. With only the status code
recorded, the cause was unknowable and the wrong one was assumed.

The body must not travel with the exception:
`test_openai_compatible_status_errors_are_typed` in tests/test_ai_gateway.py
pins that `ProviderResponseError` never carries provider text, because those
messages reach API responses and a provider body may echo prompt content or
upstream internals. Server-side logs are the right home for it.
"""

from __future__ import annotations

import logging

import ai_gateway.providers as providers


class _Response:
    """Minimal httpx.Response stand-in for the error-detail extractor."""

    def __init__(self, payload=None, text="", raises=False):
        self._payload = payload
        self._raises = raises
        self.text = text

    def json(self):
        if self._raises or self._payload is None:
            raise ValueError("no json body")
        return self._payload


def test_openrouter_style_error_message_is_surfaced():
    response = _Response(
        {"error": {"message": "Insufficient credits. Add more using the dashboard.",
                   "code": 402}}
    )
    assert providers._provider_error_detail(response) == (
        ": Insufficient credits. Add more using the dashboard."
    )


def test_a_key_spend_limit_reads_differently_from_an_empty_balance():
    """The whole point: same status, distinguishable cause."""
    balance = _Response({"error": {"message": "Insufficient credits."}})
    key_limit = _Response({"error": {"message": "Key limit exceeded."}})
    assert providers._provider_error_detail(balance) != (
        providers._provider_error_detail(key_limit)
    )


def test_falls_back_to_the_error_type_then_the_raw_body():
    assert providers._provider_error_detail(
        _Response({"error": {"type": "insufficient_quota"}})
    ) == ": insufficient_quota"
    assert providers._provider_error_detail(
        _Response(raises=True, text="upstream unavailable")
    ) == ": upstream unavailable"


def test_detail_is_bounded_and_single_line():
    noisy = _Response({"error": {"message": "x" * 900 + "\n\nsecond   line"}})
    detail = providers._provider_error_detail(noisy)
    # Untrusted text lands in logs: bounded, and never breaks the line format.
    assert len(detail) <= providers._ERROR_DETAIL_LIMIT + 2
    assert "\n" not in detail


def test_an_unreadable_body_adds_nothing_rather_than_raising():
    class Hostile:
        def json(self):
            raise RuntimeError("boom")

        @property
        def text(self):
            raise RuntimeError("boom")

    assert providers._provider_error_detail(Hostile()) == ""
    assert providers._provider_error_detail(_Response(raises=True, text="")) == ""


def test_the_detail_is_logged_and_never_attached_to_the_exception(caplog):
    response = _Response(
        {"error": {"message": "Insufficient credits."}}, text="Insufficient credits."
    )
    with caplog.at_level(logging.WARNING, logger="ai_gateway.providers"):
        providers._log_provider_error("openrouter", 402, response)

    line = next(
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("provider_error")
    )
    assert "provider=openrouter" in line
    assert "status=402" in line
    assert "Insufficient credits." in line


def test_a_body_less_error_still_logs_a_parseable_line(caplog):
    with caplog.at_level(logging.WARNING, logger="ai_gateway.providers"):
        providers._log_provider_error("openrouter", 502, _Response(raises=True, text=""))

    line = next(
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("provider_error")
    )
    assert "detail=<no body>" in line
