from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass
class TokenUsage:
    input: int = 0
    output: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output


@dataclass
class AgentBudget:
    max_cost_usd: float
    max_latency_ms: int
    model_tier: str  # triage | reasoning | frontier


@dataclass
class Step:
    description: str
    output: Any
    confidence: float


@dataclass
class Citation:
    source: str       # graph_node | memory | web | tool
    reference: str    # node id, url, memory key
    excerpt: str | None = None


@dataclass
class Tool:
    name: str
    description: str


@dataclass
class MemoryHandle:
    person_id: str
    session_id: str | None = None


@dataclass
class AgentInput:
    goal: str
    parameters: dict[str, Any]
    memory_handle: MemoryHandle
    tools: list[Tool]
    budget: AgentBudget


@dataclass
class AgentOutput:
    result: dict[str, Any]
    confidence: float           # 0.0–1.0
    reasoning_trace: list[Step] # NOT optional
    citations: list[Citation]   # NOT optional
    cost_usd: float
    tokens: TokenUsage
    warnings: list[str] = field(default_factory=list)


@runtime_checkable
class AgentProtocol(Protocol):
    name: str
    version: str

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput: ...
    def eval_suite(self) -> dict[str, Any]: ...
