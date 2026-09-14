from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from typing import Any, Sequence

from settings import Settings, settings as app_settings

from .providers import GenerationProvider, Message, create_provider
from .types import AIResponse, ProviderResponseError, extract_json, normalize_token_usage


class AIGateway:
    """Provider-neutral entry point for every text-generation task."""

    def __init__(
        self,
        config: Settings | None = None,
        provider: GenerationProvider | None = None,
    ):
        self.config = config or app_settings
        self._provider = provider

    @property
    def provider(self) -> GenerationProvider:
        if self._provider is None:
            self._provider = create_provider(self.config)
        return self._provider

    def is_configured(self) -> bool:
        try:
            return self.provider.is_configured()
        except Exception:
            return False

    async def generate(
        self,
        *,
        task: str = "default",
        user: str | None = None,
        messages: Sequence[Message] | None = None,
        system: str = "",
        max_tokens: int = 1024,
        temperature: float | None = None,
        model: str | None = None,
        reasoning: bool | None = None,
    ) -> AIResponse:
        if messages is None:
            if user is None:
                raise ValueError("Either user or messages must be provided")
            messages = [{"role": "user", "content": user}]
        if not messages:
            raise ValueError("At least one message is required")
        selected_model = model or self.config.model_for(task)
        response: AIResponse | None = None
        retry_count = 0
        for attempt in range(self.config.ai_max_retries + 1):
            try:
                response = await self.provider.generate(
                    model=selected_model,
                    messages=messages,
                    system=system,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    reasoning=reasoning,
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

        if response is None:  # pragma: no cover - loop either returns or raises
            raise ProviderResponseError("AI provider request failed")

        input_tokens, output_tokens, usage_metadata = normalize_token_usage(
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            messages=messages,
            system=system,
            response_text=response.text,
            metadata=response.metadata,
        )
        estimated_cost = self.config.estimate_cost(
            input_tokens,
            output_tokens,
            selected_model,
        )
        if not math.isfinite(estimated_cost) or estimated_cost < 0.0:
            raise ProviderResponseError(
                "AI provider cost estimate must be finite and non-negative"
            )
        provider_cost = response.metadata.get("provider_cost_usd")
        if provider_cost is None:
            settlement_cost = estimated_cost
            cost_source = "estimated"
        else:
            if isinstance(provider_cost, bool):
                raise ProviderResponseError(
                    "AI provider reported cost must be finite and non-negative"
                )
            try:
                settlement_cost = float(provider_cost)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ProviderResponseError(
                    "AI provider reported cost must be finite and non-negative"
                ) from exc
            if not math.isfinite(settlement_cost) or settlement_cost < 0.0:
                raise ProviderResponseError(
                    "AI provider reported cost must be finite and non-negative"
                )
            cost_source = "provider"
        return replace(
            response,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            metadata={
                **usage_metadata,
                "task": task,
                "retry_count": retry_count,
                # Keep the established field as the settlement amount consumed
                # by downstream budget code. The prospective model-price bound
                # remains separately observable when the provider reports the
                # exact post-call charge.
                "estimated_cost_usd": settlement_cost,
                "prospective_estimated_cost_usd": estimated_cost,
                "cost_source": cost_source,
            },
        )

    @staticmethod
    def _can_retry_without_billable_duplication(exc: ProviderResponseError) -> bool:
        if not exc.retryable or exc.billing_status == "billed":
            return False
        # Built-in providers reject rate-limited requests before generation.
        return exc.billing_status == "not_billed" or exc.status_code == 429

    async def generate_json(self, **kwargs: Any) -> tuple[Any, AIResponse]:
        response = await self.generate(**kwargs)
        try:
            return extract_json(response.text), response
        except ProviderResponseError as exc:
            exc.response = response
            raise


gateway = AIGateway()
