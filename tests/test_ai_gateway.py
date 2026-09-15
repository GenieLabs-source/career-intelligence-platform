from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import httpx
import pytest

from ai_gateway import (
    AIGateway,
    AIResponse,
    AnthropicProvider,
    EmbeddingBatchResponse,
    EmbeddingGateway,
    OpenAICompatibleEmbeddingProvider,
    OpenAICompatibleProvider,
    ProviderConfigurationError,
    ProviderResponseError,
    UnknownProviderError,
    register_embedding_provider,
    register_provider,
    extract_json,
)
from settings import Settings


class RecordingProvider:
    def __init__(self, text: str = '{"ok": true}'):
        self.text = text
        self.calls: list[dict] = []

    def is_configured(self) -> bool:
        return True

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return AIResponse(
            text=self.text,
            provider="recording",
            model=kwargs["model"],
            input_tokens=11,
            output_tokens=7,
        )


class FlakyProvider(RecordingProvider):
    def __init__(self, failures: int, *, retryable: bool = True):
        super().__init__()
        self.failures = failures
        self.retryable = retryable

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) <= self.failures:
            raise ProviderResponseError(
                "temporary failure",
                status_code=429 if self.retryable else 400,
                retryable=self.retryable,
            )
        return AIResponse(
            text=self.text,
            provider="flaky",
            model=kwargs["model"],
            input_tokens=11,
            output_tokens=7,
        )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"plain": true}', {"plain": True}),
        ('```json\n{"fenced": true}\n```', {"fenced": True}),
        ('```JSON\n[1, 2, 3]\n```', [1, 2, 3]),
        ('The result is {"nested": {"value": 4}}. Thanks.', {"nested": {"value": 4}}),
        ('First {"choice": 1} then {"choice": 2}', {"choice": 1}),
    ],
)
def test_extract_json_accepts_common_provider_output_formats(text, expected):
    assert extract_json(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        '{"truncated": true',
        '{"outer": {"risk_score": 0.0}',
    ],
)
def test_extract_json_rejects_empty_or_malformed_output(text):
    with pytest.raises(ProviderResponseError):
        extract_json(text)


@pytest.mark.asyncio
async def test_generate_json_parse_error_retains_billed_response_metadata():
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MODEL_DEFAULT": "custom-test-model",
        "AI_INPUT_COST_PER_MILLION": "1",
        "AI_OUTPUT_COST_PER_MILLION": "2",
    })
    gateway = AIGateway(config, provider=RecordingProvider('{"truncated": true'))

    with pytest.raises(ProviderResponseError) as error:
        await gateway.generate_json(user="test")

    assert error.value.response is not None
    assert error.value.response.input_tokens == 11
    assert error.value.response.output_tokens == 7
    assert error.value.response.metadata["estimated_cost_usd"] == pytest.approx(0.000025)


@pytest.mark.asyncio
async def test_gateway_routes_task_model_and_normalizes_user_message():
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MODEL_MATCHING": "cost-efficient-match-model",
    })
    provider = RecordingProvider()
    gateway = AIGateway(config, provider=provider)

    parsed, response = await gateway.generate_json(
        task="matching",
        system="Return JSON",
        user="Score this role",
        max_tokens=321,
    )

    assert parsed == {"ok": True}
    assert response.total_tokens == 18
    assert provider.calls == [{
        "model": "cost-efficient-match-model",
        "messages": [{"role": "user", "content": "Score this role"}],
        "system": "Return JSON",
        "max_tokens": 321,
        "temperature": None,
        # Unset: the provider's own default applies. Only a caller with a
        # reason to care - extraction, which must not spend its ceiling
        # thinking - says otherwise.
        "reasoning": None,
    }]


@pytest.mark.asyncio
async def test_gateway_retries_transient_errors_with_bounded_backoff(monkeypatch):
    delays: list[float] = []

    async def record_sleep(delay: float):
        delays.append(delay)

    gateway_module = importlib.import_module("ai_gateway.gateway")
    monkeypatch.setattr(gateway_module.asyncio, "sleep", record_sleep)
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MAX_RETRIES": "3",
        "AI_RETRY_BASE_SECONDS": "1",
        "AI_RETRY_MAX_SECONDS": "1.5",
    })
    provider = FlakyProvider(failures=3)

    response = await AIGateway(config, provider=provider).generate(user="retry me")

    assert len(provider.calls) == 4
    assert delays == [1.0, 1.5, 1.5]
    assert response.metadata["retry_count"] == 3


@pytest.mark.asyncio
async def test_gateway_does_not_retry_non_transient_errors():
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MAX_RETRIES": "5",
        "AI_RETRY_BASE_SECONDS": "0",
    })
    provider = FlakyProvider(failures=5, retryable=False)

    with pytest.raises(ProviderResponseError) as error:
        await AIGateway(config, provider=provider).generate(user="do not retry")

    assert len(provider.calls) == 1
    assert error.value.attempts == 1


@pytest.mark.asyncio
async def test_gateway_stops_after_configured_retry_limit():
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MAX_RETRIES": "2",
        "AI_RETRY_BASE_SECONDS": "0",
    })
    provider = FlakyProvider(failures=10)

    with pytest.raises(ProviderResponseError) as error:
        await AIGateway(config, provider=provider).generate(user="eventually stop")

    assert len(provider.calls) == 3
    assert error.value.attempts == 3


@pytest.mark.asyncio
async def test_gateway_retries_openai_rate_limit_without_duplicate_billing():
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, text="temporary")
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "recovered"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://model-host.test/v1",
        "AI_MAX_RETRIES": "1",
        "AI_RETRY_BASE_SECONDS": "0",
    })
    try:
        response = await AIGateway(
            config,
            provider=OpenAICompatibleProvider(config, client=client),
        ).generate(user="retry status")
    finally:
        await client.aclose()

    assert calls == 2
    assert response.text == "recovered"
    assert response.metadata["retry_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [408, 409, 500, 503])
async def test_gateway_does_not_retry_ambiguously_billable_http_failures(status_code):
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code, text="ambiguous failure")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://model-host.test/v1",
        "AI_MAX_RETRIES": "3",
        "AI_RETRY_BASE_SECONDS": "0",
    })
    try:
        with pytest.raises(ProviderResponseError) as error:
            await AIGateway(
                config,
                provider=OpenAICompatibleProvider(config, client=client),
            ).generate(user="do not duplicate a possibly billed generation")
    finally:
        await client.aclose()

    assert calls == 1
    assert error.value.attempts == 1


@pytest.mark.asyncio
async def test_gateway_does_not_retry_ambiguously_billable_read_timeout():
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("ambiguous timeout", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://model-host.test/v1",
        "AI_MAX_RETRIES": "1",
        "AI_RETRY_BASE_SECONDS": "0",
    })
    try:
        with pytest.raises(ProviderResponseError) as error:
            await AIGateway(
                config,
                provider=OpenAICompatibleProvider(config, client=client),
            ).generate(user="do not retry timeout")
    finally:
        await client.aclose()

    assert calls == 1
    assert error.value.attempts == 1


@pytest.mark.asyncio
async def test_custom_adapter_can_mark_failure_as_definitively_not_billed():
    class ExplicitBillingProvider(RecordingProvider):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise ProviderResponseError(
                    "provider rejected before generation",
                    status_code=503,
                    retryable=True,
                    billing_status="not_billed",
                )
            return AIResponse(
                text=self.text,
                provider="billing-aware",
                model=kwargs["model"],
                input_tokens=11,
                output_tokens=7,
            )

    provider = ExplicitBillingProvider()
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MAX_RETRIES": "1",
        "AI_RETRY_BASE_SECONDS": "0",
    })

    response = await AIGateway(config, provider=provider).generate(user="safe retry")

    assert len(provider.calls) == 2
    assert response.metadata["retry_count"] == 1


@pytest.mark.asyncio
async def test_explicitly_billed_rate_limit_is_not_retried():
    class BilledRateLimitProvider(RecordingProvider):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            raise ProviderResponseError(
                "billable failure",
                status_code=429,
                retryable=True,
                billing_status="billed",
            )

    provider = BilledRateLimitProvider()
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MAX_RETRIES": "3",
        "AI_RETRY_BASE_SECONDS": "0",
    })

    with pytest.raises(ProviderResponseError) as error:
        await AIGateway(config, provider=provider).generate(user="do not retry")

    assert len(provider.calls) == 1
    assert error.value.attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("input_tokens", "output_tokens", "metadata", "error_fragment"),
    [
        (float("nan"), 1, {}, "input_tokens"),
        (float("inf"), 1, {}, "input_tokens"),
        (-1, 1, {}, "input_tokens"),
        (1, float("-inf"), {}, "output_tokens"),
        (1, -1, {}, "output_tokens"),
        (1, 1, {"estimated_cost_usd": float("nan")}, "estimated_cost_usd"),
        (1, 1, {"estimated_cost_usd": float("inf")}, "estimated_cost_usd"),
        (1, 1, {"estimated_cost_usd": -0.01}, "estimated_cost_usd"),
        (1, 1, {"provider_cost_usd": float("nan")}, "reported cost"),
        (1, 1, {"provider_cost_usd": -0.01}, "reported cost"),
        (1, 1, {"provider_cost_usd": True}, "reported cost"),
    ],
)
async def test_gateway_rejects_invalid_accounting_from_custom_adapter(
    input_tokens,
    output_tokens,
    metadata,
    error_fragment,
):
    class InvalidAccountingProvider(RecordingProvider):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            return AIResponse(
                text='{"ok": true}',
                provider="invalid-accounting",
                model=kwargs["model"],
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                metadata=metadata,
            )

    provider = InvalidAccountingProvider()
    config = Settings.from_env({
        "AI_PROVIDER": "custom-test",
        "AI_MAX_RETRIES": "3",
    })

    with pytest.raises(ProviderResponseError, match=error_fragment) as error:
        await AIGateway(config, provider=provider).generate(user="validate accounting")

    assert error.value.retryable is False
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_custom_generation_provider_can_be_registered_without_gateway_changes():
    provider = RecordingProvider("```json\n{\"portable\": true}\n```")
    name = "registered-unit-provider"
    register_provider(name, lambda config: provider, replace=True)
    gateway = AIGateway(Settings.from_env({"AI_PROVIDER": name}))

    parsed, response = await gateway.generate_json(user="test")

    assert parsed == {"portable": True}
    assert response.provider == "recording"


@pytest.mark.asyncio
async def test_unknown_provider_fails_with_actionable_configuration_error():
    gateway = AIGateway(Settings.from_env({"AI_PROVIDER": "not-registered"}))

    assert gateway.is_configured() is False
    with pytest.raises(UnknownProviderError, match="not-registered"):
        await gateway.generate(user="test")


@pytest.mark.asyncio
async def test_anthropic_adapter_normalizes_text_and_token_usage():
    requests: list[dict] = []

    class Messages:
        async def create(self, **kwargs):
            requests.append(kwargs)
            return SimpleNamespace(
                content=[SimpleNamespace(text="first "), SimpleNamespace(text="second")],
                usage=SimpleNamespace(input_tokens=13, output_tokens=5),
                stop_reason="end_turn",
            )

    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "AI_API_KEY": "anthropic-unit-key",
    })
    provider = AnthropicProvider(config, client=SimpleNamespace(messages=Messages()))

    response = await provider.generate(
        model="anthropic-model",
        messages=[{"role": "user", "content": "hello"}],
        system="system",
        max_tokens=99,
    )

    assert response.text == "first second"
    assert response.input_tokens == 13
    assert response.output_tokens == 5
    assert response.metadata["usage_source"] == "provider"
    assert response.metadata["usage_estimated"] is False
    assert requests[0]["model"] == "anthropic-model"
    assert requests[0]["system"] == "system"


@pytest.mark.asyncio
async def test_anthropic_adapter_rejects_placeholder_key_without_network_call():
    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "AI_API_KEY": "sk-ant-...",
    })
    provider = AnthropicProvider(config, client=SimpleNamespace())

    with pytest.raises(ProviderConfigurationError):
        await provider.generate(
            model="model",
            messages=[{"role": "user", "content": "hello"}],
            system="",
            max_tokens=10,
        )


def test_anthropic_adapter_uses_configured_timeout(monkeypatch):
    observed: dict = {}

    class FakeAnthropicClient:
        def __init__(self, **kwargs):
            observed.update(kwargs)

    import anthropic

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeAnthropicClient)
    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "AI_API_KEY": "anthropic-unit-key",
        "AI_TIMEOUT_SECONDS": "7.5",
    })

    AnthropicProvider(config)

    assert observed["api_key"] == "anthropic-unit-key"
    assert observed["timeout"] == 7.5
    assert observed["max_retries"] == 0


@pytest.mark.asyncio
async def test_openai_compatible_adapter_uses_configured_endpoint_model_and_messages():
    observed: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["authorization"] = request.headers.get("Authorization")
        observed["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json={
            "choices": [{
                "message": {"content": [{"type": "text", "text": "portable response"}]},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 9, "completion_tokens": 4},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_API_KEY": "compatible-key",
        "AI_BASE_URL": "http://model-host.test/v1",
        "AI_MAX_TOKENS_FIELD": "max_completion_tokens",
        "AI_INSTRUCTION_ROLE": "developer",
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        response = await provider.generate(
            model="portable-model",
            messages=[{"role": "user", "content": "hello"}],
            system="system",
            max_tokens=44,
            temperature=0.2,
        )
    finally:
        await client.aclose()

    assert observed["url"] == "http://model-host.test/v1/chat/completions"
    assert observed["authorization"] == "Bearer compatible-key"
    assert observed["body"]["model"] == "portable-model"
    assert observed["body"]["messages"][0] == {"role": "developer", "content": "system"}
    assert observed["body"]["max_completion_tokens"] == 44
    assert response.text == "portable response"
    assert response.total_tokens == 13


@pytest.mark.asyncio
async def test_openrouter_adapter_applies_private_routing_and_settles_reported_cost():
    observed: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["authorization"] = request.headers.get("Authorization")
        observed["referer"] = request.headers.get("HTTP-Referer")
        observed["title"] = request.headers.get("X-OpenRouter-Title")
        observed["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "generation-safe-id",
            "model": "anthropic/claude-sonnet-4.6:resolved",
            "choices": [{"message": {"content": "routed"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 4,
                "cost": 0.0042,
            },
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "LLM_API_KEY": "shared-openrouter-key",
        "OPENROUTER_HTTP_REFERER": "https://coach.starity.co",
        "OPENROUTER_APP_TITLE": "Starity Career Coach",
        "OPENROUTER_DATA_COLLECTION": "deny",
        "OPENROUTER_ZDR": "true",
        "OPENROUTER_ALLOW_FALLBACKS": "true",
        "OPENROUTER_REQUIRE_PARAMETERS": "true",
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        response = await AIGateway(config, provider=provider).generate(
            model="anthropic/claude-sonnet-4.6",
            user="help with my career",
            max_tokens=80,
        )
    finally:
        await client.aclose()

    assert observed["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert observed["authorization"] == "Bearer shared-openrouter-key"
    assert observed["referer"] == "https://coach.starity.co"
    assert observed["title"] == "Starity Career Coach"
    assert observed["body"]["usage"] == {"include": True}
    assert observed["body"]["provider"] == {
        "data_collection": "deny",
        "zdr": True,
        "allow_fallbacks": True,
        "require_parameters": True,
        "max_price": {"prompt": 3.0, "completion": 15.0},
    }
    assert response.provider == "openrouter"
    assert response.model == "anthropic/claude-sonnet-4.6:resolved"
    assert response.metadata["requested_model"] == "anthropic/claude-sonnet-4.6"
    assert response.metadata["provider_response_id"] == "generation-safe-id"
    assert response.metadata["provider_cost_usd"] == pytest.approx(0.0042)
    assert response.metadata["estimated_cost_usd"] == pytest.approx(0.0042)
    assert response.metadata["cost_source"] == "provider"
    assert response.metadata["prospective_estimated_cost_usd"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_id", "response_model", "reported_cost", "error_fragment"),
    [
        ({"not": "an id"}, "anthropic/model", 0.001, "response id"),
        ("safe-id", {"not": "a model"}, 0.001, "response model"),
        ("safe-id", "   ", 0.001, "response model"),
        ("safe-id", "anthropic/model", "not-a-cost", "reported cost"),
        ("safe-id", "anthropic/model", -0.001, "reported cost"),
    ],
)
async def test_openrouter_rejects_invalid_response_accounting_metadata(
    response_id,
    response_model,
    reported_cost,
    error_fragment,
):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": response_id,
            "model": response_model,
            "choices": [{"message": {"content": "response"}}],
            "usage": {
                "prompt_tokens": 2,
                "completion_tokens": 1,
                "cost": reported_cost,
            },
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "LLM_API_KEY": "shared-openrouter-key",
    })
    try:
        with pytest.raises(ProviderResponseError, match=error_fragment):
            await OpenAICompatibleProvider(config, client=client).generate(
                model="anthropic/claude-sonnet-4.6",
                messages=[{"role": "user", "content": "hello"}],
                system="",
                max_tokens=10,
            )
    finally:
        await client.aclose()


@pytest.mark.parametrize("provider_name", ["openai", "openrouter"])
def test_first_party_openai_compatible_providers_require_a_key(provider_name):
    config = Settings.from_env({"AI_PROVIDER": provider_name})

    assert OpenAICompatibleProvider(config).is_configured() is False


def test_generic_openai_compatible_provider_preserves_optional_key_support():
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "https://private-model-host.example/v1",
    })

    assert OpenAICompatibleProvider(config).is_configured() is True


@pytest.mark.asyncio
async def test_openai_adapter_applies_transport_fields_per_model():
    observed: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        observed.append(__import__("json").loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai",
        "AI_API_KEY": "openai-unit-key",
        "AI_BASE_URL": "http://model-host.test/v1",
        "AI_MAX_TOKENS_FIELD": (
            '{"default":"max_completion_tokens","legacy-chat":"max_tokens"}'
        ),
        "AI_INSTRUCTION_ROLE": '{"default":"developer","legacy-chat":"system"}',
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        await provider.generate(
            model="reasoning-model",
            messages=[{"role": "user", "content": "first"}],
            system="modern instructions",
            max_tokens=40,
        )
        await provider.generate(
            model="legacy-chat",
            messages=[{"role": "user", "content": "second"}],
            system="legacy instructions",
            max_tokens=20,
        )
    finally:
        await client.aclose()

    assert observed[0]["messages"][0]["role"] == "developer"
    assert observed[0]["max_completion_tokens"] == 40
    assert "max_tokens" not in observed[0]
    assert observed[1]["messages"][0]["role"] == "system"
    assert observed[1]["max_tokens"] == 20
    assert "max_completion_tokens" not in observed[1]


@pytest.mark.asyncio
async def test_openai_adapter_uses_modern_transport_defaults():
    observed: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed.update(__import__("json").loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai",
        "AI_API_KEY": "openai-unit-key",
        "AI_BASE_URL": "http://model-host.test/v1",
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        response = await provider.generate(
            model="portable-model",
            messages=[{"role": "user", "content": "hello"}],
            system="instructions",
            max_tokens=44,
        )
    finally:
        await client.aclose()

    assert observed["messages"][0] == {
        "role": "developer",
        "content": "instructions",
    }
    assert observed["max_completion_tokens"] == 44
    assert "max_tokens" not in observed
    assert response.input_tokens > 0
    assert response.output_tokens > 0
    assert response.metadata["usage_source"] == "estimated"
    assert response.metadata["usage_estimated"] is True
    assert response.metadata["input_tokens_estimated"] is True
    assert response.metadata["output_tokens_estimated"] is True


@pytest.mark.asyncio
async def test_openai_compatible_http_error_does_not_expose_provider_body():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="secret provider diagnostic")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://model-host.test/v1",
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        with pytest.raises(ProviderResponseError) as error:
            await provider.generate(
                model="model",
                messages=[{"role": "user", "content": "hello"}],
                system="",
                max_tokens=10,
            )
    finally:
        await client.aclose()

    assert "HTTP 401" in str(error.value)
    assert "secret provider diagnostic" not in str(error.value)
    assert error.value.status_code == 401
    assert error.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "retryable"),
    [(403, False), (429, True), (500, True)],
)
async def test_openai_compatible_status_errors_are_typed(status_code, retryable):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="internal provider details")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://model-host.test/v1",
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        with pytest.raises(ProviderResponseError) as error:
            await provider.generate(
                model="model",
                messages=[{"role": "user", "content": "hello"}],
                system="",
                max_tokens=10,
            )
    finally:
        await client.aclose()

    assert error.value.status_code == status_code
    assert error.value.retryable is retryable
    assert "internal provider details" not in str(error.value)


@pytest.mark.asyncio
async def test_anthropic_adapter_wraps_sdk_errors_without_leaking_details():
    class Messages:
        async def create(self, **kwargs):
            error = RuntimeError("secret provider diagnostic")
            error.status_code = 429
            raise error

    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "AI_API_KEY": "anthropic-unit-key",
    })
    provider = AnthropicProvider(config, client=SimpleNamespace(messages=Messages()))

    with pytest.raises(ProviderResponseError) as error:
        await provider.generate(
            model="model",
            messages=[{"role": "user", "content": "hello"}],
            system="",
            max_tokens=10,
        )

    assert error.value.status_code == 429
    assert error.value.retryable is True
    assert "secret provider diagnostic" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        SimpleNamespace(input_tokens="not-a-number", output_tokens=1),
        SimpleNamespace(input_tokens=float("inf"), output_tokens=1),
        SimpleNamespace(input_tokens=-1, output_tokens=1),
        "opaque-usage",
    ],
)
async def test_anthropic_adapter_normalizes_malformed_usage_to_typed_error(usage):
    class Messages:
        async def create(self, **kwargs):
            return SimpleNamespace(
                content=[SimpleNamespace(text="response")],
                usage=usage,
                stop_reason="end_turn",
            )

    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "AI_API_KEY": "anthropic-unit-key",
    })
    provider = AnthropicProvider(config, client=SimpleNamespace(messages=Messages()))

    with pytest.raises(ProviderResponseError, match="token usage") as error:
        await provider.generate(
            model="model",
            messages=[{"role": "user", "content": "hello"}],
            system="",
            max_tokens=10,
        )

    assert error.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": "not-a-number", "completion_tokens": 1},
        {"prompt_tokens": float("nan"), "completion_tokens": 1},
        {"prompt_tokens": -1, "completion_tokens": 1},
        [1, 2],
    ],
)
async def test_openai_adapter_normalizes_malformed_usage_to_typed_error(usage):
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = {
            "choices": [{"message": {"content": "response"}, "finish_reason": "stop"}],
            "usage": usage,
        }
        return httpx.Response(
            200,
            content=json.dumps(payload, allow_nan=True).encode(),
            headers={"Content-Type": "application/json"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://model-host.test/v1",
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        with pytest.raises(ProviderResponseError, match="token usage") as error:
            await provider.generate(
                model="model",
                messages=[{"role": "user", "content": "hello"}],
                system="",
                max_tokens=10,
            )
    finally:
        await client.aclose()

    assert error.value.retryable is False


@pytest.mark.asyncio
async def test_gateway_does_not_retry_malformed_provider_usage():
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "response"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": "invalid", "completion_tokens": 1},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://model-host.test/v1",
        "AI_MAX_RETRIES": "3",
        "AI_RETRY_BASE_SECONDS": "0",
    })
    try:
        gateway = AIGateway(
            config,
            provider=OpenAICompatibleProvider(config, client=client),
        )
        with pytest.raises(ProviderResponseError) as error:
            await gateway.generate(user="do not multiply paid calls")
    finally:
        await client.aclose()

    assert calls == 1
    assert error.value.retryable is False
    assert error.value.attempts == 1


@pytest.mark.asyncio
async def test_embedding_adapter_validates_dimensions_and_preserves_order():
    observed: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed["body"] = __import__("json").loads(request.content)
        return httpx.Response(200, json={
            "data": [
                {"index": 1, "embedding": [4, 5, 6]},
                {"index": 0, "embedding": [1, 2, 3]},
            ]
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "openai_compatible",
        "EMBEDDING_BASE_URL": "http://embedding-host.test/v1",
        "EMBEDDING_MODEL": "embedding-model",
        "EMBEDDING_DIMENSIONS": "3",
    })
    provider = OpenAICompatibleEmbeddingProvider(config, client=client)
    try:
        batch = await provider.embed(
            model=config.embedding_model,
            inputs=["one", "two"],
            dimensions=config.embedding_dimensions,
        )
    finally:
        await client.aclose()

    assert observed["body"] == {
        "model": "embedding-model",
        "input": ["one", "two"],
        "dimensions": 3,
    }
    assert batch.vectors == [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]
    assert batch.input_tokens is None
    assert batch.metadata == {
        "usage_source": "unavailable",
        "usage_estimated": False,
    }


@pytest.mark.asyncio
async def test_embedding_adapter_preserves_provider_usage_metadata():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "data": [{"index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 17, "total_tokens": 17},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "openai_compatible",
        "EMBEDDING_BASE_URL": "http://embedding-host.test/v1",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
    })
    provider = OpenAICompatibleEmbeddingProvider(config, client=client)
    try:
        batch = await provider.embed(
            model=config.embedding_model,
            inputs=["career"],
            dimensions=2,
        )
    finally:
        await client.aclose()

    assert batch.input_tokens == 17
    assert batch.metadata == {
        "usage_source": "provider",
        "usage_estimated": False,
    }


@pytest.mark.asyncio
async def test_openrouter_embeddings_share_key_and_return_actual_model_and_cost():
    observed: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["authorization"] = request.headers.get("Authorization")
        observed["referer"] = request.headers.get("HTTP-Referer")
        observed["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "openai/text-embedding-3-large:resolved",
            "data": [{"index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 9, "total_tokens": 9, "cost": 0.0007},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "EMBEDDING_PROVIDER": "openrouter",
        "LLM_API_KEY": "shared-openrouter-key",
        "EMBEDDING_MODEL": "openai/text-embedding-3-large",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
        "OPENROUTER_HTTP_REFERER": "https://coach.starity.co",
        "OPENROUTER_DATA_COLLECTION": "deny",
        "OPENROUTER_ZDR": "true",
    })
    provider = OpenAICompatibleEmbeddingProvider(config, client=client)
    try:
        result = await EmbeddingGateway(
            config,
            provider=provider,
        ).embed_with_metadata("career")
    finally:
        await client.aclose()

    assert observed["url"] == "https://openrouter.ai/api/v1/embeddings"
    assert observed["authorization"] == "Bearer shared-openrouter-key"
    assert observed["referer"] == "https://coach.starity.co"
    assert observed["body"]["provider"] == {
        "data_collection": "deny",
        "zdr": True,
        "max_price": {"prompt": 0.13},
    }
    assert result.model == "openai/text-embedding-3-large:resolved"
    assert result.input_tokens == 9
    assert result.cost_usd == pytest.approx(0.0007)
    assert result.metadata["provider_cost_usd"] == pytest.approx(0.0007)
    assert result.metadata["estimated_cost_usd"] == pytest.approx(0.0007)
    assert result.metadata["cost_source"] == "provider"
    assert result.metadata["prospective_estimated_cost_usd"] == pytest.approx(
        9 * 0.13 / 1_000_000
    )


def test_first_party_embedding_providers_require_a_key():
    openai = Settings.from_env({"EMBEDDING_PROVIDER": "openai"})
    openrouter = Settings.from_env({"EMBEDDING_PROVIDER": "openrouter"})

    assert OpenAICompatibleEmbeddingProvider(openai).is_configured() is False
    assert OpenAICompatibleEmbeddingProvider(openrouter).is_configured() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "billing_status"),
    [(408, "unknown"), (429, "not_billed"), (500, "unknown")],
)
async def test_embedding_adapter_only_marks_rate_limits_as_not_billed(
    status_code,
    billing_status,
):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "temporary"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "openai_compatible",
        "EMBEDDING_BASE_URL": "http://embedding-host.test/v1",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
    })
    provider = OpenAICompatibleEmbeddingProvider(config, client=client)
    try:
        with pytest.raises(ProviderResponseError) as error:
            await provider.embed(
                model=config.embedding_model,
                inputs=["career"],
                dimensions=2,
            )
    finally:
        await client.aclose()

    assert error.value.status_code == status_code
    assert error.value.billing_status == billing_status
    assert error.value.retryable is True


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_value", ["nan", "inf", "-inf"])
async def test_embedding_adapter_rejects_non_finite_vector_values(invalid_value):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "data": [{"index": 0, "embedding": [invalid_value, 0.25]}]
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "openai_compatible",
        "EMBEDDING_BASE_URL": "http://embedding-host.test/v1",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
    })
    provider = OpenAICompatibleEmbeddingProvider(config, client=client)
    try:
        with pytest.raises(ProviderResponseError, match="non-finite") as error:
            await provider.embed(
                model=config.embedding_model,
                inputs=["one"],
                dimensions=2,
            )
    finally:
        await client.aclose()

    assert error.value.retryable is False


@pytest.mark.asyncio
async def test_custom_embedding_provider_can_be_registered():
    class CustomEmbeddingProvider:
        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            return [[0.1, 0.2]]

    name = "registered-embedding-provider"
    register_embedding_provider(name, lambda config: CustomEmbeddingProvider(), replace=True)
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": name,
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
    })

    assert await EmbeddingGateway(config).embed("career") == [0.1, 0.2]


@pytest.mark.asyncio
async def test_embedding_gateway_rejects_non_finite_values_from_custom_adapter():
    class CustomEmbeddingProvider:
        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            return [[0.1, float("nan")]]

    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
    })

    with pytest.raises(ProviderResponseError, match="non-finite") as error:
        await EmbeddingGateway(config, provider=CustomEmbeddingProvider()).embed("career")

    assert error.value.retryable is False


@pytest.mark.asyncio
async def test_embedding_gateway_retries_transient_provider_failures():
    class FlakyEmbeddingProvider:
        calls = 0

        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            self.calls += 1
            if self.calls < 3:
                raise ProviderResponseError(
                    "temporary",
                    retryable=True,
                    billing_status="not_billed",
                )
            return [[0.1, 0.2]]

    provider = FlakyEmbeddingProvider()
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
        "AI_MAX_RETRIES": "2",
        "AI_RETRY_BASE_SECONDS": "0",
    })

    vector = await EmbeddingGateway(config, provider=provider).embed("career")

    assert vector == [0.1, 0.2]
    assert provider.calls == 3


@pytest.mark.asyncio
async def test_embedding_gateway_does_not_retry_ambiguously_billable_failure():
    class AmbiguousEmbeddingProvider:
        calls = 0

        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            self.calls += 1
            raise ProviderResponseError("timeout", retryable=True)

    provider = AmbiguousEmbeddingProvider()
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
        "AI_MAX_RETRIES": "3",
        "AI_RETRY_BASE_SECONDS": "0",
    })

    with pytest.raises(ProviderResponseError) as error:
        await EmbeddingGateway(config, provider=provider).embed("career")

    assert provider.calls == 1
    assert error.value.attempts == 1


@pytest.mark.asyncio
async def test_embedding_gateway_exposes_usage_cost_and_retry_metadata():
    class MeteredEmbeddingProvider:
        name = "metered"

        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            from ai_gateway import EmbeddingBatchResponse

            return EmbeddingBatchResponse(
                vectors=[[0.1, 0.2]],
                input_tokens=25,
                metadata={"usage_source": "provider", "usage_estimated": False},
            )

    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_MODEL": "metered-embedding",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
        "AI_INPUT_COST_PER_MILLION": "99",
        "AI_MODEL_PRICING_JSON": '{"metered-embedding":{"input":88,"output":0}}',
        "EMBEDDING_INPUT_COST_PER_MILLION": "4",
    })

    result = await EmbeddingGateway(
        config,
        provider=MeteredEmbeddingProvider(),
    ).embed_with_metadata("career")

    assert result.vector == [0.1, 0.2]
    assert result.provider == "metered"
    assert result.model == "metered-embedding"
    assert result.input_tokens == 25
    assert result.cost_usd == pytest.approx(0.0001)
    assert result.metadata["retry_count"] == 0
    assert result.metadata["usage_source"] == "provider"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "error_fragment"),
    [
        ({"provider_cost_usd": float("nan")}, "reported cost"),
        ({"provider_cost_usd": -0.1}, "reported cost"),
        ({"response_model": {"invalid": True}}, "response model"),
    ],
)
async def test_embedding_gateway_rejects_invalid_provider_settlement_metadata(
    metadata,
    error_fragment,
):
    class Provider:
        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            return EmbeddingBatchResponse(
                vectors=[[0.1, 0.2]],
                input_tokens=3,
                metadata=metadata,
            )

    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
    })

    with pytest.raises(ProviderResponseError, match=error_fragment):
        await EmbeddingGateway(config, provider=Provider()).embed("career")


@pytest.mark.asyncio
async def test_embedding_gateway_batches_once_and_calculates_exact_known_cost():
    class MeteredBatchProvider:
        name = "metered-batch"

        def __init__(self):
            self.calls: list[dict] = []

        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            self.calls.append(kwargs)
            return EmbeddingBatchResponse(
                vectors=[[0.1, 0.2], [0.3, 0.4]],
                input_tokens=123,
                metadata={"usage_source": "provider"},
            )

    provider = MeteredBatchProvider()
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_MODEL": "metered-batch-model",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
        "EMBEDDING_INPUT_COST_PER_MILLION": "4.5",
    })

    result = await EmbeddingGateway(
        config,
        provider=provider,
    ).embed_batch_with_metadata(["career", "platform engineering"])

    assert len(provider.calls) == 1
    assert provider.calls[0]["inputs"] == ["career", "platform engineering"]
    assert result.vectors == [[0.1, 0.2], [0.3, 0.4]]
    assert result.input_tokens == 123
    assert result.cost_usd == pytest.approx(123 * 4.5 / 1_000_000)
    assert result.metadata["estimated_cost_usd"] == pytest.approx(
        123 * 4.5 / 1_000_000
    )
    assert result.metadata["call_count"] == 1
    assert result.metadata["item_count"] == 2


@pytest.mark.asyncio
async def test_embedding_gateway_does_not_invent_missing_batch_usage():
    class UnmeteredBatchProvider:
        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            return [[0.1, 0.2], [0.3, 0.4]]

    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
        "EMBEDDING_INPUT_COST_PER_MILLION": "4.5",
    })

    result = await EmbeddingGateway(
        config,
        provider=UnmeteredBatchProvider(),
    ).embed_batch_with_metadata(["career", "platform engineering"])

    assert result.input_tokens is None
    assert result.cost_usd is None
    assert result.metadata["usage_source"] == "unavailable"
    assert result.metadata["usage_estimated"] is False
    assert result.metadata["estimated_cost_usd"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vectors", "error"),
    [
        ([[0.1, 0.2]], "wrong vector count"),
        ([[0.1], [0.2]], "dimensions"),
        ([[0.1, 0.2], [0.3, float("nan")]], "non-finite"),
    ],
)
async def test_embedding_gateway_validates_every_batch_vector(vectors, error):
    class InvalidBatchProvider:
        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            return EmbeddingBatchResponse(vectors=vectors, input_tokens=5)

    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_DIMENSIONS": "2",
        "NEO4J_VECTOR_DIMENSIONS": "2",
    })

    with pytest.raises(ProviderResponseError, match=error):
        await EmbeddingGateway(
            config,
            provider=InvalidBatchProvider(),
        ).embed_batch(["career", "engineering"])


@pytest.mark.asyncio
async def test_embedding_gateway_rejects_vector_index_dimension_mismatch_before_call():
    class Provider:
        called = False

        def is_configured(self):
            return True

        async def embed(self, **kwargs):
            self.called = True
            return [[0.1, 0.2, 0.3]]

    provider = Provider()
    config = Settings.from_env({
        "EMBEDDING_PROVIDER": "custom",
        "EMBEDDING_DIMENSIONS": "3",
        "NEO4J_VECTOR_DIMENSIONS": "1536",
    })
    gateway = EmbeddingGateway(config, provider=provider)

    assert gateway.is_configured() is False
    with pytest.raises(ProviderConfigurationError, match="Neo4j"):
        await gateway.embed("career")
    assert provider.called is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reasoning", "expected"),
    [(False, {"enabled": False}), (True, {"enabled": True}), (None, None)],
)
async def test_openrouter_adapter_forwards_the_callers_reasoning_choice(
    reasoning, expected
):
    """Thinking is billed as output and drawn from the caller's max_tokens.

    A caller that only wants a document copied into a schema must be able to
    say so: on a model that thinks by default, the thinking spends the very
    ceiling the answer needs and the answer is cut off mid-object.
    """
    observed: dict = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        observed["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "copied"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        })

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "LLM_API_KEY": "shared-openrouter-key",
    })
    provider = OpenAICompatibleProvider(config, client=client)
    try:
        await AIGateway(config, provider=provider).generate(
            model="anthropic/claude-sonnet-5",
            user="resume text",
            max_tokens=80,
            reasoning=reasoning,
        )
    finally:
        await client.aclose()

    assert observed["body"].get("reasoning") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reasoning", "expected"),
    [
        (False, {"type": "disabled"}),
        (True, {"type": "adaptive"}),
        (None, None),
    ],
)
async def test_anthropic_adapter_forwards_the_callers_reasoning_choice(
    reasoning, expected
):
    requests: list[dict] = []

    class Messages:
        async def create(self, **kwargs):
            requests.append(kwargs)
            return SimpleNamespace(
                content=[SimpleNamespace(text="copied")],
                usage=SimpleNamespace(input_tokens=10, output_tokens=3),
                stop_reason="end_turn",
            )

    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "AI_API_KEY": "anthropic-unit-key",
    })
    provider = AnthropicProvider(config, client=SimpleNamespace(messages=Messages()))

    await provider.generate(
        model="claude-sonnet-5",
        messages=[{"role": "user", "content": "resume text"}],
        system="system",
        max_tokens=99,
        reasoning=reasoning,
    )

    assert requests[0].get("thinking") == expected
