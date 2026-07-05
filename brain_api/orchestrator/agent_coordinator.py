from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx

from ..models.agent import AgentBudget, AgentInput, AgentOutput, MemoryHandle, TokenUsage
from ..agents.registry import AGENT_REGISTRY
from ..career_context import merge_career_dna_summary

_DNA_URL = os.environ.get("CAREER_DNA_SERVICE_URL", "http://career_dna_service:8001")

MODEL_TIER_BY_AGENT = {
    "mentor":                  "frontier",
    "career_forecasting":      "reasoning",
    "planner":                 "triage",
    "research":                "reasoning",
    "execution":               "reasoning",
    "critic":                  "reasoning",
    "behavioral_intelligence":  "reasoning",
    "prediction":              "reasoning",
    "simulation":              "reasoning",
}

COST_CEILING_BY_TIER = {
    "triage":    0.0001,
    "reasoning": 0.003,
    "frontier":  0.03,
}


class AgentCoordinator:
    """
    Dispatches agents, injects Career DNA context, assembles final output.
    Shallow: sequential. Deep: planner → parallel workers → critic.
    """

    async def run(
        self,
        agents: list[str],
        strategy: str,
        goal: str,
        payload: dict[str, Any],
        person_id: str,
        session_id: str | None,
        budget: dict,
    ) -> dict[str, Any]:

        # Fetch Career DNA context once, but keep any caller-supplied persona
        # context. Batch matching and synthetic validation often pass a fresh
        # summary before the graph has been populated.
        fetched_summary = await self._fetch_career_dna_summary(person_id)
        career_dna_summary = merge_career_dna_summary(
            payload.get("career_dna_summary"),
            fetched_summary,
        )
        enriched_payload = {**payload, "career_dna_summary": career_dna_summary}

        memory_handle = MemoryHandle(person_id=person_id, session_id=session_id)
        outputs: list[AgentOutput] = []
        agents_invoked: list[str] = []
        total_cost = 0.0
        total_tokens = TokenUsage()

        if strategy == "shallow":
            for agent_name in agents:
                output = await self._run_agent(
                    agent_name, goal, enriched_payload, memory_handle, budget, context=outputs
                )
                outputs.append(output)
                agents_invoked.append(agent_name)
                total_cost += output.cost_usd
                total_tokens.input += output.tokens.input
                total_tokens.output += output.tokens.output

        else:
            # Deep: planner first → parallel workers → critic
            if "planner" in agents:
                planner_out = await self._run_agent(
                    "planner", goal, enriched_payload, memory_handle, budget, context=[]
                )
                outputs.append(planner_out)
                agents_invoked.append("planner")
                total_cost += planner_out.cost_usd
                total_tokens.input += planner_out.tokens.input
                total_tokens.output += planner_out.tokens.output

            worker_agents = [a for a in agents if a not in ("planner", "critic")]
            if worker_agents:
                worker_outputs = await asyncio.gather(*[
                    self._run_agent(a, goal, enriched_payload, memory_handle, budget, context=outputs)
                    for a in worker_agents
                ])
                for name, out in zip(worker_agents, worker_outputs):
                    outputs.append(out)
                    agents_invoked.append(name)
                    total_cost += out.cost_usd
                    total_tokens.input += out.tokens.input
                    total_tokens.output += out.tokens.output

            if "critic" in agents:
                critic_out = await self._run_agent(
                    "critic", goal, enriched_payload, memory_handle, budget, context=outputs
                )
                outputs.append(critic_out)
                agents_invoked.append("critic")
                total_cost += critic_out.cost_usd
                total_tokens.input += critic_out.tokens.input
                total_tokens.output += critic_out.tokens.output

        final = outputs[-1] if outputs else None
        return {
            "result": final.result if final else {},
            "confidence": min(o.confidence for o in outputs) if outputs else 0.0,
            "reasoning_trace": [step for o in outputs for step in o.reasoning_trace],
            "citations": [c for o in outputs for c in o.citations],
            "agents_invoked": agents_invoked,
            "cost_usd": total_cost,
            "tokens": total_tokens,
            "warnings": [w for o in outputs for w in o.warnings],
        }

    async def _run_agent(
        self,
        agent_name: str,
        goal: str,
        payload: dict[str, Any],
        memory_handle: MemoryHandle,
        budget: dict,
        context: list[AgentOutput],
    ) -> AgentOutput:
        agent_class = AGENT_REGISTRY.get(agent_name)
        if agent_class is None:
            from ..agents.base import StubAgent
            agent = StubAgent(name=agent_name)
        else:
            agent = agent_class()

        tier = MODEL_TIER_BY_AGENT.get(agent_name, "reasoning")
        agent_budget = AgentBudget(
            max_cost_usd=COST_CEILING_BY_TIER[tier],
            max_latency_ms=budget.get("max_latency_ms", 5000),
            model_tier=tier,
        )
        agent_input = AgentInput(
            goal=goal,
            parameters=payload,
            memory_handle=memory_handle,
            tools=[],
            budget=agent_budget,
        )
        try:
            return await agent.execute(agent_input, {"prior_outputs": context})
        except Exception as exc:
            from ..models.agent import Step

            message = f"Agent '{agent_name}' failed: {exc}"
            return AgentOutput(
                result={
                    "error": "agent_failed",
                    "agent": agent_name,
                    "message": str(exc),
                },
                confidence=0.0,
                reasoning_trace=[Step(
                    description=message,
                    output=None,
                    confidence=0.0,
                )],
                citations=[],
                cost_usd=0.0,
                tokens=TokenUsage(),
                warnings=[message],
            )

    async def _fetch_career_dna_summary(self, person_id: str) -> str:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(f"{_DNA_URL}/career-dna/{person_id}")
                if resp.status_code != 200:
                    return "No Career DNA available yet."
                data = resp.json()

                roles = data.get("roles", [])
                skills = data.get("skills", [])

                role_lines = []
                for r in roles[:4]:
                    current = " (current)" if r.get("is_current") else ""
                    role_lines.append(f"  - {r.get('title', '?')} at {r.get('employer', '?')}, {r.get('seniority', '?')}{current}")

                top_skills = [s.get("skill_id", "").replace("skill:", "") for s in skills if s.get("is_primary")][:8]

                lines = [
                    f"Career DNA for {person_id}:",
                    f"Roles ({len(roles)} total):",
                    *role_lines,
                    f"Primary skills: {', '.join(top_skills) or 'none ingested yet'}",
                ]
                return "\n".join(lines)

        except Exception:
            return "No Career DNA available yet."
