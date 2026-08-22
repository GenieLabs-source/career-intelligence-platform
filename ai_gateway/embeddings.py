from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

import httpx

from settings import Settings, settings as app_settings

from .providers import (
    _configured_secret,
    _openai_response_model,
    _provider_reported_cost,
    _requires_api_key,
)
from .types import (
    ProviderConfigurationError,
    ProviderResponseError,
    UnknownProviderError,
)


class EmbeddingProvider(Protocol):
    async def embed(
        self,
        *,
        model: str,
        inputs: Sequence[str],
        dimensions: int | None,
    ) -> EmbeddingBatchResponse | list[list[float]]:
        ...

    def is_configured(self) -> bool:
        ...


@dataclass(frozen=True)
class EmbeddingBatchResponse:
    vectors: list[list[float]]
    input_tokens: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EmbeddingBatchResult:
    vectors: list[list[float]]
    provider: str
    model: str
    input_tokens: int | None
    cost_usd: float | None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EmbeddingResult:
    vector: list[float]
    provider: str
    model: str
    input_tokens: int | None
    cost_usd: float | None
    metadata: dict[str, Any] = field(default_factory=dict)


class OpenAICompatibleEmbeddingProvider:
    def __init__(
        self,
        config: Settings,
        client: httpx.AsyncClient | None = None,
        provider_name: str | None = None,
    ):
        self._config = config
        self.name = provider_name or config.embedding_provider
        self._base_url = config.embedding_base_url or self._default_base_url(self.name)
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
            return _configured_secret(self._config.embedding_api_key)
        return True

    def _endpoint(self) -> str:
        base = self._base_url.rstrip("/")
        return base if base.endswith("/embeddings") else f"{base}/embeddings"

    async def embed(
        self,
        *,
        model: str,
        inputs: Sequence[str],
        dimensions: int | None,
    ) -> EmbeddingBatchResponse:
        if not self.is_configured():
            raise ProviderConfigurationError("The selected embedding provider is not configured")

        body: dict[str, Any] = {"model": model, "input": list(inputs)}
        if dimensions is not None:
            body["dimensions"] = dimensions
        if self.name == "openrouter":
            provider_preferences = self._config.openrouter_provider_preferences(
                embedding=True,
            )
            if provider_preferences:
                body["provider"] = provider_preferences
        headers = {"Content-Type": "application/json"}
        if self._config.embedding_api_key:
            headers["Authorization"] = f"Bearer {self._config.embedding_api_key}"
        if self.name == "openrouter":
            headers.update(self._config.openrouter_headers())

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self._config.embedding_timeout_seconds
        )
        try:
            response = await client.post(self._endpoint(), headers=headers, json=body)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            raise ProviderResponseError(
                f"Embedding provider request failed with HTTP {status_code}",
                status_code=status_code,
                retryable=status_code in {408, 409, 429} or status_code >= 500,
                billing_status="not_billed" if status_code == 429 else "unknown",
            ) from exc
        except httpx.TimeoutException as exc:
            raise ProviderResponseError(
                "Embedding provider request timed out",
                retryable=True,
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderResponseError(
                "Embedding provider request failed",
                retryable=isinstance(exc, httpx.TransportError),
            ) from exc
        finally:
            if owns_client:
                await client.aclose()

        try:
            data = payload["data"]
            if not isinstance(data, list):
                raise TypeError("data must be a list")
            if len(data) != len(inputs):
                raise ProviderResponseError(
                    "Embedding provider returned the wrong vector count"
                )
            ordered: list[list[float] | None] = [None] * len(inputs)
            for position, item in enumerate(data):
                if not isinstance(item, dict):
                    raise TypeError("embedding item must be an object")
                index = item.get("index", position)
                if (
                    isinstance(index, bool)
                    or not isinstance(index, int)
                    or index < 0
                    or index >= len(inputs)
                    or ordered[index] is not None
                ):
                    raise ValueError("embedding item has an invalid index")
                vector = item["embedding"]
                if not isinstance(vector, (list, tuple)):
                    raise TypeError("embedding must be a list")
                ordered[index] = [float(value) for value in vector]
            if any(vector is None for vector in ordered):
                raise ValueError("embedding indexes are incomplete")
            vectors = [vector for vector in ordered if vector is not None]
        except ProviderResponseError:
            raise
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as exc:
            raise ProviderResponseError(
                "Embedding provider returned an invalid response shape"
            ) from exc
        if any(not math.isfinite(value) for vector in vectors for value in vector):
            raise ProviderResponseError(
                "Embedding provider returned non-finite vector values",
                retryable=False,
            )
        if dimensions is not None and any(len(vector) != dimensions for vector in vectors):
            raise ProviderResponseError("Embedding provider returned the wrong vector dimensions")
        usage = payload.get("usage")
        input_tokens, usage_metadata = _embedding_usage(usage)
        response_model = _openai_response_model(payload, model)
        if response_model != model:
            usage_metadata.update({
                "requested_model": model,
                "response_model": response_model,
            })
        reported_cost = _provider_reported_cost(usage)
        if reported_cost is not None:
            usage_metadata["provider_cost_usd"] = reported_cost
        return EmbeddingBatchResponse(
            vectors=vectors,
            input_tokens=input_tokens,
            metadata=usage_metadata,
        )


def _embedding_usage(usage: Any) -> tuple[int | None, dict[str, Any]]:
    if usage is None:
        return None, {"usage_source": "unavailable", "usage_estimated": False}
    if not isinstance(usage, dict):
        raise ProviderResponseError(
            "Embedding provider returned invalid token usage",
            retryable=False,
    )
    raw_tokens = usage.get("prompt_tokens", usage.get("input_tokens", usage.get("total_tokens")))
    if raw_tokens is None:
        return None, {"usage_source": "unavailable", "usage_estimated": False}
    if (
        isinstance(raw_tokens, bool)
        or not isinstance(raw_tokens, (int, float))
        or not math.isfinite(float(raw_tokens))
        or raw_tokens < 0
        or not float(raw_tokens).is_integer()
    ):
        raise ProviderResponseError(
            "Embedding provider returned invalid token usage",
            retryable=False,
        )
    tokens = int(raw_tokens)
    return tokens, {"usage_source": "provider", "usage_estimated": False}


EmbeddingProviderFactory = Callable[[Settings], EmbeddingProvider]
_EMBEDDING_FACTORIES: dict[str, EmbeddingProviderFactory] = {}


def register_embedding_provider(
    name: str,
    factory: EmbeddingProviderFactory,
    *,
    replace: bool = False,
) -> None:
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("Embedding provider name is required")
    if normalized in _EMBEDDING_FACTORIES and not replace:
        raise ValueError(f"Embedding provider '{normalized}' is already registered")
    _EMBEDDING_FACTORIES[normalized] = factory


def _create_embedding_provider(config: Settings) -> EmbeddingProvider:
    name = config.embedding_provider.strip().lower()
    if name in _EMBEDDING_FACTORIES:
        return _EMBEDDING_FACTORIES[name](config)
    if name in {"openai", "openrouter", "openai_compatible", "ollama", "local"}:
        return OpenAICompatibleEmbeddingProvider(config, provider_name=name)
    raise UnknownProviderError(
        f"No embedding provider adapter is registered for '{name}'"
    )


class EmbeddingGateway:
    def __init__(
        self,
        config: Settings | None = None,
        provider: EmbeddingProvider | None = None,
    ):
        self.config = config or app_settings
        self._provider = provider

    @property
    def provider(self) -> EmbeddingProvider:
        if self._provider is None:
            self._provider = _create_embedding_provider(self.config)
        return self._provider

    def is_configured(self) -> bool:
        configured_dimensions = self.config.embedding_dimensions
        if (
            configured_dimensions is not None
            and configured_dimensions != self.config.neo4j_vector_dimensions
        ):
            return False
        try:
            return self.provider.is_configured()
        except Exception:
            return False

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_with_metadata(text)).vector

    async def embed_with_metadata(self, text: str) -> EmbeddingResult:
        batch = await self.embed_batch_with_metadata([text])
        return EmbeddingResult(
            vector=batch.vectors[0],
            provider=batch.provider,
            model=batch.model,
            input_tokens=batch.input_tokens,
            cost_usd=batch.cost_usd,
            metadata=dict(batch.metadata),
        )

    async def embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        return (await self.embed_batch_with_metadata(texts)).vectors

    async def embed_batch_with_metadata(
        self,
        texts: Sequence[str],
    ) -> EmbeddingBatchResult:
        if isinstance(texts, (str, bytes)):
            raise TypeError("Embedding batch inputs must be a sequence of strings")
        try:
            inputs = list(texts)
        except TypeError as exc:
            raise TypeError(
                "Embedding batch inputs must be a sequence of strings"
            ) from exc
        if any(not isinstance(text, str) for text in inputs):
            raise TypeError("Every embedding batch input must be a string")

        if not inputs:
            return EmbeddingBatchResult(
                vectors=[],
                provider=self.config.embedding_provider,
                model=self.config.embedding_model,
                input_tokens=0,
                cost_usd=0.0,
                metadata={
                    "usage_source": "not_applicable",
                    "usage_estimated": False,
                    "retry_count": 0,
                    "call_count": 0,
                    "item_count": 0,
                    "estimated_cost_usd": 0.0,
                },
            )

        configured_dimensions = self.config.embedding_dimensions
        expected_dimensions = self.config.neo4j_vector_dimensions
        if (
            configured_dimensions is not None
            and configured_dimensions != expected_dimensions
        ):
            raise ProviderConfigurationError(
                "Embedding dimensions do not match the Neo4j vector indexes"
            )
        batch: EmbeddingBatchResponse | None = None
        retry_count = 0
        for attempt in range(self.config.ai_max_retries + 1):
            try:
                provider_result = await self.provider.embed(
                    model=self.config.embedding_model,
                    inputs=inputs,
                    dimensions=self.config.embedding_dimensions,
                )
                batch = provider_result if isinstance(
                    provider_result, EmbeddingBatchResponse
                ) else EmbeddingBatchResponse(
                    vectors=provider_result,
                    input_tokens=None,
                    metadata={
                        "usage_source": "unavailable",
                        "usage_estimated": False,
                    },
                )
                retry_count = attempt
                break
            except ProviderResponseError as exc:
                exc.attempts = attempt + 1
                if (
                    not self._can_retry_without_billable_duplication(exc)
                    or attempt >= self.config.ai_max_retries
                ):
                    raise
                delay = min(
                    self.config.ai_retry_base_seconds * (2 ** attempt),
                    self.config.ai_retry_max_seconds,
                )
                if delay > 0:
                    await asyncio.sleep(delay)

        if batch is None:  # pragma: no cover - loop either returns or raises
            raise ProviderResponseError("Embedding provider request failed")
        vectors = self._validate_vectors(
            batch.vectors,
            expected_count=len(inputs),
            expected_dimensions=expected_dimensions,
        )
        input_tokens = self._validate_input_tokens(batch.input_tokens)
        if not isinstance(batch.metadata, dict):
            raise ProviderResponseError(
                "Embedding provider returned invalid embedding metadata",
                retryable=False,
            )
        usage_metadata = dict(batch.metadata)
        if input_tokens is None:
            usage_metadata.update({
                "usage_source": "unavailable",
                "usage_estimated": False,
            })
            prospective_cost_usd = None
        else:
            usage_source = str(usage_metadata.get("usage_source") or "provider")
            usage_metadata.update({
                "usage_source": usage_source,
                "usage_estimated": bool(
                    usage_metadata.get("usage_estimated", False)
                    or usage_source.casefold() in {"estimated", "mixed"}
                ),
            })
            prospective_cost_usd = self.config.estimate_embedding_cost(input_tokens)
            if (
                not math.isfinite(prospective_cost_usd)
                or prospective_cost_usd < 0.0
            ):
                raise ProviderResponseError(
                    "Embedding provider cost estimate must be finite and non-negative",
                    retryable=False,
                )

        provider_cost_usd = self._validate_provider_cost(
            usage_metadata.get("provider_cost_usd")
        )
        cost_usd = (
            provider_cost_usd
            if provider_cost_usd is not None
            else prospective_cost_usd
        )
        if provider_cost_usd is not None:
            cost_source = "provider"
        elif prospective_cost_usd is not None:
            cost_source = "estimated"
        else:
            cost_source = "unavailable"
        actual_model = self._validate_response_model(
            usage_metadata.get("response_model"),
            self.config.embedding_model,
        )

        return EmbeddingBatchResult(
            vectors=vectors,
            provider=str(getattr(self.provider, "name", self.config.embedding_provider)),
            model=actual_model,
            input_tokens=input_tokens,
            cost_usd=cost_usd,
            metadata={
                **usage_metadata,
                "retry_count": retry_count,
                "call_count": retry_count + 1,
                "item_count": len(inputs),
                "estimated_cost_usd": cost_usd,
                "prospective_estimated_cost_usd": prospective_cost_usd,
                "cost_source": cost_source,
            },
        )

    @staticmethod
    def _validate_provider_cost(value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ProviderResponseError(
                "Embedding provider reported cost must be finite and non-negative",
                retryable=False,
            )
        try:
            cost = float(value)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ProviderResponseError(
                "Embedding provider reported cost must be finite and non-negative",
                retryable=False,
            ) from exc
        if not math.isfinite(cost) or cost < 0.0:
            raise ProviderResponseError(
                "Embedding provider reported cost must be finite and non-negative",
                retryable=False,
            )
        return cost

    @staticmethod
    def _validate_response_model(value: Any, configured_model: str) -> str:
        if value is None:
            return configured_model
        if not isinstance(value, str) or not value.strip() or len(value) > 512:
            raise ProviderResponseError(
                "Embedding provider returned an invalid response model",
                retryable=False,
            )
        return value.strip()

    @staticmethod
    def _validate_vectors(
        vectors: Any,
        *,
        expected_count: int,
        expected_dimensions: int,
    ) -> list[list[float]]:
        if not isinstance(vectors, (list, tuple)):
            raise ProviderResponseError(
                "Embedding provider returned an invalid vector batch",
                retryable=False,
            )
        if len(vectors) != expected_count:
            raise ProviderResponseError(
                "Embedding provider returned the wrong vector count",
                retryable=False,
            )

        normalized_vectors: list[list[float]] = []
        for vector in vectors:
            if not isinstance(vector, (list, tuple)):
                raise ProviderResponseError(
                    "Embedding provider returned an invalid vector",
                    retryable=False,
                )
            if len(vector) != expected_dimensions:
                raise ProviderResponseError(
                    "Embedding dimensions do not match the Neo4j vector indexes",
                    retryable=False,
                )
            try:
                if any(isinstance(value, bool) for value in vector):
                    raise TypeError("boolean vector value")
                normalized = [float(value) for value in vector]
            except (OverflowError, TypeError, ValueError) as exc:
                raise ProviderResponseError(
                    "Embedding provider returned an invalid vector",
                    retryable=False,
                ) from exc
            if any(not math.isfinite(value) for value in normalized):
                raise ProviderResponseError(
                    "Embedding provider returned non-finite vector values",
                    retryable=False,
                )
            normalized_vectors.append(normalized)
        return normalized_vectors

    @staticmethod
    def _validate_input_tokens(input_tokens: Any) -> int | None:
        if input_tokens is None:
            return None
        if (
            isinstance(input_tokens, bool)
            or not isinstance(input_tokens, (int, float))
            or not math.isfinite(float(input_tokens))
            or input_tokens < 0
            or not float(input_tokens).is_integer()
        ):
            raise ProviderResponseError(
                "Embedding provider returned invalid input_tokens; expected a "
                "non-negative integer",
                retryable=False,
            )
        return int(input_tokens)

    @staticmethod
    def _can_retry_without_billable_duplication(exc: ProviderResponseError) -> bool:
        if not exc.retryable or exc.billing_status == "billed":
            return False
        return exc.billing_status == "not_billed" or exc.status_code == 429
