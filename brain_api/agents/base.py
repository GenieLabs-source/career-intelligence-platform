from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Any

from ai_gateway import gateway
from settings import settings as app_settings

from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage


class CostBudgetExceeded(RuntimeError):
    """Raised before an AI call when its bounded cost cannot fit the allowance."""

    def __init__(self, *, required_usd: float, remaining_usd: float):
        super().__init__(
            f"AI call requires up to ${required_usd:.8f}, but only "
            f"${remaining_usd:.8f} remains"
        )
        self.required_usd = required_usd
        self.remaining_usd = remaining_usd


@dataclass(frozen=True)
class CostReservation:
    max_tokens: int
    cost_usd: float


class CostBudget:
    """Prospectively reserves a conservative upper bound for provider calls."""

    _MESSAGE_OVERHEAD_TOKENS = 64

    def __init__(self, max_cost_usd: float, *, config: Any = None):
        self.config = config or app_settings
        self.max_cost_usd = max(float(max_cost_usd), 0.0)
        self._spent_usd = 0.0
        self._reserved_usd = 0.0
        self._lock = asyncio.Lock()

    @property
    def spent_usd(self) -> float:
        return self._spent_usd

    @property
    def remaining_usd(self) -> float:
        return max(
            self.max_cost_usd - self._spent_usd - self._reserved_usd,
            0.0,
        )

    @staticmethod
    def _input_token_upper_bound(system: str, user: str) -> int:
        # Provider tokenizers differ. A token cannot contain less than one input
        # byte, so UTF-8 byte length plus framing is a portable upper bound.
        return (
            len((system or "").encode("utf-8"))
            + len((user or "").encode("utf-8"))
            + CostBudget._MESSAGE_OVERHEAD_TOKENS
        )

    async def reserve(
        self,
        *,
        task: str,
        system: str = "",
        user: str,
        max_tokens: int,
        model: str | None = None,
        minimum_tokens: int = 1,
        require_full_max_tokens: bool = False,
    ) -> CostReservation:
        selected_model = model or self.config.model_for(task)
        requested_tokens = max(int(max_tokens), 1)
        minimum_tokens = max(min(int(minimum_tokens), requested_tokens), 1)
        input_tokens = self._input_token_upper_bound(system, user)
        input_cost = self.config.estimate_cost(input_tokens, 0, selected_model)
        output_unit_cost = self.config.estimate_cost(0, 1, selected_model)
        if (
            not math.isfinite(input_cost)
            or input_cost < 0.0
            or not math.isfinite(output_unit_cost)
            or output_unit_cost < 0.0
        ):
            raise CostBudgetExceeded(
                required_usd=float("inf"),
                remaining_usd=self.remaining_usd,
            )

        async with self._lock:
            remaining = self.remaining_usd
            if output_unit_cost <= 0.0:
                affordable_tokens = requested_tokens
            else:
                affordable_tokens = math.floor(
                    max(remaining - input_cost, 0.0) / output_unit_cost
                )
                affordable_tokens = min(affordable_tokens, requested_tokens)

            required_tokens = requested_tokens if require_full_max_tokens else minimum_tokens
            if affordable_tokens < required_tokens or input_cost > remaining + 1e-12:
                required = self.config.estimate_cost(
                    input_tokens,
                    required_tokens,
                    selected_model,
                )
                raise CostBudgetExceeded(
                    required_usd=required,
                    remaining_usd=remaining,
                )

            reserved = self.config.estimate_cost(
                input_tokens,
                affordable_tokens,
                selected_model,
            )
            if not math.isfinite(reserved) or reserved < 0.0:
                raise CostBudgetExceeded(
                    required_usd=float("inf"),
                    remaining_usd=remaining,
                )
            self._reserved_usd += reserved
            return CostReservation(
                max_tokens=affordable_tokens,
                cost_usd=reserved,
            )

    async def settle(
        self,
        reservation: CostReservation,
        actual_cost_usd: float,
    ) -> None:
        actual = float(actual_cost_usd)
        if not math.isfinite(actual) or actual < 0.0:
            actual = reservation.cost_usd
        async with self._lock:
            self._reserved_usd = max(
                self._reserved_usd - reservation.cost_usd,
                0.0,
            )
            self._spent_usd += actual
            if self._spent_usd > self.max_cost_usd + 1e-12:
                raise CostBudgetExceeded(
                    required_usd=actual,
                    remaining_usd=max(
                        self.max_cost_usd - (self._spent_usd - actual),
                        0.0,
                    ),
                )

    async def consume(self, reservation: CostReservation) -> None:
        """Conservatively consume a reservation when provider usage is unknown."""
        await self.settle(reservation, reservation.cost_usd)

    async def settle_response(
        self,
        reservation: CostReservation,
        response: Any,
        *,
        fallback_cost_usd: float | None = None,
    ) -> float:
        """Settle exact usage, or consume the bound when usage was estimated."""

        metadata = getattr(response, "metadata", {}) or {}
        usage_source = str(metadata.get("usage_source") or "").casefold()
        input_tokens = getattr(response, "input_tokens", 0)
        output_tokens = getattr(response, "output_tokens", 0)
        usage_is_estimated = bool(
            getattr(response, "usage_is_estimated", False)
            or metadata.get("usage_estimated", False)
            or metadata.get("input_tokens_estimated", False)
            or metadata.get("output_tokens_estimated", False)
            or usage_source in {"estimated", "mixed"}
            or not isinstance(input_tokens, int)
            or not isinstance(output_tokens, int)
            or input_tokens <= 0
            or output_tokens <= 0
        )
        if response is None or usage_is_estimated:
            await self.consume(reservation)
            return reservation.cost_usd

        raw_cost = metadata.get("estimated_cost_usd", fallback_cost_usd)
        try:
            actual_cost = float(raw_cost)
        except (TypeError, ValueError):
            actual_cost = reservation.cost_usd
        if not math.isfinite(actual_cost) or actual_cost < 0.0:
            actual_cost = reservation.cost_usd
        await self.settle(reservation, actual_cost)
        return actual_cost


class BaseAgent:
    """
    All agents inherit from this. Provides:
    - LLM call helpers (correct model for tier)
    - Structured output with mandatory reasoning_trace + citations
    """
    name: str = "base"
    version: str = "1.0"
    tier: str = "reasoning"

    def set_cost_budget(self, max_cost_usd: float) -> None:
        self._cost_budget = CostBudget(max_cost_usd, config=app_settings)
        self._tracked_tokens = TokenUsage()

    def model(self) -> str:
        return app_settings.model_for(self.tier)

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        raise NotImplementedError

    def eval_suite(self) -> dict[str, Any]:
        return {"canonical": [], "adversarial": [], "bias": []}

    async def _llm(self, system: str, user: str, max_tokens: int = 1024) -> tuple[str, TokenUsage]:
        reservation = None
        budget = getattr(self, "_cost_budget", None)
        if budget is not None:
            reservation = await budget.reserve(
                task=self.tier,
                model=self.model(),
                system=system,
                user=user,
                max_tokens=max_tokens,
                minimum_tokens=min(64, max_tokens),
            )
            max_tokens = reservation.max_tokens
        try:
            response = await gateway.generate(
                task=self.tier,
                model=self.model(),
                system=system,
                user=user,
                max_tokens=max_tokens,
            )
        except Exception:
            if budget is not None and reservation is not None:
                await budget.consume(reservation)
            raise
        usage = TokenUsage(
            input=response.input_tokens,
            output=response.output_tokens,
        )
        tracked_tokens = getattr(self, "_tracked_tokens", None)
        if tracked_tokens is not None:
            tracked_tokens.input += usage.input
            tracked_tokens.output += usage.output
        if budget is not None and reservation is not None:
            await budget.settle_response(
                reservation,
                response,
                fallback_cost_usd=app_settings.estimate_cost(
                    usage.input,
                    usage.output,
                    self.model(),
                ),
            )
        return response.text, usage

    def _cost(self, tokens: TokenUsage) -> float:
        token_cost = app_settings.estimate_cost(tokens.input, tokens.output, self.model())
        budget = getattr(self, "_cost_budget", None)
        if budget is None:
            return token_cost
        return max(token_cost, budget.spent_usd)


class StubAgent(BaseAgent):
    """
    Placeholder for agents not yet implemented.
    Returns a pass-through result so the pipeline works end-to-end.
    """

    def __init__(self, name: str = "stub"):
        self.name = name
        self.version = "0.0-stub"
        self.tier = "triage"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        return AgentOutput(
            result={"status": "stub", "agent": self.name, "goal": input.goal},
            confidence=0.5,
            reasoning_trace=[Step(
                description=f"Stub agent {self.name} executed — not yet implemented",
                output=None,
                confidence=0.5,
            )],
            citations=[],
            cost_usd=0.0,
            tokens=TokenUsage(),
            warnings=[f"Agent '{self.name}' is a stub — replace with real implementation"],
        )
