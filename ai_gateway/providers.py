from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any, Callable, Protocol, Sequence

import httpx

from settings import Settings

from .types import (
    AIResponse,
    ProviderConfigurationError,
    ProviderResponseError,
    UnknownProviderError,
    normalize_token_usage,
)


# A message's content is text, or a list of OpenAI-style parts when it carries
# an image ({"type": "image_url"}) or a document ({"type": "file"}). That is the
# shape OpenRouter and OpenAI accept as-is; the Anthropic adapter translates it.
Message = dict[str, Any]
_MISSING = object()


def _data_url_parts(url: str) -> tuple[str, str] | None:
    """("image/png", base64) from "data:image/png;base64,....", else None."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    header, separator, payload = url[5:].partition(",")
    media_type, _, encoding = header.partition(";")
    if not separator or encoding != "base64" or not media_type:
        return None
    return media_type, payload


def _anthropic_content(content: Any) -> Any:
    """Anthropic's block for each OpenAI-style part; text content unchanged."""
    if not isinstance(content, list):
        return content
    blocks: list[dict[str, Any]] = []
    for part in content:
        kind = part.get("type") if isinstance(part, Mapping) else None
        if kind == "image_url":
            decoded = _data_url_parts((part.get("image_url") or {}).get("url", ""))
            if decoded is None:
                raise ProviderResponseError(
                    "Only inline (data URL) images can be sent to this provider",
                    retryable=False,
                    billing_status="not_billed",
                )
            media_type, data = decoded
            blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": media_type, "data": data},
            })
        elif kind == "file":
            decoded = _data_url_parts((part.get("file") or {}).get("file_data", ""))
            if decoded is None:
                raise ProviderResponseError(
                    "Only inline (data URL) documents can be sent to this provider",
                    retryable=False,
                    billing_status="not_billed",
                )
            media_type, data = decoded
            blocks.append({
                "type": "document",
                "source": {"type": "base64", "media_type": media_type, "data": data},
            })
        else:
            blocks.append(dict(part) if isinstance(part, Mapping) else part)
    return blocks


def _configured_secret(value: str) -> bool:
    lowered = value.strip().lower()
    return bool(lowered and not lowered.startswith(("placeholder", "sk-ant-...", "sk-...")))


def _requires_api_key(provider: str, _base_url: str) -> bool:
    # First-party cloud adapters always authenticate. Generic compatible
    # endpoints may be private/self-hosted and retain their existing optional
    # bearer-token behavior.
    return provider in {"openai", "openrouter"}


def _transient_exception(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.TransportError)) or any(
        marker in name for marker in ("timeout", "connection", "ratelimit", "overloaded")
    )


_ERROR_DETAIL_LIMIT = 300
_logger = logging.getLogger("ai_gateway.providers")


def _log_provider_error(provider: str, status_code: int, response: Any) -> None:
    """Record why a provider rejected a call, without leaking it to callers.

    `ProviderResponseError` messages surface in API responses, so the body
    cannot go there. Ops still needs it: an exhausted balance and a per-key
    spend limit are both HTTP 402 and need opposite fixes.
    """
    detail = _provider_error_detail(response)
    _logger.warning(
        "provider_error provider=%s status=%d detail=%s",
        provider,
        status_code,
        detail.lstrip(": ") or "<no body>",
    )


def _provider_error_detail(response: Any) -> str:
    """Bounded, quoted excerpt of a provider's error body.

    Two different 402s need opposite fixes — an exhausted account balance versus
    a per-key spend limit — and only the body distinguishes them. Bounded
    because an error body is untrusted input that lands in logs, and a provider
    is free to echo arbitrary text back at us.
    """
    detail = ""
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping):
            detail = str(error.get("message") or error.get("type") or "")
        elif error:
            detail = str(error)
        if not detail:
            detail = str(payload.get("message") or "")
    if not detail:
        try:
            detail = str(response.text or "")
        except Exception:
            detail = ""
    detail = " ".join(detail.split())[:_ERROR_DETAIL_LIMIT].strip()
    return f": {detail}" if detail else ""


def _invalid_usage_error() -> ProviderResponseError:
    return ProviderResponseError(
        "AI provider returned invalid token usage",
        retryable=False,
    )


def _coerce_token_count(value: Any) -> int:
    if value is _MISSING or value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise _invalid_usage_error()

    try:
        if isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                raise _invalid_usage_error()
        elif isinstance(value, str):
            candidate = value.strip()
            if not candidate or not candidate.lstrip("+").isdigit():
                raise _invalid_usage_error()
            value = candidate
        parsed = int(value)
    except ProviderResponseError:
        raise
    except (OverflowError, TypeError, ValueError) as exc:
        raise _invalid_usage_error() from exc
    if parsed < 0:
        raise _invalid_usage_error()
    return parsed


def _anthropic_token_usage(usage: Any) -> tuple[int, int]:
    if usage is None:
        return 0, 0
    if isinstance(usage, Mapping):
        input_value = usage.get("input_tokens", _MISSING)
        output_value = usage.get("output_tokens", _MISSING)
    else:
        try:
            input_value = getattr(usage, "input_tokens", _MISSING)
            output_value = getattr(usage, "output_tokens", _MISSING)
        except Exception as exc:
            raise _invalid_usage_error() from exc
    if input_value is _MISSING and output_value is _MISSING:
        raise _invalid_usage_error()
    return _coerce_token_count(input_value), _coerce_token_count(output_value)


def _openai_token_usage(usage: Any) -> tuple[int, int]:
    if usage is None:
        return 0, 0
    if not isinstance(usage, Mapping):
        raise _invalid_usage_error()
    return (
        _coerce_token_count(usage.get("prompt_tokens", usage.get("input_tokens", 0))),
        _coerce_token_count(
            usage.get("completion_tokens", usage.get("output_tokens", 0))
        ),
    )


def _openai_response_model(payload: Mapping[str, Any], requested_model: str) -> str:
    value = payload.get("model")
    if value is None:
        return requested_model
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ProviderResponseError(
            "AI provider returned an invalid response model",
            retryable=False,
        )
    return value.strip()


def _provider_response_id(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("id")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ProviderResponseError(
            "AI provider returned an invalid response id",
            retryable=False,
        )
    return value.strip()


def _provider_reported_cost(usage: Any) -> float | None:
    if not isinstance(usage, Mapping) or "cost" not in usage:
        return None
    value = usage["cost"]
    if isinstance(value, bool):
        raise ProviderResponseError(
            "AI provider returned invalid reported cost",
            retryable=False,
        )
    try:
        cost = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ProviderResponseError(
            "AI provider returned invalid reported cost",
            retryable=False,
        ) from exc
    if not math.isfinite(cost) or cost < 0.0:
        raise ProviderResponseError(
            "AI provider returned invalid reported cost",
            retryable=False,
        )
    return cost


class GenerationProvider(Protocol):
    async def generate(
        self,
        *,
        model: str,
        messages: Sequence[Message],
        system: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: bool | None = None,
    ) -> AIResponse:
        ...

    def is_configured(self) -> bool:
        ...


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, config: Settings, client: Any | None = None):
        self._config = config
        if client is None:
            from anthropic import AsyncAnthropic

            kwargs: dict[str, Any] = {
                "api_key": config.ai_api_key,
                "timeout": config.ai_timeout_seconds,
                "max_retries": 0,
            }
            if config.ai_base_url:
                kwargs["base_url"] = config.ai_base_url
            client = AsyncAnthropic(**kwargs)
        self._client = client

    def is_configured(self) -> bool:
        return _configured_secret(self._config.ai_api_key)

    async def generate(
        self,
        *,
        model: str,
        messages: Sequence[Message],
        system: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: bool | None = None,
    ) -> AIResponse:
        if not self.is_configured():
            raise ProviderConfigurationError("The selected AI provider is not configured")

        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {**message, "content": _anthropic_content(message.get("content"))}
                if isinstance(message.get("content"), list)
                else message
                for message in messages
            ],
        }
        if system:
            request["system"] = system
        if temperature is not None:
            request["temperature"] = temperature
        if reasoning is not None:
            request["thinking"] = (
                {"type": "adaptive"} if reasoning else {"type": "disabled"}
            )

        try:
            response = await self._client.messages.create(**request)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            try:
                status_code = int(status_code) if status_code is not None else None
            except (TypeError, ValueError):
                status_code = None
            retryable = (
                status_code in {408, 409, 429}
                or (status_code is not None and status_code >= 500)
                or (status_code is None and _transient_exception(exc))
            )
            suffix = f" with HTTP {status_code}" if status_code is not None else ""
            raise ProviderResponseError(
                f"AI provider request failed{suffix}",
                status_code=status_code,
                retryable=retryable,
            ) from exc
        try:
            text = "".join(
                str(getattr(block, "text", ""))
                for block in getattr(response, "content", [])
                if getattr(block, "text", None) is not None
            ).strip()
        except (AttributeError, TypeError, ValueError) as exc:
            raise ProviderResponseError(
                "AI provider returned an invalid response shape",
                retryable=False,
            ) from exc
        if not text:
            raise ProviderResponseError("AI provider returned no text content")
        try:
            usage = getattr(response, "usage", None)
            stop_reason = getattr(response, "stop_reason", None)
        except Exception as exc:
            raise ProviderResponseError(
                "AI provider returned an invalid response shape",
                retryable=False,
            ) from exc
        input_tokens, output_tokens = _anthropic_token_usage(usage)
        input_tokens, output_tokens, metadata = normalize_token_usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            messages=messages,
            system=system,
            response_text=text,
            metadata={"stop_reason": stop_reason},
        )
        return AIResponse(
            text=text,
            provider=self.name,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            metadata=metadata,
        )


def _openai_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for block in value:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or ""))
            else:
                parts.append(str(getattr(block, "text", "")))
        return "".join(parts)
    return "" if value is None else str(value)


class OpenAICompatibleProvider:
    """Adapter for OpenAI and servers implementing its chat-completions API."""

    def __init__(
        self,
        config: Settings,
        client: httpx.AsyncClient | None = None,
        provider_name: str | None = None,
    ):
        self._config = config
        self.name = provider_name or config.ai_provider
        self._base_url = config.ai_base_url or self._default_base_url(self.name)
        self._client = client

    @staticmethod
    def _default_base_url(provider: str) -> str:
        if provider == "openai":
            return "https://api.openai.com/v1"
        if provider == "openrouter":
            return "https://openrouter.ai/api/v1"
        if provider in {"ollama", "local"}:
            return "http://host.docker.internal:11434/v1"
        return ""

    def is_configured(self) -> bool:
        if not self._base_url:
            return False
        if _requires_api_key(self.name, self._base_url):
            return _configured_secret(self._config.ai_api_key)
        return True

    def _endpoint(self) -> str:
        base = self._base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    async def generate(
        self,
        *,
        model: str,
        messages: Sequence[Message],
        system: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: bool | None = None,
    ) -> AIResponse:
        if not self.is_configured():
            raise ProviderConfigurationError("The selected AI provider is not configured")

        normalized_messages = list(messages)
        if system:
            normalized_messages = [
                {"role": self._config.instruction_role_for(model), "content": system},
                *normalized_messages,
            ]
        body: dict[str, Any] = {
            "model": model,
            "messages": normalized_messages,
        }
        body[self._config.max_tokens_field_for(model)] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature

        if self.name == "openrouter":
            body["usage"] = {"include": True}
            # Thinking is billed as output and drawn from the same max_tokens
            # the answer needs, so a caller that only wants a document copied
            # has to be able to say so. Models that cannot think ignore this.
            if reasoning is not None:
                body["reasoning"] = {"enabled": reasoning}
            provider_preferences = self._config.openrouter_provider_preferences(
                model=model,
            )
            if provider_preferences:
                body["provider"] = provider_preferences

        headers = {"Content-Type": "application/json"}
        if self._config.ai_api_key:
            headers["Authorization"] = f"Bearer {self._config.ai_api_key}"
        if self.name == "openrouter":
            headers.update(self._config.openrouter_headers())

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._config.ai_timeout_seconds)
        try:
            response = await client.post(self._endpoint(), headers=headers, json=body)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            # The provider explains itself in the body — "insufficient credits"
            # and "key spend limit reached" are both HTTP 402 and need opposite
            # fixes. Log it server-side so the cause is knowable, but keep it
            # out of the exception: that message reaches API responses, and
            # provider bodies may echo prompt content or upstream internals.
            _log_provider_error(self.name, status_code, exc.response)
            raise ProviderResponseError(
                f"AI provider request failed with HTTP {status_code}",
                status_code=status_code,
                retryable=status_code in {408, 409, 429} or status_code >= 500,
            ) from exc
        except httpx.TimeoutException as exc:
            raise ProviderResponseError(
                "AI provider request timed out",
                retryable=True,
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderResponseError(
                "AI provider request failed",
                retryable=isinstance(exc, httpx.TransportError),
            ) from exc
        finally:
            if owns_client:
                await client.aclose()

        try:
            choices = payload["choices"]
            choice = choices[0]
            text = _openai_content(choice["message"]["content"]).strip()
            finish_reason = choice.get("finish_reason")
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise ProviderResponseError(
                "AI provider returned an invalid response shape",
                retryable=False,
            ) from exc
        if not text:
            raise ProviderResponseError("AI provider returned no text content")

        try:
            usage = payload.get("usage")
        except AttributeError as exc:
            raise ProviderResponseError(
                "AI provider returned an invalid response shape",
                retryable=False,
            ) from exc
        input_tokens, output_tokens = _openai_token_usage(usage)
        response_model = _openai_response_model(payload, model)
        response_id = _provider_response_id(payload)
        reported_cost = _provider_reported_cost(usage)
        response_metadata: dict[str, Any] = {"finish_reason": finish_reason}
        if response_id is not None:
            response_metadata["provider_response_id"] = response_id
        if response_model != model:
            response_metadata["requested_model"] = model
        if reported_cost is not None:
            response_metadata["provider_cost_usd"] = reported_cost
        input_tokens, output_tokens, metadata = normalize_token_usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            messages=normalized_messages,
            system="",
            response_text=text,
            metadata=response_metadata,
        )
        return AIResponse(
            text=text,
            provider=self.name,
            model=response_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            metadata=metadata,
        )


ProviderFactory = Callable[[Settings], GenerationProvider]
_PROVIDER_FACTORIES: dict[str, ProviderFactory] = {}


def register_provider(name: str, factory: ProviderFactory, *, replace: bool = False) -> None:
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("Provider name is required")
    if normalized in _PROVIDER_FACTORIES and not replace:
        raise ValueError(f"AI provider '{normalized}' is already registered")
    _PROVIDER_FACTORIES[normalized] = factory


def create_provider(config: Settings) -> GenerationProvider:
    name = config.ai_provider.strip().lower()
    if name in _PROVIDER_FACTORIES:
        return _PROVIDER_FACTORIES[name](config)
    if name == "anthropic":
        return AnthropicProvider(config)
    if name in {"openai", "openrouter", "openai_compatible", "ollama", "local"}:
        return OpenAICompatibleProvider(config, provider_name=name)
    raise UnknownProviderError(
        f"No AI provider adapter is registered for '{name}'"
    )
